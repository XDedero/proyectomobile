r"""Real Chrome test of PDF markers and complete editable XLSX windows.

Run: .venv\Scripts\python.exe scripts\pdf_browser_smoke.py
Uses an isolated database, media directory, an Excel editor and a reader.
"""

import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
TEST_RUTS = {'pdf_usuario': '11111111-1', 'pdf_otro': '22222222-2'}


def serve():
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'proyectomobile.settings')
    os.environ['APP_SHARED_ACCOUNTS'] = '0'
    from django.conf import settings
    directory = Path(os.environ['PDF_BROWSER_TEST_DIR'])
    settings.DATABASES['default']['NAME'] = directory / 'test.sqlite3'
    settings.MEDIA_ROOT = directory / 'media'
    import django
    django.setup()
    from django.core.management import call_command
    from django.contrib.auth import get_user_model
    from django.contrib.auth.models import Permission
    from mobileApp.models import ButtonCategory
    call_command('migrate', verbosity=0)
    ButtonCategory.objects.update(maintenance_required=False)
    User = get_user_model()
    editor = User.objects.create_user(TEST_RUTS['pdf_usuario'], password='PruebaPDF!')
    editor.user_permissions.add(*Permission.objects.filter(
        content_type__app_label='mobileApp', codename__in=['change_workbookdocument', 'change_pdfplan'],
    ))
    User.objects.create_user(TEST_RUTS['pdf_otro'], password='PruebaPDF!')
    call_command('runserver', f"127.0.0.1:{os.environ['PDF_BROWSER_TEST_PORT']}", use_reloader=False)


def login(page, username='pdf_usuario'):
    from playwright.sync_api import expect
    page.wait_for_function('appState.authReady')
    if page.locator('#loginForm').is_visible():
        page.locator('#usernameInput').fill(TEST_RUTS[username])
        page.locator('#passwordInput').fill('PruebaPDF!')
        page.locator('#btnLogin').click()
    expect(page.locator('#btnGoToPdfSection')).to_be_visible()
    page.locator('#btnGoToPdfSection').click()
    expect(page.locator('#viewImportPDF')).to_be_visible()


def place_marker(page, name, *, x=.25, y=.35):
    page.locator('#btnPlanFullscreenMenu').click()
    page.locator('[data-project-action="add"]').click()
    page.locator('#newButtonCategory').select_option(label='Motores')
    page.locator('#newButtonName').fill(name)
    page.locator('#btnConfirmNewButton').click()
    page.wait_for_function('projectWorkspace.active.viewer.placing')
    stage = page.locator('#pdfViewport .pdf-plan-page')
    stage.scroll_into_view_if_needed()
    bounds = stage.bounding_box()
    with page.expect_response(lambda response: response.url.endswith('/markers/') and
                              response.request.method == 'POST') as saved:
        page.touchscreen.tap(bounds['x'] + bounds['width'] * x, bounds['y'] + bounds['height'] * y)
    assert saved.value.status == 201, saved.value.text()
    return saved.value.json()['marker']


