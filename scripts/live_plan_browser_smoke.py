"""Opt-in auto-save & real-time collaboration across two Chrome sessions (PDF and DXF)."""
import os
from pathlib import Path
import re
import sys
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import plan_collaboration_browser_smoke as harness
from scripts.browser_smoke import login
from scripts.generate_demo import generate
from scripts.generate_pdf_demo import generate as generate_pdf
from playwright.sync_api import expect, sync_playwright


def save_dxf_fixture(directory):
    os.environ.update(DJANGO_SETTINGS_MODULE='proyectomobile.settings', APP_SHARED_ACCOUNTS='0', PLANOS_CLOUD_MODE='0')
    from django.conf import settings
    settings.DATABASES['default']['NAME'] = directory / 'test.sqlite3'
    settings.MEDIA_ROOT = directory / 'media'
    import django
    django.setup()
    from django.contrib.auth import get_user_model
    from django.core.files.uploadedfile import SimpleUploadedFile
    from django.db import connections
    from django.test import Client
    from mobileApp.tests import plan_fixture

    try:
        client = Client()
        client.force_login(get_user_model().objects.get(username='admin'))
        upload = SimpleUploadedFile('motores_demo.dxf', (directory / 'motores_demo.dxf').read_bytes())
        plan = plan_fixture(client, 'dxf', upload).json()
        saved = client.post(plan['save_project_url'], {}, content_type='application/json')
        assert saved.status_code == 200, saved.content
    finally:
        connections.close_all()


