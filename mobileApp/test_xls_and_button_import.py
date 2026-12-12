import hashlib
from io import BytesIO
import json
from pathlib import Path
import re
import tempfile
from unittest.mock import patch
from uuid import uuid4
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Border, Side

from scripts.xls_fixture import build_rich_biff8_xls
from .button_import import flatten_xlsx_formulas, inspect_button_file
from .models import LivePlanState, PdfPlan, SavedProject, UserProfile
from .test_pdf import pdf_upload
from .tests import plan_fixture
from .workbook_charts import render_chart
from .workbook_service import document_sheets, read_cells
from .xls_converter import xls_to_xlsx


class XlsAndButtonImportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model()
        cls.owner = users.objects.create_user('xls-owner')
        UserProfile.objects.create(user=cls.owner, rut='11111111-1', role='worker')

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        cfg = override_settings(MEDIA_ROOT=directory.name)
        cfg.enable()
        self.addCleanup(cfg.disable)
        self.client.force_login(self.owner)

    def test_flatten_xlsx_formulas_keeps_cached_values_and_strips_formula_tags(self):
        wb = Workbook()
        ws = wb.active
        ws.title = 'Motor'
        ws['A1'] = 10
        ws['B1'] = '=A1*3'
        ws['C1'] = '=CONCAT("M",A1)'
        ws['D1'] = '=A1>5'
        ws['E1'] = '=A1+99'
        ws['B1'].border = Border(
            top=Side('thin', '000000'), right=Side('medium', 'FF0000'),
            bottom=Side('double', '000000'), left=Side('dashed', '0000FF'),
        )
        raw = BytesIO()
        wb.save(raw)
        wb.close()

        # Populate cached values in XML (like Excel saves them) + calcChain.xml
        patched = BytesIO()
        with ZipFile(BytesIO(raw.getvalue())) as src, ZipFile(patched, 'w') as dst:
            for info in src.infolist():
                data = src.read(info.filename)
                if info.filename == 'xl/worksheets/sheet1.xml':
                    data = re.sub(
                        rb'<c r="B1"([^>]*)><f>.*?</f>(?:<v\s*/>)?</c>',
                        rb'<c r="B1"\1><f>A1*3</f><v>30</v></c>',
                        data,
                    )
                    data = re.sub(
                        rb'<c r="C1"([^>]*)><f>.*?</f>(?:<v\s*/>)?</c>',
                        rb'<c r="C1" t="str"\1><f>CONCAT("M",A1)</f><v>M10</v></c>',
                        data,
                    )
                    data = re.sub(
                        rb'<c r="D1"([^>]*)><f>.*?</f>(?:<v\s*/>)?</c>',
                        rb'<c r="D1" t="b"\1><f>A1&gt;5</f><v>1</v></c>',
                        data,
                    )
                dst.writestr(info, data)
            dst.writestr('xl/calcChain.xml', b'<calcChain xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"/>')

        cleaned, selected = inspect_button_file(SimpleUploadedFile('ficha.xlsx', patched.getvalue()))
        self.assertEqual(selected, 'Motor')
        with ZipFile(BytesIO(cleaned)) as archive:
            self.assertNotIn('xl/calcChain.xml', archive.namelist())
            self.assertNotIn(b'<f>', archive.read('xl/worksheets/sheet1.xml'))

        reopened = load_workbook(BytesIO(cleaned), data_only=False)
        try:
            self.assertEqual(reopened['Motor']['B1'].value, 30)
            self.assertEqual(reopened['Motor']['C1'].value, 'M10')
            self.assertIs(reopened['Motor']['D1'].value, True)
            self.assertIsNone(reopened['Motor']['E1'].value)
        finally:
            reopened.close()

        cells = {(c['row'], c['col']): c for c in read_cells(cleaned, 'Motor', 1, 1, 1, 5)['cells']}
        self.assertEqual(cells[1, 2]['style']['borderTop'], '1px solid #000000')
        self.assertEqual(cells[1, 2]['style']['borderRight'], '2px solid #FF0000')
        self.assertEqual(cells[1, 2]['style']['borderBottom'], '3px double #000000')
        self.assertEqual(cells[1, 2]['style']['borderLeft'], '1px dashed #0000FF')
        self.assertNotIn('has_formulas', document_sheets(cleaned)[0]['layout'])

    def test_biff8_xls_conversion_preserves_4_borders_merged_borders_image_chart_and_static_values(self):
        xls_bytes = build_rich_biff8_xls()
        xlsx_bytes = xls_to_xlsx(xls_bytes)

        wb = load_workbook(BytesIO(xlsx_bytes), data_only=False)
        try:
            ws = wb['Ficha']
            self.assertEqual(ws['A1'].value, 'ENCABEZADO')
            self.assertEqual(ws['A2'].value, 'M1')
            self.assertEqual(ws['B2'].value, 15)
            self.assertEqual(ws['C2'].value, 30)  # Cached formula value, no '=...'
        finally:
            wb.close()

        meta = document_sheets(xlsx_bytes)[0]['layout']
        self.assertNotIn('has_formulas', meta)
        self.assertEqual(len(meta['images']), 1)
        self.assertTrue(meta['images'][0]['src'].startswith('data:image/png;base64,'))
        self.assertEqual(len(meta['charts']), 1)
        self.assertTrue(meta['charts'][0]['src'].startswith('data:image/svg+xml;base64,'))

        cells = {(c['row'], c['col']): c for c in read_cells(xlsx_bytes, 'Ficha', 1, 1, 4, 5)['cells']}
        # Merged A1:D1 gets outer 4-sided borders resolved from A1 (top/left) and D1 (bottom/right)
        merged_style = cells[1, 1]['style']
        self.assertIn('borderTop', merged_style)
        self.assertIn('borderLeft', merged_style)
        self.assertIn('borderRight', merged_style)
        self.assertIn('borderBottom', merged_style)

        # A2 has 4 distinct borders + solid fill
        a2_style = cells[2, 1]['style']
        self.assertEqual(a2_style['borderTop'], '1px solid #FF0000')
        self.assertEqual(a2_style['borderRight'], '2px solid #0000FF')
        self.assertEqual(a2_style['borderBottom'], '3px double #FF0000')
        self.assertEqual(a2_style['borderLeft'], '1px dashed #0000FF')
        self.assertEqual(a2_style['backgroundColor'], '#FFFF00')

        # D3 is a bordered blank cell
        self.assertIsNone(cells[3, 4]['value'])
        self.assertIn('borderTop', cells[3, 4]['style'])
        self.assertIn('borderBottom', cells[3, 4]['style'])

    def test_spreadsheetml_xml_xls_keeps_4_borders_and_static_values(self):
        xml_xls = b"""<?xml version="1.0"?>
        <Workbook xmlns="urn:schemas-microsoft-com:office:spreadsheet" xmlns:ss="urn:schemas-microsoft-com:office:spreadsheet">
          <Styles>
            <Style ss:ID="box">
              <Borders>
                <Border ss:Position="Top" ss:LineStyle="Continuous" ss:Weight="1" ss:Color="#112233"/>
                <Border ss:Position="Right" ss:LineStyle="Continuous" ss:Weight="2" ss:Color="#445566"/>
                <Border ss:Position="Bottom" ss:LineStyle="Double" ss:Color="#778899"/>
                <Border ss:Position="Left" ss:LineStyle="Dash" ss:Color="#AABBCC"/>
              </Borders>
            </Style>
          </Styles>
          <Worksheet ss:Name="Datos">
            <Table>
              <Row>
                <Cell ss:StyleID="box" ss:Formula="=10+20"><Data ss:Type="Number">30</Data></Cell>
              </Row>
            </Table>
          </Worksheet>
        </Workbook>"""
        xlsx_bytes = xls_to_xlsx(xml_xls)
        cells = read_cells(xlsx_bytes, 'Datos', 1, 1, 1, 1)['cells']
        self.assertEqual(cells[0]['value'], 30)
        self.assertEqual(cells[0]['style']['borderTop'], '1px solid #112233')
        self.assertEqual(cells[0]['style']['borderRight'], '2px solid #445566')
        self.assertEqual(cells[0]['style']['borderBottom'], '3px double #778899')
        self.assertEqual(cells[0]['style']['borderLeft'], '1px dashed #AABBCC')

    def test_workbook_charts_renders_multiple_chart_types(self):
        wb = Workbook()
        wb.active.title = 'Hoja1'
        chart_xmls = {
            'bar_col': b'<c:chartSpace xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><c:chart><c:plotArea><c:barChart><c:barDir val="col"/><c:grouping val="clustered"/><c:ser><c:idx val="0"/><c:order val="0"/><c:val><c:numLit><c:ptCount val="2"/><c:pt idx="0"><c:v>10</c:v></c:pt><c:pt idx="1"><c:v>20</c:v></c:pt></c:numLit></c:val></c:ser></c:barChart></c:plotArea></c:chart></c:chartSpace>',
            'bar_hor': b'<c:chartSpace xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><c:chart><c:plotArea><c:barChart><c:barDir val="bar"/><c:grouping val="stacked"/><c:ser><c:idx val="0"/><c:order val="0"/><c:val><c:numLit><c:ptCount val="2"/><c:pt idx="0"><c:v>5</c:v></c:pt><c:pt idx="1"><c:v>15</c:v></c:pt></c:numLit></c:val></c:ser></c:barChart></c:plotArea></c:chart></c:chartSpace>',
            'area': b'<c:chartSpace xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><c:chart><c:plotArea><c:areaChart><c:ser><c:idx val="0"/><c:order val="0"/><c:val><c:numLit><c:ptCount val="2"/><c:pt idx="0"><c:v>4</c:v></c:pt><c:pt idx="1"><c:v>8</c:v></c:pt></c:numLit></c:val></c:ser></c:areaChart></c:plotArea></c:chart></c:chartSpace>',
            'scatter': b'<c:chartSpace xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><c:chart><c:plotArea><c:scatterChart><c:ser><c:idx val="0"/><c:order val="0"/><c:xVal><c:numLit><c:ptCount val="2"/><c:pt idx="0"><c:v>1</c:v></c:pt><c:pt idx="1"><c:v>3</c:v></c:pt></c:numLit></c:xVal><c:yVal><c:numLit><c:ptCount val="2"/><c:pt idx="0"><c:v>2</c:v></c:pt><c:pt idx="1"><c:v>6</c:v></c:pt></c:numLit></c:yVal></c:ser></c:scatterChart></c:plotArea></c:chart></c:chartSpace>',
            'pie': b'<c:chartSpace xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><c:chart><c:plotArea><c:pieChart><c:ser><c:idx val="0"/><c:order val="0"/><c:val><c:numLit><c:ptCount val="2"/><c:pt idx="0"><c:v>30</c:v></c:pt><c:pt idx="1"><c:v>70</c:v></c:pt></c:numLit></c:val></c:ser></c:pieChart></c:plotArea></c:chart></c:chartSpace>',
        }
        for name, raw in chart_xmls.items():
            with self.subTest(chart=name):
                svg = render_chart(ET.fromstring(raw), wb, 320, 220)
                self.assertIsNotNone(svg)
                self.assertTrue(ET.fromstring(svg).tag.endswith('svg'))
        wb.close()

    def test_convert_xls_endpoint_and_live_revision_headers(self):
        xls_bytes = build_rich_biff8_xls()
        ok = self.client.post(reverse('convert_xls'), {'file': SimpleUploadedFile('equipo.xls', xls_bytes)})
        self.assertEqual(ok.status_code, 200)
        self.assertIn('spreadsheetml.sheet', ok['Content-Type'])
        wb = load_workbook(BytesIO(ok.content))
        self.assertEqual(wb['Ficha']['C2'].value, 30)
        wb.close()

        bad = self.client.post(reverse('convert_xls'), {'file': SimpleUploadedFile('danado.xls', b'not-an-xls')})
        self.assertEqual(bad.status_code, 400)
        self.assertIn('no es una planilla .xls válida', bad.json()['error'])

        self.client.logout()
        anon = self.client.post(reverse('convert_xls'), {'file': SimpleUploadedFile('equipo.xls', xls_bytes)})
        self.assertIn(anon.status_code, (401, 403))

        # Verify X-Live-Revision and status=1 live_revision fields
        self.client.force_login(self.owner)
        plan = plan_fixture(self.client, 'pdf', pdf_upload()).json()
        plan = self.client.post(plan['auto_save_url'], {'auto_save': True}, content_type='application/json').json()['plan']
        res = self.client.post(
            plan['markers_url'],
            json.dumps({'page': 1, 'x': 0.5, 'y': 0.5}),
            content_type='application/json',
            headers={'X-Live-Plan': f"pdf/{plan['cloud_key']}", 'X-Live-Token': str(uuid4())},
        )
        self.assertEqual(res.status_code, 201)
        self.assertTrue(int(res['X-Live-Revision']) >= 1)
        SavedProject.objects.update_or_create(pdf_plan_id=plan['id'], defaults={'name': plan['name'], 'content': b'zip'})
        status_data = self.client.get(f"{reverse('saved_projects')}?status=1&pdf={plan['id']}").json()
        self.assertEqual(status_data['plans'][0]['live_revision'], int(res['X-Live-Revision']))

    def test_pdf_not_reuploaded_when_drive_checksum_matches_in_manual_and_autosave(self):
        from . import cloud_projects, live_plans, terminal_monitor as monitor

        self.client.force_login(self.owner)
        upload = pdf_upload()
        source_bytes = upload.read()
        source_sha = hashlib.sha256(source_bytes).hexdigest()
        plan = plan_fixture(self.client, 'pdf', SimpleUploadedFile('Planta_Norte.pdf', source_bytes, content_type='application/pdf')).json()
        base_title = Path(plan['name']).stem
        remote_state = {
            'id': 'drive-pdf-1', 'excelId': 'drive-xlsx-1', 'projectKey': plan['cloud_key'],
            'name': f'{base_title} - 2026-12-12_12-00-00.pdf', 'excelName': f'{base_title}.xlsx',
            'pdfVersion': '2026-12-12T12:00:00Z', 'date': '2026-12-12T12:00:01Z',
            'pdfRevision': '1', 'excelRevision': '1', 'pdfChecksum': source_sha, 'excelChecksum': 'b' * 64,
        }

        def fake_excel_worker(*args, **kwargs):
            next_rev = str(int(remote_state['excelRevision']) + 1)
            next_sha = hashlib.sha256(args[4]).hexdigest()
            remote_state['excelRevision'] = next_rev
            remote_state['excelChecksum'] = next_sha
            remote_state['date'] = f'2026-12-12T12:00:0{next_rev}Z'
            return {
                'drive_file_id': 'drive-xlsx-1', 'modified_time': remote_state['date'],
                'drive_version': next_rev, 'sha256_checksum': next_sha, 'supabase_ok': True,
            }

        from django.db.models.query import QuerySet
        stages_seen = []
        orig_update = QuerySet.update

        def record_update(qs, **kwargs):
            if qs.model is SavedProject and 'cloud_stage' in kwargs:
                stages_seen.append(kwargs['cloud_stage'])
            return orig_update(qs, **kwargs)

        with (
            patch.object(cloud_projects, 'shared_publish_target', side_effect=lambda *a, **kw: dict(remote_state)),
            patch.object(cloud_projects, 'cloud_project_reference', return_value=None),
            patch.object(monitor, 'is_monitor_enabled', return_value=True),
            patch.object(monitor, '_log_line'),
            patch.object(monitor, 'enqueue_sync_task') as queue,
            patch.object(monitor, '_sync_pdf_plan_worker', return_value={
                'drive_file_id': 'drive-pdf-1', 'modified_time': '2026-12-12T12:00:00Z',
                'drive_version': '1', 'sha256_checksum': source_sha, 'supabase_ok': True,
            }) as pdf_worker,
            patch.object(monitor, '_sync_workbook_worker', side_effect=fake_excel_worker) as excel_worker,
            patch.object(monitor, 'run_supabase_sql_sync', return_value=True),
        ):
            # Back-to-back saves coalesce: superseded T1 skips and T2 uploads PDF only once
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.client.post(plan['save_project_url']).status_code, 200)
                self.assertEqual(self.client.post(plan['markers_url'], json.dumps({'page': 1, 'x': .2, 'y': .2}), content_type='application/json').status_code, 201)
                self.assertEqual(self.client.post(plan['save_project_url']).status_code, 200)
            self.assertEqual(queue.call_count, 2)
            queue.call_args_list[0].args[0]()
            self.assertEqual(pdf_worker.call_count, 0)
            queue.call_args_list[1].args[0]()
            self.assertEqual(pdf_worker.call_count, 1)
            self.assertEqual(excel_worker.call_count, 1)

            pdf_worker.reset_mock()
            excel_worker.reset_mock()
            queue.reset_mock()

            # Manual save after adding a button must NOT re-upload the PDF or emit cloud_stage='pdf'
            self.assertEqual(self.client.post(plan['markers_url'], json.dumps({'page': 1, 'x': .3, 'y': .3}), content_type='application/json').status_code, 201)
            with patch.object(QuerySet, 'update', record_update):
                with self.captureOnCommitCallbacks(execute=True):
                    self.assertEqual(self.client.post(plan['save_project_url']).status_code, 200)
                queue.call_args.args[0]()
            pdf_worker.assert_not_called()
            self.assertNotIn('pdf', stages_seen)
            self.assertEqual(excel_worker.call_count, 1)
            saved = SavedProject.objects.get(pdf_plan_id=plan['id'])
            self.assertEqual(saved.cloud_status, 'synced')

            # Auto-save mode after adding a button must NOT re-upload the PDF either
            stages_seen.clear()
            queue.reset_mock()
            excel_worker.reset_mock()
            live = self.client.post(plan['auto_save_url'], json.dumps({'auto_save': True}), content_type='application/json').json()['plan']
            self.assertEqual(self.client.post(live['markers_url'], json.dumps({'page': 1, 'x': .4, 'y': .4}), content_type='application/json').status_code, 201)
            state = LivePlanState.objects.get(pdf_plan_id=live['id'])
            with patch.object(QuerySet, 'update', record_update):
                with self.captureOnCommitCallbacks(execute=True):
                    live_plans.backup(state.pk)
                self.assertTrue(queue.called)
                queue.call_args.args[0]()
            pdf_worker.assert_not_called()
            self.assertNotIn('pdf', stages_seen)
            self.assertEqual(excel_worker.call_count, 1)
            self.assertEqual(SavedProject.objects.get(pdf_plan_id=live['id']).cloud_status, 'synced')

            # Renaming the plan triggers a PDF upload/rename as expected
            queue.reset_mock()
            self.client.post(live['auto_save_url'], json.dumps({'auto_save': False}), content_type='application/json')
            self.assertEqual(self.client.post(plan['update_url'], json.dumps({'name': 'Planta Renombrada.pdf'}), content_type='application/json').status_code, 200)
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.client.post(plan['save_project_url']).status_code, 200)
            queue.call_args.args[0]()
            self.assertEqual(pdf_worker.call_count, 1)

    def test_cloud_mode_persists_lightweight_snapshot_and_exports_full_planproj(self):
        from . import terminal_monitor as monitor
        from .cloud_save import capture_base_state

        self.client.force_login(self.owner)
        upload = pdf_upload()
        source_bytes = upload.read()
        plan_json = plan_fixture(self.client, 'pdf', SimpleUploadedFile('Ligero.pdf', source_bytes, content_type='application/pdf')).json()
        plan_obj = PdfPlan.objects.get(pk=plan_json['id'])

        with (
            override_settings(PLANOS_CLOUD_MODE=True),
            patch.object(monitor, 'is_monitor_enabled', return_value=True),
            patch.object(monitor, '_log_line'),
            patch.object(monitor, 'enqueue_sync_task') as queue,
            patch.object(monitor, '_sync_pdf_plan_worker', return_value={
                'drive_file_id': 'drive-pdf-light', 'modified_time': '2026-12-12T12:00:00Z', 'supabase_ok': True,
            }),
            patch.object(monitor, '_sync_workbook_worker', return_value={
                'drive_file_id': 'drive-xlsx-light', 'modified_time': '2026-12-12T12:00:01Z', 'supabase_ok': True,
            }),
            patch.object(monitor, 'run_supabase_sql_sync', return_value=True),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.client.post(plan_json['save_project_url']).status_code, 200)
            saved = SavedProject.objects.get(pdf_plan_id=plan_obj.pk)
            with ZipFile(BytesIO(bytes(saved.content))) as archive:
                self.assertNotIn('plan/source.pdf', archive.namelist())
                self.assertIn('manifest.json', archive.namelist())
                self.assertIn('workbooks/w1.xlsx', archive.namelist())

            base = capture_base_state(plan_obj, bytes(saved.content))
            self.assertEqual(base['source'], hashlib.sha256(source_bytes).hexdigest())

            queue.call_args.args[0]()
            saved.refresh_from_db()
            self.assertEqual(saved.cloud_status, 'synced')

            downloaded = self.client.get(reverse('download_saved_project', args=[saved.pk]))
            self.assertEqual(downloaded.status_code, 200)
            body = b''.join(downloaded.streaming_content)
            with ZipFile(BytesIO(body)) as full_zip:
                self.assertEqual(full_zip.read('plan/source.pdf'), source_bytes)

    def test_autosave_single_sheet_upload_skips_source_workbook_and_materializes_batched(self):
        from . import plan_workbook
        from .models import ButtonCategory, PdfMarker

        self.client.force_login(self.owner)
        cat_id = str(ButtonCategory.objects.create(name='Equipo Prueba', maintenance_required=False).pk)

        def make_xlsx(sheets):
            wb = Workbook()
            first = wb.active
            first.title = sheets[0]
            first['A1'] = 'Motor'
            first['B1'] = 42
            for extra in sheets[1:]:
                ws = wb.create_sheet(extra)
                ws['A1'] = extra
            out = BytesIO()
            wb.save(out)
            wb.close()
            return out.getvalue()

        single_bytes = make_xlsx(['FichaMotor'])
        multi_bytes = make_xlsx(['HojaA', 'HojaB'])

        plan = plan_fixture(self.client, 'pdf', pdf_upload()).json()
        live = self.client.post(plan['auto_save_url'], json.dumps({'auto_save': True}), content_type='application/json').json()['plan']

        placement_1 = json.dumps({'page': 1, 'x': 0.25, 'y': 0.25, 'origin': 'upload', 'category_id': cat_id, 'button_color': '#2563eb'})
        r1 = self.client.post(live['markers_url'], {'placement': placement_1, 'file': SimpleUploadedFile('m1.xlsx', single_bytes)})
        self.assertEqual(r1.status_code, 201, r1.content[:300])
        m1 = PdfMarker.objects.get(pk=r1.json()['marker']['id'])
        self.assertIsNone(m1.source_workbook_id)
        self.assertEqual(m1.sheet_name, 'FichaMotor')

        # Second identical 1-sheet button gets an independent sheet (no unintended sharing)
        placement_2 = json.dumps({'page': 1, 'x': 0.35, 'y': 0.35, 'origin': 'upload', 'category_id': cat_id, 'button_color': '#2563eb'})
        r2 = self.client.post(live['markers_url'], {'placement': placement_2, 'file': SimpleUploadedFile('m2.xlsx', single_bytes)})
        self.assertEqual(r2.status_code, 201, r2.content[:300])
        m2 = PdfMarker.objects.get(pk=r2.json()['marker']['id'])
        self.assertIsNone(m2.source_workbook_id)
        self.assertNotEqual(m2.sheet_name, m1.sheet_name)

        # Multi-sheet upload still stages source_workbook so user can switch sheets
        placement_3 = json.dumps({'page': 1, 'x': 0.45, 'y': 0.45, 'origin': 'upload', 'category_id': cat_id, 'button_color': '#2563eb'})
        r3 = self.client.post(live['markers_url'], {'placement': placement_3, 'file': SimpleUploadedFile('m3.xlsx', multi_bytes)})
        self.assertEqual(r3.status_code, 201, r3.content[:300])
        m3 = PdfMarker.objects.get(pk=r3.json()['marker']['id'])
        self.assertIsNotNone(m3.source_workbook_id)

        # Manual mode: materializing 2 dirty buttons invokes store() only once (batched)
        manual = plan_fixture(self.client, 'pdf', pdf_upload()).json()
        for idx, pos in enumerate((0.2, 0.4), start=1):
            res = self.client.post(manual['markers_url'], {
                'placement': json.dumps({'page': 1, 'x': pos, 'y': pos, 'origin': 'upload', 'category_id': cat_id, 'button_color': '#2563eb'}),
                'file': SimpleUploadedFile(f'batch{idx}.xlsx', single_bytes),
            })
            self.assertEqual(res.status_code, 201)
        manual_plan = PdfPlan.objects.get(pk=manual['id'])
        with patch.object(plan_workbook, 'store', wraps=plan_workbook.store) as store_spy:
            self.assertTrue(plan_workbook.materialize_button_sources(manual_plan, self.owner))
            self.assertEqual(store_spy.call_count, 1)

    def test_drive_oauth_token_cache_and_publish_target_excel_id_and_sheet_hash_cache(self):
        from . import cloud_projects, cloud_save, tenant_runtime

        class FakeResponse:
            def __init__(self, data):
                self._raw = json.dumps(data).encode('utf-8')
            def read(self):
                return self._raw
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        tenant_runtime._ACCESS_TOKEN_CACHE.clear()
        creds = {'client_id': 'cid', 'client_secret': 'csec', 'refresh_token': 'rtok-' + uuid4().hex}
        with patch.object(tenant_runtime, 'urlopen', side_effect=[
            FakeResponse({'access_token': 'tok-1', 'expires_in': 3600}),
            FakeResponse({'access_token': 'tok-2', 'expires_in': 3600}),
        ]) as mock_open:
            first = tenant_runtime._cached_drive_credentials('c1', creds)
            second = tenant_runtime._cached_drive_credentials('c1', creds)
            self.assertEqual(first['access_token'], 'tok-1')
            self.assertEqual(second['access_token'], 'tok-1')
            self.assertEqual(mock_open.call_count, 1)
            for key in list(tenant_runtime._ACCESS_TOKEN_CACHE):
                tenant_runtime._ACCESS_TOKEN_CACHE[key] = ('tok-1', 0)
            refreshed = tenant_runtime._cached_drive_credentials('c1', creds)
            self.assertEqual(refreshed['access_token'], 'tok-2')
            self.assertEqual(mock_open.call_count, 2)

        self.client.force_login(self.owner)
        plan = plan_fixture(self.client, 'pdf', pdf_upload()).json()
        PdfPlan.objects.filter(pk=plan['id']).update(cloud_origin='pdf-id-1', cloud_workbook_version='known-excel-99:2026-12-12')
        with patch.object(cloud_projects, 'drive_command', return_value={'ok': True, 'project': {'id': 'pdf-id-1'}}) as dc:
            cloud_projects.shared_publish_target(plan['id'], 'pdf-id-1', b'pdf')
            dc.assert_called_once_with('--publish-target', '--drive-id', 'pdf-id-1', '--excel-id', 'known-excel-99')

        cloud_save._SHEET_HASH_CACHE.clear()
        plan_obj = PdfPlan.objects.get(pk=plan['id'])
        base1 = cloud_save.capture_base_state(plan_obj)
        self.assertGreater(len(cloud_save._SHEET_HASH_CACHE), 0)
        with patch.object(cloud_save.ET, 'canonicalize', side_effect=AssertionError('cache miss on unchanged sheet')):
            base2 = cloud_save.capture_base_state(plan_obj)
        self.assertEqual(base1['sheets'], base2['sheets'])
