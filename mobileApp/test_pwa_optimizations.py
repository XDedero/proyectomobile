"""End-to-end functional & performance tests for PWA/Render optimizations."""
import hashlib
from io import BytesIO
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from openpyxl import Workbook, load_workbook

from . import cloud_projects, live_plans, shared_accounts, tenant_runtime, terminal_monitor as monitor, workbook_service
from .models import (
    ButtonCategory,
    CompanyAccount,
    LivePlanState,
    PdfMarker,
    PdfPlan,
    RELONCAVI_COMPANY_ID,
    SavedProject,
    UserProfile,
    WorkbookDocument,
)
from .test_pdf import excel_upload, pdf_upload
from .tests import plan_fixture


def make_multisheet_styled_workbook():
    wb = Workbook()
    ws1 = wb.active
    ws1.title = 'Motor 1'
    ws1['A1'] = 'Equipo'
    ws1['B1'] = 'Bomba Principal'
    ws1['A2'] = 'Corriente'
    ws1['B2'] = 12
    ws1['B3'] = 8
    ws1['B4'] = '=SUM(B2:B3)'
    ws1['A1'].font = ws1['A1'].font.copy(bold=True)
    ws2 = wb.create_sheet('Motor 2')
    ws2['A1'] = 'Reserva'
    ws3 = wb.create_sheet('Listado')
    ws3['A1'] = 'Tabla'
    out = BytesIO()
    wb.save(out)
    wb.close()
    return out.getvalue()


def make_fake_xls_bytes():
    # Tabular HTML/text accepted by xls_converter fallback or openpyxl; test also real workbook upload
    return excel_upload().read()


class FunctionalUploadAndDetailTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        ButtonCategory.objects.update(maintenance_required=False)
        cls.user = get_user_model().objects.create_superuser('perf_admin', password='clave')
        cls.category = ButtonCategory.objects.first() or ButtonCategory.objects.create(name='Motores')

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='pwa-opt-')
        self.addCleanup(directory.cleanup)
        self.enterContext(override_settings(MEDIA_ROOT=directory.name))
        self.client.force_login(self.user)
        monitor._ACTIVE_PUBLISH_KEYS.clear()
        monitor._REGISTRATION_RETRIES.clear()

    def post(self, url, data=None):
        return self.client.post(url, json.dumps(data or {}), content_type='application/json')

    def test_file_uploads_and_batched_cloud_publish_reuses_pdf_via_sha256(self):
        upload = pdf_upload()
        source_bytes = upload.read()
        source_sha = hashlib.sha256(source_bytes).hexdigest()

        plan = plan_fixture(self.client, 'pdf', SimpleUploadedFile('Planta.pdf', source_bytes, content_type='application/pdf')).json()
        wb_res = self.client.post(plan['workbook_url'], {'file': SimpleUploadedFile('Equipos.xlsx', make_multisheet_styled_workbook())})
        self.assertEqual(wb_res.status_code, 200, wb_res.content)

        # Create button with uploaded XLSX file (using multipart placement format)
        marker_res = self.client.post(plan['markers_url'], {
            'placement': json.dumps({
                'page': 1, 'x': 0.25, 'y': 0.35, 'label': 'Motor Norte',
                'origin': 'upload', 'category_id': str(self.category.pk),
            }),
            'file': SimpleUploadedFile('ficha_btn.xlsx', excel_upload().read()),
        })
        self.assertEqual(marker_res.status_code, 201, marker_res.content)
        marker = marker_res.json()['marker']
        self.assertIsNotNone(marker['workbook'])

        # Emulate Drive target + batched Node --publish-project process
        drive_state = {
            'pdf_id': 'drv-pdf-opt',
            'excel_id': 'drv-xlsx-opt',
            'pdf_sha': '',
            'xlsx_bytes': b'',
            'batch_specs': [],
            'target_calls': 0,
        }

        def fake_subprocess(cmd, **kwargs):
            args = list(cmd)
            if '--publish-target' in args:
                drive_state['target_calls'] += 1
                payload = {
                    'ok': True,
                    'project': {
                        'id': drive_state['pdf_id'],
                        'name': 'Planta - 2026-12-14_16-00-00.pdf',
                        'projectKey': plan['cloud_key'],
                        'pdfVersion': '2026-12-14T16:00:00Z',
                        'excelId': drive_state['excel_id'],
                        'excelName': 'Planta - 2026-12-14_16-00-00.xlsx',
                        'date': '2026-12-14T16:00:01Z',
                        'pdfRevision': '1',
                        'excelRevision': '1',
                        'pdfChecksum': drive_state['pdf_sha'],
                        'excelChecksum': hashlib.sha256(drive_state['xlsx_bytes']).hexdigest() if drive_state['xlsx_bytes'] else '',
                    },
                }
                return subprocess.CompletedProcess(args, 0, stdout=json.dumps(payload) + '\n', stderr='')
            if '--publish-project' in args:
                spec_path = Path(args[args.index('--spec') + 1])
                spec = json.loads(spec_path.read_text(encoding='utf-8'))
                drive_state['batch_specs'].append(spec)
                if spec.get('pdfFile'):
                    pdf_raw = Path(spec['pdfFile']).read_bytes()
                    drive_state['pdf_sha'] = hashlib.sha256(pdf_raw).hexdigest()
                wb_raw = Path(spec['workbookFile']).read_bytes()
                drive_state['xlsx_bytes'] = wb_raw
                result = {
                    'ok': True,
                    'remote': {
                        'id': drive_state['pdf_id'],
                        'name': spec['pdfName'],
                        'projectKey': spec['associationKey'],
                        'pdfVersion': '2026-12-14T16:05:00Z',
                        'excelId': drive_state['excel_id'],
                        'excelName': spec['workbookName'],
                        'date': '2026-12-14T16:05:01Z',
                        'pdfRevision': '1' if not spec.get('pdfFile') else '2',
                        'excelRevision': '2',
                        'pdfChecksum': drive_state['pdf_sha'],
                        'excelChecksum': hashlib.sha256(wb_raw).hexdigest(),
                    },
                    'pdf': {
                        'drive_file_id': drive_state['pdf_id'],
                        'name': spec['pdfName'],
                        'modified_time': '2026-12-14T16:05:00Z',
                        'drive_version': '1',
                        'sha256_checksum': drive_state['pdf_sha'],
                        'action': 'reused' if not spec.get('pdfFile') else 'updated',
                    },
                    'workbook': {
                        'drive_file_id': drive_state['excel_id'],
                        'name': spec['workbookName'],
                        'modified_time': '2026-12-14T16:05:01Z',
                        'drive_version': '2',
                        'sha256_checksum': hashlib.sha256(wb_raw).hexdigest(),
                        'action': 'updated',
                    },
                }
                return subprocess.CompletedProcess(args, 0, stdout=json.dumps(result) + '\n', stderr='')
            raise AssertionError(f'Unexpected command: {args}')

        with (
            override_settings(PLANOS_CLOUD_MODE=True),
            patch('mobileApp.tenant_runtime.drive_environment', return_value={'PLANOS_COMPANY_DRIVE': '{}'}),
            patch.object(monitor, 'is_monitor_enabled', return_value=True),
            patch.object(monitor, '_log_line'),
            patch.object(monitor, 'enqueue_sync_task', side_effect=lambda fn: fn()),
            patch.object(cloud_projects, 'supabase_query', return_value={'rows': [{'saved': True}]}),
            patch.object(cloud_projects, 'subprocess') as cloud_sub,
            patch.object(monitor, 'subprocess') as mon_sub,
        ):
            cloud_sub.run.side_effect = fake_subprocess
            mon_sub.run.side_effect = fake_subprocess

            # 1) First publish uploads both PDF and XLSX in 1 batch subprocess
            with self.captureOnCommitCallbacks(execute=True):
                res1 = self.post(plan['save_project_url'])
            self.assertEqual(res1.status_code, 200, res1.content)
            self.assertEqual(len(drive_state['batch_specs']), 1)
            self.assertIn('pdfFile', drive_state['batch_specs'][0])

            # 2) Edit workbook cell -> re-save: must NOT re-read PDF source bytes or send pdfFile, and target lookup happens at most once!
            drive_state['target_calls'] = 0
            doc = PdfPlan.objects.get(pk=plan['id']).workbook
            cur_sheet = PdfMarker.objects.get(pk=marker['id']).sheet_name
            save_wb = self.post(reverse('workbook_save', args=[doc.pk]), {
                'revision': doc.revision,
                'edits': [{'sheet': cur_sheet, 'row': 1, 'col': 1, 'value': 'Actualizado'}],
            })
            self.assertEqual(save_wb.status_code, 200, save_wb.content)

            with patch('mobileApp.project_service.open_plan_source', side_effect=AssertionError('PDF bytes should not be read when pdfSha256 reuses Drive PDF')):
                with self.captureOnCommitCallbacks(execute=True):
                    res2 = self.post(plan['save_project_url'])
            self.assertEqual(res2.status_code, 200, res2.content)
            self.assertEqual(len(drive_state['batch_specs']), 2)
            second_spec = drive_state['batch_specs'][1]
            self.assertNotIn('pdfFile', second_spec)
            self.assertEqual(second_spec['pdfSha256'], source_sha)
            # prefetched_target shared across persist_project + queue_saved_project_sync (at most 1 target lookup)
            self.assertLessEqual(drive_state['target_calls'], 1)
            saved = SavedProject.objects.get(pdf_plan_id=plan['id'])
            self.assertEqual(saved.cloud_status, 'synced')

    def test_view_excel_in_ver_mas_detalles_flow(self):
        plan = plan_fixture(self.client, 'pdf', pdf_upload()).json()
        wb_bytes = make_multisheet_styled_workbook()
        self.assertEqual(
            self.client.post(plan['workbook_url'], {'file': SimpleUploadedFile('Tablero.xlsx', wb_bytes)}).status_code,
            200,
        )
        m_res = self.post(plan['markers_url'], {
            'page': 1, 'x': 0.3, 'y': 0.4, 'label': 'Bomba 1',
            'origin': 'sheet', 'sheet': 'Motor 1', 'category_id': str(self.category.pk),
        })
        self.assertEqual(m_res.status_code, 201)
        marker = m_res.json()['marker']
        details_res = self.post(marker['details_url'], {
            'name': 'Bomba 1',
            'show_description': True,
            'descriptions': [{'key': 'Potencia', 'value': '20 kW'}],
        })
        self.assertEqual(details_res.status_code, 200)

        # Open "Ver detalles" modal payload
        det = self.client.get(marker['details_url'])
        self.assertEqual(det.status_code, 200)
        self.assertEqual(det.json()['name'], 'Bomba 1')

        # Click "Ver más detalles" -> opens metadata with ?sheet=...&context=motor + initial_tile
        wb_meta_url = marker['workbook']['metadata_url']
        meta_res = self.client.get(wb_meta_url)
        self.assertEqual(meta_res.status_code, 200)
        meta = meta_res.json()
        self.assertEqual([s['name'] for s in meta['sheets']], ['Motor 1'])
        self.assertNotIn('layout_pending', meta['sheets'][0])
        self.assertIn('initial_tile', meta)
        tile_cells = {(c['row'], c['col']): c for c in meta['initial_tile']['cells']}
        self.assertEqual(tile_cells[(1, 2)]['value'], 'Bomba Principal')
        self.assertEqual(tile_cells[(4, 2)]['value'], '=SUM(B2:B3)')

        # Fetch additional cells and save an edit while verifying styles/formulas intact
        cells_res = self.client.get(meta['cells_url'] + '?sheet=Motor+1&row=1&col=1&rows=20&cols=10')
        self.assertEqual(cells_res.status_code, 200)
        edit_res = self.post(meta['save_url'], {
            'revision': meta['revision'],
            'sheet': 'Motor 1',
            'context': 'motor',
            'edits': [{'sheet': 'Motor 1', 'row': 2, 'col': 2, 'value': 15}],
        })
        self.assertEqual(edit_res.status_code, 200)
        self.assertEqual(edit_res.json()['revision'], meta['revision'] + 1)
        doc = WorkbookDocument.objects.get(pk=meta['id'])
        wb_check = load_workbook(BytesIO(bytes(doc.content)), data_only=False)
        try:
            ws = wb_check['Motor 1']
            self.assertEqual(ws['B2'].value, 15)
            self.assertEqual(ws['B4'].value, '=SUM(B2:B3)')
            self.assertTrue(ws['A1'].font.bold)
        finally:
            wb_check.close()


