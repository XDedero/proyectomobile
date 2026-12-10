"""Check that catalog pieces persist and can be assigned to a PDF button."""

from io import BytesIO
from pathlib import Path
import sys
from urllib.parse import urljoin

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def check_browser(url, directory):
    from openpyxl import Workbook, load_workbook
    from playwright.sync_api import expect, sync_playwright
    from scripts.browser_smoke import login
    from scripts.generate_pdf_demo import generate
    from scripts.project_browser_smoke import menu

    generate(directory)
    piece_file = directory / 'equipo.xlsx'
    workbook = Workbook()
    workbook.active.title = 'Datos'
    workbook.active['B2'] = '00123'
    workbook.save(piece_file)
    workbook.create_sheet('Inspección')['B2'] = 'Hoja seleccionada'
    multiple_sheets = directory / 'equipo-multihoja.xlsx'
    workbook.save(multiple_sheets)
    workbook.active['B2'] = 'Serie 00078 desde el plano'
    workbook.remove(workbook['Inspección'])
    button_file = directory / 'ficha-del-boton.xlsx'
    workbook.save(button_file)
    workbook.close()
    errors = []
    mobile = '--webkit' in sys.argv
    with sync_playwright() as playwright, (
        playwright.webkit.launch(headless=True) if mobile
        else playwright.chromium.launch(channel='chrome', headless=True)
    ) as browser:
        options = playwright.devices['iPhone 13'] if mobile else {'viewport': {'width': 1280, 'height': 960}}
        page = browser.new_page(**options)
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.goto(url)
        login(page, 'empleado', open_import=False)
        page.locator('#btnSavedMotors').click()

        def start_piece(name):
            page.locator('#btnImportMotorRecord').click()
            page.locator('#pieceCreateCategory').select_option(label='Motores')
            page.locator('#pieceCreateName').fill(name)

        def attach_piece(file):
            with page.expect_file_chooser() as chooser:
                page.locator('#pieceCreateImport').click()
            chooser.value.set_files(file)

        page.locator('#savedMotorsSearch').fill('otra pieza')
        start_piece('Ficha base')
        page.locator('#pieceCreateBlank').click()
        expect(page.locator('#workbookEditorSheet')).to_have_value('1')
        expect(page.locator('#workbookEditorSave')).to_be_hidden()
        expect(page.locator('#workbookEditorPieceName')).to_have_value('Ficha base')
        page.locator('#workbookEditorAddress').fill('D11')
        page.locator('#workbookEditorGo').click()
        page.locator('#workbookEditorFormula').fill('Taller Sur')
        with page.expect_response('**/api/piece-library/register/') as registered:
            page.locator('#workbookEditorSaveMotor').click()
        assert registered.value.status == 201, registered.value.text()
        expect(page.locator('#workbookEditorClose')).to_be_hidden()
        expect(page.locator('#savedMotorsList')).to_contain_text('Ficha base')

        page.locator('#savedMotorsSearch').fill('solo la ficha anterior')
        expect(page.locator('#savedMotorsList article')).to_have_count(0)
        start_piece('Ficha importada')
        attach_piece(piece_file)
        expect(page.locator('#savedMotorsList article', has_text='Ficha importada')).to_be_visible()
        expect(page.locator('#workbookEditorClose')).to_be_hidden()

        start_piece('Ficha importada')
        attach_piece(multiple_sheets)
        page.locator('#pieceCreateSheet').select_option(label='Inspección')
        page.locator('#pieceCreateSave').click()
        expect(page.locator('#pieceCreateStatus')).to_contain_text('Ya existe una pieza')
        page.locator('#pieceCreateName').fill('Ficha de inspección')
        page.locator('#pieceCreateSave').click()
        card = page.locator('#savedMotorsList article', has_text='Ficha de inspección')
        card.get_by_role('button', name='Ver ficha').click()
        expect(page.locator('#workbookEditorSheet')).to_have_value('Inspección')
        expect(page.locator('#workbookEditorSheet option')).to_have_count(1)
        page.locator('#workbookEditorClose').click()

        start_piece('Ficha CSV')
        attach_piece({
            'name': 'serie.csv', 'mimeType': 'text/csv',
            'buffer': b'Campo;Valor\nSerie;00456\n',
        })
        expect(page.locator('#savedMotorsList article', has_text='Ficha CSV')).to_be_visible()

        page.reload()
        page.locator('#btnSavedMotors').click()
        expect(page.locator('#savedMotorsList article')).to_have_count(4)
        page.locator('#savedMotorsList article', has_text='Ficha base').get_by_role('button', name='Ver ficha').click()
        expect(page.locator('#workbookEditorSheet')).to_have_value('1')
        page.locator('#workbookEditorAddress').fill('D11')
        page.locator('#workbookEditorGo').click()
        expect(page.locator('#workbookEditorFormula')).to_have_value('Taller Sur')
        page.locator('#workbookEditorClose').click()
        page.locator('#btnSavedMotorsBack').click()
        page.locator('#btnGoToPdfSection').click()
        with page.expect_response('**/api/pdf/plans/import/') as imported:
            page.locator('#pdfFileInput').set_input_files(directory / 'plano_pdf_configurable.pdf')
        plan = imported.value.json()
        expect(page.locator('#pdfViewport canvas')).to_be_visible()
        page.locator('#btnPdfFullscreen').click()
        menu(page, 'add')
        page.locator('#newButtonOrigin').select_option('piece')
        page.locator('#newButtonPiece').select_option(label='Motores - Ficha base')
        page.locator('#btnConfirmNewButton').click()
        expect(page.locator('#fullscreenAddMarker')).to_have_attribute('aria-pressed', 'true')
        box = page.locator('#pdfViewport .pdf-plan-page').bounding_box()
        page.mouse.click(box['x'] + box['width'] * .25, box['y'] + box['height'] * .4)
        expect(page.locator('#workbookEditorSheet')).to_have_value('Motores-Ficha base')
        page.locator('#workbookEditorAddress').fill('D11')
        page.locator('#workbookEditorGo').click()
        expect(page.locator('#workbookEditorFormula')).to_have_value('Taller Sur')
        page.locator('#workbookEditorClose').click()

        menu(page, 'saved-motors')
        imported_piece = page.locator('#savedMotorPicker article', has_text='Ficha importada')
        imported_piece.get_by_role('button', name='Usar en botón seleccionado').click()
        expect(page.locator('#workbookEditorSheet')).to_have_value('Motores-Ficha importada')
        page.locator('#workbookEditorClose').click()

        menu(page, 'add')
        page.locator('#newButtonName').fill('Equipo para catálogo')
        page.locator('#newButtonCategory').select_option(label='Motores')
        page.locator('#newButtonOrigin').select_option('upload')
        page.locator('#newButtonFile').set_input_files(button_file)
        page.locator('#btnConfirmNewButton').click()
        expect(page.locator('#fullscreenAddMarker')).to_have_attribute('aria-pressed', 'true')
        with page.expect_response('**/markers/') as added_button:
            page.mouse.click(box['x'] + box['width'] * .65, box['y'] + box['height'] * .4)
        assert added_button.value.status == 201, added_button.value.text()
        assert added_button.value.json()['marker']['workbook']['preferred_sheet'] == 'Datos'

        with page.expect_response('**/api/projects/pdf/*/save/') as saved:
            page.locator('#fullscreenSavePlan').click()
        assert saved.value.ok, saved.value.text()
        page.wait_for_function('async id => (await relOffline.downloadedPlans()).some(row => row.plan_id === id)', arg=plan['id'])
        page.reload()
        page.wait_for_function('appState.authReady && appState.user')
        published = page.request.get(urljoin(url, plan['detail_url'])).json()
        marker = published['markers'][0]
        assert marker['sheet_name'] == 'Motores-Ficha importada', marker
        response = page.request.get(urljoin(url, marker['workbook']['download_url']))
        workbook = load_workbook(BytesIO(response.body()), read_only=True)
        try:
            assert workbook[marker['sheet_name']]['B2'].value == '00123'
        finally:
            workbook.close()

        page.locator('#btnSavedMotors').click()
        page.locator('#btnImportMotorRecord').click()
        page.locator('#pieceCreateFromPlan').click()
        page.locator('#pieceCreatePlan').select_option(label=f"{published['name']} · PDF")
        page.locator('#pieceCreatePlanButton').select_option(label='2. Equipo para catálogo · Pág. 1')
        expect(page.locator('#pieceCreateName')).to_have_value('Equipo para catálogo')
        with page.expect_response('**/api/piece-library/register/') as from_button:
            page.locator('#pieceCreateSavePlanButton').click()
        assert from_button.value.status == 201, from_button.value.text()
        catalog_card = page.locator('#savedMotorsList article', has_text='Equipo para catálogo')
        catalog_card.get_by_role('button', name='Ver ficha').click()
        expect(page.locator('#workbookEditorSheet')).to_have_value('Datos')
        page.locator('#workbookEditorAddress').fill('B2')
        page.locator('#workbookEditorGo').click()
        expect(page.locator('#workbookEditorFormula')).to_have_value('Serie 00078 desde el plano')
        page.locator('#workbookEditorClose').click()
        assert not errors, errors
        print('PASS: catalog imports, assignment and saving a selected plan button all preserve the worksheet data')


if __name__ == '__main__':
    from scripts import browser_smoke
    browser_smoke.check_browser = check_browser
    browser_smoke.main()
