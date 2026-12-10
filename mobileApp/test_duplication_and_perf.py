import hashlib
from io import BytesIO
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from time import perf_counter
from unittest.mock import patch
from zipfile import ZipFile

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from openpyxl import Workbook

from . import cloud_projects
from .models import PdfPlan, SavedProject, WorkbookDocument
from .plan_workbook import workspace_data
from .project_service import MAX_PROJECT_BYTES, export_project
from .test_pdf import pdf_upload
from .tests import plan_fixture
from .views import validate_excel


def multi_sheet_workbook_bytes(sheet_count=12):
    book = Workbook()
    book.active.title = 'Listado'
    for index in range(1, sheet_count):
        sheet = book.create_sheet(f'Motor {index}')
        for row in range(1, 20):
            sheet.cell(row=row, column=1, value=f'Equipo {index}-{row}')
            sheet.cell(row=row, column=2, value=index * row)
    output = BytesIO()
    book.save(output)
    return output.getvalue()


class DuplicationAndPerformanceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_superuser('duptest_admin', password='clave')

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='dup-perf-')
        self.addCleanup(directory.cleanup)
        setting = override_settings(MEDIA_ROOT=directory.name)
        setting.enable()
        self.addCleanup(setting.disable)
        cloud_projects.invalidate_cloud_projects_cache()
        self.client.force_login(self.user)

    def test_cloud_list_caches_deduplicates_and_honors_refresh_and_invalidation(self):
        duplicate_items = [
            {'id': 'pdf-new', 'name': 'Planta.pdf', 'date': '2026-12-10T10:00:00Z',
             'projectKey': 'project_dup', 'excelId': 'xlsx-new', 'excelName': 'Planta.xlsx'},
            {'id': 'pdf-old', 'name': 'Planta anterior.pdf', 'date': '2026-12-09T10:00:00Z',
             'projectKey': 'project_dup', 'excelId': 'xlsx-old', 'excelName': 'Planta.xlsx'},
            {'id': 'pdf-two', 'name': 'Secundario.pdf', 'date': '2026-12-10T08:00:00Z',
             'projectKey': 'project_two', 'excelId': 'xlsx-two', 'excelName': 'Secundario.xlsx'},
        ]
        calls = []

        def fake_drive(*args):
            calls.append(args)
            return {'ok': True, 'projects': [dict(item) for item in duplicate_items]}

        with patch.object(cloud_projects, 'drive_command', side_effect=fake_drive):
            first = self.client.get(reverse('cloud_projects')).json()['plans']
            self.assertEqual([item['id'] for item in first], ['pdf-new', 'pdf-two'])
            second = self.client.get(reverse('cloud_projects')).json()['plans']
            self.assertEqual([item['id'] for item in second], ['pdf-new', 'pdf-two'])
            self.assertEqual(len(calls), 1)
            refreshed = self.client.get(reverse('cloud_projects') + '?refresh=1').json()['plans']
            self.assertEqual(len(refreshed), 2)
            self.assertEqual(len(calls), 2)
            cloud_projects.invalidate_cloud_projects_cache()
            third = self.client.get(reverse('cloud_projects')).json()['plans']
            self.assertEqual(len(third), 2)
            self.assertEqual(len(calls), 3)

    def test_open_cloud_project_assigns_canonical_key_and_merges_duplicate_copies(self):
        response = plan_fixture(self.client, 'pdf', pdf_upload())
        self.assertEqual(response.status_code, 201)
        source_plan = PdfPlan.objects.get(pk=response.json()['id'])
        bundle = export_project('pdf', source_plan)
        with ZipFile(BytesIO(bundle)) as archive:
            manifest = json.loads(archive.read('manifest.json'))
            source = archive.read('plan/source.pdf')
            workbook = archive.read('workbooks/w1.xlsx')
        canonical_key = 'project_canonical_123'
        project = {
            'id': 'remote-pdf-canonical', 'name': 'Plano canonico.pdf', 'projectKey': canonical_key,
            'pdfVersion': '2026-12-10T12:00:00Z', 'excelId': 'remote-xlsx-canonical',
            'excelName': 'Plano canonico.xlsx', 'date': '2026-12-10T12:00:01Z',
            'pdfRevision': '1', 'excelRevision': '1',
            'pdfChecksum': hashlib.sha256(source).hexdigest(),
            'excelChecksum': hashlib.sha256(workbook).hexdigest(),
        }
        source_plan.delete()

        # Pre-populate two conflicting stale copies sharing cloud_origin/projectKey.
        stale_origin = PdfPlan.objects.create(name='Duplicado origen', size=len(source), cloud_origin=project['id'])
        stale_key = PdfPlan.objects.create(name='Duplicado clave', size=len(source), cloud_key=canonical_key)
        SavedProject.objects.create(pdf_plan=stale_key, name='Duplicado clave', cloud_status='synced')

        with patch('mobileApp.cloud_projects.read_cloud_snapshot',
                   return_value=(project, source, workbook, None, manifest, '')):
            restored, _ = cloud_projects.open_cloud_project(
                project['id'], self.user, replace_plan=stale_origin, merge_duplicates=True
            )

        self.assertEqual(restored.cloud_key, canonical_key)
        self.assertEqual(PdfPlan.objects.filter(cloud_origin=project['id'], draft_of__isnull=True).count(), 1)
        self.assertEqual(PdfPlan.objects.filter(cloud_key=canonical_key, draft_of__isnull=True).count(), 1)
        self.assertEqual(SavedProject.objects.filter(pdf_plan=restored).count(), 1)

    def test_fast_validate_excel_and_workspace_sheet_order_cache(self):
        large_book = multi_sheet_workbook_bytes(16)
        upload = SimpleUploadedFile('Grande.xlsx', large_book)

        start_full = perf_counter()
        full_sheets = validate_excel(upload, max_bytes=MAX_PROJECT_BYTES, fast=False)
        elapsed_full = perf_counter() - start_full

        start_fast = perf_counter()
        fast_sheets = validate_excel(upload, max_bytes=MAX_PROJECT_BYTES, fast=True)
        elapsed_fast = perf_counter() - start_fast

        self.assertEqual(fast_sheets, full_sheets)
        self.assertLess(elapsed_fast, elapsed_full)

        # Reject invalid/macro-bearing archives even in fast mode.
        macro_buf = BytesIO()
        with ZipFile(BytesIO(large_book)) as src, ZipFile(macro_buf, 'w') as dst:
            for item in src.infolist():
                dst.writestr(item.filename, src.read(item.filename))
            dst.writestr('xl/vbaProject.bin', b'macro')
        with self.assertRaises(ValidationError):
            validate_excel(SimpleUploadedFile('Macro.xlsx', macro_buf.getvalue()), fast=True)

        # workspace_data must cache sheet names without re-opening storage on repeated calls.
        response = plan_fixture(self.client, 'pdf', pdf_upload())
        plan = PdfPlan.objects.get(pk=response.json()['id'])
        self.post_json = lambda url, data: self.client.post(url, json.dumps(data), content_type='application/json')
        uploaded_wb = self.client.post(response.json()['workbook_url'], {'file': SimpleUploadedFile('Grande.xlsx', large_book), 'first_as_listing': 'true'})
        self.assertEqual(uploaded_wb.status_code, 200)
        plan.refresh_from_db()
        plan.workbook.refresh_from_db()
        from .plan_workbook import _SHEET_ORDER_CACHE
        _SHEET_ORDER_CACHE.clear()
        doc1 = WorkbookDocument.objects.get(pk=plan.workbook_id)
        doc2 = WorkbookDocument.objects.get(pk=plan.workbook_id)
        with patch.object(default_storage, 'open', wraps=default_storage.open) as opener:
            first_ws = workspace_data(plan, self.user, document=doc1)
            self.assertEqual(opener.call_count, 1)
            second_ws = workspace_data(plan, self.user, document=doc2)
            self.assertEqual(first_ws['sheet_options'], second_ws['sheet_options'])
            self.assertEqual(opener.call_count, 1)


