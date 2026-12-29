"""Open a local copy of a PDF and XLSX published to the shared Drive folders."""

import hashlib
import json
import logging
from io import BytesIO
import os
from pathlib import Path
from queue import Empty, LifoQueue
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Lock
import time
from urllib.parse import unquote, urlsplit
from zipfile import BadZipFile, ZipFile

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from datetime import timedelta
from django.db.models import Count, F, Max, Q
from django.utils import timezone

from .models import DeletedPlanRecord, LivePlanState, PdfPlan, SavedProject
from .project_service import MAX_PROJECT_BYTES, export_project, finite, import_shared_project, validate_pdf_source


class CloudUnavailable(Exception):
    def __init__(self, message, *, code='unavailable'):
        super().__init__(message)
        self.code = code


class DriveStorageError(CloudUnavailable, OSError):
    """Raised by GoogleDriveStorage so both CloudUnavailable and OSError handlers catch it."""
    def __init__(self, message, *, code='unavailable'):
        OSError.__init__(self, message)
        self.code = code


def command_json(command, message, *, timeout, env=None):
    try:
        result = subprocess.run(command, cwd=settings.BASE_DIR, capture_output=True, text=True,
                                encoding='utf-8', errors='replace', timeout=timeout, check=True, env=env)
        # The Supabase CLI can print its target before the JSON result.
        start = min((position for character in ('{', '[')
                     if (position := result.stdout.find(character)) >= 0), default=-1)
        if start < 0:
            raise ValueError
        return json.JSONDecoder().raw_decode(result.stdout[start:])[0]
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        code = 'command_failed'
        if isinstance(exc, FileNotFoundError):
            code = 'client_missing'
        elif isinstance(exc, PermissionError):
            code = 'client_permission'
        elif isinstance(exc, subprocess.TimeoutExpired):
            code = 'client_timeout'
        elif isinstance(exc, subprocess.CalledProcessError):
            detail = ((exc.stderr or '') + (exc.stdout or '')).lower()
            if 'necessary privileges' in detail or 'status 403' in detail:
                code = 'account_permission'
            elif 'access token not provided' in detail or 'status 401' in detail:
                code = 'account_authentication'
        elif isinstance(exc, ValueError):
            code = 'invalid_response'
        logging.getLogger(__name__).warning(
            'Cloud connector failed: code=%s executable=%s exit=%s',
            code, Path(command[0]).name, getattr(exc, 'returncode', None),
        )
        raise CloudUnavailable(message, code=code) from exc


def drive_command(*args):
    from .tenant_runtime import drive_environment
    env = drive_environment()
    if env is None and not (settings.BASE_DIR / 'gdrive-token.json').is_file():
        raise CloudUnavailable('Esta instalación necesita autorización para consultar los archivos de la nube.')
    result = command_json(
        ['node', str(settings.BASE_DIR / 'gdrive-sync-cli.js'), *args],
        'No se pudo consultar el almacenamiento en la nube. Revisa la conexión y los permisos.',
        timeout=65, env=env,
    )
    if not result.get('ok'):
        raise CloudUnavailable('No se pudo leer el proyecto en la nube.')
    return result


_CLOUD_PROJECTS_TTL = 5.0
_CLOUD_PROJECTS_LOCK = Lock()
_CLOUD_PROJECTS_CACHE = {}


def _cloud_cache_key():
    from .tenant_runtime import workspace
    company = workspace.get()
    return (getattr(company, 'company_id', None), id(drive_command))


def record_plan_deletion(*, cloud_key='', cloud_origin='', excel_id='', plan_name='', deleted_by=None, scope='global'):
    return None


def is_plan_tombstoned(*, cloud_key='', cloud_origin='', include_local=False):
    return False


def recent_deleted_plans(*, days=90, limit=200):
    return []


def catalog_revision_token():
    saved_agg = SavedProject.objects.aggregate(
        count=Count('id'),
        latest=Max('saved_at'),
        synced=Count('id', filter=Q(cloud_status='synced')),
    )
    plan_agg = PdfPlan.objects.filter(draft_of__isnull=True).aggregate(
        count=Count('id'),
        max_id=Max('id'),
        linked=Count('id', filter=~Q(cloud_origin='')),
    )
    latest_ts = saved_agg['latest'].isoformat() if saved_agg['latest'] else ''
    return (
        f"{saved_agg['count']}:{saved_agg['synced']}:{latest_ts}:"
        f"{plan_agg['count']}:{plan_agg['max_id'] or 0}:{plan_agg['linked']}"
    )


def invalidate_cloud_projects_cache():
    with _CLOUD_PROJECTS_LOCK:
        _CLOUD_PROJECTS_CACHE.clear()


def _deduplicate_cloud_rows(items):
    ordered = sorted(items, key=lambda item: item.get('date') or '', reverse=True)
    seen_keys = set()
    seen_ids = set()
    unique = []
    for item in ordered:
        item_id = item.get('id')
        key = item.get('projectKey') or item_id
        if (item_id and item_id in seen_ids) or (key and key in seen_keys):
            continue
        if item_id:
            seen_ids.add(item_id)
        if key:
            seen_keys.add(key)
        unique.append(item)
    return unique


def list_cloud_projects(*, force=False):
    key = _cloud_cache_key()
    now = time.monotonic()
    if not force:
        with _CLOUD_PROJECTS_LOCK:
            cached = _CLOUD_PROJECTS_CACHE.get(key)
            if cached and now - cached[0] < _CLOUD_PROJECTS_TTL:
                return [dict(item) for item in cached[1]]
    projects = _deduplicate_cloud_rows(drive_command('--list-projects')['projects'])
    stored_at = time.monotonic()
    with _CLOUD_PROJECTS_LOCK:
        cutoff = stored_at - (_CLOUD_PROJECTS_TTL * 2)
        for stale in [k for k, entry in _CLOUD_PROJECTS_CACHE.items() if entry[0] < cutoff]:
            _CLOUD_PROJECTS_CACHE.pop(stale, None)
        while len(_CLOUD_PROJECTS_CACHE) >= 64:
            _CLOUD_PROJECTS_CACHE.pop(next(iter(_CLOUD_PROJECTS_CACHE)), None)
        _CLOUD_PROJECTS_CACHE[key] = (stored_at, [dict(item) for item in projects])
    return projects


