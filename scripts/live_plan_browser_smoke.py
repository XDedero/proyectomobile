"""Mandatory auto-save & real-time collaboration across two Chrome sessions (PDF)."""
from datetime import date
from pathlib import Path
import sys
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import plan_collaboration_browser_smoke as harness
from scripts.browser_smoke import login
from scripts.generate_pdf_demo import generate as generate_pdf
from playwright.sync_api import expect, sync_playwright


def check(url, directory):
    generate_pdf(directory)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel='chrome', headless=True)
        owner_context, worker_context = browser.new_context(), browser.new_context()
        owner, worker = owner_context.new_page(), worker_context.new_page()
        errors = []
        post = """async ([url, data]) => {
            const r = await fetch(url, {method:'POST', headers:{'X-CSRFToken':csrfToken(),
                'Content-Type':'application/json'},body:JSON.stringify(data)});
            const value = await r.json().catch(() => ({}));
            if (!r.ok) { const e = Error(value.error || String(r.status)); e.status = r.status; throw e; }
            return value;
        }"""
        try:
            for page, account in [(owner, '22222222-2'), (worker, '11111111-1')]:
                page.on('pageerror', lambda exc: errors.append(str(exc)))
                page.goto(url)
                login(page, account, open_import=False)
                page.wait_for_function('appState.user && window.projectWorkspace')

            # 1. PDF defaults to mandatory auto_save=True; manual Save / toggle / outdated dialog / pwaSync do not exist.
            for forbidden in ('#btnPdfSavePlan', '#pdfAutoSaveWrap', '#planUpdateDialog', '#pwaSync'):
                expect(owner.locator(forbidden)).to_have_count(0)
            owner.locator('#btnGoToPdfSection').click()
            owner.locator('#pdfFileInput').set_input_files(directory / 'plano_pdf_configurable.pdf')
            owner.wait_for_function('projectWorkspace.active?.kind === "pdf" && projectWorkspace.active.plan.auto_save === true && !projectWorkspace.active.plan.is_draft && !projectWorkspace.active.isBusy()')

            plan = owner.evaluate('projectWorkspace.active.plan')
            assert plan['saved_at'], plan
            worker_id = worker.evaluate('appState.user.id')
            owner.evaluate(post, [plan['permissions_url'], {'grants': [{'user_id': worker_id, 'level': 'full'}]}])

            # 2. Stale version opens silently with latest data (never shows #planUpdateDialog).
            silent = worker.evaluate("""async url => {
                const fresh = await (await fetch(url)).json();
                const copy = {...fresh, project_version: '1999-01-01T00:00:00Z'};
                const opened = await planVersions.beforeOpen(copy);
                return { dialogExists: Boolean(document.getElementById('planUpdateDialog')), auto_save: opened.auto_save, id: opened.id };
            }""", plan['published_detail_url'])
            assert not silent['dialogExists'] and silent['auto_save'] and silent['id'] == plan['id'], silent

            # Worker opens the live plan cleanly.
            worker.evaluate('async url => pdfWorkflow.open(await (await fetch(url)).json())', plan['published_detail_url'])
            worker.wait_for_function('projectWorkspace.active?.plan.auto_save === true && !projectWorkspace.active.plan.is_draft')

            # 3. Live real-time sync between two devices: create button, move button, edit details + maintenance + defect, sector, rename, workbook cell.
            owner.locator('#btnPdfFullscreen').click()
            expect(owner.locator('#fullscreenSavePlan')).to_have_count(0)
            expect(owner.locator('#fullscreenAutoSave')).to_have_count(0)
            owner.locator('#btnPlanFullscreenMenu').click()
            expect(owner.locator('#fullscreenSaveMenu')).to_have_count(0)
            owner.locator('[data-project-action="add"]').click()
            owner.locator('#newButtonCategory').select_option(label='Motores')
            owner.locator('#btnConfirmNewButton').click()
            owner.wait_for_function('projectWorkspace.active.viewer.placing')
            owner.locator('#pdfViewport .pdf-plan-page').click(position={'x': 75, 'y': 90})
            worker.wait_for_function('projectWorkspace.active.plan.markers.length === 1')

            button = worker.evaluate('projectWorkspace.active.plan.markers[0]')
            worker.evaluate(post, [button['update_url'], {'x': 0.42, 'y': 0.48}])
            owner.wait_for_function('Math.abs(projectWorkspace.active.plan.markers[0].x - 0.42) < 0.001')

            today = date.today().isoformat()
            owner.evaluate(post, [button['details_url'], {
                'name': 'Bomba Live',
                'color': '#ef4444',
                'maintenance': {'last_date': today, 'interval': 15, 'unit': 'days'},
                'maintenance_defects': [{'key': 'Sello', 'value': 'Fuga leve', 'urgency': 5.0, 'recipient': ''}],
            }])
            worker.wait_for_function("projectWorkspace.active.plan.markers[0]?.label === 'Bomba Live' && projectWorkspace.active.plan.markers[0]?.has_maintenance_defects")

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

            # 4. Simulated HTTP 500 on details MUST NOT turn #pwaOpen offline/yellow or stack pending items.
            worker.route('**/buttons/pdf/*/details/', lambda route: route.fulfill(
                status=500, content_type='application/json', body='{"error": "Error simulado DB"}',
            ))
            status_code = worker.evaluate("""async ([detailsUrl]) => {
                const r = await fetch(detailsUrl, {method:'POST', headers:{'X-CSRFToken':csrfToken(), 'Content-Type':'application/json'}, body:JSON.stringify({name:'X'})});
                return r.status;
            }""", [button['details_url']])
            assert status_code == 500, status_code
            assert worker.evaluate('async () => !relOffline.offline && (await relOffline.state()).count === 0')
            expect(worker.locator('#pwaOpen')).not_to_have_class('pwa-launch is-offline')
            worker.unroute('**/buttons/pdf/*/details/')

            # Reconnecting after offline automatically pulls newer cloud/server edits.
            worker_context.set_offline(True)
            worker.wait_for_function('relOffline.offline === true')
            owner.evaluate(post, [plan['markers_url'], {'page': 1, 'x': 0.25, 'y': 0.25, 'label': 'Agregado en nube'}])
            owner.wait_for_function('projectWorkspace.active.plan.markers.length === 2')
            worker_context.set_offline(False)
            worker.wait_for_function("projectWorkspace.active.plan.markers.length === 2 && projectWorkspace.active.plan.markers.some(m => m.label === 'Agregado en nube')")

            # Deleting a button updates the other viewer live without reloading.
            second_btn = owner.evaluate('projectWorkspace.active.plan.markers[1]')
            owner.evaluate(post, [second_btn['delete_url'], {}])
            worker.wait_for_function('projectWorkspace.active?.plan.markers.length === 1')

            # 5. Row replacement (cloud refresh old_pk -> new_pk) MUST NOT close worker's open plan or exit fullscreen.
            worker.locator('#btnPdfFullscreen').click()
            worker.wait_for_function('projectWorkspace.full === true')
            old_plan = worker.evaluate('projectWorkspace.active.plan')
            new_id = old_plan['id'] + 9000
            replaced_plan = {
                **old_plan,
                'id': new_id,
                'original_plan_id': new_id,
                'detail_url': f'/api/pdf/plans/{new_id}/',
                'published_detail_url': f'/api/pdf/plans/{new_id}/',
                'live_changes_url': f'/api/projects/pdf/{new_id}/changes/',
                'markers': [
                    *old_plan['markers'],
                    {**old_plan['markers'][0], 'id': 990001, 'label': 'Agregado tras reemplazo', 'x': 0.72, 'y': 0.32},
                ],
            }
            seen_changes_query = []
            def route_changes(route):
                url_str = route.request.url
                seen_changes_query.append(url_str)
                if f'/api/projects/pdf/{old_plan["id"]}/changes/' in url_str:
                    route.fulfill(status=404, content_type='application/json', body='{}')
                elif f'/api/projects/pdf/{new_id}/changes/' in url_str:
                    route.fulfill(status=204, body='')
                else:
                    route.continue_()

            def route_status(route):
                if 'status=1' in route.request.url and f'pdf={old_plan["id"]}' in route.request.url and 'pdf_key=' in route.request.url:
                    route.fulfill(status=200, content_type='application/json', body=__import__('json').dumps({
                        'plans': [], 'cached': [],
                        'availability': {'pdf': {
                            'id': old_plan['id'], 'exists': True, 'replaced_by': new_id,
                            'detail_url': f'/api/pdf/plans/{new_id}/',
                        }},
                    }))
                else:
                    route.continue_()

            def route_detail(route):
                route.fulfill(status=200, content_type='application/json', body=__import__('json').dumps(replaced_plan))

            worker.route('**/api/projects/pdf/*/changes/*', route_changes)
            worker.route('**/api/projects/?*', route_status)
            worker.route(f'**/api/pdf/plans/{new_id}/', route_detail)
            worker.wait_for_function(
                f"projectWorkspace.active?.plan.id === {new_id} && projectWorkspace.full === true"
                " && !document.getElementById('pdfPlanSection').hidden"
                " && projectWorkspace.active.plan.markers.some(m => m.label === 'Agregado tras reemplazo')",
                timeout=10000,
            )
            assert any('cloud_key=' in q for q in seen_changes_query), seen_changes_query
            worker.unroute('**/api/projects/pdf/*/changes/*', route_changes)
            worker.unroute('**/api/projects/?*', route_status)
            worker.unroute(f'**/api/pdf/plans/{new_id}/', route_detail)

            # Restore real plan pointer for genuine deletion check.
            worker.evaluate("""async url => {
                const fresh = await (await fetch(url)).json();
                Object.assign(projectWorkspace.active.plan, fresh);
                projectWorkspace.active.refresh();
            }""", old_plan['published_detail_url'])
            worker.locator('#btnExitPlanFullscreen').click()
            owner.locator('#btnExitPlanFullscreen').click()

            # Genuine deletion closes worker's open plan cleanly.
            owner.evaluate(post, [plan['delete_url'], {}])
            worker.wait_for_function("document.getElementById('pdfPlanSection').hidden && !projectWorkspace.active", timeout=10000)

            assert not errors, errors
            print('PASS: mandatory auto-save, real-time sync, cloud replacement recovery, genuine delete, and reconnect cloud sync')
        finally:
            browser.close()


if __name__ == '__main__':
    harness.check = check
    harness.main()