def run_checks(url, directory):
    from playwright.sync_api import sync_playwright, expect
    from scripts.generate_pdf_demo import generate

    generate(directory)
    errors = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel='chrome', headless=True)
        options = {'viewport': {'width': 412, 'height': 915}, 'has_touch': True, 'is_mobile': True}
        owner = browser.new_page(**options)
        owner.on('pageerror', lambda error: errors.append(str(error)))
        owner.route('**/api/projects/cloud/', lambda route: route.fulfill(json={'plans': []}))
        owner.goto(url)
        login(owner)
        owner.locator('#pdfFileInput').set_input_files(
            {'name': 'falso.pdf', 'mimeType': 'application/pdf', 'buffer': b'bad pdf'})
        expect(owner.locator('#pdfError')).to_be_visible()
        owner.locator('#pdfFileInput').set_input_files(directory / 'plano_pdf_configurable.pdf')
        expect(owner.locator('#pdfViewport canvas').first).to_be_visible()
        expect(owner.locator('#pdfPageSelect option')).to_have_count(2)
        draft = owner.evaluate('projectWorkspace.active.plan')
        owner.locator('#btnPdfFullscreen').click()
        first = place_marker(owner, 'Bomba PDF 01')
        owner.locator('#btnExitPlanFullscreen').click()
        expect(owner.locator('#pdfViewport .pdf-plan-marker')).to_have_count(1)
        owner.locator('#pdfPageSelect').select_option('2')
        expect(owner.locator('#pdfViewport .pdf-plan-marker')).to_have_count(0)
        owner.locator('#btnPdfFullscreen').click()
        second = place_marker(owner, 'Bomba PDF 02')
        owner.locator('#btnExitPlanFullscreen').click()
        assert (first['page'], second['page']) == (1, 2)
        owner.locator('#pdfPageSelect').select_option('1')
        pin = owner.locator('#pdfViewport [data-pdf-marker-id]').first
        pin.tap()
        if not owner.locator('#workbookEditorClose').is_visible():
            pin.tap()
        expect(owner.locator('#workbookEditorSave')).to_be_visible()
        owner.locator('#workbookEditorAddress').fill('B2')
        owner.locator('#workbookEditorGo').click()
        owner.locator('#workbookEditorFormula').fill('Revisado desde PDF')
        owner.locator('#workbookEditorFormula').press('Enter')
        owner.locator('#workbookEditorSave').click()
        expect(owner.locator('#workbookEditorStatus')).to_contain_text('Cambios de Excel guardados')
        owner.locator('#workbookEditorClose').click()
        with owner.expect_response(lambda response: response.url.endswith(draft['save_project_url']) and
                                   response.request.method == 'POST') as saved:
            owner.locator('#btnPdfSavePlan').click()
        assert saved.value.ok, saved.value.text()
        plan = saved.value.json()['published_plan']
        print('PASS: PDF validation, current Add button form, page-specific pins, Excel editing and publication', flush=True)

        reader = browser.new_page(**options)
        reader.on('pageerror', lambda error: errors.append(str(error)))
        reader.route('**/api/projects/cloud/', lambda route: route.fulfill(json={'plans': []}))
        reader.goto(url)
        login(reader, 'pdf_otro')
        reader.locator('#btnPdfSaved').click()
        reader.locator('#savedPlansContainer .saved-plan-row > button').filter(has_text=plan['name']).click()
        expect(reader.locator('#pdfViewport canvas').first).to_be_visible()
        expect(reader.locator('#btnPdfAddMarker')).to_be_hidden()
        pin = reader.locator('#pdfViewport [data-pdf-marker-id]').first
        pin.tap()
        if not reader.locator('#workbookEditorClose').is_visible():
            pin.tap()
        expect(reader.locator('#workbookEditorStatus')).to_contain_text('Solo lectura')
        reader.locator('#workbookEditorAddress').fill('B2')
        reader.locator('#workbookEditorGo').click()
        expect(reader.locator('#workbookEditorFormula')).to_have_value('Revisado desde PDF')
        assert reader.locator('#workbookEditorFormula').get_attribute('readonly') is not None
        print('PASS: saved PDF reopens for another account with read-only workbook access', flush=True)

        with closing(sqlite3.connect(directory / 'test.sqlite3')) as database:
            reference, = database.execute(
                'SELECT content FROM mobileApp_workbookdocument WHERE id = ?', (plan['workbook']['id'],),
            ).fetchone()
        media = (directory / 'media').resolve()
        missing_workbook = (media / reference).resolve()
        assert missing_workbook.is_relative_to(media)
        missing_workbook.unlink()
        reader.locator('#workbookEditorClose').click()
        reader.locator('#btnPdfSaved').click()
        reader.locator('#savedPlansContainer .saved-plan-row > button').filter(has_text=plan['name']).click()
        expect(reader.locator('#pdfViewport canvas').first).to_be_visible()
        expect(reader.locator('#pdfStatus')).to_contain_text('El Excel de este plano no está disponible')
        assert not errors, errors
        print('PASS: missing workbook shows an explanation and keeps the original PDF accessible', flush=True)
        browser.close()


def main():
    artifacts = ROOT / '.test-artifacts'
    artifacts.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=artifacts, prefix='pdf-browser-', ignore_cleanup_errors=os.name == 'nt') as temporary:
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        environment = os.environ.copy()
        environment.update({
            'PDF_BROWSER_TEST_DIR': temporary, 'PDF_BROWSER_TEST_PORT': str(port),
            'XDG_CACHE_HOME': str(artifacts / 'cache'), 'PYTHONUNBUFFERED': '1',
        })
        with (artifacts / 'pdf-browser-server.log').open('w', encoding='utf-8') as output:
            server = subprocess.Popen(
                [sys.executable, __file__, '--serve'], cwd=ROOT, env=environment,
                stdout=output, stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
            )
            try:
                url = f'http://127.0.0.1:{port}/'
                for _ in range(100):
                    if server.poll() is not None:
                        raise RuntimeError('Test server failed; see .test-artifacts/pdf-browser-server.log')
                    try:
                        with urlopen(url, timeout=1):
                            break
                    except OSError:
                        time.sleep(.1)
                else:
                    raise RuntimeError('Test server did not start.')
                run_checks(url, Path(temporary))
            finally:
                server.terminate()
                server.wait(timeout=10)


if __name__ == '__main__':
    if '--serve' in sys.argv:
        serve()
    else:
        main()
