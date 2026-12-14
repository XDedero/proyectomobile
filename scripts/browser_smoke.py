r"""Exercise the real UI in Chrome against an isolated database and media folder.

Run: .venv\Scripts\python.exe scripts\browser_smoke.py
Install requirements-dev.txt first. No production records are changed.
"""

import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
TEST_RUTS = {'empleado': '11111111-1', 'admin': '22222222-2', 'lector': '33333333-3'}


def format_workbook_fixture(path):
    """A maintenance form whose geometry and formatting matter to its reader."""
    from io import BytesIO
    from PIL import Image
    from openpyxl import load_workbook
    from openpyxl.drawing.image import Image as WorkbookImage
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    workbook = load_workbook(path)
    sheet = workbook.active
    for column, width in [('A', 15), ('B', 12), ('C', 10)]:
        sheet.column_dimensions[column].width = width
    sheet.column_dimensions['E'].hidden = True
    sheet.row_dimensions[5].hidden = True
    sheet.row_dimensions[6].height = 36
    sheet.merge_cells('A6:C6')
    title = sheet['A6']
    title.value = 'FICHA DEL MOTOR'
    title.font = Font(name='Arial', size=15, bold=True, color='FFFFFF')
    title.fill = PatternFill('solid', fgColor='174EA6')
    title.alignment = Alignment(horizontal='center', vertical='center')
    title.border = Border(bottom=Side(style='medium', color='000000'))
    sheet['B4'] = .25
    sheet['B4'].number_format = '0.0%'
    sheet['A8'] = 'Observaciones de mantenimiento en varias líneas'
    sheet['A8'].alignment = Alignment(wrap_text=True, vertical='top')
    sheet.row_dimensions[8].height = 42
    source = BytesIO()
    Image.new('RGB', (24, 18), '#174EA6').save(source, format='PNG')
    source.seek(0)
    sheet.add_image(WorkbookImage(source), 'C8')
    workbook.save(path)
    workbook.close()


def check_workbook_layout(page):
    from playwright.sync_api import expect
    page.locator('#workbookEditorAddress').fill('A6')
    page.locator('#workbookEditorGo').click()
    title = page.locator('#wbe-cell-6-1')
    expect(title).to_have_text('FICHA DEL MOTOR')
    assert page.locator('#wbe-cell-6-2').count() == 0
    assert page.locator('#wbe-cell-5-1').count() == 0
    assert page.locator('#wbe-cell-1-5').count() == 0
    geometry = page.evaluate('''() => {
        const node=document.querySelector('#wbe-cell-6-1');
        const style=getComputedStyle(node), rect=node.getBoundingClientRect();
        return {width:rect.width,height:rect.height,background:style.backgroundColor,color:style.color,font:style.fontWeight,align:style.textAlign,border:style.borderBottomStyle};
    }''')
    assert geometry['height'] == 48, geometry
    assert geometry['width'] > 250, geometry
    assert geometry['background'] == 'rgb(23, 78, 166)', geometry
    assert geometry['color'] == 'rgb(255, 255, 255)', geometry
    assert geometry['font'] == '700' and geometry['align'] == 'center' and geometry['border'] == 'solid', geometry
    expect(page.locator('#wbe-cell-4-2')).to_have_text('25.0%')
    expect(page.locator('.wbe-sheet-image')).to_have_count(1)
    assert page.locator('.wbe-sheet-image').evaluate('image => image.complete && image.naturalWidth === 24')
    page.locator('#workbookEditorAddress').fill('A1')
    page.locator('#workbookEditorGo').click()


def serve():
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'proyectomobile.settings')
    os.environ['APP_SHARED_ACCOUNTS'] = '0'
    from django.conf import settings
    directory = Path(os.environ['BROWSER_TEST_DIR'])
    settings.DATABASES['default']['NAME'] = directory / 'test.sqlite3'
    settings.MEDIA_ROOT = directory / 'media'
    import django
    django.setup()
    from django.core.management import call_command
    call_command('migrate', verbosity=0)
    from django.contrib.auth import get_user_model
    from django.contrib.auth.models import Group
    from mobileApp.models import ButtonCategory, UserProfile
    ButtonCategory.objects.update(maintenance_required=False)
    User = get_user_model()
    editor = User.objects.create_user('empleado', password='PruebaDXF!')
    editor.groups.add(Group.objects.get(name='Editores de motores'))
    reader = User.objects.create_user('lector', password='PruebaDXF!')
    reader.groups.add(Group.objects.get(name='Lectores de planos'))
    admin = User.objects.create_superuser('admin', password='PruebaDXF!')
    for user, role in ((editor, UserProfile.Role.WORKER), (reader, UserProfile.Role.VIEWER),
                       (admin, UserProfile.Role.ADMINISTRATOR)):
        UserProfile.objects.update_or_create(user=user, defaults={'rut': TEST_RUTS[user.username], 'role': role})
    call_command('runserver', f"127.0.0.1:{os.environ['BROWSER_TEST_PORT']}", use_reloader=False)