def project_title(name):
    return re.sub(r'(?: - \d{4}-\d\d-\d\d_\d\d-\d\d-\d\d)?\.pdf$', '', name, flags=re.I).strip()


def supabase_command():
    """Find the installed CLI, including npm's local cache on Windows."""
    cli = shutil.which('supabase')
    if cli and Path(cli).suffix.lower() not in ('.cmd', '.bat'):
        return [cli]
    candidates = []
    if cli:
        candidates.append(Path(cli).parent / 'node_modules' / 'supabase' / 'dist' / 'supabase.js')
    candidates.append(
        Path(os.getenv('APPDATA') or Path.home() / 'AppData' / 'Roaming')
        / 'npm' / 'node_modules' / 'supabase' / 'dist' / 'supabase.js')
    node = shutil.which('node')
    if node:
        for candidate in candidates:
            if candidate.is_file():
                return [node, str(candidate)]
    # `npx supabase` installs a native CLI in npm's cache, without adding it
    # to PATH. Reuse that installation instead of requiring another login.
    cache = Path(os.environ.get('npm_config_cache') or
                 Path(os.getenv('LOCALAPPDATA') or Path.home() / 'AppData' / 'Local') / 'npm-cache')
    binaries = list(cache.glob('_npx/*/node_modules/@supabase/cli-windows-x64/bin/supabase.exe'))
    if binaries:
        return [str(max(binaries, key=lambda path: path.stat().st_mtime))]
    raise CloudUnavailable('Configure la conexión PostgreSQL privada en SUPABASE_DATABASE_URL o '
                           'conexion-base-datos.txt. No se encontró un conector alternativo de Supabase.',
                           code='client_missing')


def supabase_database_url():
    """Return the private server connection without requiring a developer CLI login."""
    value = os.environ.get('SUPABASE_DATABASE_URL', '').strip()
    if not value:
        profile = settings.BASE_DIR / 'conexion-base-datos.txt'
        try:
            if profile.is_file():
                value = profile.read_text(encoding='utf-8-sig').strip()
        except (OSError, UnicodeError) as exc:
            raise CloudUnavailable('No se pudo leer la configuración privada de la base de datos.',
                                   code='database_configuration') from exc
    if value and (not value.startswith(('postgresql://', 'postgres://'))
                  or any(character.isspace() for character in value)):
        raise CloudUnavailable('La configuración privada de la base de datos no es válida.',
                               code='database_configuration')
    if value:
        try:
            parsed = urlsplit(value)
            # Reject example strings before attempting DNS or authentication. Never
            # include the URI in an exception: it contains the database password.
            placeholder = re.search(r'\[(?:tu[_ -]?password|your[_ -]?password|password)\]',
                                    unquote(parsed.password or ''), re.I)
            if not parsed.hostname or any(char in parsed.hostname for char in '<>') or placeholder:
                raise ValueError
            parsed.port
        except ValueError as exc:
            raise CloudUnavailable(
                'Complete la URI PostgreSQL privada en SUPABASE_DATABASE_URL o conexion-base-datos.txt; '
                'los valores de ejemplo no permiten conectarse.', code='database_configuration',
            ) from exc
    return value


_PG_POOL_LOCK = Lock()
_PG_POOLS = {}


def _pg_pool(key):
    with _PG_POOL_LOCK:
        pool = _PG_POOLS.get(key)
        if pool is None:
            pool = LifoQueue(maxsize=4)
            _PG_POOLS[key] = pool
        return pool


def _run_postgres_sql(connection, sql):
    with connection.cursor() as cursor:
        cursor.execute(sql, prepare=False)
        rows = []
        while True:
            if cursor.description is not None:
                rows = cursor.fetchall()
            if not cursor.nextset():
                break
    return {'rows': rows}


def postgres_query(database_url, sql, *, read_only):
    """Run SQL through PostgreSQL directly and return the CLI-compatible row shape."""
    try:
        import psycopg
        from psycopg.rows import dict_row
    except ImportError as exc:
        raise CloudUnavailable('Esta instalación no tiene el conector de la base de datos.',
                               code='client_missing') from exc
    connection_options = {
        'connect_timeout': 12,
        'autocommit': not read_only,
        'prepare_threshold': None,
        'row_factory': dict_row,
    }
    try:
        if 'test' in sys.argv:
            with psycopg.connect(database_url, **connection_options) as connection:
                if read_only:
                    # Psycopg emits BEGIN READ ONLY for this transaction. A startup
                    # option or a session SET can fail or leak across pooler clients.
                    connection.read_only = True
                return _run_postgres_sql(connection, sql)

        pool = _pg_pool((database_url, bool(read_only)))
        connection = None
        while connection is None:
            try:
                candidate = pool.get_nowait()
            except Empty:
                break
            if candidate.closed:
                continue
            connection = candidate
            try:
                result = _run_postgres_sql(connection, sql)
                if read_only:
                    connection.rollback()
                try:
                    pool.put_nowait(connection)
                except Exception:
                    connection.close()
                return result
            except (psycopg.OperationalError, psycopg.InterfaceError):
                try:
                    connection.close()
                except Exception:
                    pass
                connection = None
            except Exception:
                try:
                    if not connection.closed:
                        connection.rollback()
                        pool.put_nowait(connection)
                except Exception:
                    try:
                        connection.close()
                    except Exception:
                        pass
                raise

        connection = psycopg.connect(database_url, **connection_options)
        keep_connection = False
        try:
            if read_only:
                connection.read_only = True
            result = _run_postgres_sql(connection, sql)
            if read_only:
                connection.rollback()
            try:
                pool.put_nowait(connection)
                keep_connection = True
            except Exception:
                pass
            return result
        finally:
            if not keep_connection:
                try:
                    connection.close()
                except Exception:
                    pass
    except psycopg.Error as exc:
        state = getattr(exc, 'sqlstate', None)
        code = {
            '42P01': 'database_schema', '3F000': 'database_schema',
            '42883': 'database_schema', '42703': 'database_schema',
            '42501': 'database_permission', '28P01': 'database_authentication',
        }.get(state, 'database_query' if state else 'database_connection')
        logging.getLogger(__name__).warning(
            'Database connector failed: code=%s sqlstate=%s', code, getattr(exc, 'sqlstate', None),
        )
        raise CloudUnavailable(
            'No se pudo consultar la base de datos. Revisa la conexión y los permisos.', code=code,
        ) from exc


