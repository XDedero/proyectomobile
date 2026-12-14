from datetime import date
from io import BytesIO
import re
from zipfile import ZIP_DEFLATED, ZipFile

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase
from openpyxl import Workbook, load_workbook
from openpyxl.drawing.image import Image
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from PIL import Image as PillowImage

from .workbook_service import document_sheets, edited_document, formatted_value, load_document, read_cells


def styled_workbook():
    book = Workbook()
    sheet = book.active
    sheet.title = 'Ficha'
    sheet.merge_cells('A1:D1')
    sheet['A1'] = 'FICHA DEL MOTOR'
    sheet['A1'].font = Font(name='Arial', size=18, bold=True, color='FFFFFF')
    sheet['A1'].fill = PatternFill('solid', fgColor='107C41')
    sheet['A1'].alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
    sheet['A1'].border = Border(bottom=Side(style='double', color='112233'))
    sheet.row_dimensions[1].height = 36
    sheet.column_dimensions['A'].width = 28
    sheet.row_dimensions[7].hidden = True
    sheet.column_dimensions['D'].hidden = True
    sheet.sheet_view.showGridLines = False
    sheet['B2'] = 1234.5
    sheet['B2'].number_format = '#,##0.00'
    sheet['C2'] = '=B2*2'
    sheet['B3'] = .125
    sheet['B3'].number_format = '0.0%'
    sheet['B4'] = date(2026, 10, 31)
    sheet['B4'].number_format = 'dd/mm/yyyy'
    sheet['C5'].fill = PatternFill('solid', fgColor='FFFF00')
    pixels = BytesIO()
    PillowImage.new('RGB', (18, 12), 'green').save(pixels, format='PNG')
    pixels.seek(0)
    sheet.add_image(Image(pixels), 'F2')
    book.create_sheet('Otra')['A1'] = 'Conservar'
    stream = BytesIO()
    book.save(stream)
    book.close()
    return stream.getvalue()