def open_test_plan(page, directory, kind='pdf', *, fixture_index=0):
    page.locator('#btnGoToPdfSection').click()
    with page.expect_response('**/api/pdf/plans/import/') as imported:
        page.locator('#pdfFileInput').set_input_files(directory / 'plano_pdf_configurable.pdf')
    assert imported.value.ok, imported.value.text()
    return imported.value.json()


def login(page, username='empleado', open_import=False):
    page.wait_for_function('appState.authReady')
    if page.locator('#loginForm').is_visible():
        page.locator('#usernameInput').fill(TEST_RUTS.get(username, username))
        page.locator('#passwordInput').fill('PruebaDXF!')
        page.locator('#loginForm button[type=submit]').click()
    if open_import:
        page.locator('#btnGoToPdfSection').click()


def check_login_without_pdf_module(browser, url):
    """A failed viewer load must not break authentication or logout."""
    from playwright.sync_api import expect
    context = browser.new_context()
    errors = []
    try:
        page = context.new_page()
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.route('**/pdf-workflow.js*', lambda route: route.abort())
        page.goto(url)
        page.wait_for_function('appState.authReady')
        assert page.evaluate('window.pdfWorkflow === undefined')
        page.evaluate('appState.user = { id: -1 }')
        login(page, open_import=False)
        expect(page.locator('#viewMainMenu')).to_be_visible()
        expect(page.locator('#loginAlert')).to_be_hidden()
        expect(page.locator('#appAuthError')).to_contain_text('visor de planos')
        assert page.request.get(url + 'api/auth/session/').json()['user']['username'] == 'empleado'
        page.reload()
        page.wait_for_function('appState.authReady')
        expect(page.locator('#viewMainMenu')).to_be_visible()
        page.locator('#userMenuBtn').click()
        page.locator('#menuItemLogout').click()
        expect(page.locator('#loginForm')).to_be_visible()
        assert page.request.get(url + 'api/auth/session/').json()['user'] is None
        login(page, 'lector', open_import=False)
        expect(page.locator('#viewMainMenu')).to_be_visible()
        assert not errors, errors
        print('PASS: login, session restoration, logout and account changes survive an unavailable viewer module', flush=True)
    finally:
        context.close()