def cloud_schema():
    from .tenant_runtime import workspace
    company = workspace.get()
    return company.schema if company else 'public'


def company_sql(sql, schema):
    from sqlparse import tokens
    from sqlparse.lexer import tokenize

    parts = list(tokenize(sql))
    return ''.join(
        schema if value == 'public' and kind in tokens.Name and parts[index + 1:index + 2] == [(tokens.Punctuation, '.')]
        else value for index, (kind, value) in enumerate(parts)
    )


def supabase_query(sql, *, read_only):
    message = 'No se pudo consultar la base de datos. Revisa la conexión y los permisos.'
    database_url = supabase_database_url()
    schema = cloud_schema()
    if schema != 'public':
        if not database_url:
            raise CloudUnavailable(message, code='database_configuration')
        sql = company_sql(sql, schema)
    if database_url:
        return postgres_query(database_url, sql, read_only=read_only)
    command = supabase_command()
    workdir = os.environ.get('PLANOS_SUPABASE_WORKDIR')
    if not workdir:
        profile = settings.BASE_DIR / 'supabase-workdir.txt'
        try:
            if profile.is_file():
                workdir = profile.read_text(encoding='utf-8-sig').strip()
        except (OSError, UnicodeError) as exc:
            raise CloudUnavailable(message) from exc
    if workdir:
        directory = Path(workdir)
        if not directory.is_absolute() or not (directory / 'supabase' / '.temp' / 'project-ref').is_file():
            raise CloudUnavailable(message, code='project_configuration')
        command.extend(['--workdir', workdir])
    with TemporaryDirectory(prefix='planos-supabase-') as directory:
        query = Path(directory) / 'query.sql'
        query.write_text(sql, encoding='utf-8')
        flag = '--read-only' if read_only else '--yes'
        environment = os.environ.copy()
        environment.update(DO_NOT_TRACK='1', SUPABASE_TELEMETRY_DISABLED='1', SUPABASE_NO_UPDATE_NOTIFIER='1')
        result = command_json(
            [*command, '--agent=no', 'db', 'query', '--output', 'json', flag, '--file', str(query), '--remote'],
            message, timeout=30 if read_only else 90, env=environment,
        )
        # CLI v3 returns a JSON array for remote queries; native PostgreSQL and
        # older CLI releases use an object containing `rows`.
        if isinstance(result, list):
            result = {'rows': result}
        if not isinstance(result, dict) or not isinstance(result.get('rows'), list):
            raise CloudUnavailable('Supabase devolvió una respuesta de consulta no válida.', code='invalid_response')
        return result


def supabase_metadata(pdf_id, excel_id):
    if not all(re.fullmatch(r'[A-Za-z0-9_-]{1,128}', key) for key in (pdf_id, excel_id)):
        raise ValidationError('Los identificadores del proyecto en la nube no son válidos.')
    sql = f"""
    select p.name, p.display_settings, w.plan_mode,
        coalesce((select jsonb_agg(jsonb_build_object(
            'page', m.page, 'x', m.x, 'y', m.y, 'label', m.label, 'sheet', m.sheet_name,
            'has_area', m.has_area, 'area_radius_x', m.area_radius_x, 'area_radius_y', m.area_radius_y,
            'area_color', m.area_color, 'area_shape', m.area_shape, 'button_color', m.button_color,
            'show_description', m.show_description, 'piece_source',m.piece_source, 'button_scale',m.button_scale, 'category_id', m.category_id, 'category_name', c.name
        ) order by m.id) from public.pdf_markers m
        left join public.button_categories c on c.id = m.category_id where m.plan_id = p.id), '[]') as markers
    from public.pdf_plans p
    left join public.workbook_documents w on w.drive_file_id = '{excel_id}'
    where p.drive_file_id = '{pdf_id}' limit 1;
    """
    result = supabase_query(sql, read_only=True)
    return next(iter(result.get('rows', [])), None)


def saved_manifest(project, source, content):
    key = project.get('projectKey')
    if not key:
        return None
    saved = SavedProject.objects.filter(pdf_plan__cloud_key=key).only('content').first()
    if not saved:
        return None
    try:
        if not saved.content:
            return None
        with ZipFile(BytesIO(saved.content)) as archive:
            if archive.read('plan/source.pdf') == source and archive.read('workbooks/w1.xlsx') == content:
                return json.loads(archive.read('manifest.json'))
    except (BadZipFile, KeyError, ValueError, OSError, CloudUnavailable):
        pass
    return None


def workbook_version(project):
    return f"{project['excelId']}:{project['date']}"


def drive_pair_version(project):
    fields = ('projectKey', 'id', 'pdfRevision', 'excelId', 'excelRevision')
    values = [project.get(field) for field in fields]
    return values if all(isinstance(value, str) and value for value in values) else None