def check(url, directory):
    generate(directory)
    generate_pdf(directory)
    save_dxf_fixture(directory)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel='chrome', headless=True)
        owner_context, worker_context = browser.new_context(), browser.new_context()
        owner, worker = owner_context.new_page(), worker_context.new_page()
        errors = []
        post = """async ([url, data]) => {
            const r = await fetch(url, {method:'POST', headers:{'X-CSRFToken':csrfToken(),
                'Content-Type':'application/json'},body:JSON.stringify(data)});
            const value = await r.json();
            if (!r.ok) throw Error(JSON.stringify(value));
            return value;
        }"""
        try:
            for page, account in [(owner, '22222222-2'), (worker, '11111111-1')]:
                page.on('pageerror', lambda exc: errors.append(str(exc)))
                page.goto(url)
                login(page, account, open_import=False)
                page.wait_for_function('appState.user && window.projectWorkspace')

            # 1. PDF defaults to auto_save=False with manual Save button & update modal preserved.
            owner.locator('#btnGoToPdfSection').click()
            owner.locator('#pdfFileInput').set_input_files(directory / 'plano_pdf_configurable.pdf')
            owner.wait_for_function('projectWorkspace.active?.kind === "pdf" && !projectWorkspace.active.isBusy()')
            expect(owner.locator('#btnPdfSavePlan')).to_be_visible()
            expect(owner.locator('#pdfAutoSaveWrap')).to_be_visible()
            expect(owner.locator('#pdfAutoSaveToggle')).not_to_be_checked()
            owner.locator('#btnPdfSavePlan').click()
            owner.wait_for_function('projectWorkspace.active.plan.saved_at && !projectWorkspace.active.plan._projectDirty')
            expect(owner.locator('#planUpdateDialog')).to_be_hidden()

            plan = owner.evaluate('projectWorkspace.active.plan')
            worker_id = worker.evaluate('appState.user.id')
            owner.evaluate(post, [plan['permissions_url'], {'grants': [{'user_id': worker_id, 'level': 'full'}]}])

            # Confirm manual mode can still trigger #planUpdateDialog when stale, while worker never sees auto-save toggle.
            worker.evaluate('async url => pdfWorkflow.open(await (await fetch(url)).json())', plan['published_detail_url'])
            worker.wait_for_function('projectWorkspace.active?.kind === "pdf" && !projectWorkspace.active.isBusy()')
            expect(worker.locator('#pdfAutoSaveWrap')).to_be_hidden()
            expect(worker.locator('#btnPdfSavePlan')).to_be_visible()
            worker.evaluate("""async () => {
                const copy = {...projectWorkspace.active.plan, project_version: '1999-01-01T00:00:00Z'};
                const promise = planVersions.beforeOpen(copy);
                window.__staleCheck = promise;
            }""")
            expect(worker.locator('#planUpdateDialog')).to_be_visible()
            worker.locator('#btnCancelStalePlan').click()
            expect(worker.locator('#planUpdateDialog')).to_be_hidden()
            worker.evaluate('() => window.__staleCheck')

            # 2. Owner enables Auto guardado -> Save button disappears; Update modal bypassed.
            owner.locator('#pdfAutoSaveToggle').check()
            owner.wait_for_function('projectWorkspace.active.plan.auto_save === true && !projectWorkspace.active.plan.is_draft')
            plan = owner.evaluate('projectWorkspace.active.plan')
            expect(owner.locator('#pdfAutoSaveToggle')).to_be_checked()
            expect(owner.locator('#btnPdfSavePlan')).to_be_hidden()
            expect(owner.locator('#fullscreenSavePlan')).to_be_hidden()

            # Stale beforeOpen returns latest silently without #planUpdateDialog when auto_save=True.
            silent = worker.evaluate("""async url => {
                const fresh = await (await fetch(url)).json();
                const copy = {...fresh, project_version: '1999-01-01T00:00:00Z'};
                const opened = await planVersions.beforeOpen(copy);
                return { visible: !document.getElementById('planUpdateDialog').hidden, auto_save: opened.auto_save };
            }""", plan['published_detail_url'])
            assert not silent['visible'] and silent['auto_save'], silent

            # Worker opens the live plan cleanly.
            worker.evaluate('async url => pdfWorkflow.open(await (await fetch(url)).json())', plan['published_detail_url'])
            worker.wait_for_function('projectWorkspace.active?.plan.auto_save === true && !projectWorkspace.active.plan.is_draft')
            expect(worker.locator('#btnPdfSavePlan')).to_be_hidden()

            # 3. Live real-time sync between two devices: create button, move button, edit details, sector, rename, workbook cell.
            owner.locator('#btnPdfFullscreen').click()
            expect(owner.locator('#fullscreenSavePlan')).to_be_hidden()
            owner.locator('#btnPlanFullscreenMenu').click()
            expect(owner.locator('#fullscreenSaveMenu')).to_be_hidden()
            expect(owner.locator('#fullscreenAutoSave')).to_be_visible()
            expect(owner.locator('#fullscreenAutoSave')).to_have_attribute('aria-pressed', 'true')
            owner.locator('[data-project-action="add"]').click()
            owner.locator('#newButtonCategory').select_option(label='Motores')
            owner.locator('#btnConfirmNewButton').click()
            owner.wait_for_function('projectWorkspace.active.viewer.placing')
            owner.locator('#pdfViewport .pdf-plan-page').click(position={'x': 75, 'y': 90})
            worker.wait_for_function('projectWorkspace.active.plan.markers.length === 1')

            button = worker.evaluate('projectWorkspace.active.plan.markers[0]')
            worker.evaluate(post, [button['update_url'], {'x': 0.42, 'y': 0.48}])
            owner.wait_for_function('Math.abs(projectWorkspace.active.plan.markers[0].x - 0.42) < 0.001')

            owner.evaluate(post, [button['details_url'], {'name': 'Bomba Live', 'color': '#ef4444'}])
            worker.wait_for_function("projectWorkspace.active.plan.markers[0]?.label === 'Bomba Live'")

            sector = {'id': str(uuid4()), 'name': 'Sector Vivo', 'shape': 'rectangle', 'color': '#22c55e',
                      'page': 1, 'x': 400, 'y': 300, 'width': 180, 'height': 120, 'rotation': 0}
            owner.evaluate(post, [plan['sectors_url'], {'action': 'save', 'sector': sector, 'previous': None}])
            worker.wait_for_function("projectWorkspace.active.plan.sectors.some(s => s.name === 'Sector Vivo')")

            owner.evaluate(post, [plan['update_url'], {'name': 'Plano en Vivo'}])
            worker.wait_for_function("projectWorkspace.active.plan.name === 'Plano en Vivo'")

            worker.evaluate('async () => workbookEditor.open(projectWorkspace.active.plan.markers[0].workbook)')
            worker.wait_for_function('workbookEditor.visible && workbookEditor.tiles.size > 0 && !workbookEditor.busy')
            owner.evaluate('async () => workbookEditor.open(projectWorkspace.active.plan.markers[0].workbook)')
            owner.wait_for_function('workbookEditor.visible && !workbookEditor.busy')
            owner.evaluate("() => workbookEditor.setPending(workbookEditor.sheet, 12, 1, 'Autoguardado')")
            owner.wait_for_function('!workbookEditor.busy && workbookEditor.pending.size === 0')
            worker.wait_for_function("""() => {
                for (const tile of workbookEditor.tiles.values()) {
                    if (tile.get('12:1')?.value === 'Autoguardado') return true;
                }
                return false;
            }""")
            worker.locator('#workbookEditorClose').click()
            owner.locator('#workbookEditorClose').click()

            # 4. Offline & 503 outage queueing and automatic upload on reconnect (plus offline temp button creation).
            worker_context.set_offline(True)
            worker.evaluate(post, [button['update_url'], {'x': 0.66, 'y': 0.55}])
            worker.evaluate(post, [plan['markers_url'], {'page': 1, 'x': 0.25, 'y': 0.25}])
            worker.wait_for_function('async () => (await relOffline.state()).count === 2')
            worker_context.set_offline(False)
            worker.wait_for_function('async () => (await relOffline.state()).count === 0')
            owner.wait_for_function('projectWorkspace.active.plan.markers.length === 2 && Math.abs(projectWorkspace.active.plan.markers[0].x - 0.66) < 0.001')

            # 503 differs from browser offline; survives reload and replays automatically.
            worker.route('**/api/pdf/markers/*/', lambda route: route.fulfill(status=503, body='Unavailable'))
            worker.evaluate(post, [button['update_url'], {'x': 0.72}])
            worker.wait_for_function('async () => (await relOffline.state()).count === 1')
            worker.unroute('**/api/pdf/markers/*/')
            worker.reload()
            worker.wait_for_function('appState.user && window.relOffline')
            worker.wait_for_function('async () => (await relOffline.state()).count === 0')
            owner.wait_for_function('Math.abs(projectWorkspace.active.plan.markers[0].x - 0.72) < 0.001')

            # Deleting a button updates the other viewer live without reloading.
            worker.evaluate('async url => pdfWorkflow.open(await (await fetch(url)).json())', plan['published_detail_url'])
            worker.wait_for_function('projectWorkspace.active?.plan.markers.length === 2')
            second_btn = owner.evaluate('projectWorkspace.active.plan.markers[1]')
            owner.evaluate(post, [second_btn['delete_url'], {}])
            worker.wait_for_function('projectWorkspace.active?.plan.markers.length === 1')

            # 5. Disabling Auto guardado restores manual Save button & manual mode.
            owner.locator('#btnExitPlanFullscreen').click()
            owner.locator('#pdfAutoSaveToggle').uncheck()
            owner.wait_for_function('projectWorkspace.active.plan.auto_save === false && projectWorkspace.active.plan.is_draft')
            expect(owner.locator('#btnPdfSavePlan')).to_be_visible()
            worker.wait_for_function('projectWorkspace.active?.plan.auto_save === false')
            expect(worker.locator('#btnPdfSavePlan')).to_be_visible()

            # 6. DXF opt-in toggle & live movement check.
            owner.locator('#btnPdfBack').click()
            owner.locator('#btnSavedPlans').click()
            owner.locator('#savedPlansContainer').get_by_role('button', name=re.compile('motores_demo')).click()
            owner.wait_for_function('projectWorkspace.active?.kind === "dxf" && !projectWorkspace.active.isBusy()')
            expect(owner.locator('#btnCadSavePlan')).to_be_visible()
            expect(owner.locator('#cadAutoSaveToggle')).not_to_be_checked()
            owner.locator('#cadAutoSaveToggle').check()
            owner.wait_for_function('projectWorkspace.active.plan.auto_save === true && !projectWorkspace.active.plan.is_draft')
            expect(owner.locator('#btnCadSavePlan')).to_be_hidden()
            cad = owner.evaluate('projectWorkspace.active.plan')
            owner.evaluate(post, [cad['permissions_url'], {'grants': [{'user_id': worker_id, 'level': 'full'}]}])
            worker.evaluate('switchView(viewMainMenu)')
            worker.evaluate('async url => planWorkflow.open(await (await fetch(url)).json())', cad['published_detail_url'])
            worker.wait_for_function('projectWorkspace.active?.kind === "dxf" && projectWorkspace.active.plan.auto_save === true')
            motor = worker.evaluate('projectWorkspace.active.plan.motors[0]')
            new_x = motor['svg_x'] + 25
            worker.evaluate(post, [motor['move_url'], {'svg_x': new_x, 'svg_y': motor['svg_y']}])
            owner.wait_for_function(f'Math.abs(projectWorkspace.active.plan.motors[0].svg_x - {new_x}) < 0.01')
            owner.locator('#cadAutoSaveToggle').uncheck()
            owner.wait_for_function('projectWorkspace.active.plan.auto_save === false && projectWorkspace.active.plan.is_draft')
            expect(owner.locator('#btnCadSavePlan')).to_be_visible()

            assert not errors, errors
            print('PASS: opt-in auto-save toggle, live real-time sync, offline/503 replay, and manual modal preserved for PDF & DXF')
        finally:
            browser.close()


if __name__ == '__main__':
    harness.check = check
    harness.main()