class AutoSaveAndPollingOptimizationTests(TransactionTestCase):
    def _drain_workers(self):
        with live_plans._lock:
            timers = list(live_plans._timers.values())
            live_plans._timers.clear()
            live_plans._first_queued.clear()
        for timer in timers:
            timer.cancel()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            with live_plans._lock:
                if not live_plans._scheduled:
                    break
            time.sleep(0.02)

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='live-opt-')
        self.addCleanup(directory.cleanup)
        self.addCleanup(self._drain_workers)
        setting = override_settings(MEDIA_ROOT=directory.name, PLANOS_LIVE_BACKUP_DEBOUNCE_SECONDS=0.1)
        setting.enable()
        self.addCleanup(setting.disable)
        self.user = get_user_model().objects.create_superuser('live_opt_admin', password='clave')
        self.client.force_login(self.user)

    def test_create_marker_immediate_update_coalesces_and_changes_ignores_arch(self):
        plan = plan_fixture(self.client, 'pdf', pdf_upload()).json()
        with patch('mobileApp.live_plans.queue_backup'):
            plan = self.client.post(plan['auto_save_url'], json.dumps({'auto_save': True}), content_type='application/json').json()['plan']

        persist_calls = []

        def fake_persist(kind, p, user, **kwargs):
            persist_calls.append((p.pk, time.monotonic()))
            return SavedProject.objects.filter(pdf_plan_id=p.pk).first(), False

        with (
            override_settings(PLANOS_LIVE_BACKUP_DEBOUNCE_SECONDS=1.5),
            patch('mobileApp.project_views.persist_project', side_effect=fake_persist),
            patch.object(monitor, 'is_monitor_enabled', return_value=False),
            patch('mobileApp.live_plans.queue_backup', wraps=live_plans.queue_backup) as qb_spy,
        ):
            t0 = time.monotonic()
            c_res = self.client.post(
                plan['markers_url'],
                json.dumps({'page': 1, 'x': 0.25, 'y': 0.25}),
                content_type='application/json',
                headers={'X-Live-Plan': f"pdf/{plan['cloud_key']}", 'X-Live-Token': str(uuid4())},
            )
            self.assertEqual(c_res.status_code, 201)
            self.assertTrue(qb_spy.call_args.kwargs.get('immediate'))
            deadline = t0 + 0.8
            while len(persist_calls) == 0 and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(len(persist_calls), 1)
            self.assertLess(persist_calls[0][1] - t0, 0.8)
            state = LivePlanState.objects.get(pdf_plan_id=plan['id'])
            deadline = time.monotonic() + 2.0
            while state.archived_revision != state.revision and time.monotonic() < deadline:
                time.sleep(0.02)
                state.refresh_from_db()
            self.assertEqual(state.archived_revision, state.revision)

            # Verify /changes/?since= does NOT re-download when only archived_revision changes
            ch1 = self.client.get(plan['live_changes_url']).json()
            LivePlanState.objects.filter(pk=state.pk).update(archived_revision=state.archived_revision + 1)
            ch2 = self.client.get(plan['live_changes_url'] + f"?since={ch1['revision']}")
            self.assertEqual(ch2.status_code, 204)
            LivePlanState.objects.filter(pk=state.pk).update(archived_revision=state.revision)

            # Rapid project_display (opacity slider) edits coalesce via debounce (immediate=False),
            # while explicit update_marker runs immediately (immediate=True).
            persist_calls.clear()
            marker = c_res.json()['marker']
            u_res = self.client.post(
                marker['update_url'],
                json.dumps({'x': 0.45, 'y': 0.5}),
                content_type='application/json',
                headers={'X-Live-Plan': f"pdf/{plan['cloud_key']}", 'X-Live-Token': str(uuid4())},
            )
            self.assertEqual(u_res.status_code, 200)
            self.assertTrue(qb_spy.call_args.kwargs.get('immediate'))
            self._drain_workers()

            persist_calls.clear()
            with override_settings(PLANOS_LIVE_BACKUP_DEBOUNCE_SECONDS=0.08):
                for idx in range(3):
                    d_res = self.client.post(
                        plan['display_url'],
                        json.dumps({'display_settings': {'opacity': 0.5 + idx * 0.1}}),
                        content_type='application/json',
                        headers={'X-Live-Plan': f"pdf/{plan['cloud_key']}", 'X-Live-Token': str(uuid4())},
                    )
                    self.assertEqual(d_res.status_code, 200)
                self.assertFalse(qb_spy.call_args.kwargs.get('immediate'))
                self.assertEqual(len(persist_calls), 0)
                deadline = time.monotonic() + 2.0
                while len(persist_calls) == 0 and time.monotonic() < deadline:
                    time.sleep(0.02)
                time.sleep(0.1)
                self.assertEqual(len(persist_calls), 1)
            self._drain_workers()

        # saved_projects?status=1&pdf=<id> scopes resume_backups to the queried plan
        with patch('mobileApp.live_plans.resume_backups') as res_spy:
            st = self.client.get(f"{reverse('saved_projects')}?status=1&pdf={plan['id']}")
            self.assertEqual(st.status_code, 200)
            res_spy.assert_called_once_with([plan['id']])