def drive_pair_checksums(project):
    fields = ('projectKey', 'id', 'pdfChecksum', 'excelId', 'excelChecksum')
    values = [project.get(field) for field in fields]
    if not all(isinstance(value, str) and value for value in values):
        return None
    return [values[0], values[1], values[2].lower(), values[3], values[4].lower()]


def drive_pair_matches(plan, remote):
    base_state = plan.cloud_base_state or {}
    saved_checksums = base_state.get('drive_checksums')
    latest_checksums = drive_pair_checksums(remote)
    if saved_checksums and latest_checksums:
        return saved_checksums == latest_checksums
    previous = base_state.get('drive_pair')
    latest = drive_pair_version(remote)
    if previous and latest:
        return previous == latest
    return workbook_version(remote) == plan.cloud_workbook_version


def snapshot_identity(project, metadata, portable):
    transport_fields = {'pdfChecksum', 'excelChecksum'}
    stable_project = {key: value for key, value in project.items() if key not in transport_fields}
    return hashlib.sha256(json.dumps([stable_project, metadata, portable], sort_keys=True).encode()).hexdigest()


def manifest_metadata(manifest):
    return {'name': manifest.get('name'), 'plan_mode': manifest.get('workbook_mode'), 'markers': manifest.get('markers'), 'display_settings':manifest.get('display_settings', {}), 'sectors': manifest.get('sectors', [])}


def _latest_mobile_manifest(project_key, excel_id, excel_sha256, expected_sheets):
    """Return the latest metadata-only manifest from app_mobile.projects when it matches Drive's XLSX."""
    if (not project_key or not excel_id or not excel_sha256
            or not re.fullmatch(r'[A-Za-z0-9_-]{1,120}', str(project_key))
            or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', str(excel_id))
            or not re.fullmatch(r'[a-fA-F0-9]{64}', str(excel_sha256))):
        return None
    from .models import RELONCAVI_COMPANY_ID
    from .tenant_runtime import workspace
    company = workspace.get()
    company_uuid = str(company.company_id) if company else str(RELONCAVI_COMPANY_ID)
    safe_key = str(project_key).replace("'", "''")
    safe_excel = str(excel_id).replace("'", "''")
    safe_sha = str(excel_sha256).lower()
    sql = (
        "SELECT manifest FROM app_mobile.projects "
        f"WHERE company_id = '{company_uuid}'::uuid "
        f"AND project_key = '{safe_key}' "
        "AND deleted_at IS NULL "
        f"AND files->'workbook'->>'id' = '{safe_excel}' "
        f"AND lower(COALESCE(files->'workbook'->>'sha256Checksum', '')) = '{safe_sha}' "
        "LIMIT 1;"
    )
    try:
        result = supabase_query(sql, read_only=True)
    except CloudUnavailable:
        return None
    rows = result.get('rows') if isinstance(result, dict) else None
    if not rows or not isinstance(rows[0], dict):
        return None
    manifest = rows[0].get('manifest')
    if isinstance(manifest, str):
        try:
            manifest = json.loads(manifest)
        except ValueError:
            return None
    if (not isinstance(manifest, dict)
            or manifest.get('format') != 'motor-plan-project'
            or manifest.get('version') != 3
            or manifest.get('kind') != 'pdf'
            or not isinstance(manifest.get('name'), str)
            or not manifest['name'].strip()
            or not isinstance(manifest.get('markers'), list)
            or not isinstance(manifest.get('sectors', []), list)):
        return None
    manifest_sheets = manifest.get('sheets')
    if not isinstance(manifest_sheets, list) or not manifest_sheets:
        return None
    names = [row.get('name') for row in manifest_sheets if isinstance(row, dict) and isinstance(row.get('name'), str)]
    if len(names) != len(manifest_sheets) or set(names) != set(expected_sheets):
        return None
    return manifest


def read_cloud_snapshot(pdf_id):
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', pdf_id):
        raise ValidationError('El identificador del plano en la nube no es válido.')
    with TemporaryDirectory(prefix='planos-drive-') as directory:
        result = drive_command('--read-project', '--drive-id', pdf_id, '--output', directory)
        project = result['project']
        portable = result.get('manifest')
        source = (Path(directory) / 'plan.pdf').read_bytes()
        content = (Path(directory) / 'project.xlsx').read_bytes()
    for field, data in (('pdfChecksum', source), ('excelChecksum', content)):
        if project.get(field) and project[field].lower() != hashlib.sha256(data).hexdigest():
            raise CloudUnavailable('Los archivos cambiaron durante la descarga. Vuelve a abrir el plano.')
    warning = ''
    metadata = None
    if portable is None:
        try:
            metadata = supabase_metadata(pdf_id, project['excelId'])
        except CloudUnavailable:
            warning = 'La base de datos no respondió al consultar los botones. El Excel completo está disponible en «Ver hojas de Excel».'
        if not metadata or not metadata.get('markers'):
            portable = saved_manifest(project, source, content)
        if not metadata and portable is None and not warning:
            warning = 'Este guardado no tiene coordenadas de botones en la base de datos. Puedes consultar sus hojas de Excel.'
    if portable is not None:
        if (not isinstance(portable, dict) or portable.get('format') != 'motor-plan-project'
                or portable.get('version') != 3 or portable.get('kind') != 'pdf'):
            raise ValidationError('El Excel contiene una configuración de proyecto incompatible.')
        expected_sheets = [
            row.get('name') for row in (portable.get('sheets') or [])
            if isinstance(row, dict) and isinstance(row.get('name'), str)
        ]
        if expected_sheets and project.get('projectKey') and project.get('excelId') and project.get('excelChecksum'):
            latest_manifest = _latest_mobile_manifest(
                project['projectKey'], project['excelId'], project['excelChecksum'], expected_sheets,
            )
            if latest_manifest is not None:
                portable = latest_manifest
        metadata = manifest_metadata(portable)
        warning = ''
    return project, source, content, metadata, portable, warning