def check_browser(url, directory):
    from openpyxl import Workbook
    from playwright.sync_api import sync_playwright, expect
    from scripts.generate_pdf_demo import generate as generate_pdf
    generate_pdf(directory)
    for name, value in [('motor_01.xlsx', 'Operativo'), ('motor_02.xlsx', 'Standby')]:
        workbook = Workbook()
        workbook.active.title = 'Datos'
        workbook.active['A1'] = 'Motor'
        workbook.active['C2'] = value
        workbook.save(directory / name)
        workbook.close()
    format_workbook_fixture(directory / 'motor_01.xlsx')
    errors = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel='chrome', headless=True)
        try:
            context = browser.new_context(viewport={'width': 412, 'height': 915}, is_mobile=True, has_touch=True, device_scale_factor=1)
            page = context.new_page()
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto(url)
            page.wait_for_function('appState.authReady')
            page.locator('#usernameInput').fill('usuario_ficticio')
            page.locator('#passwordInput').fill('PruebaDXF!')
            page.locator('#btnLogin').click()
            expect(page.locator('#loginAlert')).to_contain_text('incorrectos')
            expect(page.locator('#viewMainMenu')).to_be_hidden()
            login(page, open_import=True)
            expect(page.locator('#btnAdminister')).to_be_hidden()
            page.locator('#pdfFileInput').set_input_files({
                'name': 'rechazado.txt', 'mimeType': 'text/plain', 'buffer': b'not a pdf',
            })
            expect(page.locator('#pdfError')).to_be_visible()
            with page.expect_response('**/api/pdf/plans/import/'):
                page.locator('#pdfFileInput').set_input_files(directory / 'plano_pdf_configurable.pdf')
            expect(page.locator('#pdfViewport canvas').first).to_be_visible()
            expect(page.locator('#pdfError')).to_be_hidden()
            print('PASS: PDF-only import and real canvas rendering', flush=True)

            initial_scale = page.evaluate('projectWorkspace.active.viewer.scale')
            page.locator('#btnPdfZoomIn').click()
            assert page.evaluate('projectWorkspace.active.viewer.scale') > initial_scale
            page.locator('#btnPdfFit').click()
            assert abs(page.evaluate('projectWorkspace.active.viewer.scale') - initial_scale) < 0.01

            page.locator('#btnPdfAddMarker').click()
            page.locator('#newButtonCategory').select_option(label='Motores')
            page.locator('#newButtonName').fill('MOTOR_BOMBA_01')
            page.locator('#btnConfirmNewButton').click()
            box = page.locator('#pdfViewport .pdf-plan-page').bounding_box()
            with page.expect_response('**/markers/'):
                page.touchscreen.tap(box['x'] + box['width'] * .35, box['y'] + box['height'] * .35)
            expect(page.locator('#workbookEditorClose')).to_be_visible()
            page.locator('#workbookEditorAddress').fill('C2')
            page.locator('#workbookEditorGo').click()
            page.locator('#workbookEditorFormula').fill('Revisado')
            page.locator('#workbookEditorFormula').press('Enter')
            page.locator('#workbookEditorSave').click()
            expect(page.locator('#workbookEditorStatus')).to_contain_text('Cambios de Excel guardados')
            page.locator('#workbookEditorClose').click()
            page.locator('#pdfMarkerList button').first.click()
            expect(page.locator('#pdfSelectedMarker')).to_be_visible()
            expect(page.locator('#pdfSelectedMarkerName')).to_contain_text('MOTOR_BOMBA_01')
            page.locator('#btnPdfSavePlan').click()
            expect(page.locator('#pdfSaveBadge')).to_have_text('Guardado')
            page.reload()
            login(page, open_import=False)
            page.locator('[data-bs-toggle=dropdown]').click()
            page.locator('#menuItemPlanos').click()
            page.locator('#savedPlansContainer button').first.click()
            expect(page.locator('#pdfViewport .pdf-plan-marker')).to_have_count(1)
            page.screenshot(path=ROOT / '.test-artifacts' / 'pdf-mobile.png')
            page.set_viewport_size({'width': 1280, 'height': 1024})
            page.screenshot(path=ROOT / '.test-artifacts' / 'pdf-desktop.png')

            reader_context = browser.new_context(viewport={'width': 412, 'height': 915}, is_mobile=True, has_touch=True)
            reader_page = reader_context.new_page()
            reader_page.on('pageerror', lambda error: errors.append(str(error)))
            reader_page.goto(url)
            login(reader_page, 'lector', open_import=False)
            expect(reader_page.locator('#permissionSummary')).to_contain_text('lectura')
            expect(reader_page.locator('#btnAdminister')).to_be_hidden()
            reader_page.locator('#userMenuBtn').click()
            reader_page.locator('#menuItemPlanos').click()
            reader_page.locator('#savedPlansContainer button').first.click()
            expect(reader_page.locator('#pdfViewport .pdf-plan-marker')).to_have_count(1)
            expect(reader_page.locator('#btnRenamePdfPlan')).to_be_hidden()
            expect(reader_page.locator('#btnDeletePdfPlan')).to_be_hidden()
            reader_page.locator('#pdfMarkerList button').first.click()
            reader_page.locator('.pdf-plan-marker').first.tap()
            expect(reader_page.locator('#workbookEditorStatus')).to_contain_text('Solo lectura')
            expect(reader_page.locator('#workbookEditorSave')).to_be_hidden()
            reader_page.locator('#workbookEditorClose').click()
            protected = reader_page.evaluate('''async () => {
                const plan=appState.currentPlan, headers={'Content-Type':'application/json','X-CSRFToken':csrfToken()};
                const rename=await fetch(plan.update_url,{method:'POST',headers,body:JSON.stringify({name:'No permitido'})});
                const remove=await fetch(plan.delete_url,{method:'POST',headers,body:'{}'});
                return [rename.status,remove.status];
            }''')
            assert protected == [403, 403], protected
            reader_context.close()

            admin_context = browser.new_context()
            admin_page = admin_context.new_page()
            admin_page.on('pageerror', lambda error: errors.append(str(error)))
            admin_page.goto(url)
            login(admin_page, 'admin', open_import=False)
            expect(admin_page.locator('#btnAdminister')).to_be_visible()
            admin_page.locator('#btnAdminister').click()
            expect(admin_page).to_have_url(url + 'administracion/')
            admin_context.close()

            page.locator('#btnPdfBack').click()
            page.locator('#userMenuBtn').click()
            page.locator('#menuItemLogout').click()
            expect(page.locator('#loginForm')).to_be_visible()
            assert page.request.get(url + 'api/pdf/plans/').status == 401
            print('PASS: logout invalidates the real server session', flush=True)
            assert not errors, errors
            check_login_without_pdf_module(browser, url)
        finally:
            browser.close()


def main():
    artifacts = ROOT / '.test-artifacts'
    artifacts.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=artifacts, prefix='browser-', ignore_cleanup_errors=os.name == 'nt') as temporary:
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        environment = os.environ.copy()
        environment.update({
            'BROWSER_TEST_DIR': temporary, 'BROWSER_TEST_PORT': str(port),
            'XDG_CACHE_HOME': str(artifacts / 'cache'), 'PYTHONUNBUFFERED': '1',
        })
        with (artifacts / 'browser-server.log').open('w', encoding='utf-8') as output:
            server = subprocess.Popen(
                [sys.executable, __file__, '--serve'], cwd=ROOT, env=environment,
                stdout=output, stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
            )
            try:
                url = f'http://127.0.0.1:{port}/'
                for _ in range(100):
                    if server.poll() is not None:
                        raise RuntimeError('Test server failed; see .test-artifacts/browser-server.log')
                    try:
                        with urlopen(url, timeout=1):
                            break
                    except OSError:
                        time.sleep(.1)
                else:
                    raise RuntimeError('Test server did not start.')
                check_browser(url, Path(temporary))
            finally:
                server.terminate()
                server.wait(timeout=10)


if __name__ == '__main__':
    if '--serve' in sys.argv:
        serve()
    else:
        main()