class RenderCpuRamMiddlewareTests(TestCase):
    def test_workspace_user_fast_path_zero_locks_and_updates_when_changed(self):
        account = SimpleNamespace(
            pk=9991, first_name='Ana', last_name='Pérez',
            rut='11111111-1', role=UserProfile.Role.WORKER,
        )
        u1 = tenant_runtime.workspace_user(account)
        self.assertEqual(u1.first_name, 'Ana')

        # Warm read path: exactly 1 read query and zero INSERT/UPDATE/FOR UPDATE
        with CaptureQueriesContext(connection) as ctx:
            u2 = tenant_runtime.workspace_user(account)
        self.assertEqual(u1.pk, u2.pk)
        self.assertEqual(len(ctx), 1)
        sql_upper = ctx[0]['sql'].upper()
        self.assertNotIn('UPDATE', sql_upper)
        self.assertNotIn('INSERT', sql_upper)
        self.assertNotIn('FOR UPDATE', sql_upper)

        # Role change falls back cleanly to locked update + permission grant
        account.role = UserProfile.Role.ADMINISTRATOR
        u3 = tenant_runtime.workspace_user(account)
        self.assertTrue(u3.is_staff)
        self.assertTrue(u3.user_permissions.filter(codename='administer_application').exists())

    def test_shared_account_middleware_releases_lock_during_query(self):
        user = get_user_model().objects.create_user('lockfree_user', password='pw')
        cloud_uuid = uuid4()
        UserProfile.objects.create(user=user, rut='22222222-2', role='worker', cloud_id=cloud_uuid, cloud_revision=3)
        account_row = {
            'id': str(cloud_uuid), 'revision': 3, 'is_active': True,
            'rut': '22222222-2', 'first_name': '', 'last_name': '',
            'password_hash': user.password, 'role': 'worker', 'username': user.username,
        }
        shared_accounts._checked.clear()
        lock_states = []

        def check_unlocked_query(sql):
            lock_states.append(shared_accounts._lock.locked())
            return [account_row]

        mw = shared_accounts.SharedAccountMiddleware(lambda req: 'OK')
        req = type('Req', (), {'user': user})()
        with (
            override_settings(APP_SHARED_ACCOUNTS=True),
            patch('mobileApp.shared_accounts.query', side_effect=check_unlocked_query),
        ):
            self.assertEqual(mw(req), 'OK')
        self.assertEqual(lock_states, [False])

    def test_bounded_caches_and_runtime_workspace_reuse(self):
        self.assertLessEqual(workbook_service._MAX_SINGLE_SHEET_BYTES, 8 * 1024 * 1024)
        self.assertLessEqual(workbook_service._MAX_SANITIZED_BYTES, 8 * 1024 * 1024)

        tenant_runtime._DRIVE_CACHE.clear()
        tenant_runtime._READY_SCHEMAS.clear()
        fake_drive = {'credentials': {'client_id': 'c'}, 'folders': {'pdf': 'p', 'excel': 'e', 'originals': 'o', 'root': 'r'}}
        acc = SimpleNamespace(company_id=RELONCAVI_COMPANY_ID, company=SimpleNamespace())
        with (
            override_settings(PLANOS_CLOUD_MODE=True),
            patch.object(tenant_runtime, '_runtime_cache_enabled', return_value=True),
            patch.object(tenant_runtime, 'load_drive', return_value=fake_drive) as ld,
            patch.object(tenant_runtime, 'workspace_is_ready', return_value=True) as wr,
        ):
            ws1, _ = tenant_runtime.resolve_workspace(acc)
            ws2, _ = tenant_runtime.resolve_workspace(acc)
            self.assertIsNotNone(ws1)
            self.assertEqual(ws1.schema, ws2.schema)
            self.assertEqual(ld.call_count, 1)
            self.assertEqual(wr.call_count, 1)
            tenant_runtime.invalidate_company_drive_cache(RELONCAVI_COMPANY_ID)
            tenant_runtime.resolve_workspace(acc)
            self.assertEqual(ld.call_count, 2)