def cloud_project_reference(pdf_id, *, excel_id=''):
    """Look up the pair without transferring file contents."""
    args = ['--publish-target', '--drive-id', pdf_id]
    if excel_id:
        args.extend(['--excel-id', excel_id])
    return drive_command(*args)['project']


def shared_publish_target(plan_id, pdf_id, source=None):
    """Resolve the original files; an explicit save replaces their current contents."""
    excel_id = ''
    if plan_id:
        version = PdfPlan.objects.filter(pk=plan_id).values_list('cloud_workbook_version', flat=True).first() or ''
        candidate = version.partition(':')[0]
        if re.fullmatch(r'[A-Za-z0-9_-]{1,128}', candidate):
            excel_id = candidate
    project = cloud_project_reference(pdf_id, excel_id=excel_id)
    if project is None:
        raise CloudUnavailable('El PDF original ya no está disponible en la nube.')
    return project


def has_unsynced_local_changes(plan):
    from .terminal_monitor import is_monitor_enabled

    statuses = ('pending', 'uploaded', 'partial', 'error', 'local') if is_monitor_enabled() else ('pending', 'uploaded', 'partial', 'error')
    return (
        SavedProject.objects.filter(pdf_plan=plan, cloud_status__in=statuses).exists()
        or LivePlanState.objects.filter(pdf_plan=plan, revision__gt=F('archived_revision')).exists()
    )


def _is_empty_cloud_stub(plan):
    """Metadata-only cloud stub (e.g. created by the APK) with no local PDF, SavedProject, or dirty drafts."""
    return (
        not plan.cloud_origin
        and not plan.source
        and not SavedProject.objects.filter(pdf_plan=plan).exists()
        and not plan.drafts.filter(draft_dirty=True).exists()
    )


def _plan_has_protected_local_data(plan):
    if plan.drafts.filter(draft_dirty=True).exists():
        return True
    if _is_empty_cloud_stub(plan):
        return False
    if has_unsynced_local_changes(plan):
        return True
    has_local_artifact = bool(plan.source) or SavedProject.objects.filter(pdf_plan=plan).exists()
    if not plan.cloud_origin and has_local_artifact and not SavedProject.objects.filter(pdf_plan=plan, cloud_status='synced').exists():
        return True
    return False


def _merge_duplicate_local_plans(canonical, user, pdf_id, project_key=''):
    if canonical is None:
        return
    scope = Q(cloud_origin=pdf_id)
    if project_key:
        scope |= Q(cloud_key=project_key)
    extra_ids = list(
        PdfPlan.objects.filter(scope, draft_of__isnull=True).exclude(pk=canonical.pk).values_list('pk', flat=True)
    )
    for extra_id in extra_ids:
        with transaction.atomic():
            extra = PdfPlan.objects.select_for_update().filter(pk=extra_id, draft_of__isnull=True).first()
            if not extra or _plan_has_protected_local_data(extra):
                continue
            should_adopt_key = bool(project_key and canonical.cloud_key != project_key and extra.cloud_key == project_key)
            _replace_cached_plan(extra, canonical, preserve_key=should_adopt_key)


def _read_embedded_sheets(wb_bytes, project_key, valid_sheets):
    """Extract sheet definitions from customXml/reloncavi-project.xml when intact."""
    import base64
    try:
        with ZipFile(BytesIO(wb_bytes)) as archive:
            info = archive.getinfo('customXml/reloncavi-project.xml')
            if info.file_size > 16 * 1024 * 1024:
                return None
            xml = archive.read(info).decode('utf-8', errors='replace')
    except (BadZipFile, KeyError, OSError, ValueError):
        return None
    match = re.search(r'<project xmlns="urn:reloncavi:project:1">([A-Za-z0-9+/=]+)</project>', xml)
    if not match:
        return None
    try:
        payload = json.loads(base64.b64decode(match.group(1)).decode('utf-8'))
    except (ValueError, UnicodeError):
        return None
    if not isinstance(payload, dict) or payload.get('version') != 1 or payload.get('projectKey') != project_key:
        return None
    manifest = payload.get('manifest')
    specs = manifest.get('sheets') if isinstance(manifest, dict) else None
    if not isinstance(specs, list) or not specs:
        return None
    names = [row.get('name') for row in specs if isinstance(row, dict) and isinstance(row.get('name'), str)]
    if len(names) != len(specs) or set(names) != set(valid_sheets):
        return None
    return specs


