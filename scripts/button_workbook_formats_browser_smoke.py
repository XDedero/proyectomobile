"""Check device workbook conversion, editing and offline sync on PDF buttons."""

from io import BytesIO
from pathlib import Path
import sys
from urllib.parse import urljoin
from zipfile import ZipFile

from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def spreadsheets(page, directory):
    page.add_script_tag(url=page.locator('[data-sheetjs-url]').get_attribute('data-sheetjs-url'))
    samples = page.evaluate("""() => {
        const book = XLSX.utils.book_new();
        const sheet = XLSX.utils.aoa_to_sheet([['Ficha'], ['00123', 2, 4, new Date(Date.UTC(2024, 0, 2))]]);
        sheet.C2.f = 'B2*2';
        sheet['!merges'] = [XLSX.utils.decode_range('A1:D1')];
        XLSX.utils.book_append_sheet(book, sheet, 'Inspección');
        return Object.fromEntries(Object.entries({
            xls: 'biff8', xlsx: 'xlsx', xlsm: 'xlsm', xlsb: 'xlsb', xml: 'xlml', ods: 'ods',
        }).map(([extension, bookType]) => [
            extension, [...new Uint8Array(XLSX.write(book, {bookType, type: 'array'}))],
        ]));
    }""")
    files = {}
    for extension, sample in samples.items():
        files[extension] = directory / f'Equipo.{extension}'
        files[extension].write_bytes(bytes(sample))
    for extension, source, content_type, template_type in [
        ('xltx', 'xlsx', b'openxmlformats-officedocument.spreadsheetml.sheet.main+xml',
            b'openxmlformats-officedocument.spreadsheetml.template.main+xml'),
        ('xltm', 'xlsm', b'ms-excel.sheet.macroEnabled.main+xml', b'ms-excel.template.macroEnabled.main+xml'),
    ]:
        files[extension] = directory / f'Equipo.{extension}'
        with ZipFile(files[source]) as original, ZipFile(files[extension], 'w') as template:
            for name in original.namelist():
                data = original.read(name)
                template.writestr(name, data.replace(content_type, template_type) if name == '[Content_Types].xml' else data)
    return files


