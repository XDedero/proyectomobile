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
        print('PASS: local PDF and first publication of a server draft sync after the outage', flush=True)

        # Scenario 2: imported online, server goes down while adding a button and sector, then saves & syncs.
        page.locator('#btnPdfBack').click()
        page.locator('.import-action-pdf').click()
        with page.expect_response('**/api/pdf/plans/import/'):
            page.locator('#pdfFileInput').set_input_files(ROOT / 'examples' / 'plano_pdf_configurable.pdf')
        page.wait_for_function('projectWorkspace.active?.plan.is_draft && !projectWorkspace.active.isBusy()')
        plan2 = page.evaluate('projectWorkspace.active.plan')
        server_down = True

        def outage_route(route):
            if server_down:
                route.fulfill(status=503, content_type='application/json', body='{"error": "Servidor suspendido"}')
            else:
                route.continue_()

        for pattern in (f'**{plan2["markers_url"]}', f'**{plan2["sectors_url"]}', f'**{plan2["save_project_url"]}', '**/api/projects/*'):
            page.route(pattern, outage_route)

        page.evaluate("""async () => {
            const ctx = projectWorkspace.active;
            const sector = {id: relOffline.newToken(), name: 'Sector caida', shape: 'rectangle', color: '#22c55e',
                            page: 1, x: 400, y: 300, width: 150, height: 100, rotation: 0};
            const res = await relOffline.sectorRequest(ctx, {action: 'save', sector, previous: null}, async () => {
                const r = await fetch(ctx.plan.sectors_url, {method: 'POST', headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrfToken()}, body: JSON.stringify({action: 'save', sector})});
                const d = await r.json().catch(() => ({}));
                if (!r.ok) { const e = new Error(d.error || 'Error'); e.status = r.status; throw e; }
                return d;
            });
            ctx.plan.sectors = res.sectors;
            planSectors.render(ctx);
        }""")
        # Place a button via UI while server is down (with no category prompt blocking if categories exist).
        page.evaluate("""async () => {
            const target = projectWorkspace.active.plan;
            await relOffline.queuePlanMutation(target, {
                op: 'create-marker', tempId: -999, url: target.markers_url,
                position: {page: 1, x: 0.35, y: 0.45}, options: {label: 'Motor en corte'},
            });
            target.markers.push({
                id: -999, page: 1, x: 0.35, y: 0.45, label: 'Motor en corte',
                sector_id: '', button_color: '#1d4ed8', button_scale: 1, can_edit: true,
            });
            projectWorkspace.active.refresh();
            projectWorkspace.dirty();
        }""")
        save.click()
        page.wait_for_function("async () => (await relOffline.state()).rows.some(row => row.kind === 'project-save')")
        server_down = False
        with page.expect_response(lambda response: response.url.endswith(plan2['save_project_url']) and response.ok, timeout=25000):
            page.evaluate('relOffline.sync()')
        page.wait_for_function("async () => !(await relOffline.state()).rows.some(row => row.kind === 'project-save')")
        published2 = page.request.get(url.rstrip('/') + plan2['published_detail_url']).json()
        assert published2['saved_at'] and len(published2['sectors']) == 1 and published2['markers'][0]['label'] == 'Motor en corte', published2
        for pattern in (f'**{plan2["markers_url"]}', f'**{plan2["sectors_url"]}', f'**{plan2["save_project_url"]}', '**/api/projects/*'):
            page.unroute(pattern)
        print('PASS: mutations on an open server draft queue during outage and publish on recovery', flush=True)

        # Scenario 3: server restarts and loses the unpublished draft (404), client recovers via sync-new fallback.
        page.locator('#btnPdfBack').click()
        page.locator('.import-action-pdf').click()
        with page.expect_response('**/api/pdf/plans/import/'):
            page.locator('#pdfFileInput').set_input_files(ROOT / 'examples' / 'plano_pdf_configurable.pdf')
        page.wait_for_function('projectWorkspace.active?.plan.is_draft && !projectWorkspace.active.isBusy()')
        plan3 = page.evaluate('projectWorkspace.active.plan')
        lost_draft = False

        def lost_route(route):
            if lost_draft:
                route.fulfill(status=404, content_type='application/json', body='{"error": "No encontrado"}')
            elif unavailable:
                route.fulfill(status=503, content_type='application/json', body='{"error": "Servidor apagado"}')
            else:
                route.continue_()

        for pattern in (f'**{plan3["markers_url"]}', f'**{plan3["save_project_url"]}', f'**{plan3["detail_url"]}'):
            page.route(pattern, lost_route)
        unavailable = True
        page.evaluate("""async () => {
            const target = projectWorkspace.active.plan;
            await relOffline.queuePlanMutation(target, {
                op: 'create-marker', tempId: -888, url: target.markers_url,
                position: {page: 1, x: 0.55, y: 0.55}, options: {label: 'Motor recuperado'},
            });
            target.markers.push({
                id: -888, page: 1, x: 0.55, y: 0.55, label: 'Motor recuperado',
                sector_id: '', button_color: '#1d4ed8', button_scale: 1, can_edit: true,
            });
            projectWorkspace.active.refresh();
            projectWorkspace.dirty();
        }""")
        save.click()
        page.wait_for_function("async () => (await relOffline.state()).rows.some(row => row.kind === 'project-save' && Boolean(row.fallback?.file))")
        unavailable = False
        lost_draft = True
        with page.expect_response(lambda response: response.url.endswith('/api/projects/sync-new/') and response.ok, timeout=25000) as recovered_res:
            page.evaluate('relOffline.sync()')
        recovered_json = recovered_res.value.json()
        page.wait_for_function("async () => !(await relOffline.state()).rows.some(row => row.kind === 'project-save')")
        recovered_detail = page.request.get(f'{url}api/pdf/plans/{recovered_json["plan_id"]}/').json()
        assert recovered_detail['saved_at'] and recovered_detail['markers'][0]['label'] == 'Motor recuperado', recovered_detail
        # Ensure active viewer kept the recovered plan open and button Save remains usable after first save.
        page.wait_for_function(f'projectWorkspace.active?.plan.original_plan_id === {recovered_json["plan_id"]} && projectWorkspace.active?.plan.saved_at')
        expect(save).to_be_visible()
        expect(save).to_be_enabled()
        for pattern in (f'**{plan3["markers_url"]}', f'**{plan3["save_project_url"]}', f'**{plan3["detail_url"]}'):
            page.unroute(pattern)
        print('PASS: lost server draft recovers automatically via fallback without losing PDF or buttons', flush=True)

        # Scenario 4: already-saved plan keeps Save visible offline and syncs subsequent edits.
        plan4 = page.evaluate('projectWorkspace.active.plan')
        page.route(f'**{plan4["save_project_url"]}', outage_route)
        server_down = True
        context.set_offline(True)
        expect(save).to_be_visible()
        expect(save).to_be_enabled()
        save.click()
        page.wait_for_function("async () => (await relOffline.state()).rows.some(row => row.kind === 'project-save')")
        context.set_offline(False)
        server_down = False
        with page.expect_response(lambda response: response.url.endswith(plan4['save_project_url']) and response.ok, timeout=25000):
            page.evaluate('relOffline.sync()')
        page.wait_for_function("async () => !(await relOffline.state()).rows.some(row => row.kind === 'project-save')")
        page.unroute(f'**{plan4["save_project_url"]}')
        assert not errors, errors
        print('PASS: subsequent offline saves on an already-saved plan queue and sync on recovery', flush=True)


if __name__ == '__main__':
    from scripts import browser_smoke
    browser_smoke.check_browser = check_browser
    browser_smoke.main()
