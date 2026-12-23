"""Real Chrome E2E verification for:
1. Only primary administrator sees delete plan buttons by default (normal admin & worker do not).
2. Normal admin does not see #userCanDeletePlans in /administracion/.
3. Primary admin grants #userCanDeletePlans -> normal admin sees delete buttons, sees permanent-delete
   confirmation text, permanently deletes plan (zero DB rows remain), and re-imports exported .planproj cleanly.
4. Notification inbox expires >24h general notices, keeps >24h overdue & defect notices, shows no app update
   notices, and "Confirmar desperfecto" removes the defect from the inbox.
"""
from datetime import date, timedelta
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from urllib.request import urlopen
from uuid import uuid4

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PRIMARY_RUT = '12345678-5'
ADMIN_RUT = '11111111-1'
WORKER_RUT = '22222222-2'
PASSWORD = 'Test-password!'


def _setup_django(directory):
    os.environ.update(
        DJANGO_SETTINGS_MODULE='proyectomobile.settings',
        APP_SHARED_ACCOUNTS='0',
        PLANOS_CLOUD_MODE='0',
    )
    from django.conf import settings
    settings.DATABASES['default']['NAME'] = Path(directory) / 'test.sqlite3'
    settings.MEDIA_ROOT = Path(directory) / 'media'
    import django
    django.setup()


def serve():
    directory = Path(os.environ['DP_BROWSER_DIR'])
    _setup_django(directory)
    from django.core.management import call_command
    call_command('migrate', verbosity=0)
    from django.contrib.auth import get_user_model
    from django.utils import timezone
    from mobileApp.models import ButtonCategory, MaintenanceNotification, PdfMarker, PdfPlan, UserProfile

    ButtonCategory.objects.filter(name='Motores').update(maintenance_required=False)
    User = get_user_model()
    primary = User.objects.create_superuser('primary_dp', first_name='Carlos', last_name='Principal', password=PASSWORD)
    regular = User.objects.create_superuser('regular_dp', first_name='Ana', last_name='Admin', password=PASSWORD)
    worker = User.objects.create_user('worker_dp', first_name='Luis', last_name='Operario', password=PASSWORD)
    UserProfile.objects.create(user=primary, rut=PRIMARY_RUT, role='administrator', is_primary_administrator=True)
    UserProfile.objects.create(user=regular, rut=ADMIN_RUT, role='administrator')
    UserProfile.objects.create(user=worker, rut=WORKER_RUT, role='worker')

    old_time = timezone.now() - timedelta(hours=25)
    today = timezone.localdate()
    MaintenanceNotification.objects.create(
        kind=MaintenanceNotification.Kind.GENERAL,
        recipient=primary, day=today, title='Anuncio vencido', message='Debe desaparecer',
        created_at=old_time,
    )
    MaintenanceNotification.objects.create(
        kind=MaintenanceNotification.Kind.UPDATE,
        recipient=primary, day=today, sender_name='planimetry cl', message='No debe aparecer',
    )
    dummy_plan = PdfPlan.objects.create(name='Plano Alertas', size=0, owner_username=primary.username, imported_by=primary)
    mkey = uuid4()
    PdfMarker.objects.create(
        plan=dummy_plan, label='Bomba Alerta', page=1, x=0.5, y=0.5, maintenance_key=mkey,
        last_maintenance=date.today() - timedelta(days=10), next_maintenance=date.today() - timedelta(days=1),
        maintenance_responsibles=[primary.username], maintenance_supervisors=[primary.username],
    )
    MaintenanceNotification.objects.create(
        kind=MaintenanceNotification.Kind.ALERT,
        recipient=primary, responsible=primary, responsible_name='Carlos Principal',
        maintenance_key=mkey, last_maintenance=date.today() - timedelta(days=10),
        due_date=date.today() - timedelta(days=1), day=today,
        plan_name=dummy_plan.name, button_name='Bomba Alerta', created_at=old_time,
    )
    MaintenanceNotification.objects.create(
        kind=MaintenanceNotification.Kind.DEFECT,
        recipient=primary, day=today, maintenance_key=uuid4(), title='Sello',
        sender_name='Luis Operario', plan_name=dummy_plan.name, button_name='Bomba Alerta',
        message='Urgencia 9/10 · Sello · Bomba Alerta', description='Fuga persistente',
        created_at=old_time,
    )
    call_command('runserver', '127.0.0.1:' + os.environ['DP_BROWSER_PORT'], use_reloader=False)