def check(url, directory):
    from playwright.sync_api import expect, sync_playwright
    from scripts.browser_smoke import login
    from scripts.generate_pdf_demo import generate as generate_pdf

    generate_pdf(directory)
    with sync_playwright() as playwright, playwright.chromium.launch(channel='chrome', headless=True) as browser:
        page = browser.new_page(viewport={'width': 1360, 'height': 900})
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.goto(url)
        login(page, 'admin', open_import=False)
        files = spreadsheets(page, directory)
        for extension, path in files.items():
            # Exercise the browser worker and ensure it returns an editable OOXML workbook.
            file_input = page.locator('#newButtonFile')
            file_input.set_input_files(path)
            result = file_input.evaluate("""async input => {
                const file = await workbookFields.normalizeButtonUpload(input.files[0]);
                return {name: file.name, bytes: [...new Uint8Array(await file.arrayBuffer())]};
            }""")
            assert result['name'].endswith('.xlsx')
            book = load_workbook(BytesIO(bytes(result['bytes'])))
            sheet = book['Inspección']
            assert sheet['A2'].value == '00123' and sheet['D2'].value.year == 2024, extension
            assert 'A1:D1' in sheet.merged_cells, extension
            assert sheet['C2'].value == 4, (extension, sheet['C2'].value)
            assert sheet['C2'].data_type != 'f', (extension, sheet['C2'].data_type)
            book.close()

        def published_value(detail_url):
            published = page.request.get(urljoin(url, detail_url)).json()
            marker, = published['markers']
            shared = page.request.get(urljoin(url, published['workbook_url'])).json()['workbook']
            exported = page.request.get(urljoin(url, shared['download_url']))
            book = load_workbook(BytesIO(exported.body()))
            try:
                return book[marker['sheet_name']]['A2'].value
            finally:
                book.close()

        page.locator('#btnGoToPdfSection').click()
        pdf = directory / 'plano_pdf_configurable.pdf'
        with page.expect_response('**/api/pdf/plans/import/') as imported:
            page.locator('#pdfFileInput').set_input_files(pdf)
        detail_url = imported.value.json()['detail_url']
        page.wait_for_function("projectWorkspace.active?.kind === 'pdf' && !projectWorkspace.active.isBusy()")
        page.locator('#btnPdfFullscreen').click()
        page.locator('#fullscreenAddMarker').click()
        page.locator('#newButtonCategory').select_option(label='Motores')
        page.locator('#newButtonOrigin').select_option('upload')
        page.locator('#newButtonFile').set_input_files({
            'name': 'danado.xls', 'mimeType': 'application/vnd.ms-excel', 'buffer': b'invalid file',
        })
        page.locator('#btnConfirmNewButton').click()
        expect(page.locator('#newPlanButton .excel-manager-status')).to_contain_text('no es una planilla .xls válida')
        assert not page.evaluate('projectWorkspace.active.viewer.placing')
        page.locator('#newButtonFile').set_input_files(files['xls'])
        page.locator('#btnConfirmNewButton').click()
        page.wait_for_function('projectWorkspace.active.viewer.placing')
        box = page.locator('#pdfViewport .pdf-plan-page').bounding_box()
        with page.expect_response('**/markers/') as created:
            page.mouse.click(box['x'] + box['width'] * .4, box['y'] + box['height'] * .4)
        assert created.value.ok, created.value.text()
        page.locator('#pdfMarkerList button').first.click()
        expect(page.locator('#workbookEditorSheet')).to_have_value('Inspección')
        page.locator('#workbookEditorAddress').fill('A2')
        page.locator('#workbookEditorGo').click()
        expect(page.locator('#workbookEditorFormula')).to_have_value('00123')
        page.locator('#workbookEditorFormula').fill('Modificado en la app')
        page.locator('#workbookEditorSave').click()
        expect(page.locator('#workbookEditorStatus')).to_contain_text('Cambios de Excel guardados')
        page.locator('#workbookEditorClose').click()
        with page.expect_response('**/api/projects/pdf/*/save/') as saved:
            page.locator('#fullscreenSavePlan').click()
        assert saved.value.ok, saved.value.text()
        assert published_value(detail_url) == 'Modificado en la app'

        page.evaluate('pdfWorkflow.select(projectWorkspace.active.plan.markers[0].id)')
        page.locator('.plan-button-sidebar [data-button-action="assign"]:visible').click()
        expect(page.locator('#btnAssignmentImportWorkbook')).to_be_enabled()
        page.locator('#buttonWorkbookInput').set_input_files(files['ods'])
        expect(page.locator('#buttonWorkbookPreview')).to_contain_text('00123')
        page.locator('#btnConfirmButtonWorkbook').click()
        expect(page.locator('#workbookEditorSheet')).to_have_value('Inspección')
        page.wait_for_function('!workbookEditor.busy')
        page.locator('#workbookEditorClose').click()

        # Verify rich BIFF8 .xls renders 4-sided borders, embedded chart, and static cached value without formula notice
        from scripts.xls_fixture import build_rich_biff8_xls
        rich_xls = directory / 'ficha_rica.xls'
        rich_xls.write_bytes(build_rich_biff8_xls())
        page.locator('#fullscreenAddMarker').click()
        page.locator('#newButtonCategory').select_option(label='Motores')
        page.locator('#newButtonOrigin').select_option('upload')
        page.locator('#newButtonFile').set_input_files(rich_xls)
        page.locator('#btnConfirmNewButton').click()
        page.wait_for_function('projectWorkspace.active.viewer.placing')
        with page.expect_response('**/markers/') as created_rich:
            page.mouse.click(box['x'] + box['width'] * .65, box['y'] + box['height'] * .45)
        assert created_rich.value.ok, created_rich.value.text()
        page.locator('#pdfMarkerList button').last.click()
        expect(page.locator('#workbookEditorSheet')).to_have_value('Ficha')
        page.wait_for_function('!workbookEditor.busy && document.querySelectorAll(".wbe-borders-layer line").length >= 4')
        expect(page.locator('#workbookEditorViewport .wbe-sheet-chart')).to_be_visible()
        expect(page.locator('#workbookEditorCalculationNotice')).to_be_hidden()
        page.locator('#workbookEditorAddress').fill('C2')
        page.locator('#workbookEditorGo').click()
        expect(page.locator('#workbookEditorFormula')).to_have_value('30')
        page.locator('#workbookEditorClose').click()
        page.locator('#btnExitPlanFullscreen').click()

        page.wait_for_function('navigator.serviceWorker.controller !== null')
        page.context.set_offline(True)
        page.locator('#pdfFileInput').set_input_files(pdf)
        editor = page.locator('.offline-project-editor')
        expect(editor.locator('.pdf-plan-canvas').first).to_be_visible()
        editor.locator('[name=add]').click()
        editor.locator('.pdf-plan-page').click(position={'x': 100, 'y': 100})
        editor.locator('[name=sheet]').set_input_files(files['xlsm'])
        expect(editor.locator('[data-file=sheet]')).to_have_text('Equipo.xlsx')
        editor.locator('[name=save]').click()
        expect(editor).to_be_hidden()
        with page.expect_response('**/api/projects/sync-new/') as synced:
            page.context.set_offline(False)
            page.evaluate('relOffline.sync()')
        assert synced.value.ok, synced.value.text()
        assert published_value(f'/api/pdf/plans/{synced.value.json()["plan_id"]}/') == '00123'
        assert not errors, errors
        print('PASS: spreadsheet conversion, PDF button creation/assignment, XLSX export and offline sync')


if __name__ == '__main__':
    from scripts import plan_collaboration_browser_smoke as harness
    harness.check = check
    harness.main()
