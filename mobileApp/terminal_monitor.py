"""
Monitor en tiempo real para mostrar en la terminal todos los cambios que se
realizan mientras se prueba la aplicación (Planos, Botones, Área Circular,
Tablas Excel/CSV, y sincronización con Supabase Cloud y Google Drive).
"""

import hashlib
from collections import Counter
import json
import math
import os
import queue
import re
import subprocess
import time
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
from io import BytesIO
from types import SimpleNamespace
from zipfile import BadZipFile, ZipFile

from django.contrib.auth.signals import user_logged_in, user_logged_out
from django.db import transaction, close_old_connections
from django.db.models import Q
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver
from django.utils import timezone

from .models import (
    ButtonCategory,
    PdfMarker,
    PdfPlan,
    PlanWorkbookSheet,
    SavedMotor,
    SavedProject,
    WorkbookDocument,
)


_REGISTRATION_LOCK = threading.Lock()
_PINNED_CONTENT_REFS = Counter()


def is_content_ref_pinned(name):
    if not isinstance(name, str) or not name:
        return False
    with _REGISTRATION_LOCK:
        return _PINNED_CONTENT_REFS.get(name, 0) > 0


def _pin_content_refs(refs):
    if not refs:
        return
    with _REGISTRATION_LOCK:
        for ref in refs:
            if isinstance(ref, str) and ref:
                _PINNED_CONTENT_REFS[ref] += 1


def _unpin_content_refs(refs):
    released = []
    if not refs:
        return released
    with _REGISTRATION_LOCK:
        for ref in refs:
            if not isinstance(ref, str) or not ref:
                continue
            remaining = _PINNED_CONTENT_REFS.get(ref, 0) - 1
            if remaining <= 0:
                _PINNED_CONTENT_REFS.pop(ref, None)
                released.append(ref)
            else:
                _PINNED_CONTENT_REFS[ref] = remaining
    return released


@receiver(post_delete, sender=WorkbookDocument)
@receiver(post_delete, sender=SavedProject)
def delete_private_content(sender, instance, using, **kwargs):
    from django.core.files.storage import default_storage
    name = instance.__dict__.get('content')
    if not isinstance(name, str) or not name:
        return

    def remove():
        # Fixtures or copied records can share a reference. Also respect a
        # transaction rollback, in-flight cloud uploads, and still-live records.
        if is_content_ref_pinned(name):
            return
        if any(model.objects.using(using).filter(content=name).exists()
               for model in (WorkbookDocument, SavedProject)):
            return
        try:
            default_storage.delete(name)
        except OSError:
            _log_line('No se pudo retirar un archivo privado sin referencias.')

    transaction.on_commit(remove, using=using)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_FILE = os.path.join(BASE_DIR, 'debug_app.log')
GDRIVE_CLI = os.path.join(BASE_DIR, 'gdrive-sync-cli.js')

_CLOUD_WORKERS = 2 if (os.environ.get('RENDER') or os.environ.get('PLANOS_CLOUD_MODE', '').lower() in {'1', 'true', 'yes'}) else 4
_SYNC_EXECUTOR = ThreadPoolExecutor(max_workers=_CLOUD_WORKERS, thread_name_prefix='cloud-sync')


def is_monitor_enabled():
    if 'test' in sys.argv:
        return False
    from .tenant_runtime import workspace
    return workspace.get() is not None or os.environ.get('APP_TERMINAL_DEBUG') == '1' or 'runserver' in sys.argv


def is_terminal_debug_enabled():
    """Verbose per-event tracing, off by default so requests never pay for it."""
    return 'test' not in sys.argv and os.environ.get('APP_TERMINAL_DEBUG') == '1'


def _log_line(msg):
    try:
        print(msg, flush=True)
    except UnicodeEncodeError:
        encoding = sys.stdout.encoding or 'utf-8'
        print(msg.encode(encoding, errors='backslashreplace').decode(encoding), flush=True)
    if not is_terminal_debug_enabled():
        return
    try:
        with open(LOG_FILE, 'a', encoding='utf-8') as f:
            f.write(msg + '\n')
    except OSError:
        pass


def enqueue_sync_task(fn):
    if not is_monitor_enabled():
        return
    from .tenant_runtime import capture_workspace

    wrapped = capture_workspace(fn)

    def runner():
        close_old_connections()
        try:
            wrapped()
        except Exception as exc:
            _log_line(f"  ↳ [SYNC INFO] Error en tarea en segundo plano: {exc}")
        finally:
            close_old_connections()

    _SYNC_EXECUTOR.submit(runner)


_ORIGINAL_ENQUEUE_SYNC_TASK = enqueue_sync_task


def print_live_event(tag, title, lines):
    if not is_terminal_debug_enabled():
        return
    now = datetime.now().strftime('%H:%M:%S')
    border = '─' * 72
    output = [
        f"\n┌{border}",
        f"│ [{now}] [{tag}] {title}",
    ]
    for line in lines:
        output.append(f"│   • {line}")
    output.append(f"└{border}")
    _log_line('\n'.join(output))


_SQL_STATE = threading.local()


def reset_sql_rows():
    _SQL_STATE.rows = []


def last_sql_rows():
    """Rows returned by the last statement of the latest successful run_supabase_sql_sync call."""
    return list(getattr(_SQL_STATE, 'rows', []))


def run_supabase_sql_sync(description, sql_statement, attempts=3):
    from .cloud_projects import CloudUnavailable, supabase_query

    now = datetime.now().strftime('%H:%M:%S')
    reset_sql_rows()
    for attempt in range(attempts):
        try:
            result = supabase_query(sql_statement, read_only=False)
            _SQL_STATE.rows = result.get('rows', []) if isinstance(result, dict) else []
        except CloudUnavailable as exc:
            _log_line(f"  ↳ [{now}] [SUPABASE-CLOUD RETRY {attempt + 1}/3] {description}: {exc}")
            if attempt < attempts - 1:
                time.sleep(attempt + 1)
        else:
            _log_line(f"  ↳ [{now}] [SUPABASE-CLOUD OK] {description}")
            return True
    return False


def run_gdrive_upload_sync(file_path, file_name, assoc_key, local_key, extra_args=()):
    """Invoca gdrive-sync-cli.js (Node.js) para subir o actualizar el archivo en Google Drive."""
    from .tenant_runtime import drive_environment
    try:
        proc = subprocess.run(
            [
                'node', GDRIVE_CLI,
                '--fast-auth',
                '--upload',
                '--file', file_path,
                '--name', file_name,
                '--key', assoc_key,
                '--local-key', local_key,
                *extra_args,
            ],
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=45,
            env=drive_environment(),
        )
        now = datetime.now().strftime('%H:%M:%S')
        stdout = (proc.stdout or '').strip().splitlines()
        last_line = stdout[-1] if stdout else '{}'
        data = json.loads(last_line)
        if data.get('ok') and data.get('record'):
            rec = data['record']
            verb = {'updated': 'Actualizado en', 'reused': 'Reutilizado en'}.get(rec.get('action'), 'Subido a')
            _log_line(
                f"  ↳ [{now}] [GDRIVE-CLOUD OK] {verb} carpeta '{rec.get('folder_name')}': "
                f"'{rec.get('name')}' (Drive ID: {rec.get('drive_file_id')})"
            )
            return rec
        elif data.get('readonlyScope'):
            _log_line(
                f"  ↳ [{now}] [GDRIVE-CLOUD PERMISO REQUERIDO] No se pudo subir '{file_name}' porque el token "
                f"actual es de SOLO LECTURA ({data.get('currentScope')}). "
                f"Autoriza permiso de escritura con: node gdrive-sync-cli.js --exchange-code <CODIGO>"
            )
            return None
        else:
            _log_line(f"  ↳ [{now}] [GDRIVE-CLOUD WARN] '{file_name}': {data.get('error', 'Error desconocido')}")
            return None
    except Exception as exc:
        _log_line(f"  ↳ [GDRIVE-CLOUD INFO] Error al ejecutar puente Node.js: {exc}")
        return None


def sync_sql_to_supabase_async(description, sql_statement):
    enqueue_sync_task(lambda: run_supabase_sql_sync(description, sql_statement))


def category_upsert_sql(category):
    name = category.name.replace("'", "''")
    return f"""
    INSERT INTO public.button_categories (id, name)
    VALUES ('{category.pk}', '{name}')
    ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name;
    """


@receiver(post_save, sender=ButtonCategory)
def on_category_saved(sender, instance, using, **kwargs):
    sql = category_upsert_sql(instance)
    transaction.on_commit(lambda: sync_sql_to_supabase_async('Categoría de botón guardada', sql), using=using)
    if not kwargs.get('created') and SavedMotor.objects.filter(category=instance).exists():
        SavedMotor.objects.filter(category=instance).update(cloud_status='local')
        from .piece_service import queue_catalog_sync
        queue_catalog_sync()


@receiver(post_delete, sender=ButtonCategory)
def on_category_deleted(sender, instance, using, **kwargs):
    sql = f"DELETE FROM public.button_categories WHERE id = '{instance.pk}';"
    transaction.on_commit(lambda: sync_sql_to_supabase_async('Categoría de botón eliminada', sql), using=using)


@receiver(user_logged_in)
def on_user_login(sender, request, user, **kwargs):
    if not is_terminal_debug_enabled():
        return
    print_live_event(
        'SESIÓN INICIADA',
        f"Usuario '{user.username}' ingresó a la aplicación",
        [
            f"ID Usuario: {user.pk} | Email: {user.email or 'N/A'}",
            f"Rol Superusuario/Admin: {'SÍ' if user.is_superuser else 'Usuario Normal'}",
        ],
    )


@receiver(user_logged_out)
def on_user_logout(sender, request, user, **kwargs):
    if user and is_terminal_debug_enabled():
        print_live_event(
            'SESIÓN CERRADA',
            f"Usuario '{user.username}' cerró sesión",
            [f"ID Usuario: {user.pk}"],
        )