def _login(page, rut):
    page.wait_for_function('appState.authReady')
    if page.locator('#loginForm').is_visible():
        page.locator('#usernameInput').fill(rut)
        page.locator('#passwordInput').fill(PASSWORD)
        page.locator('#loginForm button[type=submit]').click()
    page.wait_for_function('appState.user && window.projectWorkspace')


def check_browser(url, directory):
    from playwright.sync_api import expect, sync_playwright
    from scripts.generate_pdf_demo import generate as generate_pdf

    generate_pdf(directory)
    errors = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel='chrome', headless=True)
        try:
            primary_ctx = browser.new_context(viewport={'width': 1280, 'height': 900})
            regular_ctx = browser.new_context(viewport={'width': 1280, 'height': 900})
            worker_ctx = browser.new_context(viewport={'width': 1280, 'height': 900})
            primary, regular, worker = primary_ctx.new_page(), regular_ctx.new_page(), worker_ctx.new_page()
            for page in (primary, regular, worker):
                page.on('pageerror', lambda exc: errors.append(str(exc)))
                page.route('**/api/projects/cloud/*', lambda route: route.fulfill(
                    status=503,
                    content_type='application/json',
                    body='{"error": "Prueba local sin nube."}',
                ))
                page.goto(url)

            _login(primary, PRIMARY_RUT)
            _login(regular, ADMIN_RUT)
            _login(worker, WORKER_RUT)

            # Import a real PDF plan as Primary Admin.
            primary.locator('#btnGoToPdfSection').click()
            with primary.expect_response('**/api/pdf/plans/import/') as imp:
                primary.locator('#pdfFileInput').set_input_files(directory / 'plano_pdf_configurable.pdf')
            plan = imp.value.json()
            primary.wait_for_function(f'projectWorkspace.active?.plan.id === {plan["id"]} && !projectWorkspace.active.isBusy()')

            # Export .planproj before deletion so we verify clean re-import in the browser.
            exported_path = directory / 'exportado.planproj'
            with primary.expect_download() as dl:
                primary.locator('#btnPdfExportProject').click()
            dl.value.save_as(exported_path)

            # Primary Admin sees delete buttons in normal view, fullscreen, and saved plans modal.
            expect(primary.locator('#btnDeletePdfPlan')).to_be_visible()
            primary.locator('#btnPdfFullscreen').click()
            expect(primary.locator('#fullscreenDeletePlan')).to_be_visible()
            primary.locator('#btnExitPlanFullscreen').click()
            primary.locator('#btnPdfSaved').click()
            expect(primary.locator(f'#savedPlansContainer [data-delete-plan="{plan["id"]}"]')).to_be_visible()
            primary.locator('#modalSavedPlans .btn-close').click()

            # Regular Admin and Worker do NOT see delete plan buttons anywhere.
            for page, label in ((regular, 'regular admin'), (worker, 'worker')):
                page.evaluate('async url => pdfWorkflow.open(await (await fetch(url)).json())', plan['published_detail_url'])
                page.wait_for_function(f'projectWorkspace.active?.plan.id === {plan["id"]}')
                expect(page.locator('#btnDeletePdfPlan')).to_be_hidden()
                page.locator('#btnPdfFullscreen').click()
                expect(page.locator('#fullscreenDeletePlan')).to_be_hidden()
                page.locator('#btnExitPlanFullscreen').click()
                page.locator('#btnPdfSaved').click()
                expect(page.locator('#savedPlansContainer [data-delete-plan]')).to_have_count(0)
                page.locator('#modalSavedPlans .btn-close').click()
                print(f'PASS: {label} sees no delete buttons by default', flush=True)

            # Regular Admin on /administracion/ does NOT see #userDeletePlansGroup.
            regular.goto(url + 'administracion/')
            regular.locator('#userRows button', has_text='Editar').first.click()
            expect(regular.locator('#userDeletePlansGroup')).to_be_hidden()

            # Primary Admin grants #userCanDeletePlans to Regular Admin.
            primary.goto(url + 'administracion/')
            primary.locator('#userSearch').fill('Ana Admin')
            primary.locator('#userRows button', has_text='Editar').first.click()
            expect(primary.locator('#userDeletePlansGroup')).to_be_visible()
            expect(primary.locator('#userCanDeletePlans')).not_to_be_checked()
            primary.locator('#userCanDeletePlans').check()
            primary.locator('#saveUser').click()
            expect(primary.locator('#managementStatus')).to_contain_text('Usuario actualizado')
            expect(primary.locator('#userRows')).to_contain_text('Puede eliminar planos')

            # Regular Admin returns to main view, opens plan, sees delete button, and permanently deletes it.
            regular.goto(url)
            regular.wait_for_function('appState.user && window.projectWorkspace')
            regular.evaluate('async url => pdfWorkflow.open(await (await fetch(url)).json())', plan['published_detail_url'])
            regular.wait_for_function(f'projectWorkspace.active?.plan.id === {plan["id"]}')
            expect(regular.locator('#btnDeletePdfPlan')).to_be_visible()
            regular.locator('#btnDeletePdfPlan').click()
            confirm_dialog = regular.locator('dialog.app-confirm--plan-delete')
            expect(confirm_dialog).to_be_visible()
            expect(confirm_dialog).to_contain_text('permanentemente')
            expect(confirm_dialog).not_to_contain_text('Papelera de la nube')
            with regular.expect_response(f'**{plan["delete_url"]}') as deleted_resp:
                confirm_dialog.locator('[value="accept"]').click()
            assert deleted_resp.value.status == 200
            regular.wait_for_function('!projectWorkspace.active')
            assert regular.request.get(url.rstrip('/') + plan['detail_url']).status == 404

            # Re-importing the previously exported .planproj works cleanly.
            with regular.expect_response('**/api/projects/import/') as reimport_resp:
                regular.locator('#projectFileInput').set_input_files(exported_path)
            assert reimport_resp.value.status == 201
            reimported = reimport_resp.value.json()['plan']
            assert reimported['cloud_key'] != plan['cloud_key']
            print('PASS: delegated delete permission, permanent delete, and .planproj re-import verified in Chrome', flush=True)

            # Verify notification inbox behavior as Primary Admin.
            primary.goto(url + 'notificaciones/')
            inbox = primary.locator('[data-inbox-list]')
            expect(inbox).not_to_contain_text('Anuncio vencido')
            expect(inbox).not_to_contain_text('No debe aparecer')
            expect(inbox).to_contain_text('Bomba Alerta')
            expect(inbox).to_contain_text('Fuga persistente')
            primary.locator('button', has_text='Confirmar desperfecto').click()
            expect(inbox).not_to_contain_text('Fuga persistente')
            print('PASS: 24h notification TTL, overdue/defect exemptions, defect confirmation, and no app-update notices verified', flush=True)

            assert not errors, errors
        finally:
            browser.close()


def main():
    artifacts = ROOT / '.test-artifacts'
    artifacts.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=artifacts, prefix='dp-browser-', ignore_cleanup_errors=os.name == 'nt') as tmp:
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        env = os.environ.copy()
        env.update({
            'DP_BROWSER_DIR': tmp,
            'DP_BROWSER_PORT': str(port),
            'XDG_CACHE_HOME': str(artifacts / 'cache'),
            'PYTHONUNBUFFERED': '1',
        })
        with (artifacts / 'dp-browser-server.log').open('w', encoding='utf-8') as log:
            server = subprocess.Popen(
                [sys.executable, __file__, '--serve'],
                cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
            )
            try:
                url = f'http://127.0.0.1:{port}/'
                for _ in range(100):
                    if server.poll() is not None:
                        raise RuntimeError('Test server failed; see .test-artifacts/dp-browser-server.log')
                    try:
                        with urlopen(url, timeout=1):
                            break
                    except OSError:
                        time.sleep(.1)
                else:
                    raise RuntimeError('Test server did not start.')
                check_browser(url, Path(tmp))
            finally:
                server.terminate()
                server.wait(timeout=10)


if __name__ == '__main__':
    if '--serve' in sys.argv:
        serve()
    else:
        main()
