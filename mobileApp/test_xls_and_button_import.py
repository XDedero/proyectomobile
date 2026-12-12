from io import BytesIO
import json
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