def sync_mobile_workbook(plan, user=None):
    """Refresh PostgreSQL's cached WorkbookDocument when mobile committed a newer XLSX to Drive."""
    if not plan or not getattr(plan, 'pk', None) or not getattr(plan, 'cloud_origin', '') or plan.draft_of_id:
        return False
    base = plan.cloud_base_state
    if not isinstance(base, dict) or not isinstance(base.get('mobile_workbook'), dict):
        return False
    if has_unsynced_local_changes(plan) or plan.drafts.filter(draft_dirty=True).exists():
        return False
    mobile_info = dict(base['mobile_workbook'])
    expected_sha = str(mobile_info.get('sha256') or '').lower()
    excel_id = str(mobile_info.get('excel_id') or '').strip()
    target_version = str(mobile_info.get('version') or '')

    current_sha = ''
    if plan.workbook_id:
        from .models import WorkbookDocument
        ref = plan.workbook.__dict__.get('content')
        if not isinstance(ref, str):
            ref = WorkbookDocument.objects.filter(pk=plan.workbook_id).values_list('content', flat=True).first() or ''
        if isinstance(ref, str) and ref and len(Path(ref).stem) == 64:
            current_sha = Path(ref).stem.lower()
        if not current_sha:
            try:
                current_sha = hashlib.sha256(bytes(plan.workbook.content)).hexdigest().lower()
            except OSError:
                current_sha = ''

    synced_cloud = base.get('synced_cloud') if isinstance(base.get('synced_cloud'), dict) else {}
    remote_wb_sha = str(synced_cloud.get('remote_workbook_sha256') or '').lower()
    same_as_last_upload = bool(
        expected_sha
        and synced_cloud.get('excel_id') == excel_id
        and remote_wb_sha == expected_sha
        and current_sha
        and str(synced_cloud.get('workbook_sha256') or '').lower() == current_sha
    )
    wb_bytes = None
    remote = None
    if not (expected_sha and (current_sha == expected_sha or same_as_last_upload)):
        args = ['--read-workbook', '--drive-id', plan.cloud_origin]
        if excel_id and re.fullmatch(r'[A-Za-z0-9_-]{1,128}', excel_id):
            args.extend(['--excel-id', excel_id])
        with TemporaryDirectory(prefix='planos-wb-') as directory:
            result = drive_command(*args, '--output', directory)
            remote = result.get('project') or {}
            wb_bytes = (Path(directory) / 'project.xlsx').read_bytes()
        actual_sha = hashlib.sha256(wb_bytes).hexdigest().lower()
        remote_sha = str(remote.get('excelChecksum') or '').lower()
        if remote_sha and remote_sha != actual_sha:
            raise CloudUnavailable('El Excel cambió durante la descarga. Reintenta abrir el plano.')
        if expected_sha and actual_sha != expected_sha and not remote_sha:
            raise CloudUnavailable('El Excel descargado no coincide con la versión publicada.')

    from .models import PlanWorkbookSheet, WorkbookDocument
    from .plan_workbook import store
    from .views import validate_excel
    from .xlsx_package import read_sheet_origins

    raw_name = str((remote or {}).get('excelName') or '')
    excel_name = (
        raw_name[:-5][:250] + '.xlsx'
        if raw_name.lower().endswith('.xlsx')
        else (plan.workbook.name if plan.workbook_id else f'{project_title(plan.name)[:250]}.xlsx')
    )
    sheets = None
    origins = {}
    if wb_bytes is not None:
        sheets = validate_excel(SimpleUploadedFile(excel_name, wb_bytes), max_bytes=MAX_PROJECT_BYTES, fast=True)
        origins = read_sheet_origins(wb_bytes)

    with transaction.atomic():
        locked = PdfPlan.objects.select_for_update().filter(pk=plan.pk, draft_of__isnull=True).first()
        if not locked:
            return False
        if has_unsynced_local_changes(locked) or locked.drafts.filter(draft_dirty=True).exists():
            return False
        current_base = locked.cloud_base_state if isinstance(locked.cloud_base_state, dict) else {}
        if current_base.get('mobile_workbook') != mobile_info:
            return False
        document = locked.workbook
        if wb_bytes is not None:
            actor = user if getattr(user, 'is_authenticated', False) else locked.imported_by
            mode = document.plan_mode if (document and document.plan_mode in ('template', 'imported')) else 'imported'
            if document is not None:
                if bytes(document.content) != wb_bytes:
                    store(document, wb_bytes, actor)
                elif document.name != excel_name:
                    document.name = excel_name
                    document.save(update_fields=['name'])
            else:
                document = WorkbookDocument.objects.create(
                    name=excel_name, content=wb_bytes, plan_mode=mode, updated_by=actor,
                )
            embedded_specs = _read_embedded_sheets(wb_bytes, locked.cloud_key, sheets)
            existing_sheets = {row.name: row for row in document.plan_sheets.all()}
            if embedded_specs is not None:
                spec_rows = embedded_specs
                listings = [row['name'] for row in spec_rows if row.get('is_listing')]
            else:
                used = set(locked.markers.exclude(sheet_name='').values_list('sheet_name', flat=True))
                listings = [s for s in sheets if s not in used and s.casefold().startswith('listado')]
                spec_rows = [
                    {
                        'name': s,
                        'is_listing': s in listings or bool(existing_sheets.get(s) and existing_sheets[s].is_listing and s not in used),
                        'is_primary': bool((listings and s == listings[0]) or (not listings and existing_sheets.get(s) and existing_sheets[s].is_primary)),
                        'is_protected': bool((listings and s == listings[0]) or (existing_sheets.get(s) and existing_sheets[s].is_protected)),
                        'listing_order': (listings.index(s) + 1) if s in listings else 0,
                        'origin_uuid': None,
                    }
                    for s in sheets
                ]
            PlanWorkbookSheet.objects.filter(workbook=document).delete()
            PlanWorkbookSheet.objects.bulk_create([
                PlanWorkbookSheet(
                    workbook=document,
                    name=row['name'],
                    is_listing=bool(row.get('is_listing')),
                    is_primary=bool(row.get('is_primary')),
                    is_protected=bool(row.get('is_protected', row.get('is_primary'))),
                    listing_order=int(row.get('listing_order') or 0),
                    origin_uuid=origins.get(row['name']) or row.get('origin_uuid') or (existing_sheets[row['name']].origin_uuid if row['name'] in existing_sheets else None),
                    created_by=actor,
                )
                for row in spec_rows
            ])
            locked.markers.filter(source_workbook__isnull=True).exclude(sheet_name='').update(workbook=document)
            synced_names = {row['name'] for row in spec_rows}
            stale_sources = list(
                locked.markers.filter(source_workbook__isnull=False, sheet_name__in=synced_names)
                .values_list('pk', 'source_workbook_id')
            )
            if stale_sources:
                stale_ids = [pk for pk, _ in stale_sources]
                stale_doc_ids = {doc_id for _, doc_id in stale_sources if doc_id}
                locked.markers.filter(pk__in=stale_ids).update(
                    workbook=document, source_workbook=None, source_sheet='', source_output='', source_revision=None,
                )
                WorkbookDocument.objects.filter(
                    pk__in=stale_doc_ids, plan_mode='source', markers__isnull=True,
                ).delete()
            locked.workbook = document
            locked.listing = document if listings else None

        next_base = dict(current_base)
        next_base.pop('mobile_workbook', None)
        if remote:
            pair = drive_pair_version(remote)
            checksums = drive_pair_checksums(remote)
            if pair:
                next_base['drive_pair'] = pair
            if checksums:
                next_base['drive_checksums'] = checksums
        locked.cloud_base_state = next_base or None
        update_fields = ['cloud_base_state']
        if wb_bytes is not None:
            update_fields.extend(['workbook', 'listing'])
        if remote and remote.get('excelId') and remote.get('date'):
            locked.cloud_workbook_version = workbook_version(remote)
            update_fields.append('cloud_workbook_version')
        elif target_version and not locked.cloud_workbook_version:
            locked.cloud_workbook_version = target_version
            update_fields.append('cloud_workbook_version')
        locked.save(update_fields=update_fields)

    plan.workbook = locked.workbook
    plan.workbook_id = locked.workbook_id
    plan.listing = locked.listing
    plan.listing_id = locked.listing_id
    plan.cloud_base_state = locked.cloud_base_state
    plan.cloud_workbook_version = locked.cloud_workbook_version
    return True