class FrontendDisplayAndLibraryTests(SimpleTestCase):
    def test_frontend_opacity_only_library_dedup_and_gdrive_cloud_projects(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('Node.js not installed')
        base = Path(__file__).resolve().parent.parent
        script = f"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const base = {json.dumps(str(base))};

// 1. Check plan-display.js removes button resize and keeps opacity only.
const displaySrc = fs.readFileSync(path.join(base, 'mobileApp/static/mobileApp/plan-display.js'), 'utf8');
assert.ok(!displaySrc.includes('Tamaño del botón'));
assert.ok(!displaySrc.includes('plan-size-control'));
assert.ok(displaySrc.includes('planAnnotationOpacity'));

const mockEl = (tag) => ({{
    tagName: tag, hidden: false, innerHTML: '', value: '100', className: '',
    listeners: {{}}, style: {{ setProperty() {{}} }}, classList: {{ toggle() {{}} }},
    closest() {{ return null; }}, after() {{}},
    addEventListener(name, fn) {{ this.listeners[name] = fn; }},
    querySelector(sel) {{
        if (sel === 'input') return this._input || (this._input = mockEl('input'));
        if (sel === 'output') return this._output || (this._output = mockEl('output'));
        return null;
    }},
}});
const displayCtx = {{
    document: {{ createElement: (tag) => mockEl(tag) }},
    window: {{}},
    Number, String, Math,
}};
vm.runInNewContext(displaySrc, displayCtx);
assert.equal(displayCtx.window.planDisplay.flush(), true);

function extractFunction(src, header) {{
    const start = src.indexOf(header);
    assert.ok(start >= 0, header + ' should exist');
    let depth = 0, opened = false;
    for (let i = start; i < src.length; i++) {{
        if (src[i] === '{{') {{ depth++; opened = true; }}
        else if (src[i] === '}}' && opened) {{
            depth--;
            if (depth === 0) return src.slice(start, i + 1);
        }}
    }}
    throw new Error('Unclosed function: ' + header);
}}

// 2. Check project-workflow.js deduplicates renamed UUID/local/cloud/device rows cleanly.
const wfSrc = fs.readFileSync(path.join(base, 'mobileApp/static/mobileApp/project-workflow.js'), 'utf8');
assert.ok(!wfSrc.includes('plan-size-control'));
assert.ok(wfSrc.includes('reloncavi.cloudRows.'));
const libraryFnSrc = extractFunction(wfSrc, 'function libraryRows()');
const cloudRows = [
    {{ id: 'drv-1', name: 'Plano A actualizado.pdf', title: 'Plano A actualizado', date: '2026-12-10T10:00:00Z', cloud_key: 'uuid-key-1' }},
    {{ id: 'drv-1-dup', name: 'Plano A viejo.pdf', title: 'Plano A viejo', date: '2026-12-09T10:00:00Z', cloud_key: 'uuid-key-1' }},
];
const localRows = [
    {{ kind: 'pdf', plan_id: 1, name: 'Plano A original', cloud_key: 'uuid-key-1', cloud_origin: 'drv-1', date: '2026-12-10T09:00:00Z' }},
    {{ kind: 'pdf', plan_id: 2, name: 'Plano A duplicado', cloud_key: 'uuid-key-1', cloud_origin: '', date: '2026-12-10T09:30:00Z' }},
];
const deviceRows = [
    {{ kind: 'pdf', plan_id: 1, name: 'Plano A original', cloud_key: 'uuid-key-1', cloud_origin: 'drv-1', date: '2026-12-10T09:00:00Z' }},
    {{ kind: 'pdf', plan_id: 99, name: 'Solo dispositivo', cloud_key: 'dev-only', cloud_origin: '', date: '2026-12-10T08:00:00Z' }},
    {{ kind: 'pdf', plan_id: 99, name: 'Solo dispositivo dup', cloud_key: 'dev-only', cloud_origin: '', date: '2026-12-10T07:00:00Z' }},
];
const libCtx = {{
    cloudRows, localRows, deviceRows, ownHistory: false,
    matchesDevice: (copy, device) => copy.kind === device.kind && (copy.plan_id === device.plan_id || (copy.cloud_key && copy.cloud_key === device.cloud_key)),
    byId: (id) => ({{ value: id === 'savedDeviceFilter' ? 'all' : id === 'savedCloudOrder' ? 'newest' : '' }}),
    Intl, Date, Number, Boolean, Set,
}};
vm.runInNewContext(libraryFnSrc, libCtx);
const merged = libCtx.libraryRows();
assert.equal(merged.length, 2);
assert.equal(merged[0].cloud.id, 'drv-1');
assert.equal(merged[0].copies.length, 2);
assert.ok(merged[0].device);
assert.equal(merged[1].device.plan_id, 99);

// 3. Check gdrive-sync-cli.js Map grouping produces valid O(N) projects.
const cliSrc = fs.readFileSync(path.join(base, 'gdrive-sync-cli.js'), 'utf8');
const cliFnSrc = extractFunction(cliSrc, 'async function cloudProjects()');
const pdfs = [
    {{ id: 'p1', name: 'Uno.pdf', modifiedTime: '2026-12-10T01:00:00Z', appProperties: {{ associationKey: 'k1' }} }},
    {{ id: 'p2', name: 'Dup.pdf', modifiedTime: '2026-12-10T01:00:00Z', appProperties: {{ associationKey: 'k2' }} }},
    {{ id: 'p3', name: 'Dup2.pdf', modifiedTime: '2026-12-10T02:00:00Z', appProperties: {{ associationKey: 'k2' }} }},
];
const books = [
    {{ id: 'b1', name: 'Uno.xlsx', modifiedTime: '2026-12-10T03:00:00Z', appProperties: {{ associationKey: 'k1' }} }},
    {{ id: 'b2', name: 'Dup.xlsx', modifiedTime: '2026-12-10T03:00:00Z', appProperties: {{ associationKey: 'k2' }} }},
];
const cliCtx = {{
    GOOGLE_DRIVE_CONFIG: {{ FOLDERS: {{ PDF: 'pdf', EXCEL_CSV: 'excel' }} }},
    GoogleDriveService: {{ async listFilesInFolder(folder) {{ return folder === 'pdf' ? pdfs : books; }} }},
    Map, Promise,
}};
(async () => {{
    vm.runInNewContext(cliFnSrc, cliCtx);
    const out = await cliCtx.cloudProjects();
    assert.equal(JSON.stringify(out.map(x => x.id)), JSON.stringify(['p1']));
}})().catch(err => {{ console.error(err); process.exit(1); }});
"""
        completed = subprocess.run([node, '-e', script], capture_output=True, text=True)
        self.assertEqual(completed.returncode, 0, completed.stderr or completed.stdout)
