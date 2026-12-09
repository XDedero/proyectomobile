"""A new PDF survives a database outage and is published when the API recovers."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def check_browser(url, directory):
    from playwright.sync_api import expect, sync_playwright
    from scripts.browser_smoke import login

    with sync_playwright() as playwright, playwright.chromium.launch(channel='chrome', headless=True) as browser:
        context = browser.new_context(service_workers='block', viewport={'width': 1280, 'height': 1000})
        page = context.new_page()
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        unavailable = True

        def intercept(route):
            if unavailable:
                route.fulfill(status=500, body='Database unavailable')
            else:
                route.continue_()

        page.goto(url)
        login(page, open_import=False)
        for endpoint in ('**/api/pdf/plans/import/', '**/api/projects/sync-new/', '**/api/auth/session/'):
            page.route(endpoint, intercept)
        page.locator('.import-action-pdf').click()
        page.locator('#pdfFileInput').set_input_files(ROOT / 'examples' / 'plano_pdf_configurable.pdf')
        editor = page.locator('.offline-project-editor')
        expect(editor.locator('.pdf-plan-canvas').first).to_be_visible()
        editor.locator('[name="add"]').click()
        box = editor.locator('.pdf-plan-page').bounding_box()

        def draw(fraction):
            page.mouse.click(box['x'] + box['width'] * fraction, box['y'] + box['height'] * fraction)

        draw(.4)
        expect(editor.locator('.pdf-plan-marker')).to_have_count(1)
        label = editor.locator('[name="label"]')
        label.fill('Motor local')
        label.press('Tab')
        expect(editor.locator('[name="marker"]')).to_contain_text('Motor local')
        editor.locator('[name="sector"]').click()
        draw(.24)
        draw(.55)
        expect(editor.locator('.offline-project-sector')).to_have_count(1)
        editor.locator('[name="listing"]').set_input_files(ROOT / 'examples' / 'equipos_pdf.xlsx')
        expect(editor.locator('[data-file="listing"]')).to_have_text('equipos_pdf.xlsx')

        editor.locator('[name="close"]').click()
        page.reload()
        page.wait_for_function("async () => appState.user && (await relOffline.state()).rows.some(row => row.editing)")
        page.locator('#pwaOpen').click()
        page.get_by_role('button', name='Abrir borrador').click()
        expect(editor.locator('.pdf-plan-marker')).to_have_count(1)
        expect(editor.locator('.offline-project-sector')).to_have_count(1)
        expect(editor.locator('[data-file="listing"]')).to_have_text('equipos_pdf.xlsx')
        editor.locator('[name="name"]').fill('Plano de terreno')
        editor.locator('[name="save"]').click()
        expect(page.locator('#pwaProjects')).to_contain_text('Pendiente de sincronizar')

        page.reload()
        page.wait_for_function("async () => (await relOffline.state()).rows.some(row => row.kind === 'project' && !row.editing)")
        unavailable = False
        with page.expect_response(lambda response: response.url.endswith('/api/projects/sync-new/') and response.ok, timeout=25000) as synced:
            pass
        result = synced.value.json()
        assert result['kind'] == 'pdf', result
        page.wait_for_function("async () => !(await relOffline.state()).rows.some(row => row.kind === 'project')")
        detail = page.request.get(f'{url}api/pdf/plans/{result["plan_id"]}/').json()
        assert detail['saved_at'] and detail['markers'][0]['label'] == 'Motor local', detail
        assert detail['name'] == 'Plano de terreno', detail
        assert len(detail['sectors']) == 1 and detail['listings'], detail

        page.locator('.import-action-pdf').click()
        with page.expect_response('**/api/pdf/plans/import/'):
            page.locator('#pdfFileInput').set_input_files(ROOT / 'examples' / 'plano_pdf_configurable.pdf')
        save = page.locator('#btnPdfSavePlan')
        page.wait_for_function('projectWorkspace.active?.plan.is_draft && !projectWorkspace.active.isBusy()')
        expect(save).to_be_visible()
        expect(save).to_be_enabled()
        plan = page.evaluate('projectWorkspace.active.plan')
        page.route(f'**{plan["save_project_url"]}', intercept)
        unavailable = True
        save.click()
        page.wait_for_function("async () => (await relOffline.state()).rows.some(row => row.kind === 'project-save')")
        unavailable = False
        with page.expect_response(lambda response: response.url.endswith(plan['save_project_url']) and response.ok, timeout=25000):
            pass
        published = page.request.get(url.rstrip('/') + plan['published_detail_url']).json()
        assert published['saved_at'], published
        assert not errors, errors
        print('PASS: local PDF and first publication of a server draft sync after the outage', flush=True)


if __name__ == '__main__':
    from scripts import browser_smoke
    browser_smoke.check_browser = check_browser
    browser_smoke.main()