def open_cloud_project(pdf_id, user, replace_plan=None, *, merge_duplicates=False):
    from .authorization import can_access_plan
    from .views import validate_excel

    candidate_scope = Q(cloud_origin=pdf_id)
    if replace_plan and replace_plan.cloud_key:
        candidate_scope |= Q(cloud_key=replace_plan.cloud_key)
    candidates = PdfPlan.objects.filter(candidate_scope, cloud_snapshot__isnull=False, draft_of__isnull=True)
    candidates = [plan for plan in candidates
                  if ((plan.cloud_base_state or {}).get('drive_checksums') or (plan.cloud_base_state or {}).get('drive_pair'))
                  and can_access_plan(user, plan)]
    if candidates:
        reference = cloud_project_reference(pdf_id)
        if not reference or not reference.get('excelId'):
            raise CloudUnavailable('El par PDF y Excel ya no está disponible en la nube.')
        latest_checksums = drive_pair_checksums(reference)
        version = drive_pair_version(reference)
        previous = next((
            plan for plan in candidates
            if (latest_checksums and (plan.cloud_base_state or {}).get('drive_checksums') == latest_checksums)
            or (version and (plan.cloud_base_state or {}).get('drive_pair') == version)
        ), None)
        if previous:
            if replace_plan and previous.pk != replace_plan.pk:
                if not _replace_cached_plan(replace_plan, previous):
                    live = PdfPlan.objects.filter(pk=replace_plan.pk, draft_of__isnull=True).first()
                    if live:
                        return live, ''
            if merge_duplicates:
                _merge_duplicate_local_plans(previous, user, pdf_id, reference.get('projectKey') or '')
            return previous, ''

    project, source, content, metadata, portable, warning = read_cloud_snapshot(pdf_id)
    version = workbook_version(project)
    project_key = project.get('projectKey') if isinstance(project.get('projectKey'), str) else ''
    # Only the embedded manifest binds the configuration to the exact Drive
    # bytes. Legacy projects can get independent metadata updates in Supabase.
    pair = drive_pair_version(project) if portable and project.get('pdfChecksum') and project.get('excelChecksum') else None
    checksums = drive_pair_checksums(project) if portable else None
    identity = snapshot_identity(project, metadata, portable)
    previous = PdfPlan.objects.filter(cloud_snapshot=identity).first()
    if replace_plan and previous and previous.pk != replace_plan.pk:
        # Reuse an already validated download, preserving role assignments.
        if not _replace_cached_plan(replace_plan, previous):
            live = PdfPlan.objects.filter(pk=replace_plan.pk, draft_of__isnull=True).first()
            if live:
                return live, ''
    if previous:
        fields = {}
        if not previous.auto_save:
            fields['auto_save'] = True
        if not previous.cloud_workbook_version:
            fields.update(cloud_origin=pdf_id, cloud_workbook_version=version)
        if (pair or checksums) and previous.cloud_base_state:
            updated_state = dict(previous.cloud_base_state)
            if pair:
                updated_state['drive_pair'] = pair
            if checksums:
                updated_state['drive_checksums'] = checksums
            fields['cloud_base_state'] = updated_state
        if fields:
            PdfPlan.objects.filter(pk=previous.pk).update(**fields)
            for key, value in fields.items():
                setattr(previous, key, value)
        LivePlanState.objects.get_or_create(pdf_plan=previous, defaults={'revision': 1, 'archived_revision': 1})
        if merge_duplicates:
            _merge_duplicate_local_plans(previous, user, pdf_id, project_key)
        return previous, warning

    name = (metadata or {}).get('name') or project_title(project['name'])
    excel_name = project['excelName'][:-5][:250] + '.xlsx'
    pages = validate_pdf_source(source)
    sheets = validate_excel(SimpleUploadedFile(excel_name, content), max_bytes=MAX_PROJECT_BYTES, fast=True)
    markers = (metadata or {}).get('markers', [])
    if not isinstance(markers, list) or len(markers) > 5000 or any(
        not isinstance(marker, dict) or type(marker.get('page')) is not int or not 1 <= marker['page'] <= len(pages)
        or any(not finite(marker.get(axis)) or not 0 <= marker[axis] <= 1 for axis in ('x', 'y'))
        or not isinstance(marker.get('label', ''), str) or len(marker.get('label', '')) > 120
        or any(marker.get(key) is not None and (not isinstance(marker[key], str) or len(marker[key]) > limit)
               for key, limit in [('sheet', 31), ('category_id', 36), ('category_name', 80), ('area_color', 50)])
        or any(marker.get(key) is not None and (not finite(marker[key]) or not 0 < marker[key] <= 1)
               for key in ('area_radius_x', 'area_radius_y'))
        for marker in markers
    ):
        raise ValidationError('La configuración de botones no es válida para este PDF.')
    markers = [item.copy() for item in markers]
    for marker in markers:
        sheet = marker.get('sheet') or ''
        if sheet and sheet not in sheets:
            if portable is not None:
                raise ValidationError('La hoja de un botón no está en el Excel de este guardado.')
            warning = 'Se recuperaron los botones. Algunas fichas referenciadas faltan en el Excel almacenado en la nube.'
            sheet = ''
        marker.update(sheet=sheet, workbook='w1' if sheet else None, label=marker.get('label') or '',
                      has_area=bool(marker.get('has_area')), area_color=marker.get('area_color') or 'rgba(59, 130, 246, 0.25)')
    used = {marker['sheet'] for marker in markers}
    listings = [sheet for sheet in sheets if sheet not in used and sheet.casefold().startswith('listado')]
    mode = (metadata or {}).get('plan_mode')
    manifest = {'display_settings':(metadata or {}).get('display_settings', {}), 'workbook': 'w1', 'workbook_mode': mode if mode in ('template', 'imported') else 'imported', 'sheets': [
        {'name': sheet, 'is_listing': sheet in listings, 'is_primary': bool(listings and sheet == listings[0]),
         'listing_order': listings.index(sheet) + 1 if sheet in listings else 0}
        for sheet in sheets
    ]}
    if portable is not None:
        manifest = portable
    owner = (portable or {}).get('owner_username', '')
    if not isinstance(owner, str) or len(owner) > 150:
        raise ValidationError('El creador del plano publicado no es válido.')
    plan = PdfPlan(name=name[:255], size=len(source), pages=pages, imported_by=user, owner_username=owner, cloud_snapshot=identity,
                   cloud_origin=pdf_id, cloud_workbook_version=version, auto_save=True)
    if hasattr(plan, 'source_content'):
        plan.source_content = source
    try:
        with transaction.atomic():
            if replace_plan is not None:
                locked_replace = PdfPlan.objects.select_for_update().filter(pk=replace_plan.pk, draft_of__isnull=True).first()
                if locked_replace is not None and _plan_has_protected_local_data(locked_replace):
                    return locked_replace, ''
            import_shared_project(plan, source, markers,
                                  {'w1': {'name': excel_name, 'content': content, 'sheets': sheets}}, manifest, user,
                                  restore_maintenance=True)
            from .cloud_save import capture_base_state
            plan.cloud_base_state = capture_base_state(plan, source=source)
            if pair:
                plan.cloud_base_state['drive_pair'] = pair
            if checksums:
                plan.cloud_base_state['drive_checksums'] = checksums
            plan.save(update_fields=['cloud_base_state'])
            LivePlanState.objects.get_or_create(pdf_plan=plan, defaults={'revision': 1, 'archived_revision': 1})
            if replace_plan and replace_plan.pk != plan.pk:
                # Cloud copies are regenerated on demand; only local installs keep a zipped snapshot.
                bundle = b'' if getattr(settings, 'PLANOS_CLOUD_MODE', False) else export_project('pdf', plan, source=source)
                if not _replace_cached_plan(replace_plan, plan, content=bundle):
                    live = PdfPlan.objects.filter(pk=replace_plan.pk, draft_of__isnull=True).first()
                    if live:
                        plan.source.delete(save=False) if plan.source else None
                        plan.delete()
                        return live, ''
            if merge_duplicates:
                _merge_duplicate_local_plans(plan, user, pdf_id, project_key)
            if not replace_plan and project_key and len(project_key) <= 80 and plan.cloud_key != project_key:
                if not PdfPlan.objects.exclude(pk=plan.pk).filter(cloud_key=project_key).exists():
                    PdfPlan.objects.filter(pk=plan.pk).update(cloud_key=project_key)
                    plan.cloud_key = project_key
    except Exception as exc:
        if plan.source:
            plan.source.delete(save=False)
        if isinstance(exc, IntegrityError):
            previous = PdfPlan.objects.filter(cloud_snapshot=identity).first()
            if previous:
                if replace_plan and previous.pk != replace_plan.pk:
                    if not _replace_cached_plan(replace_plan, previous):
                        live = PdfPlan.objects.filter(pk=replace_plan.pk, draft_of__isnull=True).first()
                        if live:
                            return live, ''
                if merge_duplicates:
                    _merge_duplicate_local_plans(previous, user, pdf_id, project_key)
                return previous, warning
        raise
    return plan, warning