class FrontendPwaOptimizationTests(SimpleTestCase):
    def test_frontend_editor_cache_incremental_markers_and_idb_blob_reuse(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('Node.js not installed')
        static_dir = Path(__file__).resolve().parent / 'static' / 'mobileApp'
        script = f"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const dir = {json.dumps(str(static_dir))};
const wbeSrc = fs.readFileSync(path.join(dir, 'workbook-editor.js'), 'utf8');
const detailsSrc = fs.readFileSync(path.join(dir, 'button-details.js'), 'utf8');
const pdfWfSrc = fs.readFileSync(path.join(dir, 'pdf-workflow.js'), 'utf8');
const viewerSrc = fs.readFileSync(path.join(dir, 'pdf-viewer.js'), 'utf8');
const offlineSrc = fs.readFileSync(path.join(dir, 'pwa-offline.js'), 'utf8');
const projWfSrc = fs.readFileSync(path.join(dir, 'project-workflow.js'), 'utf8');

assert.ok(detailsSrc.includes('window.workbookEditor?.prefetch'), 'button-details prefetch missing');
assert.ok(pdfWfSrc.includes('getWorkbook:'), 'pdf-workflow getWorkbook missing');
assert.ok(projWfSrc.includes('scheduleReceiveChanges'), 'adaptive polling missing');
assert.ok(offlineSrc.includes('keepKeys'), 'IDB keepKeys reuse missing');

function makeEl(tag) {{
    const el = {{
        tagName: String(tag || 'DIV').toUpperCase(),
        style: {{ setProperty() {{}} }},
        dataset: {{}},
        value: '',
        hidden: false,
        disabled: false,
        readOnly: false,
        textContent: '',
        className: '',
        scrollTop: 0,
        scrollLeft: 0,
        clientWidth: 800,
        clientHeight: 600,
        clientLeft: 0,
        clientTop: 0,
        classList: {{
            _set: new Set(),
            toggle(c, force) {{ if (force === undefined) {{ if (this._set.has(c)) this._set.delete(c); else this._set.add(c); }} else if (force) this._set.add(c); else this._set.delete(c); }},
            add(...cs) {{ cs.forEach(c => this._set.add(c)); }},
            remove(...cs) {{ cs.forEach(c => this._set.delete(c)); }},
            contains(c) {{ return this._set.has(c); }},
        }},
        setAttribute() {{}},
        addEventListener() {{}},
        removeEventListener() {{}},
        matches() {{ return false; }},
        append(...args) {{ this.children.push(...args); }},
        prepend(...args) {{ this.children.unshift(...args); }},
        replaceChildren(...args) {{ this.children = [...args]; }},
        getBoundingClientRect() {{ return {{ left: 0, top: 0, width: 400, height: 300 }}; }},
        querySelector() {{ return null; }},
        querySelectorAll() {{ return []; }},
        focus() {{}},
        remove() {{ this._removed = true; }},
        get options() {{ return this.children; }},
        children: [],
    }};
    return el;
}}

// 1) Test WorkbookEditor prefetch + openCache + seedInitialTile + invalidation
const wbeCtx = {{
    console, Date, Math, Map, Set, JSON, URL, URLSearchParams,
    Option: function () {{ return makeEl('OPTION'); }},
    ResizeObserver: class {{ observe() {{}} disconnect() {{}} }},
    requestAnimationFrame: () => 0,
    setTimeout, clearTimeout,
    location: {{ href: 'http://localhost/' }},
    document: {{
        body: makeEl('BODY'),
        createElement: makeEl,
        createElementNS: (_, tag) => makeEl(tag),
        createDocumentFragment: () => makeEl('FRAG'),
        addEventListener() {{}}, removeEventListener() {{}}, activeElement: null, cookie: '',
    }},
    window: {{ addEventListener() {{}}, removeEventListener() {{}}, innerWidth: 1024, innerHeight: 768 }},
}};
vm.runInNewContext(wbeSrc, wbeCtx);
const WorkbookEditor = wbeCtx.window.WorkbookEditor;

// 2) Test PdfPlanViewer incremental marker reconciliation (no plan-view-changed!)
const viewerEvents = [];
const vContainer = makeEl('DIV');
vContainer.dispatchEvent = (ev) => viewerEvents.push(ev.type);
const vCtx = {{
    console, Date, Math, Map, Set, JSON, Event: function (t) {{ return {{ type: t }}; }},
    defaultPlanButtonColor: '#2563eb',
    AbortController: class {{ constructor() {{ this.signal = {{}}; }} abort() {{}} }},
    ResizeObserver: class {{ observe() {{}} disconnect() {{}} }},
    requestAnimationFrame: () => 0, setTimeout, clearTimeout,
    document: {{ createElement: makeEl }},
    window: {{}},
}};
vm.runInNewContext(viewerSrc, vCtx);
const viewer = new vCtx.window.PdfPlanViewer(vContainer);
viewer.pageNumber = 1;
viewer.setMarkers([{{ id: 10, page: 1, x: 0.2, y: 0.3, label: 'M1', button_color: '#2563eb' }}]);
const btnBefore = viewer.buttons.get(10);
assert.ok(btnBefore);
assert.equal(viewerEvents.includes('plan-view-changed'), false, 'renderMarkers must not fire plan-view-changed');
viewer.setMarkers([{{ id: 10, page: 1, x: 0.5, y: 0.6, label: 'M1 editado', button_color: '#10b981' }}]);
const btnAfter = viewer.buttons.get(10);
assert.strictEqual(btnBefore, btnAfter, 'Existing marker DOM node should be updated in place');
assert.equal(btnAfter.style.left, '50%');
assert.equal(btnAfter.dataset.hoverName, 'M1 editado');
assert.equal(viewerEvents.includes('plan-view-changed'), false);

(async () => {{
    const calls = [];
    const payload = {{
        id: 7, name: 'Tablero.xlsx', revision: 4, can_edit: false, can_export: false,
        sheets: [{{
            name: 'Motor 1', rows: 50, columns: 10,
            layout: {{ default_row_height: 20, default_column_width: 64, row_heights: {{}}, column_widths: {{}}, hidden_rows: [], hidden_columns: [], merges: [], images: [], charts: [], presentation: 'grid' }},
        }}],
        initial_tile: {{
            sheet: 'Motor 1', row: 1, col: 1, rows: 100, cols: 20, revision: 4,
            cells: [{{ row: 1, col: 2, value: 'Bomba', display: 'Bomba' }}],
        }},
    }};
    const editor = new WorkbookEditor({{
        request: async (url) => {{
            calls.push(url);
            if (url.includes('/cells/')) throw new Error('Unexpected /cells/ request');
            return payload;
        }},
    }});
    const metaUrl = '/api/pdf/workbooks/7/metadata/?sheet=Motor+1&context=motor';
    await editor.prefetch({{ id: 7, revision: 4, metadata_url: metaUrl }});
    assert.equal(calls.length, 1);
    const opened = await editor.open({{ id: 7, revision: 4, preferred_sheet: 'Motor 1', metadata_url: metaUrl }});
    assert.equal(opened, true, 'open failed: ' + editor.status.textContent);
    assert.equal(calls.length, 1);
    assert.ok(editor.tiles.has(editor.tileInfo(1, 1, 'Motor 1').key));
    editor.markStale();
    assert.equal(editor.openCache.has(metaUrl), false);
    editor.destroy();
    viewer.destroy();
}})().catch((err) => {{ console.error(err); process.exit(1); }});
"""
        done = subprocess.run([node, '-e', script], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr or done.stdout)

    def test_unused_excel_sheets_and_listing_buttons_are_removed_from_ui(self):
        root = Path(__file__).resolve().parent
        index_html = (root / 'templates' / 'mobileApp' / 'index.html').read_text(encoding='utf-8')
        project_wf = (root / 'static' / 'mobileApp' / 'project-workflow.js').read_text(encoding='utf-8')
        plan_excel = (root / 'static' / 'mobileApp' / 'plan-excel.js').read_text(encoding='utf-8')
        for forbidden in ('btnPdfAssignListing', 'btnPdfOpenListing', 'fullscreenOpenListing', 'btnPdfWorkbookSheets', 'Ver hojas de Excel'):
            self.assertNotIn(forbidden, index_html)
            self.assertNotIn(forbidden, project_wf)
            self.assertNotIn(forbidden, plan_excel)
        self.assertNotIn('data-project-action="assign-listing"', project_wf)
        self.assertNotIn('data-project-action="open-listing"', project_wf)


class ButtonPlacementSpeedOptimizationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_superuser('speed_admin', password='clave')
        cls.category = ButtonCategory.objects.first() or ButtonCategory.objects.create(name='Motores')
        cls.category.maintenance_required = False
        cls.category.save(update_fields=['maintenance_required'])

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='pwa-speed-')
        self.addCleanup(directory.cleanup)
        self.enterContext(override_settings(MEDIA_ROOT=directory.name))
        self.client.force_login(self.user)
        monitor._ACTIVE_PUBLISH_KEYS.clear()
        monitor._REGISTRATION_RETRIES.clear()

    def test_live_sync_skips_sheet_hashes_and_reuses_single_node_batch_process(self):
        from . import cloud_save

        upload = pdf_upload()
        pdf_bytes = upload.read()
        pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()
        plan_data = plan_fixture(self.client, 'pdf', SimpleUploadedFile('Rapido.pdf', pdf_bytes, content_type='application/pdf')).json()
        res_btn = self.client.post(
            plan_data['markers_url'],
            json.dumps({'page': 1, 'x': 0.25, 'y': 0.25, 'label': 'Motor Base', 'origin': 'blank', 'category_id': str(self.category.pk)}),
            content_type='application/json',
        )
        self.assertEqual(res_btn.status_code, 201, res_btn.content)
        plan = PdfPlan.objects.get(pk=plan_data['id'])
        plan.cloud_origin = 'drv-pdf-speed'
        plan.cloud_workbook_version = 'drv-xlsx-speed:2026-12-27T10:00:00Z'
        plan.cloud_base_state = {
            'name': plan.name,
            'source': pdf_sha,
            'drive_checksums': [plan.cloud_key, 'drv-pdf-speed', pdf_sha, 'drv-xlsx-speed', '0' * 64],
        }
        plan.save(update_fields=['cloud_origin', 'cloud_workbook_version', 'cloud_base_state'])
        saved, _ = SavedProject.objects.update_or_create(
            pdf_plan=plan,
            defaults={'name': plan.name, 'saved_by': self.user, 'content': b''},
        )

        commands = []

        def fake_subprocess(cmd, **kwargs):
            args = list(cmd)
            commands.append(args)
            if '--publish-project' not in args:
                raise AssertionError(f'Unexpected extra subprocess: {args}')
            spec_path = Path(args[args.index('--spec') + 1])
            spec = json.loads(spec_path.read_text(encoding='utf-8'))
            self.assertIn('--fast-auth', args)
            self.assertIsNone(spec.get('remote'))
            self.assertNotIn('pdfFile', spec)
            wb_raw = Path(spec['workbookFile']).read_bytes()
            result = {
                'ok': True,
                'remote': {
                    'id': 'drv-pdf-speed',
                    'name': spec['pdfName'],
                    'projectKey': spec['associationKey'],
                    'pdfVersion': '2026-12-27T10:00:00Z',
                    'excelId': 'drv-xlsx-speed',
                    'excelName': spec['workbookName'],
                    'date': '2026-12-27T10:05:00Z',
                    'pdfRevision': '1',
                    'excelRevision': '2',
                    'pdfChecksum': pdf_sha,
                    'excelChecksum': hashlib.sha256(wb_raw).hexdigest(),
                },
                'pdf': {
                    'drive_file_id': 'drv-pdf-speed',
                    'name': spec['pdfName'],
                    'modified_time': '2026-12-27T10:00:00Z',
                    'drive_version': '1',
                    'sha256_checksum': pdf_sha,
                    'action': 'reused',
                },
                'workbook': {
                    'drive_file_id': 'drv-xlsx-speed',
                    'name': spec['workbookName'],
                    'modified_time': '2026-12-27T10:05:00Z',
                    'drive_version': '2',
                    'sha256_checksum': hashlib.sha256(wb_raw).hexdigest(),
                    'action': 'updated',
                },
            }
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(result) + '\n', stderr='')

        hash_states = []
        real_sheet_hashes = cloud_save._sheet_hashes

        def spy_sheet_hashes(*args, **kwargs):
            hash_states.append(SavedProject.objects.filter(pk=saved.pk).values_list('cloud_status', flat=True).first())
            return real_sheet_hashes(*args, **kwargs)

        with (
            patch.object(cloud_save, '_sheet_hashes', side_effect=spy_sheet_hashes),
            patch('mobileApp.tenant_runtime.drive_environment', return_value={'PLANOS_COMPANY_DRIVE': '{}'}),
            patch.object(monitor, 'is_monitor_enabled', return_value=True),
            patch.object(monitor, '_log_line'),
            patch.object(monitor, 'enqueue_sync_task', side_effect=lambda fn: fn()),
            patch.object(cloud_projects, 'supabase_query', return_value={'rows': [{'saved': True}]}),
            patch.object(cloud_projects, 'subprocess') as cloud_sub,
            patch.object(monitor, 'subprocess') as mon_sub,
        ):
            cloud_sub.run.side_effect = fake_subprocess
            mon_sub.run.side_effect = fake_subprocess
            with self.captureOnCommitCallbacks(execute=True):
                monitor.queue_saved_project_sync('pdf', plan, None, saved.saved_at, content_reference='', live=True)

        self.assertEqual(len(commands), 1)
        self.assertIn('--publish-project', commands[0])
        self.assertEqual(hash_states, ['synced'])
        plan.refresh_from_db()
        self.assertIsInstance(plan.cloud_base_state.get('sheets'), dict)
        self.assertEqual(len(plan.cloud_base_state['sheets']), 1)
        self.assertEqual(cloud_save.added_buttons(plan.cloud_base_state, plan.cloud_base_state), [])

        # Adding another button after live backfill is detected cleanly by added_buttons (enabling merge_only_additions).
        res_btn2 = self.client.post(
            plan_data['markers_url'],
            json.dumps({'page': 1, 'x': 0.5, 'y': 0.5, 'label': 'Motor Nuevo', 'origin': 'blank', 'category_id': str(self.category.pk)}),
            content_type='application/json',
        )
        self.assertEqual(res_btn2.status_code, 201, res_btn2.content)
        plan.refresh_from_db()
        self.assertEqual(len(cloud_save.added_buttons(plan.cloud_base_state, cloud_save.capture_base_state(plan))), 1)

        # capture_base_state with include_sheet_hashes=False preserves previous sheets when workbook is unchanged.
        reused_base = cloud_save.capture_base_state(plan, previous_base=plan.cloud_base_state, include_sheet_hashes=False)
        self.assertIsNone(reused_base['sheets'])

        # When workbook bytes and sheet list match previous_base, include_sheet_hashes=False reuses previous sheets.
        synced_base = cloud_save.capture_base_state(plan)
        reused_unchanged = cloud_save.capture_base_state(plan, previous_base=synced_base, include_sheet_hashes=False)
        self.assertEqual(reused_unchanged['sheets'], synced_base['sheets'])

    def test_saved_projects_status_only_returns_none_for_can_delete_plans_and_calls_deleted(self):
        from .accounts import next_test_rut

        primary_admin = get_user_model().objects.create_superuser('primary_del_admin', password='clave')
        UserProfile.objects.update_or_create(
            user=primary_admin,
            defaults={'rut': next_test_rut(), 'role': UserProfile.Role.ADMINISTRATOR, 'is_primary_administrator': True, 'can_delete_plans': True},
        )
        self.client.force_login(primary_admin)
        plan_data = plan_fixture(self.client, 'pdf', pdf_upload()).json()
        plan = PdfPlan.objects.get(pk=plan_data['id'])
        SavedProject.objects.update_or_create(pdf_plan=plan, defaults={'name': plan.name, 'saved_by': primary_admin, 'content': b''})

        with patch('mobileApp.cloud_projects.recent_deleted_plans', return_value=[{'cloud_key': 'k_del'}]) as deleted_spy:
            st = self.client.get(f"{reverse('saved_projects')}?status=1&pdf={plan.pk}")
        self.assertEqual(st.status_code, 200)
        deleted_spy.assert_called_once()
        st_json = st.json()
        self.assertIsNone(st_json['can_delete_plans'])
        self.assertEqual(st_json['deleted'], [{'cloud_key': 'k_del'}])

        full = self.client.get(reverse('saved_projects')).json()
        self.assertIs(full['can_delete_plans'], True)

        worker = get_user_model().objects.create_user('no_delete_worker', password='clave')
        UserProfile.objects.update_or_create(
            user=worker,
            defaults={'rut': next_test_rut(), 'role': UserProfile.Role.WORKER, 'can_delete_plans': False},
        )
        self.client.force_login(worker)
        self.assertIs(self.client.get(reverse('saved_projects')).json()['can_delete_plans'], False)
        self.assertIsNone(self.client.get(f"{reverse('saved_projects')}?status=1&pdf={plan.pk}").json()['can_delete_plans'])

    def test_batched_publish_recovers_missing_drive_excel_without_duplicate_row(self):
        upload = pdf_upload()
        pdf_bytes = upload.read()
        pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()
        plan_data = plan_fixture(self.client, 'pdf', SimpleUploadedFile('Recuperar.pdf', pdf_bytes, content_type='application/pdf')).json()
        plan = PdfPlan.objects.get(pk=plan_data['id'])
        plan.cloud_origin = 'drv-pdf-rec'
        plan.cloud_workbook_version = 'drv-xlsx-old:2026-12-27T10:00:00Z'
        plan.cloud_base_state = {
            'name': plan.name,
            'source': pdf_sha,
            'drive_checksums': [plan.cloud_key, 'drv-pdf-rec', pdf_sha, 'drv-xlsx-old', '0' * 64],
        }
        plan.save(update_fields=['cloud_origin', 'cloud_workbook_version', 'cloud_base_state'])
        saved, _ = SavedProject.objects.update_or_create(
            pdf_plan=plan, defaults={'name': plan.name, 'saved_by': self.user, 'content': b''},
        )
        executed_sql = []

        def fake_batch(cmd, **kwargs):
            spec_path = Path(cmd[cmd.index('--spec') + 1])
            spec = json.loads(spec_path.read_text(encoding='utf-8'))
            wb_raw = Path(spec['workbookFile']).read_bytes()
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({
                'ok': True,
                'remote': {
                    'id': 'drv-pdf-rec', 'name': spec['pdfName'], 'projectKey': spec['associationKey'],
                    'pdfVersion': '2026-12-27T10:00:00Z', 'excelId': None, 'excelName': '',
                    'date': '2026-12-27T10:00:00Z', 'pdfRevision': '1', 'pdfChecksum': pdf_sha,
                },
                'pdf': {
                    'drive_file_id': 'drv-pdf-rec', 'name': spec['pdfName'],
                    'modified_time': '2026-12-27T10:00:00Z', 'drive_version': '1',
                    'sha256_checksum': pdf_sha, 'action': 'reused',
                },
                'workbook': {
                    'drive_file_id': 'drv-xlsx-new', 'name': spec['workbookName'],
                    'modified_time': '2026-12-27T10:05:00Z', 'drive_version': '2',
                    'sha256_checksum': hashlib.sha256(wb_raw).hexdigest(), 'action': 'created',
                },
            }) + '\n', stderr='')

        def spy_sql(sql, *, read_only=False):
            executed_sql.append(sql)
            return {'rows': [{'saved': True}]}

        with (
            patch('mobileApp.tenant_runtime.drive_environment', return_value={'PLANOS_COMPANY_DRIVE': '{}'}),
            patch.object(monitor, 'is_monitor_enabled', return_value=True),
            patch.object(monitor, '_log_line'),
            patch.object(monitor, 'enqueue_sync_task', side_effect=lambda fn: fn()),
            patch.object(cloud_projects, 'supabase_query', side_effect=spy_sql),
            patch.object(monitor, 'subprocess') as mon_sub,
        ):
            mon_sub.run.side_effect = fake_batch
            with self.captureOnCommitCallbacks(execute=True):
                monitor.queue_saved_project_sync('pdf', plan, None, saved.saved_at, content_reference='', live=True)

        self.assertTrue(executed_sql)
        self.assertIn("drive_file_id = 'drv-xlsx-old'", executed_sql[0])
        self.assertIn("NOT EXISTS (SELECT 1 FROM public.workbook_documents WHERE drive_file_id = 'drv-xlsx-new')", executed_sql[0])

    def test_batched_publish_preserves_drive_error_and_retries_only_on_fallback(self):
        upload = pdf_upload()
        pdf_bytes = upload.read()
        pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()
        plan_data = plan_fixture(self.client, 'pdf', SimpleUploadedFile('Errores.pdf', pdf_bytes, content_type='application/pdf')).json()
        plan = PdfPlan.objects.get(pk=plan_data['id'])
        plan.cloud_origin = 'drv-pdf-err'
        plan.cloud_workbook_version = 'drv-xlsx-err:2026-12-27T10:00:00Z'
        plan.cloud_base_state = {
            'name': plan.name, 'source': pdf_sha,
            'drive_checksums': [plan.cloud_key, 'drv-pdf-err', pdf_sha, 'drv-xlsx-err', '0' * 64],
        }
        plan.save(update_fields=['cloud_origin', 'cloud_workbook_version', 'cloud_base_state'])
        saved, _ = SavedProject.objects.update_or_create(
            pdf_plan=plan, defaults={'name': plan.name, 'saved_by': self.user, 'content': b''},
        )

        calls = []

        def fake_error(cmd, **kwargs):
            calls.append(cmd)
            return subprocess.CompletedProcess(
                cmd, 1,
                stdout=json.dumps({'ok': False, 'error': 'El PDF original ya no está disponible en la nube.'}) + '\n',
                stderr='',
            )

        with (
            patch('mobileApp.tenant_runtime.drive_environment', return_value={'PLANOS_COMPANY_DRIVE': '{}'}),
            patch.object(monitor, 'is_monitor_enabled', return_value=True),
            patch.object(monitor, '_log_line'),
            patch.object(monitor, 'enqueue_sync_task', side_effect=lambda fn: fn()),
            patch.object(monitor, 'subprocess') as mon_sub,
        ):
            mon_sub.run.side_effect = fake_error
            with self.captureOnCommitCallbacks(execute=True):
                monitor.queue_saved_project_sync('pdf', plan, None, saved.saved_at, content_reference='', live=True)

        self.assertEqual(len(calls), 1)
        saved.refresh_from_db()
        self.assertEqual(saved.cloud_status, 'error')
        self.assertEqual(saved.cloud_error, 'El PDF original ya no está disponible en la nube.')

        fallback_specs = []

        def fake_fallback(cmd, **kwargs):
            spec_path = Path(cmd[cmd.index('--spec') + 1])
            spec = json.loads(spec_path.read_text(encoding='utf-8'))
            fallback_specs.append('pdfFile' in spec)
            if len(fallback_specs) == 1:
                return subprocess.CompletedProcess(
                    cmd, 1, stdout=json.dumps({'ok': False, 'error': 'FALLBACK_PDF_UPLOAD_REQUIRED'}) + '\n', stderr='',
                )
            wb_raw = Path(spec['workbookFile']).read_bytes()
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({
                'ok': True,
                'remote': {
                    'id': 'drv-pdf-err', 'name': spec['pdfName'], 'projectKey': spec['associationKey'],
                    'pdfVersion': '2026-12-27T10:00:00Z', 'excelId': 'drv-xlsx-err', 'excelName': spec['workbookName'],
                    'date': '2026-12-27T10:05:00Z', 'pdfRevision': '2', 'excelRevision': '2',
                    'pdfChecksum': pdf_sha, 'excelChecksum': hashlib.sha256(wb_raw).hexdigest(),
                },
                'pdf': {'drive_file_id': 'drv-pdf-err', 'name': spec['pdfName'], 'modified_time': '2026-12-27T10:00:00Z', 'drive_version': '2', 'sha256_checksum': pdf_sha, 'action': 'updated'},
                'workbook': {'drive_file_id': 'drv-xlsx-err', 'name': spec['workbookName'], 'modified_time': '2026-12-27T10:05:00Z', 'drive_version': '2', 'sha256_checksum': hashlib.sha256(wb_raw).hexdigest(), 'action': 'updated'},
            }) + '\n', stderr='')

        with (
            patch('mobileApp.tenant_runtime.drive_environment', return_value={'PLANOS_COMPANY_DRIVE': '{}'}),
            patch.object(monitor, 'is_monitor_enabled', return_value=True),
            patch.object(monitor, '_log_line'),
            patch.object(monitor, 'enqueue_sync_task', side_effect=lambda fn: fn()),
            patch.object(cloud_projects, 'supabase_query', return_value={'rows': [{'saved': True}]}),
            patch.object(monitor, 'subprocess') as mon_sub,
        ):
            mon_sub.run.side_effect = fake_fallback
            with self.captureOnCommitCallbacks(execute=True):
                monitor.queue_saved_project_sync('pdf', plan, None, saved.saved_at, content_reference='', live=True)

        self.assertEqual(fallback_specs, [False, True])
        saved.refresh_from_db()
        self.assertEqual(saved.cloud_status, 'synced')

    def test_template_reader_caches_unchanged_sheets_across_appends(self):
        from . import button_descriptions
        from .plan_workbook import empty_workbook, template_bytes
        from .xlsx_package import append_sheet, sheet_names

        button_descriptions._TEMPLATE_VALUES_CACHE.clear()
        tpl = template_bytes()
        tpl_sheet = sheet_names(tpl)[0]
        wb1, name1 = append_sheet(empty_workbook(), tpl, tpl_sheet, 'Motor 1')
        doc1 = WorkbookDocument.objects.create(name='Plano.xlsx', content=wb1, plan_mode='template', updated_by=self.user)
        with button_descriptions.TemplateReader(doc1) as reader:
            val1 = reader.read(doc1.pk, name1)
        self.assertTrue(val1)

        # L1 cache hit by storage reference does not read bytes or open ZipFile.
        with (
            patch.object(button_descriptions, 'ZipFile', side_effect=AssertionError('L1 ref cache must not open ZipFile')),
            patch.object(button_descriptions.TemplateReader, '_package', side_effect=AssertionError('L1 ref cache must not call _package')),
        ):
            with button_descriptions.TemplateReader(doc1) as reader:
                self.assertEqual(reader.read(doc1.pk, name1), val1)

        wb2, name2 = append_sheet(wb1, tpl, tpl_sheet, 'Motor 2')
        doc2 = WorkbookDocument.objects.create(name='Plano2.xlsx', content=wb2, plan_mode='template', updated_by=self.user)
        with patch.object(button_descriptions, 'load_document', side_effect=AssertionError('Unchanged sheet should hit per-sheet cache')):
            with button_descriptions.TemplateReader(doc2) as reader:
                self.assertEqual(reader.read(doc2.pk, name1), val1)
                self.assertEqual(reader.read(doc2.pk, name2), val1)

    def test_template_reader_handles_corrupt_xml_mixed_case_and_date1904(self):
        from zipfile import ZipFile
        from . import button_descriptions

        button_descriptions._TEMPLATE_VALUES_CACHE.clear()
        self.assertEqual(button_descriptions._workbook_epoch_flag(b'<workbook><workbookPr date1904="0"/></workbook>'), b'\x00')
        self.assertEqual(button_descriptions._workbook_epoch_flag(b'<workbook><workbookPr date1904="1"/></workbook>'), b'\x01')
        self.assertEqual(button_descriptions._workbook_epoch_flag(b'<workbook><workbookPr date1904="true"/></workbook>'), b'\x01')
        self.assertEqual(button_descriptions._workbook_epoch_flag(b'<broken'), b'\x00')

        closed = []

        class TrackingZip(ZipFile):
            def close(self):
                closed.append(True)
                super().close()

        def make_zip(entries):
            buf = BytesIO()
            with ZipFile(buf, 'w') as zf:
                for k, v in entries.items():
                    zf.writestr(k, v)
            return buf.getvalue()

        # Corrupt XML / missing <sheets> must return {} safely and close ZipFile.
        bad_doc = WorkbookDocument.objects.create(
            name='Corrupt.xlsx',
            content=make_zip({'xl/workbook.xml': b'<broken'}),
            updated_by=self.user,
        )
        with patch.object(button_descriptions, 'ZipFile', TrackingZip):
            with button_descriptions.TemplateReader(bad_doc) as reader:
                self.assertEqual(reader.read(bad_doc.pk, 'Hoja1'), {})
        self.assertTrue(closed)

        no_sheets_doc = WorkbookDocument.objects.create(
            name='NoSheets.xlsx',
            content=make_zip({'xl/workbook.xml': b'<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"/>'}),
            updated_by=self.user,
        )
        with button_descriptions.TemplateReader(no_sheets_doc) as reader:
            self.assertEqual(reader.read(no_sheets_doc.pk, 'Hoja1'), {})

        # Mixed-case ZIP members produce non-empty strings_digest and avoid collisions.
        mixed_doc = WorkbookDocument.objects.create(
            name='Mixed.xlsx',
            content=make_zip({
                'xl/Workbook.xml': b'<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><workbookPr date1904="0"/><sheets><sheet name="Hoja1" sheetId="1" r:id="rId1"/></sheets></workbook>',
                'xl/_rels/workbook.xml.rels': b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>',
                'xl/SharedStrings.xml': b'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><si><t>Hola</t></si></sst>',
                'xl/Styles.xml': b'<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"/>',
                'xl/worksheets/sheet1.xml': b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData/></worksheet>',
            }),
            updated_by=self.user,
        )
        with button_descriptions.TemplateReader(mixed_doc) as reader:
            _, _, _, _, _, strings_digest, _ = reader._package(mixed_doc.pk)
            self.assertTrue(strings_digest)


class AutosaveDecouplingAndMetadataOnlyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_superuser('decouple_admin', password='clave')
        cls.category = ButtonCategory.objects.first() or ButtonCategory.objects.create(name='Motores Decouple')
        cls.category.maintenance_required = False
        cls.category.save(update_fields=['maintenance_required'])

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='pwa-decouple-')
        self.addCleanup(directory.cleanup)
        self.enterContext(override_settings(MEDIA_ROOT=directory.name))
        self.client.force_login(self.user)
        monitor._ACTIVE_PUBLISH_KEYS.clear()
        monitor._REGISTRATION_RETRIES.clear()

    def test_immediate_backup_views_and_auto_heal_auto_save(self):
        for view_name in (
            'create_marker', 'delete_marker', 'plan_sectors', 'update_marker',
            'button_details', 'update_pdf_plan', 'assign_marker_workbook', 'workbook_save',
        ):
            self.assertIn(view_name, live_plans.IMMEDIATE_BACKUP_VIEWS)
        self.assertNotIn('project_display', live_plans.IMMEDIATE_BACKUP_VIEWS)

        plan_data = plan_fixture(self.client, 'pdf', pdf_upload()).json()
        PdfPlan.objects.filter(pk=plan_data['id']).update(auto_save=False)

        # detail_pdf auto-enables auto_save instead of leaving legacy False state.
        detail = self.client.get(plan_data['detail_url'])
        self.assertEqual(detail.status_code, 200)
        self.assertTrue(detail.json()['auto_save'])
        self.assertTrue(PdfPlan.objects.get(pk=plan_data['id']).auto_save)

        # X-Live-Plan edit auto-enables auto_save instead of returning HTTP 409.
        PdfPlan.objects.filter(pk=plan_data['id']).update(auto_save=False)
        res = self.client.post(
            plan_data['markers_url'],
            json.dumps({'page': 1, 'x': 0.2, 'y': 0.3, 'label': 'AutoHeal'}),
            content_type='application/json',
            HTTP_X_LIVE_PLAN=f"pdf/{plan_data['cloud_key']}",
            HTTP_X_LIVE_TOKEN=str(uuid4()),
        )
        self.assertEqual(res.status_code, 201, res.content)
        self.assertTrue(PdfPlan.objects.get(pk=plan_data['id']).auto_save)

    def test_live_edits_never_call_export_project_and_leave_content_empty(self):
        from . import project_views

        plan_data = plan_fixture(self.client, 'pdf', pdf_upload()).json()
        plan = PdfPlan.objects.get(pk=plan_data['id'])
        with (
            override_settings(PLANOS_CLOUD_MODE=True),
            patch.object(monitor, 'is_monitor_enabled', return_value=False),
            patch.object(project_views, 'export_project', side_effect=AssertionError('export_project must not run on live/cloud persist')),
        ):
            res_m = self.client.post(
                plan_data['markers_url'],
                json.dumps({'page': 1, 'x': 0.3, 'y': 0.4, 'label': 'M1', 'origin': 'blank', 'category_id': str(self.category.pk)}),
                content_type='application/json',
            )
            self.assertEqual(res_m.status_code, 201)
            sector = {'id': str(uuid4()), 'name': 'Sector Rápido', 'shape': 'rectangle', 'color': '#22c55e', 'page': 1, 'x': 200, 'y': 200, 'width': 100, 'height': 80, 'rotation': 0}
            res_s = self.client.post(
                plan_data['sectors_url'],
                json.dumps({'action': 'save', 'sector': sector}),
                content_type='application/json',
            )
            self.assertEqual(res_s.status_code, 200, res_s.content)
            saved, _ = project_views.persist_project('pdf', plan, self.user, live=True)
            self.assertEqual(saved.__dict__['content'], '')
            saved_cloud, _ = project_views.persist_project('pdf', plan, self.user, live=False)
            self.assertEqual(saved_cloud.__dict__['content'], '')

    def test_metadata_only_sync_skips_drive_updates_mobile_projects_and_interoperates_with_apk(self):
        from . import cloud_save

        upload = pdf_upload()
        pdf_bytes = upload.read()
        pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()
        plan_data = plan_fixture(self.client, 'pdf', SimpleUploadedFile('MetaOnly.pdf', pdf_bytes, content_type='application/pdf')).json()
        marker_res = self.client.post(
            plan_data['markers_url'],
            json.dumps({'page': 1, 'x': 0.25, 'y': 0.25, 'label': 'Bomba 1', 'origin': 'blank', 'category_id': str(self.category.pk)}),
            content_type='application/json',
        )
        self.assertEqual(marker_res.status_code, 201, marker_res.content)
        marker = marker_res.json()['marker']
        plan = PdfPlan.objects.get(pk=plan_data['id'])
        raw_wb_sha = cloud_save.workbook_digest(plan.workbook)
        remote_wb_sha = 'e' * 64
        wb_md5 = 'f' * 32
        sql_log = []

        def fake_sql(sql, *, read_only=False):
            sql_log.append(sql)
            if 'SELECT m.id FROM public.pdf_markers' in sql:
                count = PdfPlan.objects.get(pk=plan.pk).markers.count()
                return {'rows': [{'id': 500 + i} for i in range(count)]}
            return {'rows': [{'saved': True}]}

        # 1) Initial upload records drive_checksums, drive_pair, cloud_workbook_version and remote_workbook_sha256.
        with (
            patch.object(monitor, 'is_monitor_enabled', return_value=True),
            patch.object(monitor, '_log_line'),
            patch.object(monitor, 'enqueue_sync_task', side_effect=lambda fn: fn()),
            patch.object(cloud_projects, 'supabase_query', side_effect=fake_sql),
            patch.object(monitor, '_sync_pdf_plan_worker', return_value={
                'drive_file_id': 'drv-pdf-meta', 'modified_time': '2026-12-28T01:00:00Z',
                'drive_version': '1', 'sha256_checksum': pdf_sha, 'md5_checksum': 'a' * 32, 'size_bytes': len(pdf_bytes),
            }),
            patch.object(monitor, '_sync_workbook_worker', return_value={
                'drive_file_id': 'drv-xlsx-meta', 'modified_time': '2026-12-28T01:00:05Z',
                'drive_version': '3', 'sha256_checksum': remote_wb_sha, 'md5_checksum': wb_md5, 'size_bytes': 12345,
            }),
        ):
            saved, _ = SavedProject.objects.update_or_create(pdf_plan=plan, defaults={'name': plan.name, 'saved_by': self.user, 'content': b''})
            with self.captureOnCommitCallbacks(execute=True):
                monitor.queue_saved_project_sync('pdf', plan, None, saved.saved_at, content_reference='', live=True)

        plan.refresh_from_db()
        original_version = plan.cloud_workbook_version
        original_checksums = list(plan.cloud_base_state['drive_checksums'])
        original_pair = list(plan.cloud_base_state['drive_pair'])
        self.assertEqual(original_version, 'drv-xlsx-meta:2026-12-28T01:00:05Z')
        self.assertEqual(plan.cloud_base_state['synced_cloud']['remote_workbook_sha256'], remote_wb_sha)
        self.assertTrue(any(
            'INSERT INTO app_mobile.projects' in s
            and 'ON CONFLICT (company_id, project_key) DO UPDATE' in s
            and "workbook_sheet_cache" in s
            and 'deleted_at IS NULL' in s
            for s in sql_log
        ))

        # 2) Creating a sector + renaming/recoloring button + changing opacity/display_settings:
        #    ZERO Drive uploads, ZERO Node processes, ZERO sheet re-hashing, ONLY metadata SQL + app_mobile.projects.
        sql_log.clear()
        sector = {'id': str(uuid4()), 'name': 'Sector Norte', 'shape': 'rectangle', 'color': '#10b981', 'page': 1, 'x': 150, 'y': 150, 'width': 120, 'height': 90, 'rotation': 0}
        self.assertEqual(self.client.post(plan_data['sectors_url'], json.dumps({'action': 'save', 'sector': sector}), content_type='application/json').status_code, 200)
        self.assertEqual(self.client.post(marker['details_url'], json.dumps({'name': 'Bomba Norte', 'color': '#ef4444'}), content_type='application/json').status_code, 200)
        self.assertEqual(self.client.post(plan_data['display_url'], json.dumps({'display_settings': {'opacity': 0.65}}), content_type='application/json').status_code, 200)
        plan.refresh_from_db()
        saved, _ = SavedProject.objects.update_or_create(pdf_plan=plan, defaults={'name': plan.name, 'saved_by': self.user, 'content': b''})

        with (
            patch.object(monitor, 'is_monitor_enabled', return_value=True),
            patch.object(monitor, '_log_line'),
            patch.object(monitor, 'enqueue_sync_task', side_effect=lambda fn: fn()),
            patch.object(monitor, '_run_gdrive_publish_batch', side_effect=AssertionError('Must not spawn Drive batch when Excel is unchanged')),
            patch.object(monitor, '_sync_pdf_plan_worker', side_effect=AssertionError('Must not upload PDF')),
            patch.object(monitor, '_sync_workbook_worker', side_effect=AssertionError('Must not upload Excel')),
            patch.object(cloud_save, '_sheet_hashes', side_effect=AssertionError('Must not re-hash sheets')),
            patch.object(cloud_projects, 'supabase_query', side_effect=fake_sql),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                monitor.queue_saved_project_sync('pdf', plan, None, saved.saved_at, content_reference='', live=True)

        self.assertEqual(len(sql_log), 1)
        self.assertIn('UPDATE app_mobile.projects', sql_log[0])
        self.assertIn('Sector Norte', sql_log[0])
        self.assertIn('Bomba Norte', sql_log[0])
        plan.refresh_from_db()
        self.assertEqual(plan.cloud_workbook_version, original_version)
        self.assertEqual(plan.cloud_base_state['drive_checksums'], original_checksums)
        self.assertEqual(plan.cloud_base_state['drive_pair'], original_pair)
        self.assertEqual(plan.cloud_base_state['synced_cloud']['workbook_sha256'], raw_wb_sha)
        self.assertEqual(plan.cloud_base_state['synced_cloud']['remote_workbook_sha256'], remote_wb_sha)

        # 3) APK metadata_only commit referencing remote_workbook_sha256 skips unnecessary Drive download in sync_mobile_workbook.
        from django.db.models import F
        LivePlanState.objects.filter(pdf_plan=plan).update(archived_revision=F('revision'))
        next_base = dict(plan.cloud_base_state)
        next_base['mobile_workbook'] = {
            'excel_id': 'drv-xlsx-meta',
            'sha256': remote_wb_sha,
            'md5': wb_md5,
            'version': original_version,
            'modified_time': '2026-12-28T01:00:05Z',
        }
        plan.cloud_base_state = next_base
        plan.save(update_fields=['cloud_base_state'])
        with patch.object(cloud_projects, 'drive_command', side_effect=AssertionError('Should not re-download identical workbook')):
            self.assertTrue(cloud_projects.sync_mobile_workbook(plan, self.user))
        plan.refresh_from_db()
        self.assertNotIn('mobile_workbook', plan.cloud_base_state)

        # 4) Editing only maintenance_responsibles still triggers metadata-only app_mobile.projects update.
        from .models import PdfMarker
        from .project_service import build_project_manifest
        plan.refresh_from_db()
        base_resp = dict(plan.cloud_base_state)
        base_resp['synced_cloud'] = {
            **base_resp['synced_cloud'],
            'manifest_extra_sha256': monitor._manifest_extra_sha256(build_project_manifest(plan)[0]),
        }
        plan.cloud_base_state = base_resp
        plan.save(update_fields=['cloud_base_state'])
        PdfMarker.objects.filter(pk=marker['id']).update(maintenance_responsibles=['operador_test'])
        plan.refresh_from_db()
        saved, _ = SavedProject.objects.update_or_create(pdf_plan=plan, defaults={'name': plan.name, 'saved_by': self.user, 'content': b''})
        sql_log.clear()
        with (
            patch.object(monitor, 'is_monitor_enabled', return_value=True),
            patch.object(monitor, '_log_line'),
            patch.object(monitor, 'enqueue_sync_task', side_effect=lambda fn: fn()),
            patch.object(monitor, '_run_gdrive_publish_batch', side_effect=AssertionError('Must not spawn Drive batch')),
            patch.object(monitor, '_sync_pdf_plan_worker', side_effect=AssertionError('Must not upload PDF')),
            patch.object(monitor, '_sync_workbook_worker', side_effect=AssertionError('Must not upload Excel')),
            patch.object(cloud_projects, 'supabase_query', side_effect=fake_sql),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                monitor.queue_saved_project_sync('pdf', plan, None, saved.saved_at, content_reference='', live=True)
        self.assertEqual(len(sql_log), 1)
        self.assertIn('UPDATE app_mobile.projects', sql_log[0])
        self.assertIn('operador_test', sql_log[0])

        # 5) read_cloud_snapshot overlays latest manifest from app_mobile.projects when Drive workbook matches.
        wb_bytes = bytes(plan.workbook.content)
        wb_sha_actual = hashlib.sha256(wb_bytes).hexdigest()
        stale_manifest, _, _ = build_project_manifest(plan)
        stale_manifest['sectors'] = []
        fresh_manifest, _, _ = build_project_manifest(plan)

        # 5b) _latest_mobile_manifest ignores corrupt rows missing name/markers list.
        corrupt_manifest = {**fresh_manifest, 'markers': 'not-a-list'}
        expected_sheets = [row['name'] for row in fresh_manifest['sheets']]
        with patch.object(cloud_projects, 'supabase_query', return_value={'rows': [{'manifest': corrupt_manifest}]}):
            self.assertIsNone(cloud_projects._latest_mobile_manifest(plan.cloud_key, 'drv-xlsx-meta', wb_sha_actual, expected_sheets))
        unnamed_manifest = {**fresh_manifest, 'name': '   '}
        with patch.object(cloud_projects, 'supabase_query', return_value={'rows': [{'manifest': unnamed_manifest}]}):
            self.assertIsNone(cloud_projects._latest_mobile_manifest(plan.cloud_key, 'drv-xlsx-meta', wb_sha_actual, expected_sheets))

        # 5c) Missing md5_checksum on workbook upload must never write an invalid files.workbook entry.
        sql_log.clear()
        incomplete_wb_plan = PdfPlan.objects.get(pk=plan_data['id'])
        incomplete_wb_plan.cloud_base_state = {}
        incomplete_wb_plan.save(update_fields=['cloud_base_state'])
        with (
            patch.object(monitor, 'is_monitor_enabled', return_value=True),
            patch.object(monitor, '_log_line'),
            patch.object(monitor, 'enqueue_sync_task', side_effect=lambda fn: fn()),
            patch.object(cloud_projects, 'shared_publish_target', return_value={
                'id': 'drv-pdf-meta', 'projectKey': incomplete_wb_plan.cloud_key, 'name': incomplete_wb_plan.name,
                'pdfVersion': '2026-12-28T01:00:00Z', 'pdfChecksum': pdf_sha,
                'excelId': 'drv-xlsx-meta', 'date': '2026-12-28T01:00:05Z',
            }),
            patch.object(cloud_projects, 'supabase_query', side_effect=fake_sql),
            patch.object(monitor, '_sync_pdf_plan_worker', return_value={
                'drive_file_id': 'drv-pdf-meta', 'modified_time': '2026-12-28T01:05:00Z',
                'drive_version': '2', 'sha256_checksum': pdf_sha,
            }),
            patch.object(monitor, '_sync_workbook_worker', return_value={
                'drive_file_id': 'drv-xlsx-meta', 'modified_time': '2026-12-28T01:05:05Z',
                'drive_version': '4', 'sha256_checksum': 'c' * 64,
            }),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                monitor.queue_saved_project_sync('pdf', incomplete_wb_plan, None, saved.saved_at, content_reference='', live=True)
        self.assertTrue(any('UPDATE app_mobile.projects' in s and 'files =' not in s for s in sql_log))

        def fake_read_drive(*args):
            out_dir = Path(args[args.index('--output') + 1])
            (out_dir / 'plan.pdf').write_bytes(pdf_bytes)
            (out_dir / 'project.xlsx').write_bytes(wb_bytes)
            return {
                'ok': True,
                'project': {
                    'id': 'drv-pdf-meta', 'projectKey': plan.cloud_key, 'name': plan.name,
                    'pdfVersion': '2026-12-28T01:00:00Z', 'pdfChecksum': pdf_sha,
                    'excelId': 'drv-xlsx-meta', 'excelName': 'MetaOnly.xlsx',
                    'date': '2026-12-28T01:00:05Z', 'excelChecksum': wb_sha_actual,
                },
                'manifest': stale_manifest,
            }

        with (
            patch.object(cloud_projects, 'drive_command', side_effect=fake_read_drive),
            patch.object(cloud_projects, 'supabase_query', return_value={'rows': [{'manifest': fresh_manifest}]}),
        ):
            _, _, _, meta_out, portable_out, warning = cloud_projects.read_cloud_snapshot('drv-pdf-meta')
        self.assertEqual(warning, '')
        self.assertEqual(portable_out['sectors'], fresh_manifest['sectors'])
        self.assertEqual(meta_out['sectors'], fresh_manifest['sectors'])

    def test_download_project_and_saved_project_rebuild_fresh_planproj_without_queuing_sync(self):
        from django.db.models.signals import post_save
        from zipfile import ZipFile

        plan_data = plan_fixture(self.client, 'pdf', pdf_upload()).json()
        plan = PdfPlan.objects.get(pk=plan_data['id'])
        saved, _ = SavedProject.objects.update_or_create(
            pdf_plan=plan, defaults={'name': plan.name, 'content': b'', 'saved_by': self.user},
        )

        # Add a marker and sector AFTER creating SavedProject (without calling save_project).
        m_res = self.client.post(
            plan_data['markers_url'],
            json.dumps({'page': 1, 'x': 0.4, 'y': 0.5, 'label': 'Motor Fresco', 'origin': 'blank', 'category_id': str(self.category.pk)}),
            content_type='application/json',
        )
        self.assertEqual(m_res.status_code, 201)
        sector = {'id': str(uuid4()), 'name': 'Sector Fresco', 'shape': 'rectangle', 'color': '#2563eb', 'page': 1, 'x': 120, 'y': 140, 'width': 80, 'height': 60, 'rotation': 0}
        self.assertEqual(self.client.post(plan_data['sectors_url'], json.dumps({'action': 'save', 'sector': sector}), content_type='application/json').status_code, 200)

        signals_fired = []

        def on_saved(sender, **kwargs):
            signals_fired.append(sender)

        post_save.connect(on_saved, sender=SavedProject)
        self.addCleanup(post_save.disconnect, on_saved, sender=SavedProject)

        with patch.object(monitor, 'queue_saved_project_sync', side_effect=AssertionError('Export must never queue cloud sync')):
            # Local mode: refreshes .planproj on disk via .update() with zero post_save signals.
            r1 = self.client.get(plan_data['export_project_url'])
            self.assertEqual(r1.status_code, 200)
            body1 = b''.join(r1.streaming_content)
            r1.close()
            with ZipFile(BytesIO(body1)) as zf:
                m1 = json.loads(zf.read('manifest.json'))
            self.assertEqual([item['label'] for item in m1['markers']], ['Motor Fresco'])
            self.assertEqual([item['name'] for item in m1['sectors']], ['Sector Fresco'])
            saved.refresh_from_db()
            saved_ref = SavedProject.objects.filter(pk=saved.pk).values_list('content', flat=True).get()
            self.assertTrue(saved_ref.endswith('.planproj'), saved_ref)

            # Add another marker -> download_saved_project must NOT return stale cached ZIP.
            m2_res = self.client.post(
                plan_data['markers_url'],
                json.dumps({'page': 1, 'x': 0.6, 'y': 0.7, 'label': 'Motor Dos', 'origin': 'blank', 'category_id': str(self.category.pk)}),
                content_type='application/json',
            )
            self.assertEqual(m2_res.status_code, 201)
            r2 = self.client.get(reverse('download_saved_project', args=[saved.pk]))
            self.assertEqual(r2.status_code, 200)
            body2 = b''.join(r2.streaming_content)
            r2.close()
            with ZipFile(BytesIO(body2)) as zf:
                m2 = json.loads(zf.read('manifest.json'))
            self.assertEqual([item['label'] for item in m2['markers']], ['Motor Fresco', 'Motor Dos'])
            self.assertEqual(signals_fired, [])

            # Cloud mode: still builds fresh .planproj on demand and keeps SavedProject.content untouched.
            SavedProject.objects.filter(pk=saved.pk).update(content='')
            with override_settings(PLANOS_CLOUD_MODE=True):
                r3 = self.client.get(reverse('download_saved_project', args=[saved.pk]))
                self.assertEqual(r3.status_code, 200)
                body3 = b''.join(r3.streaming_content)
                r3.close()
            with ZipFile(BytesIO(body3)) as zf:
                m3 = json.loads(zf.read('manifest.json'))
            self.assertEqual([item['label'] for item in m3['markers']], ['Motor Fresco', 'Motor Dos'])
            self.assertEqual(SavedProject.objects.filter(pk=saved.pk).values_list('content', flat=True).get(), '')
            self.assertEqual(signals_fired, [])

            # Exporting a private draft must never overwrite the parent plan's SavedProject.content.
            from .models import PdfMarker
            SavedProject.objects.filter(pk=saved.pk).update(content='documents/parent-sentinel.planproj')
            draft = PdfPlan.objects.create(
                name='Borrador Privado', source=plan.source, size=plan.size, pages=plan.pages,
                workbook=plan.workbook, listing=plan.listing, imported_by=self.user,
                draft_of=plan, draft_user=self.user,
            )
            PdfMarker.objects.create(plan=draft, page=1, x=0.1, y=0.1, label='Solo Borrador')
            r_draft = self.client.get(reverse('download_project', args=['pdf', draft.pk]))
            self.assertEqual(r_draft.status_code, 200)
            r_draft.close()
            self.assertEqual(
                SavedProject.objects.filter(pk=saved.pk).values_list('content', flat=True).get(),
                'documents/parent-sentinel.planproj',
            )

    def test_create_marker_skips_eligible_users_for_future_maintenance_and_notifies_when_due(self):
        from datetime import date, timedelta
        from .models import MaintenanceNotification

        plan = plan_fixture(self.client, 'pdf', pdf_upload()).json()
        with patch('mobileApp.maintenance_reports.eligible_users', side_effect=AssertionError('Future new button should not sync eligible_users')):
            res_future = self.client.post(
                plan['markers_url'],
                json.dumps({
                    'page': 1, 'x': 0.2, 'y': 0.2, 'label': 'Futuro',
                    'origin': 'blank', 'category_id': str(self.category.pk),
                    'maintenance': {'last_date': date.today().isoformat(), 'interval': 30, 'unit': 'days'},
                }),
                content_type='application/json',
            )
        self.assertEqual(res_future.status_code, 201, res_future.content)

        overdue_date = (date.today() - timedelta(days=40)).isoformat()
        res_due = self.client.post(
            plan['markers_url'],
            json.dumps({
                'page': 1, 'x': 0.4, 'y': 0.4, 'label': 'Vencido',
                'origin': 'blank', 'category_id': str(self.category.pk),
                'maintenance': {'last_date': overdue_date, 'interval': 10, 'unit': 'days'},
            }),
            content_type='application/json',
        )
        self.assertEqual(res_due.status_code, 201, res_due.content)
        self.assertTrue(MaintenanceNotification.objects.filter(button_name='Vencido').exists())