class WorkbookFidelityTests(SimpleTestCase):
    def test_layout_includes_original_sizes_merges_hidden_dimensions_and_image(self):
        sheet = document_sheets(styled_workbook())[0]
        layout = sheet['layout']
        self.assertEqual(layout['row_heights']['1'], 48)
        self.assertGreater(layout['column_widths']['1'], layout['default_column_width'])
        self.assertEqual(layout['hidden_rows'], [7])
        self.assertEqual(layout['hidden_columns'], [4])
        self.assertEqual(layout['merges'], [{'min_row': 1, 'max_row': 1, 'min_col': 1, 'max_col': 4}])
        self.assertFalse(layout['show_gridlines'])
        self.assertEqual(layout['default_style']['color'], '#000000')
        self.assertEqual(len(layout['images']), 1)
        image = layout['images'][0]
        self.assertTrue(image['src'].startswith('data:image/png;base64,'))
        self.assertEqual((image['width'], image['height']), (18, 12))

    def test_cells_include_original_font_fill_border_alignment_and_formatted_values(self):
        result = read_cells(styled_workbook(), 'Ficha', 1, 1, 5, 4)
        cells = {(cell['row'], cell['col']): cell for cell in result['cells']}
        title = cells[1, 1]['style']
        self.assertEqual(title['fontFamily'], 'Arial')
        self.assertEqual(title['fontSize'], '24px')
        self.assertEqual(title['fontWeight'], 'bold')
        self.assertEqual(title['color'], '#FFFFFF')
        self.assertEqual(title['backgroundColor'], '#107C41')
        self.assertEqual(title['textAlign'], 'center')
        self.assertEqual(title['borderBottom'], '3px double #112233')
        self.assertEqual(cells[2, 2]['display'], '1,234.50')
        self.assertEqual(cells[3, 2]['display'], '12.5%')
        self.assertEqual(cells[4, 2]['display'], '31/10/2026')
        self.assertIsNone(cells[5, 3]['value'])
        self.assertEqual(cells[5, 3]['style']['backgroundColor'], '#FFFF00')

    def test_formula_display_uses_excel_cached_result_with_raw_formula_for_editing(self):
        original = styled_workbook()
        stream = BytesIO()
        with ZipFile(BytesIO(original)) as source, ZipFile(stream, 'w') as target:
            for info in source.infolist():
                payload = source.read(info.filename)
                if info.filename == 'xl/worksheets/sheet1.xml':
                    payload = re.sub(rb'<f>B2\*2</f><v\s*/>', b'<f>B2*2</f><v>2469</v>', payload)
                target.writestr(info, payload)
        cell = read_cells(stream.getvalue(), 'Ficha', 2, 3, 1, 1)['cells'][0]
        self.assertEqual(cell['value'], '=B2*2')
        self.assertEqual(cell['display'], '2469')
        self.assertTrue(cell['formula_cached'])

    def test_formula_without_cached_result_shows_formula_and_calculation_notice(self):
        content = styled_workbook()
        cell = read_cells(content, 'Ficha', 2, 3, 1, 1)['cells'][0]
        self.assertEqual(cell['display'], '=B2*2')
        self.assertFalse(cell['formula_cached'])
        layout = document_sheets(content)[0]['layout']
        self.assertTrue(layout['has_formulas'])
        self.assertIn('no se recalculan aquí', layout['calculation_notice'])

    def test_value_save_preserves_every_unmodified_zip_part_and_other_cells(self):
        original = styled_workbook()
        # Include a part unknown to openpyxl; ordinary saves must retain it.
        stream = BytesIO()
        with ZipFile(BytesIO(original)) as source, ZipFile(stream, 'w') as target:
            for info in source.infolist():
                target.writestr(info, source.read(info.filename))
            target.writestr('xl/drawings/original-custom-shape.xml', b'<shape preserve="exactly"/>')
        original = stream.getvalue()
        updated, metadata = edited_document(original, [{'sheet': 'Ficha', 'row': 2, 'col': 2, 'value': 2222.75}], [])
        with ZipFile(BytesIO(original)) as before, ZipFile(BytesIO(updated)) as after:
            self.assertEqual(before.namelist(), after.namelist())
            for name in before.namelist():
                if name != 'xl/worksheets/sheet1.xml':
                    self.assertEqual(before.read(name), after.read(name), name)
            old_cell = re.search(rb'<c r="A1".*?</c>', before.read('xl/worksheets/sheet1.xml'))[0]
            self.assertIn(old_cell, after.read('xl/worksheets/sheet1.xml'))
        workbook = load_workbook(BytesIO(updated))
        self.assertEqual(workbook['Ficha']['B2'].value, 2222.75)
        self.assertEqual(workbook['Ficha']['B2'].number_format, '#,##0.00')
        self.assertEqual(workbook['Ficha']['C2'].value, '=B2*2')
        self.assertEqual(workbook['Otra']['A1'].value, 'Conservar')
        self.assertEqual(len(metadata[0]['layout']['images']), 1)
        workbook.close()

    def test_lossless_save_can_create_typed_cells_and_rows_without_losing_layout(self):
        updated, metadata = edited_document(styled_workbook(), [
            {'sheet': 'Ficha', 'row': 400, 'col': 31, 'value': True},
            {'sheet': 'Ficha', 'row': 400, 'col': 2, 'value': '<Motor & bomba>'},
            {'sheet': 'Ficha', 'row': 300, 'col': 1, 'value': '=B2+5'},
            {'sheet': 'Ficha', 'row': 2, 'col': 2, 'value': None},
        ], [])
        workbook = load_workbook(BytesIO(updated))
        self.assertTrue(workbook['Ficha']['AE400'].value)
        self.assertEqual(workbook['Ficha']['B400'].value, '<Motor & bomba>')
        self.assertEqual(workbook['Ficha']['A300'].value, '=B2+5')
        self.assertIsNone(workbook['Ficha']['B2'].value)
        self.assertEqual(workbook['Ficha']['B2'].number_format, '#,##0.00')
        self.assertEqual(metadata[0]['rows'], 400)
        self.assertEqual(metadata[0]['columns'], 31)
        workbook.close()

    def test_merged_cell_only_allows_editing_its_anchor(self):
        with self.assertRaises(ValidationError):
            edited_document(styled_workbook(), [{'sheet': 'Ficha', 'row': 1, 'col': 2, 'value': 'x'}], [])

    def test_number_formats_and_text_literals(self):
        for value, pattern, expected in [
            (12.5, '"$"#,##0.00', '$12.50'),
            (-12.5, '#,##0.00;[Red](#,##0.00)', '(12.50)'),
            (4, '00000', '00004'),
            (.5, '0.##', '0.5'),
            (0, '0;-0;"Sin datos"', 'Sin datos'),
            (1250000, '0.0,," M"', '1.3 M'),
        ]:
            with self.subTest(pattern=pattern):
                self.assertEqual(formatted_value(value, pattern), expected)

    def test_append_and_interior_insert_keep_original_drawings_and_parts(self):
        original = styled_workbook()
        for operations in [
            [{'sheet': 'Ficha', 'type': 'insert_row', 'index': 8}, {'sheet': 'Ficha', 'type': 'insert_column', 'index': 5}],
            [{'sheet': 'Ficha', 'type': 'insert_row', 'index': 2}, {'sheet': 'Ficha', 'type': 'insert_column', 'index': 2}],
        ]:
            with self.subTest(operations=operations):
                updated, metadata = edited_document(original, [], operations)
                with ZipFile(BytesIO(original)) as before, ZipFile(BytesIO(updated)) as after:
                    for name in before.namelist():
                        if name not in ('xl/worksheets/sheet1.xml', 'xl/styles.xml'):
                            self.assertEqual(before.read(name), after.read(name), name)
                workbook = load_workbook(BytesIO(updated))
                self.assertEqual(len(workbook['Ficha']._images), 1)
                self.assertEqual(len(metadata[0]['layout']['images']), 1)
                workbook.close()

    def test_hidden_sheet_state_survives_editing_and_is_exposed_in_metadata(self):
        workbook = Workbook()
        workbook.active.title = 'Visible'
        hidden = workbook.create_sheet('Reservada')
        hidden.sheet_state = 'veryHidden'
        hidden['A1'] = 'Oculto en el original'
        stream = BytesIO()
        workbook.save(stream)
        workbook.close()
        updated, sheets = edited_document(stream.getvalue(), [{'sheet': 'Visible', 'row': 1, 'col': 1, 'value': 'Cambio'}], [])
        self.assertEqual(sheets[1]['state'], 'veryHidden')
        reopened = load_workbook(BytesIO(updated))
        self.assertEqual(reopened['Reservada'].sheet_state, 'veryHidden')
        reopened.close()

    def test_editing_shared_formula_master_keeps_other_shared_formulas_valid(self):
        workbook = Workbook()
        workbook.active['A1'] = 3
        workbook.active['B1'] = '=A1*2'
        workbook.active['B2'] = '=A2*2'
        stream = BytesIO()
        workbook.save(stream)
        workbook.close()
        shared = BytesIO()
        with ZipFile(BytesIO(stream.getvalue())) as source, ZipFile(shared, 'w') as target:
            for info in source.infolist():
                payload = source.read(info.filename)
                if info.filename == 'xl/worksheets/sheet1.xml':
                    payload = payload.replace(b'<f>A1*2</f>', b'<f t="shared" ref="B1:B2" si="0">A1*2</f>')
                    payload = payload.replace(b'<f>A2*2</f>', b'<f t="shared" si="0"/>')
                target.writestr(info, payload)
        updated, sheets = edited_document(shared.getvalue(), [{'sheet': 'Sheet', 'row': 1, 'col': 2, 'value': 99}], [])
        reopened = load_workbook(BytesIO(updated))
        self.assertEqual(reopened.active['B1'].value, 99)
        self.assertEqual(reopened.active['B2'].value, '=A2*2')
        reopened.close()

    def test_load_document_and_editing_recover_quirky_ooxml_parts(self):
        wb = Workbook()
        ws = wb.active
        ws.title = 'Motor 1'
        ws['A1'] = 'TAG'
        ws['B1'] = 'M-101'
        stream = BytesIO()
        wb.save(stream)
        wb.close()
        raw = stream.getvalue()

        def patch_zip(mutator):
            out = BytesIO()
            with ZipFile(BytesIO(raw)) as src, ZipFile(out, 'w', compression=ZIP_DEFLATED) as dst:
                parts = {name: src.read(name) for name in src.namelist()}
                mutator(parts)
                for name, data in parts.items():
                    dst.writestr(name, data)
            return out.getvalue()

        def add_ext_link(p):
            p['xl/workbook.xml'] = p['xl/workbook.xml'].replace(
                b'</sheets>', b'</sheets><externalReferences><externalReference r:id="rId99"/></externalReferences>',
            )
            p['xl/_rels/workbook.xml.rels'] = p['xl/_rels/workbook.xml.rels'].replace(
                b'</Relationships>',
                b'<Relationship Id="rId99" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/externalLink" Target="externalLinks/externalLink1.xml"/></Relationships>',
            )
            p['xl/externalLinks/externalLink1.xml'] = b'<?xml version="1.0" encoding="UTF-8"?><externalLink xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><ddeLink ddeService="Excel" ddeTopic="Book1"/></externalLink>'

        def add_col_and_row_attrs(p):
            p['xl/worksheets/sheet1.xml'] = p['xl/worksheets/sheet1.xml'].replace(
                b'<sheetData>', b'<cols><col min="1" max="1" width="12" customWidth="1" MDW="7" phonetic="1" level="1"/></cols><sheetData>',
            ).replace(b'<row r="1">', b'<row r="1" level="1">')

        def bad_font_family(p):
            p['xl/styles.xml'] = p['xl/styles.xml'].replace(b'<family val="2" />', b'<family val="52" />').replace(b'<family val="2"/>', b'<family val="52"/>')

        def oob_style(p):
            p['xl/worksheets/sheet1.xml'] = p['xl/worksheets/sheet1.xml'].replace(b'<c r="A1"', b'<c r="A1" s="999"')

        def broken_hyperlink(p):
            p['xl/worksheets/sheet1.xml'] = p['xl/worksheets/sheet1.xml'].replace(
                b'<worksheet ', b'<worksheet xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" ',
            ).replace(b'</worksheet>', b'<hyperlinks><hyperlink ref="A1" r:id="rIdMissing"/></hyperlinks></worksheet>')

        def broken_drawing_img(p):
            p['xl/worksheets/sheet1.xml'] = p['xl/worksheets/sheet1.xml'].replace(
                b'<worksheet ', b'<worksheet xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" ',
            ).replace(b'</worksheet>', b'<drawing r:id="rIdDraw1"/></worksheet>')
            p['xl/worksheets/_rels/sheet1.xml.rels'] = b'<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rIdDraw1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/drawing" Target="../drawings/drawing1.xml"/></Relationships>'
            p['xl/drawings/drawing1.xml'] = b'<?xml version="1.0" encoding="UTF-8"?><xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><xdr:twoCellAnchor><xdr:from><xdr:col>0</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>0</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:from><xdr:to><xdr:col>2</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>2</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:to><xdr:pic><xdr:nvPicPr><xdr:cNvPr id="2" name="Pic"/><xdr:cNvPicPr/></xdr:nvPicPr><xdr:blipFill><a:blip r:embed="rIdMissingImg"/></xdr:blipFill><xdr:spPr/></xdr:pic><xdr:clientData/></xdr:twoCellAnchor></xdr:wsDr>'

        def broken_chart(p):
            p['xl/worksheets/sheet1.xml'] = p['xl/worksheets/sheet1.xml'].replace(
                b'<worksheet ', b'<worksheet xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" ',
            ).replace(b'</worksheet>', b'<drawing r:id="rIdDraw1"/></worksheet>')
            p['xl/worksheets/_rels/sheet1.xml.rels'] = b'<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rIdDraw1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/drawing" Target="../drawings/drawing1.xml"/></Relationships>'
            p['xl/drawings/drawing1.xml'] = b'<?xml version="1.0" encoding="UTF-8"?><xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart"><xdr:twoCellAnchor><xdr:from><xdr:col>0</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>0</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:from><xdr:to><xdr:col>4</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>4</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:to><xdr:graphicFrame><xdr:nvGraphicFramePr><xdr:cNvPr id="2" name="Chart 1"/><xdr:cNvGraphicFramePr/></xdr:nvGraphicFramePr><xdr:xfrm><a:off x="0" y="0"/><a:ext cx="100" cy="100"/></xdr:xfrm><a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/chart"><c:chart r:id="rIdChart1"/></a:graphicData></a:graphic></xdr:graphicFrame><xdr:clientData/></xdr:twoCellAnchor></xdr:wsDr>'
            p['xl/drawings/_rels/drawing1.xml.rels'] = b'<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rIdChart1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/chart" Target="../charts/chart1.xml"/></Relationships>'
            p['xl/charts/chart1.xml'] = b'<?xml version="1.0" encoding="UTF-8"?><c:chartSpace xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart"><c:chart><c:plotArea><c:barChart><c:barDir val="badDir"/></c:barChart></c:plotArea></c:chart></c:chartSpace>'

        def oob_cf_dxf(p):
            p['xl/worksheets/sheet1.xml'] = p['xl/worksheets/sheet1.xml'].replace(
                b'</worksheet>', b'<conditionalFormatting sqref="A1"><cfRule type="cellIs" dxfId="5" priority="1" operator="equal"><formula>1</formula></cfRule></conditionalFormatting></worksheet>',
            )

        def bad_autofilter(p):
            p['xl/worksheets/sheet1.xml'] = p['xl/worksheets/sheet1.xml'].replace(
                b'</sheetData>', b'</sheetData><autoFilter ref="A1:B1"><filterColumn colId="0"><filters><dateGroupItem year="2026" dateTimeGrouping="invalidGroup"/></filters></filterColumn></autoFilter>',
            )

        def bad_table_rel(p):
            p['xl/worksheets/sheet1.xml'] = p['xl/worksheets/sheet1.xml'].replace(
                b'<worksheet ', b'<worksheet xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" ',
            ).replace(b'</worksheet>', b'<tableParts count="1"><tablePart r:id="rIdTbl1"/></tableParts></worksheet>')

        def bad_props(p):
            p['docProps/core.xml'] = p['docProps/core.xml'].replace(b'Z</dcterms:created>', b'-03:00</dcterms:created>')
            p['docProps/custom.xml'] = b'<not-valid-xml'

        def empty_views(p):
            p['xl/worksheets/sheet1.xml'] = p['xl/worksheets/sheet1.xml'].replace(
                b'<sheetViews><sheetView workbookViewId="0" /></sheetViews>', b'<sheetViews/>',
            )

        def corrupt_styles(p):
            p['xl/styles.xml'] = b'<styleSheet><broken'

        cases = [
            ('external_link', add_ext_link), ('col_row_attrs', add_col_and_row_attrs),
            ('font_family_52', bad_font_family), ('oob_style', oob_style),
            ('broken_hyperlink', broken_hyperlink), ('broken_drawing_img', broken_drawing_img),
            ('broken_chart', broken_chart), ('oob_cf_dxf', oob_cf_dxf),
            ('bad_autofilter', bad_autofilter), ('bad_table_rel', bad_table_rel),
            ('bad_props', bad_props), ('empty_views', empty_views),
            ('corrupt_styles', corrupt_styles),
        ]
        for label, mutator in cases:
            with self.subTest(case=label):
                payload = patch_zip(mutator)
                sheets = document_sheets(payload)
                self.assertEqual([s['name'] for s in sheets], ['Motor 1'])
                cells = read_cells(payload, 'Motor 1', 1, 1, 5, 5)
                self.assertEqual(next(c['value'] for c in cells['cells'] if c['row'] == 1 and c['col'] == 2), 'M-101')
                updated, _ = edited_document(payload, [{'sheet': 'Motor 1', 'row': 1, 'col': 2, 'value': 'M-999'}], [])
                after = read_cells(updated, 'Motor 1', 1, 1, 5, 5)
                self.assertEqual(next(c['value'] for c in after['cells'] if c['row'] == 1 and c['col'] == 2), 'M-999')

    def test_prefixed_worksheet_edit_after_structural_insert_preserves_sheetdata_xmlns(self):
        wb = Workbook()
        wb.active.title = 'Ficha'
        wb.active['A1'] = 'Motor'
        stream = BytesIO()
        wb.save(stream)
        wb.close()
        prefixed = BytesIO()
        with ZipFile(BytesIO(stream.getvalue())) as src, ZipFile(prefixed, 'w', compression=ZIP_DEFLATED) as dst:
            for name in src.namelist():
                data = src.read(name)
                if name == 'xl/worksheets/sheet1.xml':
                    xml = data.decode('utf-8')
                    xml = xml.replace('xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"',
                                      'xmlns:x="http://schemas.openxmlformats.org/spreadsheetml/2006/main"')
                    xml = re.sub(r'<(/?)(?!(?:\?|/))', r'<\1x:', xml)
                    data = xml.encode('utf-8')
                dst.writestr(name, data)
        inserted, _ = edited_document(prefixed.getvalue(), [], [{'sheet': 'Ficha', 'type': 'insert_row', 'index': 1}])
        edited, _ = edited_document(inserted, [{'sheet': 'Ficha', 'row': 1, 'col': 1, 'value': 'Prefixed OK'}], [])
        with ZipFile(BytesIO(edited)) as archive:
            self.assertIn(b'<sheetData xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">', archive.read('xl/worksheets/sheet1.xml'))
        after = read_cells(edited, 'Ficha', 1, 1, 5, 5)
        self.assertEqual(next(c['value'] for c in after['cells'] if c['row'] == 1 and c['col'] == 1), 'Prefixed OK')

    def test_non_zip_workbook_remains_rejected(self):
        with self.assertRaises(ValidationError):
            load_document(b'not a valid xlsx archive')

    def test_flatten_xlsx_formulas_handles_self_closing_shared_formula_str_and_case_paths(self):
        from .button_import import flatten_xlsx_formulas

        wb = Workbook()
        wb.active.title = 'Datos'
        wb.active['A1'] = '=1+1'
        raw = BytesIO()
        wb.save(raw)
        wb.close()

        patched = BytesIO()
        with ZipFile(BytesIO(raw.getvalue())) as src, ZipFile(patched, 'w', compression=ZIP_DEFLATED) as dst:
            for name in src.namelist():
                data = src.read(name)
                if name == 'xl/worksheets/sheet1.xml':
                    data = (
                        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                        b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
                        b'<row r="1">'
                        b'<c r="A1" t="str"><f t="shared" si="0"/><v>OK &amp; Listo</v></c>'
                        b'<c r="B1"><f/><v/></c>'
                        b'</row></sheetData></worksheet>'
                    )
                    dst.writestr('XL/WORKSHEETS/SHEET1.XML', data)
                else:
                    dst.writestr(name, data)
            dst.writestr('XL/CALCCHAIN.XML', b'<calcChain xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"/>')

        flattened = flatten_xlsx_formulas(patched.getvalue())
        with ZipFile(BytesIO(flattened)) as out_zip:
            lower_names = {n.lower(): n for n in out_zip.namelist()}
            self.assertNotIn('xl/calcchain.xml', lower_names)
            sheet_xml = out_zip.read(lower_names['xl/worksheets/sheet1.xml'])
            self.assertNotIn(b'<f', sheet_xml)
        cells = read_cells(flattened, 'Datos', 1, 1, 5, 5)
        self.assertEqual(next(c['display'] for c in cells['cells'] if c['row'] == 1 and c['col'] == 1), 'OK & Listo')

    def test_xls_to_xlsx_spreadsheetml_tolerates_automatic_color_and_bad_width(self):
        from .xls_converter import xls_to_xlsx

        xml_xls = (
            '<?xml version="1.0"?>'
            '<Workbook xmlns="urn:schemas-microsoft-com:office:spreadsheet" '
            'xmlns:ss="urn:schemas-microsoft-com:office:spreadsheet">'
            '<Styles><Style ss:ID="s1">'
            '<Font ss:FontName="Arial" ss:Size="10" ss:Color="Automatic"/>'
            '</Style></Styles>'
            '<Worksheet ss:Name="Hoja1"><Table>'
            '<Column ss:Index="1" ss:Width="not-a-number"/>'
            '<Row ss:Index="1"><Cell ss:StyleID="s1"><Data ss:Type="String">Dato</Data></Cell></Row>'
            '</Table></Worksheet></Workbook>'
        ).encode('utf-8')
        converted = xls_to_xlsx(xml_xls)
        cells = read_cells(converted, 'Hoja1', 1, 1, 5, 5)
        self.assertEqual(next(c['display'] for c in cells['cells'] if c['row'] == 1 and c['col'] == 1), 'Dato')

    def test_add_chart_layouts_handles_percent_gradient_and_broken_chart_without_crashing(self):
        from .workbook_charts import add_chart_layouts

        wb = Workbook()
        wb.active.title = 'Hoja1'
        wb.active['A1'] = 'Etiqueta'
        raw = BytesIO()
        wb.save(raw)
        wb.close()

        patched = BytesIO()
        chart1 = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<c:chartSpace xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" '
            b'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            b'<c:spPr><a:gradFill><a:gsLst><a:gs pos="50%"><a:srgbClr val="FF0000"/></a:gs></a:gsLst></a:gradFill></c:spPr>'
            b'<c:chart><c:plotArea><c:barChart><c:barDir val="col"/><c:grouping val="clustered"/>'
            b'<c:ser><c:idx val="0"/><c:order val="0"/><c:tx><c:v>S1</c:v></c:tx>'
            b'<c:cat><c:strRef><c:strCache><c:ptCount val="1"/><c:pt idx="0"><c:v>A</c:v></c:pt></c:strCache></c:strRef></c:cat>'
            b'<c:val><c:numRef><c:numCache><c:ptCount val="1"/><c:pt idx="0"><c:v>10</c:v></c:pt></c:numCache></c:numRef></c:val>'
            b'</c:ser><c:axId val="1"/><c:axId val="2"/></c:barChart><c:valAx><c:axId val="2"/></c:valAx></c:plotArea></c:chart>'
            b'</c:chartSpace>'
        )
        drawing = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" '
            b'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
            b'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
            b'xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart">'
            b'<xdr:twoCellAnchor><xdr:from><xdr:col>0</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>0</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:from>'
            b'<xdr:to><xdr:col>5</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>10</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:to>'
            b'<xdr:graphicFrame><xdr:nvGraphicFramePr><xdr:cNvPr id="1" name="C1"/><xdr:cNvGraphicFramePr/></xdr:nvGraphicFramePr>'
            b'<a:graphic><a:graphicData><c:chart r:id="rId1"/></a:graphicData></a:graphic></xdr:graphicFrame></xdr:twoCellAnchor>'
            b'<xdr:twoCellAnchor><xdr:from><xdr:col>0</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>0</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:from>'
            b'<xdr:to><xdr:col>5</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>10</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:to>'
            b'<xdr:graphicFrame><xdr:nvGraphicFramePr><xdr:cNvPr id="2" name="C2"/><xdr:cNvGraphicFramePr/></xdr:nvGraphicFramePr>'
            b'<a:graphic><a:graphicData><c:chart r:id="rId2"/></a:graphicData></a:graphic></xdr:graphicFrame></xdr:twoCellAnchor>'
            b'</xdr:wsDr>'
        )
        drawing_rels = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            b'<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/chart" Target="../charts/chart1.xml"/>'
            b'<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/chart" Target="../charts/broken.xml"/>'
            b'</Relationships>'
        )
        sheet_rels = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            b'<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/drawing" Target="../drawings/drawing1.xml"/>'
            b'</Relationships>'
        )
        with ZipFile(BytesIO(raw.getvalue())) as src, ZipFile(patched, 'w', compression=ZIP_DEFLATED) as dst:
            for name in src.namelist():
                data = src.read(name)
                if name == 'xl/worksheets/sheet1.xml':
                    data = data.replace(b'</worksheet>', b'<drawing r:id="rId1"/></worksheet>')
                    if b'xmlns:r=' not in data:
                        data = data.replace(b'<worksheet ', b'<worksheet xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" ', 1)
                dst.writestr(name, data)
            dst.writestr('xl/worksheets/_rels/sheet1.xml.rels', sheet_rels)
            dst.writestr('xl/drawings/drawing1.xml', drawing)
            dst.writestr('xl/drawings/_rels/drawing1.xml.rels', drawing_rels)
            dst.writestr('xl/charts/chart1.xml', chart1)
            dst.writestr('xl/charts/broken.xml', b'<c:chartSpace invalid')

        sheets = document_sheets(patched.getvalue())
        self.assertEqual(len(sheets[0]['layout']['charts']), 1)

    def test_extract_single_sheet_zip_preserves_target_and_skips_broken_unrelated_sheet(self):
        from .motor_service import template_bytes
        from .workbook_service import extract_single_sheet_zip, inspect_sheet_for_viewer
        from .xlsx_package import append_sheet

        base, second = append_sheet(template_bytes(), template_bytes(), '1', 'Segunda')
        # Corrupt the unrelated first sheet drawing rel/XML while keeping 'Segunda' intact.
        patched = BytesIO()
        with ZipFile(BytesIO(base)) as src, ZipFile(patched, 'w', compression=ZIP_DEFLATED) as dst:
            for name in src.namelist():
                data = src.read(name)
                if name == 'xl/worksheets/sheet1.xml':
                    data = b'<worksheet invalid'
                dst.writestr(name, data)

        single = extract_single_sheet_zip(patched.getvalue(), second)
        self.assertIsNotNone(single)
        with ZipFile(BytesIO(single)) as archive:
            sheet_parts = [n for n in archive.namelist() if n.startswith('xl/worksheets/') and n.endswith('.xml')]
            self.assertEqual(len(sheet_parts), 1)
        bundle = inspect_sheet_for_viewer(patched.getvalue(), second, include_initial_tile=True)
        self.assertEqual(bundle['sheet']['name'], second)
        self.assertEqual(bundle['sheet']['layout']['presentation'], 'form')
        self.assertEqual(len(bundle['sheet']['layout']['charts']), 2)
        self.assertEqual(len(bundle['sheet']['layout']['images']), 1)
        self.assertEqual(bundle['initial_tile']['sheet'], second)
        self.assertTrue(bundle['initial_tile']['cells'])

    def test_file_content_single_pass_read_and_drive_single_flight(self):
        import concurrent.futures
        from hashlib import sha256
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from django.test import override_settings
        from .drive_storage import GoogleDriveStorage
        from .file_content import read_content, write_content

        payload = b'motor-xlsx-bytes-123'
        with tempfile.TemporaryDirectory() as tmp:
            with override_settings(MEDIA_ROOT=Path(tmp)):
                ref = write_content(payload, 'xlsx')
                self.assertEqual(read_content(ref), payload)
                bad_ref = ref.replace(sha256(payload).hexdigest(), '0' * 64)
                with patch('mobileApp.file_content.default_storage.open', side_effect=lambda *_: BytesIO(payload)):
                    with self.assertRaises(OSError):
                        read_content(bad_ref)

                storage = GoogleDriveStorage()
                calls = []

                def fake_command(*args):
                    calls.append(args)
                    out_idx = args.index('--output') + 1
                    Path(args[out_idx]).write_bytes(payload)
                    return {'ok': True}

                with patch.object(storage, 'command', side_effect=fake_command):
                    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                        results = [f.result() for f in [
                            pool.submit(lambda: storage.open('gdrive/drv_123/test.xlsx').read())
                            for _ in range(4)
                        ]]
                self.assertEqual(results, [payload] * 4)
                self.assertEqual(len(calls), 1)