@transaction.atomic
def _replace_cached_plan(old, new, *, content=None, preserve_key=True):
    from .models import PlanEditGrant, PlanRole
    from .project_views import clear_plan_files
    locked_old = PdfPlan.objects.select_for_update().filter(pk=old.pk, draft_of__isnull=True).first()
    if locked_old is None or locked_old.pk == new.pk:
        return False
    if _plan_has_protected_local_data(locked_old):
        return False
    for role in PlanRole.objects.filter(pdf_plans=locked_old):
        role.pdf_plans.add(new)
    saved = SavedProject.objects.filter(pdf_plan=locked_old).first()
    if saved:
        SavedProject.objects.update_or_create(pdf_plan=new, defaults={
            'name': new.name, 'content': content if content is not None else export_project('pdf', new), 'saved_by': saved.saved_by,
            'cloud_status': 'synced', 'cloud_error': ''})
    original_key = locked_old.cloud_key
    if not preserve_key and original_key and new.cloud_key and original_key != new.cloud_key:
        for grant in PlanEditGrant.objects.filter(cloud_key=original_key):
            PlanEditGrant.objects.get_or_create(
                cloud_key=new.cloud_key,
                user_id=grant.user_id,
                defaults={'level': grant.level, 'sector_id': grant.sector_id},
            )
    clear_plan_files('pdf', locked_old)
    if preserve_key and original_key and new.cloud_key != original_key:
        PdfPlan.objects.filter(pk=new.pk).update(cloud_key=original_key)
        new.cloud_key = original_key
    return True
