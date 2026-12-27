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

            # Rapid update_marker edits coalesce via debounce (immediate=False)
            persist_calls.clear()
            marker = c_res.json()['marker']
            with override_settings(PLANOS_LIVE_BACKUP_DEBOUNCE_SECONDS=0.08):
                for idx in range(3):
                    u_res = self.client.post(
                        marker['update_url'],
                        json.dumps({'x': 0.4 + idx * 0.1, 'y': 0.5}),
                        content_type='application/json',
                        headers={'X-Live-Plan': f"pdf/{plan['cloud_key']}", 'X-Live-Token': str(uuid4())},
                    )
                    self.assertEqual(u_res.status_code, 200)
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

        with (
            patch.object(cloud_save, '_sheet_hashes', side_effect=AssertionError('_sheet_hashes must not run on live=True')),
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
        plan.refresh_from_db()
        self.assertIsNone(plan.cloud_base_state.get('sheets'))
        self.assertEqual(cloud_save.added_buttons(plan.cloud_base_state, plan.cloud_base_state), [])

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

        wb2, name2 = append_sheet(wb1, tpl, tpl_sheet, 'Motor 2')
        doc2 = WorkbookDocument.objects.create(name='Plano2.xlsx', content=wb2, plan_mode='template', updated_by=self.user)
        with patch.object(button_descriptions, 'load_document', side_effect=AssertionError('Unchanged sheet should hit per-sheet cache')):
            with button_descriptions.TemplateReader(doc2) as reader:
                self.assertEqual(reader.read(doc2.pk, name1), val1)
                self.assertEqual(reader.read(doc2.pk, name2), val1)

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