def _upload_drive_content(content, file_name, assoc_key, local_key, manifest=None, project_source=None, drive_target=None, project_source_sha256=None):
    if not content:
        return None
    with tempfile.TemporaryDirectory(prefix='planos-publish-') as directory:
        from pathlib import Path
        path = Path(directory)
        (path / 'content').write_bytes(content)
        extra = []
        if manifest is not None and (project_source is not None or project_source_sha256):
            (path / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
            if project_source is None and isinstance(project_source_sha256, str) and re.fullmatch(r'[0-9a-fA-F]{64}', project_source_sha256):
                extra = ['--manifest', str(path / 'manifest.json'), '--pdf-sha256', project_source_sha256.lower()]
            elif project_source is not None:
                (path / 'plan.source').write_bytes(project_source)
                extra = ['--manifest', str(path / 'manifest.json'), '--project-source', str(path / 'plan.source')]
        if drive_target:
            if drive_target.get('force'):
                extra += ['--force-replace']
            if drive_target.get('missing'):
                extra += ['--create-only']
            else:
                extra += ['--drive-id', drive_target['id'], '--modified-time', drive_target['modifiedTime']]
        return run_gdrive_upload_sync(str(path / 'content'), file_name, assoc_key, local_key, extra)


def _sync_pdf_plan_worker(plan_pk, plan_name, source, pages_list, file_name, assoc_key=None, drive_target=None, register=True):
    local_key = assoc_key or f"local_pdf_{plan_pk}"
    rec = _upload_drive_content(source, file_name, local_key, local_key, drive_target=drive_target)
    if not rec or not rec.get('drive_file_id'):
        return
    return _register_pdf_record(rec, plan_pk, plan_name, source, pages_list, assoc_key, drive_target) if register else rec


def _register_pdf_record(rec, plan_pk, plan_name, source, pages_list, assoc_key=None, drive_target=None, sql_only=False, source_size=None):
    local_key = assoc_key or f"local_pdf_{plan_pk}"
    drive_id = rec['drive_file_id']
    stream_url = rec.get('drive_stream_url', f"https://www.googleapis.com/drive/v3/files/{drive_id}?alt=media")
    preview_url = rec.get('drive_preview_url', f"https://drive.google.com/file/d/{drive_id}/preview")
    byte_len = int(source_size if source_size is not None else len(source))

    safe_name = plan_name.replace("'", "''")
    pages_json = json.dumps(pages_list or []).replace("'", "''")
    legacy_match = '' if (drive_target or not local_key.startswith('project_')) else f" OR (drive_file_id = '{local_key}' AND association_key = '{local_key}')"
    sql = f"""
    UPDATE public.pdf_plans
    SET association_key = '{local_key}',
        name = '{safe_name}',
        drive_file_id = '{drive_id}',
        size_bytes = {byte_len},
        pages_data = '{pages_json}',
        drive_stream_url = '{stream_url}',
        drive_preview_url = '{preview_url}'
    WHERE drive_file_id = '{drive_id}'{legacy_match};

    INSERT INTO public.pdf_plans (
        company_id, association_key, name, drive_file_id, drive_folder_id,
        size_bytes, pages_data, drive_stream_url, drive_preview_url
    )
    SELECT
        1, '{local_key}', '{safe_name}', '{drive_id}', '1d7sf6i8zPsi52JVQJuaPu-Vv25GHHXoX',
        {byte_len}, '{pages_json}', '{stream_url}', '{preview_url}'
    WHERE NOT EXISTS (
        SELECT 1 FROM public.pdf_plans WHERE drive_file_id = '{drive_id}'
    );
    """
    if sql_only:
        return sql
    rec['supabase_ok'] = run_supabase_sql_sync(
        f"Plano PDF '{plan_name}' sincronizado en Supabase (tabla pdf_plans, Drive ID: {drive_id})",
        sql,
    )
    return rec


@receiver(post_save, sender=PdfPlan)
def on_pdf_plan_saved(sender, instance, created, **kwargs):
    if not is_terminal_debug_enabled():
        return
    action = 'NUEVO PLANO PDF IMPORTADO' if created else 'PLANO PDF ACTUALIZADO'
    print_live_event(
        action,
        f"Plano PDF: '{instance.name}' (ID Local: {instance.pk})",
        [
            f"Páginas detectadas : {len(instance.pages or [])} página(s)",
            f"Tamaño del archivo : {instance.size:,} bytes",
            f"Carpeta Google Drive destino: pdf (1d7sf6i8zPsi52JVQJuaPu-Vv25GHHXoX)",
            f"Libro Excel vinculado ID: {instance.workbook_id or 'En creación...'}",
        ],
    )


@receiver(post_delete, sender=PdfPlan)
def on_plan_deleted(sender, instance, **kwargs):
    if instance.draft_of_id:
        return
    if not is_monitor_enabled() or getattr(instance, '_keep_cloud', False):
        return
    if not getattr(instance, '_force_cloud_delete', False):
        return
    project_key = instance.cloud_key
    if not isinstance(project_key, str) or not project_key.startswith('project_'):
        return
    using = kwargs.get('using')
    origin = getattr(instance, 'cloud_origin', '') or ''
    siblings = Q(cloud_key=project_key)
    if origin:
        siblings |= Q(cloud_origin=origin)
    if PdfPlan.objects.using(using).filter(siblings, draft_of__isnull=True).exists():
        return
    workbook_id = instance.workbook_id or instance.listing_id
    workbook_key = ''
    if workbook_id:
        references = Q(workbook_id=workbook_id) | Q(listing_id=workbook_id)
        if not (PdfPlan.objects.filter(references).exists()
                or SavedMotor.objects.filter(workbook_id=workbook_id).exists()):
            workbook_key = f'{project_key}_xlsx' if project_key.startswith('project_') else f'local_xlsx_{workbook_id}'

    def enqueue():
        enqueue_sync_task(lambda: _delete_drive_copy('excel', 'workbook_documents', workbook_key, project_key))
        enqueue_sync_task(lambda: _delete_drive_copy('pdf', 'pdf_plans', project_key, project_key))

    transaction.on_commit(enqueue, using=kwargs.get('using'))


def _delete_drive_copy(folder, table, local_key, project_key):
    from .tenant_runtime import drive_environment
    args = ['node', GDRIVE_CLI, '--delete', '--folder', folder, '--project-key', project_key]
    if local_key:
        args.extend(['--local-key', local_key])
    proc = subprocess.run(
        args,
        capture_output=True, text=True, encoding='utf-8', errors='replace',
        timeout=30,
        env=drive_environment(),
    )
    output = (proc.stdout or '').strip().splitlines()
    data = json.loads(output[-1]) if output else {}
    if not data.get('ok'):
        raise RuntimeError(f"Google Drive ({project_key}, {folder}): {data.get('error', 'no se pudo eliminar la copia')}")
    result = data['result']
    errors = result.get('errors', [])
    ids = result.get('driveFileIds', [])
    if local_key and not errors:
        ids.append(local_key)
    safe_key = project_key.replace("'", "''") if project_key.startswith('project_') else ''
    if ids or safe_key:
        id_clause = ''
        if ids:
            targets = ', '.join("'" + identifier.replace("'", "''") + "'" for identifier in ids)
            id_clause = f"drive_file_id IN ({targets})"
        assoc_clause = f"association_key = '{safe_key}'" if safe_key else ''
        where_clause = ' OR '.join(part for part in (id_clause, assoc_clause) if part)
        sql_parts = [f"DELETE FROM public.{table} WHERE {where_clause};"]
        if table == 'pdf_plans':
            saved_clauses = []
            if ids:
                targets = ', '.join("'" + identifier.replace("'", "''") + "'" for identifier in ids)
                saved_clauses.append(f"pdf_drive_file_id IN ({targets})")
            if safe_key:
                saved_clauses.append(f"association_key = '{safe_key}'")
            if saved_clauses:
                sql_parts.append(f"DELETE FROM public.saved_projects WHERE {' OR '.join(saved_clauses)};")
            if safe_key:
                sql_parts.append(
                    "DO $$ BEGIN "
                    "IF to_regclass('app_mobile.projects') IS NOT NULL THEN "
                    f"DELETE FROM app_mobile.projects WHERE project_key = '{safe_key}'; "
                    "END IF; "
                    "IF to_regclass('app_mobile.operations') IS NOT NULL THEN "
                    f"DELETE FROM app_mobile.operations WHERE entity = '{safe_key}'; "
                    "END IF; "
                    "END $$;"
                )
        run_supabase_sql_sync(
            f"Registros de {project_key} eliminados permanentemente de {table}",
            ' '.join(sql_parts),
        )
    if errors:
        raise RuntimeError(f"Google Drive ({project_key}, {folder}): {'; '.join(errors)}")
    if not result.get('deleted'):
        _log_line(f"  ↳ [GDRIVE-CLOUD INFO] No se encontró una copia {folder} para {project_key}.")


@receiver(post_save, sender=PdfMarker)
def on_pdf_marker_saved(sender, instance, created, **kwargs):
    if not is_terminal_debug_enabled():
        return
    action = 'BOTÓN CREADO EN PLANO PDF' if created else 'BOTÓN MODIFICADO EN PLANO PDF'
    has_area = bool(instance.has_area)
    rx_str = f"{instance.area_radius_x * 100:.1f}% (valor SQL: {instance.area_radius_x:.4f})" if instance.area_radius_x is not None else "NULL (No obligatorio)"
    ry_str = f"{instance.area_radius_y * 100:.1f}% (valor SQL: {instance.area_radius_y:.4f})" if instance.area_radius_y is not None else "NULL (No obligatorio)"

    print_live_event(
        action,
        f"Botón #{instance.pk} — Nombre: '{instance.label or f'Botón {instance.pk}'}'",
        [
            f"Plano PDF ID       : {instance.plan_id} | Página: {instance.page}",
            f"Coordenadas (X, Y) : X = {instance.x:.4f} ({instance.x * 100:.1f}%), Y = {instance.y:.4f} ({instance.y * 100:.1f}%)",
            f"Hoja Excel asignada: '{instance.sheet_name or 'Sin hoja'}'",
            f"Casilla Área Circular/Elíptica (has_area): {'✅ ACTIVADA' if has_area else '⬜ DESACTIVADA'}",
            f"Radio Horizontal (area_radius_x): {rx_str}",
            f"Radio Vertical   (area_radius_y): {ry_str}",
        ],
    )

    # Marker state is published atomically with its PDF/XLSX snapshot on Save.


@receiver(post_delete, sender=PdfMarker)
def on_pdf_marker_deleted(sender, instance, **kwargs):
    if not is_terminal_debug_enabled():
        return
    print_live_event(
        'BOTÓN ELIMINADO',
        f"Se eliminó el Botón #{instance.pk} ('{instance.label or 'Sin nombre'}')",
        [f"Plano ID: {instance.plan_id} | Página: {instance.page}"],
    )


@receiver(post_delete, sender=PdfMarker)
def delete_button_source(sender, instance, using, **kwargs):
    source_id = instance.source_workbook_id
    if not source_id:
        return
    if PdfMarker.objects.using(using).filter(source_workbook_id=source_id).exists():
        return
    WorkbookDocument.objects.using(using).filter(
        pk=source_id, plan_mode='source',
        pdf_workspaces__isnull=True, pdf_listings__isnull=True,
        markers__isnull=True, saved_motor__isnull=True,
    ).delete()


def _sync_workbook_worker(wb_pk, wb_revision, wb_plan_mode, wb_is_motor, content_bytes, assoc_key, drive_filename,
                          manifest=None, project_source=None, drive_target=None, register=True, project_source_sha256=None):
    local_key = f"{assoc_key}_xlsx" if assoc_key.startswith("project_") else f"local_xlsx_{wb_pk}"
    rec = _upload_drive_content(
        content_bytes, drive_filename, assoc_key, local_key, manifest, project_source, drive_target,
        project_source_sha256=project_source_sha256,
    )
    if not rec or not rec.get('drive_file_id'):
        return
    return _register_workbook_record(rec, wb_pk, wb_revision, wb_plan_mode, wb_is_motor, content_bytes,
                                     assoc_key, drive_filename, manifest, drive_target) if register else rec


_ORIGINAL_SYNC_PDF_WORKER = _sync_pdf_plan_worker
_ORIGINAL_SYNC_WORKBOOK_WORKER = _sync_workbook_worker


def _sheets_sql(drive_id, sheets):
    payload = json.dumps(sheets).replace("'", "''")
    return f"""
        DELETE FROM public.plan_workbook_sheets WHERE workbook_id IN
            (SELECT id FROM public.workbook_documents WHERE drive_file_id = '{drive_id}');
        INSERT INTO public.plan_workbook_sheets(workbook_id, name, is_listing, is_primary, is_protected, listing_order, origin_uuid)
        SELECT w.id, item->>'name', (item->>'is_listing')::boolean, (item->>'is_primary')::boolean,
            (item->>'is_protected')::boolean, (item->>'listing_order')::integer, item->>'origin_uuid'
        FROM public.workbook_documents w, jsonb_array_elements('{payload}'::jsonb) WITH ORDINALITY AS tabs(item, position)
        WHERE w.drive_file_id = '{drive_id}' ORDER BY position;
        """


def _refs_sql(drive_id, indices):
    references = json.dumps(indices)
    return f"""
        DELETE FROM public.workbook_button_description_refs WHERE workbook_id IN
            (SELECT id FROM public.workbook_documents WHERE drive_file_id = '{drive_id}');
        INSERT INTO public.workbook_button_description_refs(workbook_id, button_index, description_ref)
        SELECT w.id, idx::integer, 'drive:' || w.drive_file_id || '#markers/' || idx || '/descriptions'
        FROM public.workbook_documents w, jsonb_array_elements_text('{references}'::jsonb) AS buttons(idx)
        WHERE w.drive_file_id = '{drive_id}';
        """


def _listing_sql(assoc_key, drive_id, has_listing):
    listing = 'book.id' if has_listing else 'NULL'
    return f"""
        UPDATE public.pdf_plans AS plan
        SET workbook_id = book.id, listing_id = {listing}
        FROM public.workbook_documents AS book
        WHERE plan.company_id = book.company_id AND plan.association_key = '{assoc_key}'
          AND book.drive_file_id = '{drive_id}';
        """


def _plan_catalog_sql(drive_id, key, manifest, previous):
    """Tiny per-plan tables are replaced only when their saved value changed."""
    sheets = manifest['sheets']
    refs = [index for index, marker in enumerate(manifest['markers']) if marker.get('descriptions')]
    listing = bool(manifest.get('listing'))
    known = previous or {}
    sql = ''
    if previous is None or sheets != known.get('sheets'):
        sql += _sheets_sql(drive_id, sheets)
    if previous is None or refs != known.get('refs'):
        sql += _refs_sql(drive_id, refs)
    if previous is None or listing != known.get('listing'):
        sql += _listing_sql(key, drive_id, listing)
    return sql


def _register_workbook_record(rec, wb_pk, wb_revision, wb_plan_mode, wb_is_motor, content_bytes, assoc_key,
                              drive_filename, manifest=None, drive_target=None, sql_only=False):
    local_key = f"{assoc_key}_xlsx" if assoc_key.startswith("project_") else f"local_xlsx_{wb_pk}"
    drive_id = rec['drive_file_id']
    stream_url = rec.get('drive_stream_url', f"https://www.googleapis.com/drive/v3/files/{drive_id}?alt=media")

    safe_name = drive_filename.replace("'", "''")
    file_fmt = 'csv' if drive_filename.lower().endswith('.csv') else 'xlsx'
    legacy_match = '' if (drive_target or not assoc_key.startswith('project_')) else f" OR (drive_file_id = '{local_key}' AND association_key = '{assoc_key}')"
    if drive_target and drive_target.get('missing'):
        previous_id = drive_target.get('previous_id', '')
        if re.fullmatch(r'[A-Za-z0-9_-]{1,128}', previous_id):
            legacy_match = f" OR (drive_file_id = '{previous_id}' AND association_key = '{assoc_key}' AND NOT EXISTS (SELECT 1 FROM public.workbook_documents WHERE drive_file_id = '{drive_id}'))"
    sql = f"""
    UPDATE public.workbook_documents
    SET association_key = '{assoc_key}',
        name = '{safe_name}',
        plan_mode = '{wb_plan_mode or 'pdf'}',
        is_motor = {'TRUE' if wb_is_motor else 'FALSE'},
        drive_file_id = '{drive_id}',
        size_bytes = {len(content_bytes)},
        drive_stream_url = '{stream_url}',
        revision = {int(wb_revision or 1)},
        updated_at = CURRENT_TIMESTAMP
    WHERE drive_file_id = '{drive_id}'{legacy_match};

    INSERT INTO public.workbook_documents (
        company_id, association_key, name, file_format, plan_mode,
        drive_file_id, drive_folder_id, size_bytes, drive_stream_url, revision, is_motor
    )
    SELECT
        1, '{assoc_key}', '{safe_name}', '{file_fmt}', '{wb_plan_mode or 'pdf'}',
        '{drive_id}', '13sc_1Nt_LBWvKNlGPV42LLb6XP6Qd0-s',
        {len(content_bytes)}, '{stream_url}',
        {int(wb_revision or 1)}, {'TRUE' if wb_is_motor else 'FALSE'}
    WHERE NOT EXISTS (
        SELECT 1 FROM public.workbook_documents WHERE drive_file_id = '{drive_id}'
    );
    """
    if manifest is not None:
        sql += _sheets_sql(drive_id, manifest['sheets'])
        sql += _refs_sql(drive_id, [index for index, marker in enumerate(manifest['markers']) if marker.get('descriptions')])
    if (manifest or {}).get('kind') == 'pdf' or assoc_key.startswith('local_pdf_'):
        sql += _listing_sql(assoc_key, drive_id, manifest is None or bool(manifest['listing']))
    if sql_only:
        return sql
    rec['supabase_ok'] = run_supabase_sql_sync(
        f"Libro Excel '{drive_filename}' (Rev #{wb_revision}) sincronizado en Supabase (workbook_documents, Drive ID: {drive_id})",
        f'BEGIN; {sql} COMMIT;',
    )
    return rec


@receiver(post_save, sender=WorkbookDocument)
def on_workbook_saved(sender, instance, created, **kwargs):
    if not is_terminal_debug_enabled():
        return
    action = 'NUEVO LIBRO EXCEL CREADO' if created else 'CAMBIOS GUARDADOS EN LIBRO EXCEL'
    print_live_event(
        action,
        f"Libro Excel: '{instance.name}' (ID: {instance.pk})",
        [
            f"Revisión actual     : #{instance.revision}",
        ],
    )


@receiver(post_save, sender=PlanWorkbookSheet)
def on_sheet_saved(sender, instance, created, **kwargs):
    if created and is_terminal_debug_enabled():
        tipo = 'Listado de motores' if instance.is_listing else 'Ficha de motor'
        print_live_event(
            'HOJA DE EXCEL REGISTRADA',
            f"Hoja '{instance.name}' en Libro ID {instance.workbook_id}",
            [
                f"Tipo de hoja: {tipo}",
                f"Protegida   : {'Sí' if instance.is_protected else 'No'}",
            ],
        )


@receiver(post_save, sender=SavedProject)
def on_project_saved(sender, instance, created, **kwargs):
    if not is_terminal_debug_enabled():
        return
    action = 'PROYECTO GUARDADO EN BIBLIOTECA' if created else 'PROYECTO ACTUALIZADO EN BIBLIOTECA'
    print_live_event(
        action,
        f"Proyecto: '{instance.name}' (ID: {instance.pk})",
        [
            f"Plano PDF vinculado ID: {instance.pdf_plan_id or 'N/A'}",
        ],
    )


_DEFAULT_AREA_COLOR = 'rgba(59, 130, 246, 0.25)'


def _sql_text(value):
    return "'" + str(value).replace("'", "''") + "'"


def _sql_value(value):
    if value is None:
        return 'NULL'
    if isinstance(value, bool):
        return 'TRUE' if value else 'FALSE'
    if isinstance(value, float):
        return repr(value) if math.isfinite(value) else 'NULL'
    if isinstance(value, int):
        return str(value)
    return _sql_text(value)


def _has_mobile_file_integrity(meta):
    return bool(
        meta
        and re.fullmatch(r'[a-f0-9]{32}', str(meta.get('md5Checksum') or ''))
        and str(meta.get('size') or '').isdigit()
        and int(meta['size']) > 0
    )


def _mobile_project_manifest_sql(company_uuid, key, plan_name, manifest, *, files_update_sql='', insert_meta=None):
    if not re.fullmatch(r'[0-9a-fA-F-]{36}', str(company_uuid or '')) or not key:
        return ''
    manifest_json = _sql_text(json.dumps(manifest, ensure_ascii=False))
    if insert_meta is not None:
        owner = str(insert_meta.get('owner_username') or '')
        files_json = _sql_text(json.dumps({'source': insert_meta['source'], 'workbook': insert_meta['workbook']}))
        statement = (
            "INSERT INTO app_mobile.projects("
            "company_id, project_key, revision, name, kind, owner_username, manifest, files, updated_at, deleted_at"
            ") VALUES ("
            f"{_sql_text(company_uuid)}::uuid, {_sql_text(key)}, gen_random_uuid(), "
            f"{_sql_text(plan_name)}, 'pdf', {_sql_text(owner)}, {manifest_json}::jsonb, "
            f"{files_json}::jsonb, now(), NULL"
            ") ON CONFLICT (company_id, project_key) DO UPDATE SET "
            "revision = EXCLUDED.revision, name = EXCLUDED.name, owner_username = EXCLUDED.owner_username, "
            "manifest = EXCLUDED.manifest, "
            "files = (COALESCE(app_mobile.projects.files, '{}'::jsonb) - 'workbook_sheet_cache') || EXCLUDED.files, "
            "updated_at = now() "
            "WHERE app_mobile.projects.deleted_at IS NULL;"
        )
    else:
        statement = (
            "UPDATE app_mobile.projects "
            f"SET revision = gen_random_uuid(), name = {_sql_text(plan_name)}, "
            f"manifest = {manifest_json}::jsonb{files_update_sql}, updated_at = now() "
            f"WHERE company_id = {_sql_text(company_uuid)}::uuid "
            f"AND project_key = {_sql_text(key)} AND deleted_at IS NULL;"
        )
    inner = (
        "BEGIN "
        "IF to_regclass('app_mobile.projects') IS NOT NULL THEN "
        f"{statement} "
        "END IF; "
        "END;"
    )
    tag = '$rel_mob$'
    suffix = 0
    while tag in inner:
        suffix += 1
        tag = f'$rel_mob_{suffix}$'
    return f"DO {tag} {inner} {tag};\n"


def _mobile_file_json(record, name, *, fallback_size=0, fallback_sha=''):
    drive_id = record.get('drive_file_id') or ''
    if not drive_id:
        return None
    size_val = record.get('size_bytes')
    try:
        size_int = int(size_val) if size_val is not None else int(fallback_size or 0)
    except (TypeError, ValueError):
        size_int = int(fallback_size or 0)
    entry = {
        'id': drive_id,
        'name': record.get('name') or name,
    }
    if size_int > 0:
        entry['size'] = str(size_int)
    if record.get('md5_checksum'):
        entry['md5Checksum'] = str(record['md5_checksum']).lower()
    sha = record.get('sha256_checksum') or fallback_sha
    if sha:
        entry['sha256Checksum'] = str(sha).lower()
    if record.get('modified_time'):
        entry['modifiedTime'] = str(record['modified_time'])
    if record.get('drive_version'):
        entry['version'] = str(record['drive_version'])
    return entry


def _manifest_extra_sha256(manifest):
    """Hash portable fields not mirrored to SQL marker columns (sectors, descriptions, maintenance, defects)."""
    marker_extras = []
    for item in manifest.get('markers') or []:
        sector_id = item.get('sector_id') or ''
        descriptions = item.get('descriptions') or []
        maintenance = item.get('maintenance') or {}
        defects = item.get('maintenance_defects') or []
        maintenance_key = item.get('maintenance_key') or ''
        responsibles = item.get('maintenance_responsibles')
        supervisors = item.get('maintenance_supervisors')
        creator = item.get('button_creator') or ''
        if (sector_id or descriptions or maintenance or defects or maintenance_key
                or responsibles is not None or supervisors is not None or creator):
            marker_extras.append([
                item.get('page'), item.get('label', ''), item.get('sheet', ''),
                sector_id, descriptions, maintenance, defects,
                maintenance_key, responsibles, supervisors, creator,
            ])
    marker_extras.sort(key=lambda row: json.dumps(row, sort_keys=True, ensure_ascii=False))
    payload = {
        'sectors': manifest.get('sectors') or [],
        'marker_extras': marker_extras,
        'sheets_meta': [
            [
                row.get('name'), bool(row.get('is_listing')), bool(row.get('is_primary')),
                bool(row.get('is_protected')), int(row.get('listing_order') or 0),
                row.get('origin_uuid') or None,
            ]
            for row in (manifest.get('sheets') or [])
        ],
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()


def _marker_cloud_row(item):
    """The exact public.pdf_markers values that one saved button produces."""
    scale = item.get('button_scale')
    return {
        'page': int(item['page']), 'x': float(item['x']), 'y': float(item['y']),
        'label': item.get('label') or '', 'sheet': item.get('sheet') or '',
        'category_id': item.get('category_id'), 'category_name': item.get('category_name'),
        'has_area': bool(item.get('has_area', False)),
        'area_radius_x': item.get('area_radius_x'), 'area_radius_y': item.get('area_radius_y'),
        'area_color': item.get('area_color') or _DEFAULT_AREA_COLOR,
        'area_shape': item.get('area_shape') or 'ellipse',
        'button_color': item.get('button_color') or '',
        'show_description': bool(item.get('show_description', False)),
        'piece_source': bool(item.get('piece_source', False)),
        'button_scale': 1 if scale is None else scale,
    }


def _marker_plan_sql(pdf_id):
    return f"(SELECT p.id FROM public.pdf_plans p WHERE p.drive_file_id = {_sql_text(pdf_id)})"


def _marker_lock_sql(pdf_id):
    return f"SELECT 1 FROM public.pdf_plans WHERE drive_file_id = {_sql_text(pdf_id)} FOR UPDATE;\n"


def _marker_setval_sql():
    from .cloud_projects import cloud_schema
    return (f"SELECT setval(pg_get_serial_sequence('{cloud_schema()}.pdf_markers', 'id'),\n"
            "    GREATEST(COALESCE((SELECT max(id) FROM public.pdf_markers), 0) + 1, 1), false);\n")


def _marker_categories_sql(markers):
    payload = json.dumps(markers).replace("'", "''")
    return f"""INSERT INTO public.button_categories(id, name)
        SELECT DISTINCT (item->>'category_id')::uuid, item->>'category_name'
        FROM jsonb_array_elements('{payload}'::jsonb) item
        WHERE item->>'category_id' IS NOT NULL AND item->>'category_name' IS NOT NULL
        ON CONFLICT DO NOTHING;
    """


def _marker_insert_sql(pdf_id, markers, expected=None):
    """Insert buttons in list order; ``expected`` turns a wrong row count into an error."""
    payload = json.dumps(markers).replace("'", "''")
    insert = f"""INSERT INTO public.pdf_markers(plan_id, page, x, y, label, sheet_name, workbook_id,
        category_id, has_area, area_radius_x, area_radius_y, area_color, area_shape, button_color, show_description, piece_source, button_scale)
    SELECT p.id, (item->>'page')::int, (item->>'x')::float, (item->>'y')::float,
        COALESCE(item->>'label', ''), COALESCE(item->>'sheet', ''),
        CASE WHEN COALESCE(item->>'sheet', '') <> '' THEN p.workbook_id END,
        (SELECT c.id FROM public.button_categories c
         WHERE c.id::text = item->>'category_id' OR lower(c.name) = lower(item->>'category_name') LIMIT 1),
        COALESCE((item->>'has_area')::boolean, false), (item->>'area_radius_x')::float,
        (item->>'area_radius_y')::float, COALESCE(item->>'area_color', '{_DEFAULT_AREA_COLOR}'),
        COALESCE(item->>'area_shape', 'ellipse'), COALESCE(item->>'button_color', ''), COALESCE((item->>'show_description')::boolean, false), COALESCE((item->>'piece_source')::boolean,false), COALESCE((item->>'button_scale')::float,1)
    FROM public.pdf_plans p, jsonb_array_elements('{payload}'::jsonb) WITH ORDINALITY AS t(item, position)
    WHERE p.drive_file_id = {_sql_text(pdf_id)} ORDER BY t.position"""
    if expected is None:
        return insert + ';\n'
    return (f"WITH i AS ({insert} RETURNING id)\n"
            f"SELECT 1 / CASE WHEN (SELECT count(*) FROM i) = {int(expected)} THEN 1 ELSE 0 END;\n")


def _marker_update_sql(pdf_id, remote_id, row):
    sheet = _sql_text(row['sheet'])
    category = (f"(SELECT c.id FROM public.button_categories c WHERE c.id::text = {_sql_value(row['category_id'])} "
                f"OR lower(c.name) = lower({_sql_value(row['category_name'])}) LIMIT 1)")
    return (
        f"WITH u AS (UPDATE public.pdf_markers SET page = {int(row['page'])}, x = {_sql_value(row['x'])}, y = {_sql_value(row['y'])}, "
        f"label = {_sql_text(row['label'])}, sheet_name = {sheet}, "
        f"workbook_id = CASE WHEN {sheet} <> '' THEN (SELECT p.workbook_id FROM public.pdf_plans p WHERE p.drive_file_id = {_sql_text(pdf_id)}) END, "
        f"category_id = {category}, has_area = {_sql_value(row['has_area'])}, "
        f"area_radius_x = {_sql_value(row['area_radius_x'])}, area_radius_y = {_sql_value(row['area_radius_y'])}, "
        f"area_color = {_sql_text(row['area_color'])}, area_shape = {_sql_text(row['area_shape'])}, "
        f"button_color = {_sql_text(row['button_color'])}, show_description = {_sql_value(row['show_description'])}, "
        f"piece_source = {_sql_value(row['piece_source'])}, button_scale = {_sql_value(row['button_scale'])} "
        f"WHERE id = {int(remote_id)} AND plan_id = {_marker_plan_sql(pdf_id)} RETURNING id)\n"
        "SELECT 1 / CASE WHEN (SELECT count(*) FROM u) = 1 THEN 1 ELSE 0 END;\n")


def _marker_ids_sql(pdf_id):
    return ("SELECT m.id FROM public.pdf_markers m JOIN public.pdf_plans p ON p.id = m.plan_id "
            f"WHERE p.drive_file_id = {_sql_text(pdf_id)} ORDER BY m.id;")


def _sync_marker_snapshot(pdf_id, manifest, sql_only=False):
    """Replace only this project's saved buttons; local numeric IDs are not global."""
    markers = manifest.get('markers', [])
    sql = (_marker_lock_sql(pdf_id) + _marker_setval_sql() + _marker_categories_sql(markers)
           + f"DELETE FROM public.pdf_markers WHERE plan_id IN {_marker_plan_sql(pdf_id)};\n"
           + _marker_insert_sql(pdf_id, markers))
    if sql_only:
        return sql
    return run_supabase_sql_sync('Botones del proyecto guardado sincronizados', f'BEGIN; {sql} COMMIT;')


def _sync_marker_delta(pdf_id, previous, current, remote_ids):
    """SQL for only the buttons that changed, or None when remote rows cannot be addressed.

    ``previous``/``current`` map local button ids to their cloud rows and
    ``remote_ids`` maps them to ``public.pdf_markers.id``. Every UPDATE/DELETE
    checks its row count, so a diverged remote makes the transaction fail.
    Returns ``(sql, added_ids)``; empty SQL means nothing changed.
    """
    removed = [pk for pk in previous if pk not in current]
    changed = [pk for pk in current if pk in previous and previous[pk] != current[pk]]
    added = [pk for pk in current if pk not in previous]
    if any(not isinstance(remote_ids.get(pk), int) for pk in removed + changed):
        return None
    if not (removed or changed or added):
        return '', []
    touched = [current[pk] for pk in changed + added]
    sql = _marker_lock_sql(pdf_id)
    if added:
        sql += _marker_setval_sql()
    if touched:
        sql += _marker_categories_sql(touched)
    if removed:
        identifiers = ', '.join(str(remote_ids[pk]) for pk in removed)
        sql += (f"WITH d AS (DELETE FROM public.pdf_markers WHERE plan_id = {_marker_plan_sql(pdf_id)} "
                f"AND id IN ({identifiers}) RETURNING id)\n"
                f"SELECT 1 / CASE WHEN (SELECT count(*) FROM d) = {len(removed)} THEN 1 ELSE 0 END;\n")
    for pk in changed:
        sql += _marker_update_sql(pdf_id, remote_ids[pk], current[pk])
    if added:
        sql += _marker_insert_sql(pdf_id, [current[pk] for pk in added], expected=len(added))
    return sql, added


def _verify_saved_registration(kind, manifest, source, content, pdf_id, excel_id, key, revision, filename, source_size=None):
    """Confirm the exact saved data when a write response was lost or timed out."""
    from .cloud_projects import CloudUnavailable, supabase_query

    def literal(value):
        return "'" + str(value).replace("'", "''") + "'"
    def payload(value):
        return literal(json.dumps(value)) + '::jsonb'

    sheets = [{name: row.get(name) for name in ('name', 'is_listing', 'is_primary', 'is_protected', 'listing_order', 'origin_uuid')}
              for row in manifest['sheets']]
    references = [{'button_index': index, 'description_ref': f'drive:{excel_id}#markers/{index}/descriptions'}
                  for index, button in enumerate(manifest['markers']) if button.get('descriptions')]
    expected_markers = [{
        'page': button['page'], 'x': button['x'], 'y': button['y'], 'label': button.get('label', ''),
        'sheet': button.get('sheet', ''), 'category_name': button.get('category_name'),
        'has_area': button.get('has_area', False), 'area_radius_x': button.get('area_radius_x'),
        'area_radius_y': button.get('area_radius_y'), 'area_color': button.get('area_color') or 'rgba(59, 130, 246, 0.25)',
        'area_shape':button.get('area_shape', 'ellipse'), 'button_color':button.get('button_color', ''), 'show_description':button.get('show_description', False),
        'piece_source':button.get('piece_source',False), 'button_scale':button.get('button_scale',1),
        'workbook_drive_id': excel_id if button.get('sheet') else None,
    } for button in manifest['markers']] if kind == 'pdf' else []
    pdf_ok, markers_ok = 'TRUE', 'TRUE'
    if kind == 'pdf':
        src_bytes = int(source_size if source_size is not None else len(source))
        pdf_ok = f"EXISTS(SELECT 1 FROM public.pdf_plans WHERE drive_file_id={literal(pdf_id)} AND name={literal(manifest['name'])} AND size_bytes={src_bytes})"
        actual_markers = f"""COALESCE((SELECT jsonb_agg(jsonb_build_object(
            'page', m.page, 'x', m.x, 'y', m.y, 'label', m.label, 'sheet', m.sheet_name,
            'category_name', c.name, 'has_area', m.has_area, 'area_radius_x', m.area_radius_x,
            'area_radius_y', m.area_radius_y, 'area_color', m.area_color, 'workbook_drive_id', w.drive_file_id
            , 'area_shape', m.area_shape, 'button_color', m.button_color, 'show_description', m.show_description
            , 'piece_source', m.piece_source, 'button_scale', m.button_scale
        ) ORDER BY m.id) FROM public.pdf_markers m
            JOIN public.pdf_plans p ON p.id=m.plan_id
            LEFT JOIN public.button_categories c ON c.id=m.category_id
            LEFT JOIN public.workbook_documents w ON w.id=m.workbook_id
            WHERE p.drive_file_id={literal(pdf_id)}), '[]'::jsonb)"""
        # Supabase numeric columns can round coordinates to fewer decimals.
        # Compare every other field exactly and positions within 1e-12.
        markers_ok = f"""NOT EXISTS(SELECT 1 FROM
            jsonb_array_elements({actual_markers}) WITH ORDINALITY AS a(item, position)
            FULL JOIN jsonb_array_elements({payload(expected_markers)}) WITH ORDINALITY AS e(item, position) USING(position)
            WHERE a.item IS NULL OR e.item IS NULL
            OR (a.item - ARRAY['x','y','area_radius_x','area_radius_y']) <> (e.item - ARRAY['x','y','area_radius_x','area_radius_y'])
            OR EXISTS(SELECT 1 FROM unnest(ARRAY['x','y','area_radius_x','area_radius_y']) AS coordinates(field)
                WHERE ((a.item->>field) IS NULL) IS DISTINCT FROM ((e.item->>field) IS NULL)
                OR abs((a.item->>field)::double precision - (e.item->>field)::double precision) > 1e-12))"""
    sql = f"""SELECT {pdf_ok} AS pdf_ok, {markers_ok} AS markers_ok,
        EXISTS(SELECT 1 FROM public.workbook_documents WHERE drive_file_id={literal(excel_id)}
            AND association_key={literal(key)} AND revision={int(revision)}
            AND size_bytes={len(content)} AND name={literal(filename)})
        AND COALESCE((SELECT jsonb_agg(jsonb_build_object('name', s.name, 'is_listing', s.is_listing,
            'is_primary', s.is_primary, 'is_protected', s.is_protected, 'listing_order', s.listing_order,
            'origin_uuid', s.origin_uuid) ORDER BY s.id)
            FROM public.plan_workbook_sheets s JOIN public.workbook_documents w ON w.id=s.workbook_id
            WHERE w.drive_file_id={literal(excel_id)}), '[]'::jsonb) = {payload(sheets)}
        AND COALESCE((SELECT jsonb_agg(jsonb_build_object('button_index', r.button_index,
            'description_ref', r.description_ref) ORDER BY r.button_index)
            FROM public.workbook_button_description_refs r JOIN public.workbook_documents w ON w.id=r.workbook_id
            WHERE w.drive_file_id={literal(excel_id)}), '[]'::jsonb) = {payload(references)} AS workbook_ok;"""
    try:
        rows = supabase_query(sql, read_only=True).get('rows', [])
        return bool(rows and all(rows[0].get(name) is True for name in ('pdf_ok', 'workbook_ok', 'markers_ok')))
    except CloudUnavailable:
        return False


_PLAN_LOCKS = {}
_PLAN_LOCKS_GUARD = threading.Lock()


@contextmanager
def publication_lock(saved_pk):
    """Serialize Drive writes per project across threads and Django processes."""
    from django.db import connection
    from .tenant_runtime import workspace

    company = workspace.get()
    lock_key = (company.company_id if company else None, saved_pk)
    with _PLAN_LOCKS_GUARD:
        if len(_PLAN_LOCKS) > 512:
            for stale_key in [k for k, v in _PLAN_LOCKS.items() if not v.locked()]:
                _PLAN_LOCKS.pop(stale_key, None)
        thread_lock = _PLAN_LOCKS.setdefault(lock_key, threading.Lock())
    with thread_lock:
        if connection.vendor != 'postgresql':
            yield
            return
        with connection.cursor() as cursor:
            cursor.execute("SELECT hashtextextended(current_schema() || ':plan:' || %s, 0)", [str(saved_pk)])
            key = cursor.fetchone()[0]
            cursor.execute('SELECT pg_advisory_lock(%s)', [key])
            try:
                yield
            finally:
                cursor.execute('SELECT pg_advisory_unlock(%s)', [key])


class _FallbackPdfUploadRequired(Exception):
    pass


def _seq_item(seq, index, default=''):
    return seq[index] if isinstance(seq, (list, tuple)) and len(seq) > index and seq[index] else default


_SHEET_HASH_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix='sheet-hash-backfill')
_SHEET_HASH_BACKFILL_LOCK = threading.Lock()
_PENDING_SHEET_HASH_JOBS = {}
_SHEET_HASH_DRAINING = False


def _backfill_sheet_hashes(plan_pk, wb_version, workbook_sha256, workbook_content, rows, included_pks):
    from .cloud_save import build_sheets_state

    if not workbook_content or not rows or not wb_version or not workbook_sha256:
        return
    current_base = PdfPlan.objects.filter(
        pk=plan_pk, cloud_workbook_version=wb_version,
    ).values_list('cloud_base_state', flat=True).first()
    if (not isinstance(current_base, dict)
            or current_base.get('workbook_sha256') != workbook_sha256
            or isinstance(current_base.get('sheets'), dict)):
        return
    try:
        sheets_state = build_sheets_state(workbook_content, rows, included_pks)
    except Exception as exc:
        _log_line(f'  ↳ [SHEET HASH BACKFILL SKIP] plan={plan_pk}: {exc}')
        return
    with transaction.atomic():
        plan = PdfPlan.objects.select_for_update().filter(
            pk=plan_pk, cloud_workbook_version=wb_version,
        ).first()
        if not plan or not isinstance(plan.cloud_base_state, dict):
            return
        if (plan.cloud_base_state.get('workbook_sha256') != workbook_sha256
                or isinstance(plan.cloud_base_state.get('sheets'), dict)):
            return
        plan.cloud_base_state = {**plan.cloud_base_state, 'sheets': sheets_state}
        plan.save(update_fields=['cloud_base_state'])


def _schedule_sheet_hash_backfill(plan_pk, wb_version, workbook_sha256, workbook_content, rows, included_pks):
    global _SHEET_HASH_DRAINING
    if 'test' in sys.argv:
        _backfill_sheet_hashes(plan_pk, wb_version, workbook_sha256, workbook_content, rows, included_pks)
        return
    from .tenant_runtime import capture_workspace, workspace

    company = workspace.get()
    job_key = (company.company_id if company else None, plan_pk)
    job_args = (plan_pk, wb_version, workbook_sha256, workbook_content, rows, included_pks)

    def drain():
        global _SHEET_HASH_DRAINING
        try:
            while True:
                with _SHEET_HASH_BACKFILL_LOCK:
                    if not _PENDING_SHEET_HASH_JOBS:
                        _SHEET_HASH_DRAINING = False
                        return
                    next_key = next(iter(_PENDING_SHEET_HASH_JOBS))
                    _, job_fn, args = _PENDING_SHEET_HASH_JOBS.pop(next_key)
                close_old_connections()
                try:
                    job_fn(*args)
                except Exception as exc:
                    _log_line(f'  ↳ [SHEET HASH BACKFILL ERROR] {exc}')
                finally:
                    close_old_connections()
        except Exception:
            with _SHEET_HASH_BACKFILL_LOCK:
                _SHEET_HASH_DRAINING = False
            raise

    wrapped_job = capture_workspace(_backfill_sheet_hashes)
    with _SHEET_HASH_BACKFILL_LOCK:
        _PENDING_SHEET_HASH_JOBS[job_key] = (job_key, wrapped_job, job_args)
        if _SHEET_HASH_DRAINING:
            return
        _SHEET_HASH_DRAINING = True
    _SHEET_HASH_EXECUTOR.submit(drain)


def _run_gdrive_publish_batch(spec):
    from pathlib import Path
    from .cloud_projects import CloudUnavailable
    from .tenant_runtime import drive_environment

    with tempfile.TemporaryDirectory(prefix='planos-batch-') as directory:
        temp_dir = Path(directory)
        payload = {k: v for k, v in spec.items() if k not in ('workbookBytes', 'pdfBytes', 'manifest')}
        wb_path = temp_dir / 'workbook.xlsx'
        wb_path.write_bytes(spec['workbookBytes'])
        payload['workbookFile'] = str(wb_path)
        if spec.get('pdfBytes') is not None:
            pdf_path = temp_dir / 'source.pdf'
            pdf_path.write_bytes(spec['pdfBytes'])
            payload['pdfFile'] = str(pdf_path)
        if spec.get('manifest') is not None:
            manifest_path = temp_dir / 'manifest.json'
            manifest_path.write_text(json.dumps(spec['manifest']), encoding='utf-8')
            payload['manifestFile'] = str(manifest_path)
        spec_path = temp_dir / 'spec.json'
        spec_path.write_text(json.dumps(payload), encoding='utf-8')
        try:
            proc = subprocess.run(
                ['node', GDRIVE_CLI, '--fast-auth', '--publish-project', '--spec', str(spec_path)],
                capture_output=True, text=True, encoding='utf-8', errors='replace',
                timeout=120,
                env=drive_environment(),
            )
        except (subprocess.TimeoutExpired, OSError):
            raise CloudUnavailable('No se pudo comunicar con el almacenamiento en la nube. Se reintentará la sincronización automáticamente.')
        output = (proc.stdout or '').strip().splitlines()
        try:
            result = json.loads(output[-1]) if output else {}
        except (ValueError, TypeError):
            result = {}
        if not isinstance(result, dict):
            result = {}
        if result.get('ok'):
            return result
        raw_error = result.get('error')
        err_msg = str(raw_error or proc.stderr or '').strip()
        if 'FALLBACK_PDF_UPLOAD_REQUIRED' in err_msg:
            raise _FallbackPdfUploadRequired()
        _log_line(f"  ↳ [GDRIVE-CLOUD BATCH ERROR] {err_msg or f'exit {proc.returncode}'}")
        public_msg = str(raw_error).strip() if isinstance(raw_error, str) and raw_error.strip() else 'No se pudo subir el proyecto en la nube. Se reintentará la sincronización automáticamente.'
        raise CloudUnavailable(public_msg)


def queue_saved_project_sync(kind, plan, content, saved_at, *, content_reference=None, manifest=None,
                             document=None, marker_pks=None, live=False,
                             prefetched_base_state=None, prefetched_remote=None):
    """Publish one immutable save, then record its actual remote outcome.

    Files that did not change since the last confirmed publication are never
    uploaded again: the PDF and the workbook are compared by SHA-256 and, when
    both match, only the database rows that changed are written.
    """
    if not is_monitor_enabled():
        return
    from .cloud_projects import (CloudUnavailable, drive_pair_checksums, drive_pair_version,
                                 manifest_metadata, project_title, shared_publish_target, snapshot_identity, workbook_version)
    from .cloud_save import capture_base_state
    from .file_content import read_content
    from .models import WorkbookDocument
    from .plan_workbook import ensure_workbook
    from .project_service import build_project_manifest, open_plan_source
    from .tenant_runtime import workspace

    plan_pk, plan_name = plan.pk, plan.name
    plan_size = int(getattr(plan, 'size', 0) or 0)
    if document is None:
        document = ensure_workbook(plan)
    assoc_key = plan.cloud_key
    shared = bool(getattr(plan, 'cloud_origin', ''))
    pdf_id = getattr(plan, 'cloud_origin', '')
    timestamp = timezone.localtime(saved_at).strftime('%Y-%m-%d_%H-%M-%S')
    title = re.sub(r'\.(pdf|xlsx|csv)$', '', plan_name, flags=re.IGNORECASE).strip() or 'Plano'
    basename = f'{title[:255 - len(timestamp) - 8].rstrip()} - {timestamp}'
    workbook_args = document.pk, document.revision, document.plan_mode, document.is_motor
    previous_workbook_version = getattr(plan, 'cloud_workbook_version', '')
    has_snapshot = bool(getattr(plan, 'cloud_snapshot', None))
    pages = list(plan.pages)
    target = {'pdf_plan_id': plan_pk, 'saved_at': saved_at}
    saved_pk = SavedProject.objects.filter(**target).values_list('pk', flat=True).first()
    if content_reference is None:
        content_reference = SavedProject.objects.filter(**target).values_list('content', flat=True).get()

    from_zip, zip_bytes = False, content
    if manifest is None:
        if zip_bytes is None and content_reference:
            try:
                zip_bytes = read_content(content_reference)
            except OSError:
                zip_bytes = None
        if zip_bytes:
            try:
                with ZipFile(BytesIO(zip_bytes)) as archive:
                    manifest = json.loads(archive.read('manifest.json'))
                from_zip = True
            except (BadZipFile, KeyError, ValueError):
                zip_bytes = None
        if manifest is None:
            manifest, document, rows = build_project_manifest(plan, document=document)
            marker_pks = [row.pk for row in rows]
    if from_zip or (marker_pks is not None and len(marker_pks) != len(manifest['markers'])):
        marker_pks = None
    if from_zip:
        base_state = capture_base_state(plan, zip_bytes, document=document)
    elif prefetched_base_state is not None:
        base_state = prefetched_base_state
    else:
        base_state = capture_base_state(plan, manifest=manifest, document=document, marker_pks=marker_pks,
                                        previous_base=plan.cloud_base_state, include_sheet_hashes=not live)
    backfill_rows = None
    backfill_included = None
    if base_state.get('sheets') is None:
        used_sheets = {item['sheet'] for item in manifest.get('markers', [])}
        sheet_rows = list(document.plan_sheets.all())
        backfill_rows = [
            SimpleNamespace(
                pk=row.pk, name=row.name, is_listing=row.is_listing, is_primary=row.is_primary,
                is_protected=row.is_protected, listing_order=row.listing_order, origin_uuid=row.origin_uuid,
            ) for row in sheet_rows
        ]
        backfill_included = {
            row.pk for row in sheet_rows
            if row.name != 'Sin fichas' or row.is_listing or row.name in used_sheets
        }
    zip_bytes = None
    source_sha256, workbook_sha256 = base_state['source'], base_state['workbook_sha256']
    workbook_ref = document.__dict__.get('content')
    if not isinstance(workbook_ref, str):
        workbook_ref = WorkbookDocument.objects.filter(pk=document.pk).values_list('content', flat=True).first() or ''
    curr_rows = ({str(pk): _marker_cloud_row(item) for pk, item in zip(marker_pks, manifest['markers'])}
                 if marker_pks is not None else None)
    manifest_extra_sha256 = _manifest_extra_sha256(manifest)
    refs = [index for index, item in enumerate(manifest['markers']) if item.get('descriptions')]
    display = manifest.get('display_settings', {})
    company = workspace.get()
    from .models import RELONCAVI_COMPANY_ID
    company_uuid = str(company.company_id) if company else str(RELONCAVI_COMPANY_ID)
    active_key = (company.company_id if company else None, saved_pk or plan_pk, saved_at.isoformat())
    pinned_refs = tuple({ref for ref in (content_reference, workbook_ref) if isinstance(ref, str) and ref})
    pinned_now = [False]
    with _REGISTRATION_LOCK:
        _ACTIVE_PUBLISH_KEYS.add(active_key)
    SavedProject.objects.filter(**target).update(cloud_status='pending', cloud_error='', cloud_stage='queued', cloud_progress=5)
    queued_at = time.perf_counter()

    def wrap(body, pdf_drive_id, with_ids):
        tail = _marker_ids_sql(pdf_drive_id) if with_ids else 'SELECT true AS saved;'
        return f'BEGIN; {body} COMMIT; {tail}'

    def confirmed_ids(with_ids):
        """Map local button ids to the database ids returned by the last statement."""
        if not with_ids or curr_rows is None:
            return None
        found = [row['id'] for row in last_sql_rows() if isinstance(row, dict) and isinstance(row.get('id'), int)]
        return dict(zip(curr_rows, found)) if len(found) == len(curr_rows) else None

    def synced_state(pdf_drive_id, excel_drive_id, key, source_hash, workbook_hash, remote_ids, remote_workbook_sha256=''):
        data = {
            'pdf_id': pdf_drive_id, 'excel_id': excel_drive_id, 'key': key,
            'source_sha256': source_hash, 'workbook_sha256': workbook_hash,
            'manifest_extra_sha256': manifest_extra_sha256, 'title': title,
            'name': manifest['name'], 'display': display, 'sheets': manifest['sheets'], 'refs': refs,
            'listing': bool(manifest.get('listing')), 'revision': workbook_args[1], 'plan_mode': workbook_args[2],
            'markers': curr_rows, 'remote_marker_ids': remote_ids,
        }
        if remote_workbook_sha256:
            data['remote_workbook_sha256'] = str(remote_workbook_sha256).lower()
        return data

    def read_workbook_only():
        if content_reference:
            try:
                with ZipFile(BytesIO(read_content(content_reference))) as archive:
                    return archive.read('workbooks/w1.xlsx')
            except (BadZipFile, KeyError, OSError, ValueError):
                pass
        return read_content(workbook_ref)

    def read_source_only():
        if content_reference:
            try:
                with ZipFile(BytesIO(read_content(content_reference))) as archive:
                    if 'plan/source.pdf' in archive.namelist():
                        return archive.read('plan/source.pdf')
            except (BadZipFile, KeyError, OSError, ValueError):
                pass
        with open_plan_source('pdf', PdfPlan.objects.get(pk=plan_pk)) as stream:
            return stream.read()

    def _preserve_sheets(target_base, prev_base_state):
        if (target_base.get('sheets') is None
                and isinstance(prev_base_state, dict)
                and isinstance(prev_base_state.get('sheets'), dict)
                and prev_base_state.get('workbook_sha256') == target_base.get('workbook_sha256')
                and prev_base_state.get('sheet_names') == target_base.get('sheet_names')):
            return {**target_base, 'sheets': prev_base_state['sheets']}
        return target_base

    def publish():
        state, error = 'error', 'No se pudo almacenar el proyecto completo en la nube. Se reintentará la sincronización automáticamente.'
        completed = 5
        timings = []
        stage, started = 'queued', queued_at
        pdf_reused = unchanged = superseded = False
        current_pdf_id = pdf_id
        pending_backfill = None

        def is_superseded():
            return is_cloud_key_deleted(assoc_key, current_pdf_id) or not SavedProject.objects.filter(**target).exists()

        def next_stage(name):
            nonlocal stage, started
            now = time.perf_counter()
            timings.append(f'{stage}={(now - started) * 1000:.0f}ms')
            stage, started = name, now

        def progress(name, value):
            nonlocal completed
            next_stage(name)
            completed = value
            SavedProject.objects.filter(**target).update(cloud_stage=name, cloud_progress=value)

        def publish_unchanged(prev_base, prev_cloud, pdf_drive_id, workbook_version_now):
            """Both files match the last confirmed publication: write only changed rows."""
            nonlocal completed, superseded
            progress('database', 60)
            excel_drive_id, key = prev_cloud['excel_id'], prev_cloud['key']
            remote_ids = {str(pk): value for pk, value in (prev_cloud.get('remote_marker_ids') or {}).items()}
            pdf_literal = _sql_text(pdf_drive_id)
            name_sql = (f"UPDATE public.pdf_plans SET name = {_sql_text(plan_name)}, "
                        f"display_settings = {_sql_text(json.dumps(display))}::jsonb WHERE drive_file_id = {pdf_literal};\n")
            book_sql = (f"UPDATE public.workbook_documents SET revision = {int(workbook_args[1] or 1)}, "
                        f"plan_mode = {_sql_text(workbook_args[2] or 'pdf')}, updated_at = CURRENT_TIMESTAMP "
                        f"WHERE drive_file_id = {_sql_text(excel_drive_id)};\n")
            mobile_sql = _mobile_project_manifest_sql(company_uuid, key, plan_name, manifest)
            full_body = (name_sql + book_sql + _plan_catalog_sql(excel_drive_id, key, manifest, None)
                         + _sync_marker_snapshot(pdf_drive_id, manifest, sql_only=True) + mobile_sql)
            full_script = wrap(full_body, pdf_drive_id, True)
            delta = None
            if curr_rows is not None and isinstance(prev_cloud.get('markers'), dict):
                delta = _sync_marker_delta(pdf_drive_id, prev_cloud['markers'], curr_rows, remote_ids)
            script, with_ids = full_script, True
            if delta is not None:
                head = ''
                if manifest['name'] != prev_cloud.get('name') or display != prev_cloud.get('display'):
                    head += name_sql
                if list(workbook_args[1:3]) != [prev_cloud.get('revision'), prev_cloud.get('plan_mode')]:
                    head += book_sql
                head += _plan_catalog_sql(excel_drive_id, key, manifest, prev_cloud)
                with_ids = bool(delta[0].strip())
                if manifest_extra_sha256 != prev_cloud.get('manifest_extra_sha256') or head or with_ids:
                    head += mobile_sql
                body = head + delta[0]
                script = wrap(body, pdf_drive_id, with_ids) if body.strip() else None
            synced = synced_state(
                pdf_drive_id, excel_drive_id, key, source_sha256, workbook_sha256,
                remote_ids if delta is not None else {},
                remote_workbook_sha256=prev_cloud.get('remote_workbook_sha256') or '',
            )
            if script is None:
                database_ok = True
            else:
                if is_superseded():
                    superseded = True
                    return False
                merged_base = _preserve_sheets({**prev_base, **base_state}, prev_base)
                receipt = {'sql': full_script, 'pdf_pk': plan_pk, 'workbook_version': workbook_version_now,
                           'base_state': merged_base, 'synced_cloud': {**synced, 'remote_marker_ids': {}}}
                SavedProject.objects.filter(**target).update(cloud_receipt=receipt, cloud_status='uploaded', cloud_error='',
                                                             cloud_stage='database', cloud_progress=100)
                completed = 100
                database_ok = run_supabase_sql_sync('Cambios del plano registrados', script, attempts=1)
                if not database_ok and delta is not None and not is_superseded():
                    # The remote rows drifted or the reply was lost: rewrite this plan's rows in one transaction.
                    database_ok = run_supabase_sql_sync('Plano completo registrado en una transacción', full_script, attempts=1)
                    with_ids = True
            if not database_ok:
                return False
            ids = confirmed_ids(with_ids and script is not None)
            if ids is not None:
                synced['remote_marker_ids'] = ids
            elif script is not None and with_ids:
                synced['remote_marker_ids'] = {}
            merged_base = _preserve_sheets({**prev_base, **base_state}, prev_base)
            PdfPlan.objects.filter(pk=plan_pk, cloud_workbook_version=current_previous_workbook_version).update(
                cloud_base_state={**merged_base, 'synced_cloud': synced})
            return True

        try:
            if is_superseded():
                superseded = True
                return
            current_shared, current_pdf_id = shared, pdf_id
            current_previous_workbook_version, current_has_snapshot = previous_workbook_version, has_snapshot
            prev_base = {}
            latest = PdfPlan.objects.filter(pk=plan_pk).values(
                'cloud_origin', 'cloud_workbook_version', 'cloud_snapshot', 'cloud_base_state',
            ).first()
            if latest:
                current_pdf_id = latest['cloud_origin'] or ''
                current_shared = bool(current_pdf_id)
                current_previous_workbook_version = latest['cloud_workbook_version'] or ''
                current_has_snapshot = bool(latest['cloud_snapshot'])
                prev_base = latest['cloud_base_state'] if isinstance(latest['cloud_base_state'], dict) else {}
            prev_cloud = prev_base.get('synced_cloud')
            if not isinstance(prev_cloud, dict):
                prev_cloud = None
            progress('preparing', 10)
            same_pdf = bool(
                current_shared and prev_cloud and prev_cloud.get('pdf_id') == current_pdf_id
                and prev_cloud.get('excel_id') and prev_cloud.get('key')
                and prev_cloud.get('source_sha256') == source_sha256
                and (prev_cloud.get('title') or '').casefold() == title.casefold()
            )
            if same_pdf and prev_cloud.get('workbook_sha256') == workbook_sha256 and not isinstance(prev_base.get('mobile_workbook'), dict):
                unchanged = pdf_reused = True
                database_ok = publish_unchanged(prev_base, prev_cloud, current_pdf_id, current_previous_workbook_version)
                if superseded:
                    return
                state = 'synced' if database_ok else 'uploaded'
                error = ''
                return
            workbook_content = read_workbook_only()
            source = None
            key = assoc_key
            pdf_options, workbook_options = {}, {}
            remote = None
            use_batched = (
                _sync_pdf_plan_worker is _ORIGINAL_SYNC_PDF_WORKER
                and _sync_workbook_worker is _ORIGINAL_SYNC_WORKBOOK_WORKER
            )
            known_key = (
                (prev_cloud.get('key') if prev_cloud else '')
                or _seq_item(prev_base.get('drive_checksums'), 0)
                or _seq_item(prev_base.get('drive_pair'), 0)
                or ''
            )
            known_pdf_sha = (
                (prev_cloud.get('source_sha256') if prev_cloud else '')
                or _seq_item(prev_base.get('drive_checksums'), 2)
                or prev_base.get('source')
                or ''
            )
            previous_excel_id = (
                current_previous_workbook_version.partition(':')[0]
                or (prev_cloud.get('excel_id') if prev_cloud else '')
                or _seq_item(prev_base.get('drive_checksums'), 3)
                or _seq_item(prev_base.get('drive_pair'), 3)
            )
            known_title = (prev_cloud.get('title') if prev_cloud else '') or prev_base.get('name') or ''
            if current_shared:
                if not current_pdf_id:
                    raise CloudUnavailable('Vuelve a abrir la versión de la nube para vincular el Excel original.')
                if use_batched and prefetched_remote is None and re.fullmatch(r'[A-Za-z0-9_-]{1,120}', str(known_key)) and known_pdf_sha:
                    remote = None
                    key = str(known_key)
                else:
                    remote = prefetched_remote if prefetched_remote is not None else shared_publish_target(plan_pk, current_pdf_id)
                    key = remote['projectKey']
                    if not re.fullmatch(r'[A-Za-z0-9_-]{1,120}', key):
                        raise CloudUnavailable('El proyecto original tiene una asociación no válida en la nube.')
                    pdf_options['drive_target'] = {'id': current_pdf_id, 'modifiedTime': remote['pdfVersion'], 'force': True}
                    if remote.get('excelId'):
                        workbook_options['drive_target'] = {'id': remote['excelId'], 'modifiedTime': remote['date'], 'force': True}
                    else:
                        workbook_options['drive_target'] = {
                            'missing': True, 'previous_id': previous_excel_id, 'force': True,
                        }
            actual_workbook_sha256 = hashlib.sha256(workbook_content).hexdigest()
            can_reuse_pdf = bool(
                current_shared and (
                    (remote and remote.get('id') and remote.get('pdfChecksum')
                     and str(remote['pdfChecksum']).lower() == source_sha256
                     and project_title(remote.get('name', '')).casefold() == title.casefold())
                    or (remote is None and known_pdf_sha and str(known_pdf_sha).lower() == source_sha256
                        and (not known_title or project_title(str(known_title)).casefold() == title.casefold()))
                )
            )
            if is_superseded():
                superseded = True
                return
            if use_batched:
                progress('excel' if can_reuse_pdf else 'pdf', 45 if can_reuse_pdf else 20)
                batch_spec = {
                    'shared': current_shared,
                    'pdfId': current_pdf_id,
                    'expectedExcelId': previous_excel_id,
                    'associationKey': key,
                    'pdfLocalKey': assoc_key or f'local_pdf_{plan_pk}',
                    'workbookLocalKey': f"{key}_xlsx" if key.startswith('project_') else f'local_xlsx_{workbook_args[0]}',
                    'pdfName': f'{basename}.pdf',
                    'workbookName': f'{basename}.xlsx',
                    'pdfSha256': source_sha256,
                    'forceReplace': True,
                    'remote': remote,
                    'workbookBytes': workbook_content,
                    'manifest': manifest,
                }
                if not can_reuse_pdf:
                    source = read_source_only()
                    batch_spec['pdfSha256'] = hashlib.sha256(source).hexdigest()
                    batch_spec['pdfBytes'] = source
                try:
                    batch_res = _run_gdrive_publish_batch(batch_spec)
                except _FallbackPdfUploadRequired:
                    if not current_shared or batch_spec.get('pdfBytes') is not None:
                        raise CloudUnavailable('No se pudo subir el proyecto en la nube.')
                    source = read_source_only()
                    batch_spec['pdfSha256'] = hashlib.sha256(source).hexdigest()
                    batch_spec['pdfBytes'] = source
                    progress('pdf', 20)
                    batch_res = _run_gdrive_publish_batch(batch_spec)
                if not batch_res or not batch_res.get('pdf') or not batch_res.get('workbook'):
                    raise RuntimeError('No se pudo subir el proyecto en la nube.')
                if batch_res.get('remote'):
                    remote = batch_res['remote']
                    key = remote.get('projectKey') or key
                    if current_shared:
                        pdf_options.setdefault('drive_target', {
                            'id': current_pdf_id,
                            'modifiedTime': remote.get('pdfVersion') or '',
                            'force': True,
                        })
                        if not workbook_options.get('drive_target'):
                            if remote.get('excelId'):
                                workbook_options['drive_target'] = {
                                    'id': remote['excelId'],
                                    'modifiedTime': remote.get('date') or '',
                                    'force': True,
                                }
                            else:
                                workbook_options['drive_target'] = {
                                    'missing': True,
                                    'previous_id': previous_excel_id,
                                    'force': True,
                                }
                pdf = batch_res['pdf']
                book = batch_res['workbook']
                pdf_reused = pdf.get('action') == 'reused'
            elif can_reuse_pdf:
                progress('excel', 45)
                pdf = {
                    'drive_file_id': remote['id'],
                    'name': remote['name'],
                    'modified_time': remote['pdfVersion'],
                    'drive_version': remote.get('pdfRevision'),
                    'sha256_checksum': remote['pdfChecksum'],
                    'md5_checksum': remote.get('pdfMd5'),
                    'size_bytes': int(remote['pdfSize']) if remote.get('pdfSize') else None,
                    'action': 'reused',
                }
                pdf_reused = True
                if _sync_workbook_worker is _ORIGINAL_SYNC_WORKBOOK_WORKER:
                    book = _sync_workbook_worker(
                        *workbook_args, workbook_content, key, f'{basename}.xlsx',
                        manifest, None, register=False, project_source_sha256=source_sha256, **workbook_options,
                    )
                else:
                    source = read_source_only()
                    book = _sync_workbook_worker(
                        *workbook_args, workbook_content, key, f'{basename}.xlsx',
                        manifest, source, register=False, **workbook_options,
                    )
            else:
                progress('pdf', 20)
                source = read_source_only()
                # Only the two independent file transfers overlap. SQL, version
                # checks, receipts and the outer publication queue stay ordered.
                from .tenant_runtime import capture_workspace
                with ThreadPoolExecutor(max_workers=2, thread_name_prefix='project-upload') as uploads:
                    pdf_job = uploads.submit(
                        capture_workspace(_sync_pdf_plan_worker),
                        plan_pk, plan_name, source, pages, f'{basename}.pdf', key, register=False, **pdf_options,
                    )
                    book_job = uploads.submit(
                        capture_workspace(_sync_workbook_worker),
                        *workbook_args, workbook_content, key, f'{basename}.xlsx', manifest, source, register=False, **workbook_options,
                    )
                    pdf = pdf_job.result()
                    if not pdf:
                        raise RuntimeError('No se pudo subir el PDF.')
                    pdf_reused = pdf.get('action') == 'reused'
                    progress('excel', 50)
                    book = book_job.result()
            actual_source_sha256 = hashlib.sha256(source).hexdigest() if source is not None else source_sha256
            src_size = len(source) if source is not None else plan_size
            if not book:
                raise RuntimeError('No se pudo subir el Excel.')
            if not current_shared:
                remote = {'id': pdf['drive_file_id'], 'excelId': book['drive_file_id'], 'projectKey': key}
            pdf_name = pdf['name'] if pdf_reused and pdf.get('name') else f'{basename}.pdf'
            remote.update(excelId=book['drive_file_id'], name=pdf_name, pdfVersion=pdf['modified_time'],
                          excelName=f'{basename}.xlsx', date=book['modified_time'])
            remote.pop('pdfHash', None)
            for field, attr, record in [
                ('pdfRevision', 'drive_version', pdf),
                ('excelRevision', 'drive_version', book),
                ('pdfChecksum', 'sha256_checksum', pdf),
                ('excelChecksum', 'sha256_checksum', book),
            ]:
                remote.pop(field, None)
                if record.get(attr):
                    remote[field] = record[attr]
            if is_superseded():
                superseded = True
                if not is_cloud_key_deleted(key, pdf['drive_file_id']):
                    latest_row = PdfPlan.objects.filter(pk=plan_pk).values_list('cloud_base_state', flat=True).first()
                    if isinstance(latest_row, dict):
                        patched = dict(latest_row)
                        sc = dict(patched.get('synced_cloud') or {})
                        sc['excel_id'] = book['drive_file_id']
                        sc['workbook_sha256'] = actual_workbook_sha256
                        if book.get('sha256_checksum'):
                            sc['remote_workbook_sha256'] = str(book['sha256_checksum']).lower()
                        patched['synced_cloud'] = sc
                        PdfPlan.objects.filter(pk=plan_pk).update(cloud_base_state=patched)
                return
            identity = snapshot_identity(remote, manifest_metadata(manifest), manifest)
            local = PdfPlan.objects.filter(pk=plan_pk)
            local.update(cloud_origin=pdf['drive_file_id'], cloud_workbook_version=workbook_version(remote),
                         owner_username=manifest.get('owner_username', ''), cloud_base_state=base_state)
            if current_has_snapshot and not PdfPlan.objects.exclude(pk=plan_pk).filter(cloud_snapshot=identity).exists():
                local.update(cloud_snapshot=identity)
            pdf_drive_id, excel_drive_id = pdf['drive_file_id'], book['drive_file_id']
            body = _register_pdf_record(pdf, plan_pk, plan_name, source or b'', pages, key, pdf_options.get('drive_target'), sql_only=True, source_size=src_size)
            body += _register_workbook_record(book, *workbook_args, workbook_content, key,
                f'{basename}.xlsx', manifest, workbook_options.get('drive_target'), sql_only=True)
            snapshot_markers = _sync_marker_snapshot(pdf_drive_id, manifest, sql_only=True)
            display_json = json.dumps(display).replace("'", "''")
            display_sql = f"UPDATE public.pdf_plans SET display_settings='{display_json}'::jsonb WHERE drive_file_id='{pdf_drive_id}';"
            files_update_sql = ''
            insert_meta = None
            wb_file_meta = _mobile_file_json(book, f'{basename}.xlsx')
            src_file_meta = _mobile_file_json(pdf, pdf_name, fallback_sha=actual_source_sha256)
            if _has_mobile_file_integrity(wb_file_meta) and _has_mobile_file_integrity(src_file_meta):
                insert_meta = {
                    'owner_username': manifest.get('owner_username') or '',
                    'source': src_file_meta,
                    'workbook': wb_file_meta,
                }
            elif _has_mobile_file_integrity(wb_file_meta):
                files_expr = (
                    "jsonb_set(COALESCE(files, '{}'::jsonb) - 'workbook_sheet_cache', "
                    f"'{{workbook}}', {_sql_text(json.dumps(wb_file_meta))}::jsonb, true)"
                )
                files_update_sql = f", files = {files_expr}"
            mobile_sql = _mobile_project_manifest_sql(
                company_uuid, key, plan_name, manifest,
                files_update_sql=files_update_sql, insert_meta=insert_meta,
            )
            full_script = wrap(body + snapshot_markers + display_sql + mobile_sql, pdf_drive_id, True)
            delta = None
            known_ids = {}
            if (prev_cloud and curr_rows is not None and isinstance(prev_cloud.get('markers'), dict)
                    and prev_cloud.get('pdf_id') == pdf_drive_id and prev_cloud.get('excel_id') == excel_drive_id):
                known_ids = {str(pk): value for pk, value in (prev_cloud.get('remote_marker_ids') or {}).items()}
                delta = _sync_marker_delta(pdf_drive_id, prev_cloud['markers'], curr_rows, known_ids)
            script, with_ids = full_script, True
            if delta is not None:
                with_ids = bool(delta[0].strip())
                script = wrap(body + delta[0] + display_sql + mobile_sql, pdf_drive_id, with_ids)
            wb_version = workbook_version(remote)
            pair = drive_pair_version(remote)
            checksums = drive_pair_checksums(remote)
            synced = synced_state(
                pdf_drive_id, excel_drive_id, key, actual_source_sha256, actual_workbook_sha256,
                known_ids if delta is not None else {},
                remote_workbook_sha256=book.get('sha256_checksum') or '',
            )
            preserved_base = _preserve_sheets(dict(base_state), prev_base)
            receipt = {'sql': full_script, 'pdf_pk': plan_pk, 'workbook_version': wb_version, 'base_state': preserved_base,
                       'synced_cloud': {**synced, 'remote_marker_ids': {}}}
            if pair or checksums:
                receipt.update(drive_pair=pair, drive_checksums=checksums)
            # Receipt survives restarts: retry database registration without uploading files again.
            SavedProject.objects.filter(**target).update(cloud_receipt=receipt, cloud_status='uploaded', cloud_error='', cloud_stage='database', cloud_progress=100)
            next_stage('database')
            completed = 100
            database_ok = run_supabase_sql_sync('Proyecto completo registrado en una transacción', script, attempts=1)
            registered = database_ok
            if not database_ok and delta is not None:
                database_ok = registered = run_supabase_sql_sync('Proyecto completo registrado en una transacción', full_script, attempts=1)
                with_ids = True
            if not database_ok:
                database_ok = _verify_saved_registration(kind, manifest, source or b'', workbook_content,
                    pdf_drive_id, excel_drive_id, key, workbook_args[1], f'{basename}.xlsx', source_size=src_size)
            state = 'synced' if database_ok else 'uploaded'
            error = ''
            if database_ok:
                ids = confirmed_ids(registered and with_ids)
                if ids is not None:
                    synced['remote_marker_ids'] = ids
                elif not registered or with_ids:
                    synced['remote_marker_ids'] = {}
                updated_base = _preserve_sheets(dict(base_state), prev_base)
                if pair:
                    updated_base['drive_pair'] = pair
                if checksums:
                    updated_base['drive_checksums'] = checksums
                updated_base['synced_cloud'] = synced
                local.filter(cloud_workbook_version=wb_version).update(
                    cloud_base_state=updated_base)
                if updated_base.get('sheets') is None and backfill_rows is not None and workbook_content:
                    pending_backfill = (plan_pk, wb_version, actual_workbook_sha256, workbook_content, backfill_rows, backfill_included)
        except CloudUnavailable as exc:
            error = str(exc)
        except Exception as exc:
            _log_line(f'  ↳ [SYNC ERROR] No se completó la publicación de {plan_name}: {exc}')
        finally:
            with _REGISTRATION_LOCK:
                _ACTIVE_PUBLISH_KEYS.discard(active_key)
            next_stage('finished')
            if superseded:
                _log_line(f"  [PROJECT PERF] kind={kind} state=superseded live={live} unchanged_files={unchanged} pdf_reused={pdf_reused} {' '.join(timings)}")
                return
            _log_line(f"  [PROJECT PERF] kind={kind} state={state} live={live} unchanged_files={unchanged} pdf_reused={pdf_reused} {' '.join(timings)}")
            if state == 'synced':
                from .cloud_projects import invalidate_cloud_projects_cache
                invalidate_cloud_projects_cache()
            SavedProject.objects.filter(**target).update(cloud_status=state, cloud_error=error,
                cloud_stage='done' if state == 'synced' else state, cloud_progress=100 if state == 'synced' else completed)
        return pending_backfill

    def publish_in_order():
        pending_backfill = None
        if not pinned_now[0] and pinned_refs:
            _pin_content_refs(pinned_refs)
            pinned_now[0] = True
        try:
            with publication_lock(saved_pk or plan_pk):
                pending_backfill = publish()
        finally:
            if pinned_now[0]:
                released = _unpin_content_refs(pinned_refs)
                pinned_now[0] = False
                if released:
                    from .project_views import _schedule_cleanup_replaced_content
                    for ref in released:
                        if ref and not any(
                            model.objects.filter(content=ref).exists()
                            for model in (WorkbookDocument, SavedProject)
                        ):
                            _schedule_cleanup_replaced_content(ref)
        if pending_backfill is not None:
            _schedule_sheet_hash_backfill(*pending_backfill)

    def schedule():
        if enqueue_sync_task is _ORIGINAL_ENQUEUE_SYNC_TASK and pinned_refs:
            _pin_content_refs(pinned_refs)
            pinned_now[0] = True
        try:
            enqueue_sync_task(publish_in_order)
        except Exception:
            if pinned_now[0]:
                _unpin_content_refs(pinned_refs)
                pinned_now[0] = False
            raise

    transaction.on_commit(schedule)


_REGISTRATION_RETRIES = {}
_ACTIVE_PUBLISH_KEYS = set()
_DELETED_CLOUD_KEYS = {}
_MAX_DELETED_KEYS = 512


def _prune_deleted_keys(now):
    cutoff = now - 300
    for stale in [k for k, ts in _DELETED_CLOUD_KEYS.items() if ts < cutoff]:
        _DELETED_CLOUD_KEYS.pop(stale, None)
    while len(_DELETED_CLOUD_KEYS) >= _MAX_DELETED_KEYS:
        _DELETED_CLOUD_KEYS.pop(next(iter(_DELETED_CLOUD_KEYS)), None)


def mark_cloud_key_deleted(cloud_key='', cloud_origin=''):
    now = time.monotonic()
    with _REGISTRATION_LOCK:
        _prune_deleted_keys(now)
        if cloud_key:
            _DELETED_CLOUD_KEYS[f'key:{cloud_key}'] = now
        if cloud_origin:
            _DELETED_CLOUD_KEYS[f'origin:{cloud_origin}'] = now


def is_cloud_key_deleted(cloud_key='', cloud_origin=''):
    now = time.monotonic()
    with _REGISTRATION_LOCK:
        _prune_deleted_keys(now)
        return (
            (bool(cloud_key) and f'key:{cloud_key}' in _DELETED_CLOUD_KEYS)
            or (bool(cloud_origin) and f'origin:{cloud_origin}' in _DELETED_CLOUD_KEYS)
        )


_MAX_REGISTRATION_RETRIES = 512


def _prune_registration_retries(now):
    cutoff = now - 600
    for stale in [k for k, ts in _REGISTRATION_RETRIES.items() if ts < cutoff]:
        _REGISTRATION_RETRIES.pop(stale, None)
    while len(_REGISTRATION_RETRIES) >= _MAX_REGISTRATION_RETRIES:
        _REGISTRATION_RETRIES.pop(next(iter(_REGISTRATION_RETRIES)), None)


def retry_cloud_registrations(project_ids=None):
    """Resume acknowledged file uploads after a lost DB reply or an app restart."""
    if not is_monitor_enabled():
        return
    from .tenant_runtime import workspace
    company = workspace.get()
    candidates = SavedProject.objects.filter(cloud_status='uploaded')
    if project_ids is not None:
        candidates = candidates.filter(pk__in=project_ids)
    for saved in candidates.only('id', 'saved_at', 'cloud_receipt'):
        sql = saved.cloud_receipt.get('sql')
        if not sql:
            continue
        with _REGISTRATION_LOCK:
            key = (company.company_id if company else None, saved.pk, saved.saved_at.isoformat())
            now = time.monotonic()
            if now - _REGISTRATION_RETRIES.get(key, -1000) < 60:
                continue
            _prune_registration_retries(now)
            _REGISTRATION_RETRIES[key] = now
        def resume(pk=saved.pk, stamp=saved.saved_at, sql=sql, receipt=saved.cloud_receipt):
            query = SavedProject.objects.filter(pk=pk, saved_at=stamp, cloud_status='uploaded')
            if not query.exists():
                return
            pdf_pk = receipt.get('pdf_pk')
            if pdf_pk:
                plan_state = PdfPlan.objects.filter(pk=pdf_pk).values_list('cloud_base_state', flat=True).first()
                if isinstance(plan_state, dict) and isinstance(plan_state.get('mobile_workbook'), dict):
                    return
            if run_supabase_sql_sync('Confirmación automática del guardado', sql, attempts=1):
                from .cloud_projects import invalidate_cloud_projects_cache
                invalidate_cloud_projects_cache()
                query.update(cloud_status='synced', cloud_stage='done', cloud_progress=100, cloud_error='')
                if (receipt.get('drive_pair') or receipt.get('drive_checksums') or receipt.get('synced_cloud')) and receipt.get('pdf_pk'):
                    updated_base = dict(receipt.get('base_state') or {})
                    if receipt.get('drive_pair'):
                        updated_base['drive_pair'] = receipt['drive_pair']
                    if receipt.get('drive_checksums'):
                        updated_base['drive_checksums'] = receipt['drive_checksums']
                    if receipt.get('synced_cloud'):
                        updated_base['synced_cloud'] = receipt['synced_cloud']
                    PdfPlan.objects.filter(
                        pk=receipt['pdf_pk'],
                        cloud_workbook_version=receipt.get('workbook_version', ''),
                    ).update(cloud_base_state=updated_base)
        def resume_in_order(callback=resume, pk=saved.pk):
            with publication_lock(pk):
                callback()
        enqueue_sync_task(resume_in_order)

    cutoff = timezone.now() - timedelta(seconds=90)
    stale_pending = SavedProject.objects.filter(
        Q(cloud_status__in=['pending', 'error'])
        | Q(cloud_status='local', pdf_plan__auto_save=True),
        saved_at__lte=cutoff,
        pdf_plan__draft_of__isnull=True,
    ).select_related('pdf_plan__workbook')
    if project_ids is not None:
        stale_pending = stale_pending.filter(pk__in=project_ids)
    for saved in stale_pending:
        plan = saved.pdf_plan
        content_ref = saved.__dict__.get('content')
        if not plan:
            continue
        if not plan.workbook_id:
            from .plan_workbook import ensure_workbook
            try:
                ensure_workbook(plan, saved.saved_by or plan.imported_by)
            except Exception:
                continue
        with _REGISTRATION_LOCK:
            key = (company.company_id if company else None, saved.pk, saved.saved_at.isoformat())
            now = time.monotonic()
            if key in _ACTIVE_PUBLISH_KEYS or now - _REGISTRATION_RETRIES.get(key, -1000) < 60:
                continue
            _prune_registration_retries(now)
            _REGISTRATION_RETRIES[key] = now
        try:
            queue_saved_project_sync('pdf', plan, None, saved.saved_at, content_reference=content_ref or '', live=True)
        except OSError:
            SavedProject.objects.filter(pk=saved.pk, saved_at=saved.saved_at, cloud_status='pending').update(
                cloud_status='error',
                cloud_error='No se pudo reanudar la subida pendiente a la nube. Se reintentará la sincronización automáticamente.',
                cloud_stage='error',
            )
