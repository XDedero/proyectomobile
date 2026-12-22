"""PWA acceptance tests with real Chromium and isolated database/media."""
from pathlib import Path
import sys
from uuid import uuid4

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def check_browser(url, directory):
    from playwright.sync_api import sync_playwright, expect
    from scripts.browser_smoke import login
    from scripts.generate_pdf_demo import generate

    generate(directory)
    with sync_playwright() as playwright:
        browser = playwright.webkit.launch(headless=True) if '--webkit' in sys.argv else playwright.chromium.launch(channel='chrome', headless=True)
        context = browser.new_context(**playwright.devices['iPhone 13'])
        page = context.new_page()
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        try:
            page.goto(url)
            login(page, 'empleado', open_import=False)
            page.evaluate('navigator.serviceWorker.ready')
            page.wait_for_function('navigator.serviceWorker.controller !== null')
            assert page.request.get(url + 'manifest.webmanifest').json()['display'] == 'standalone'
            page.locator('#pwaOpen').click()
            expect(page.locator('#pwaPanel')).to_be_visible()
            expect(page.locator('#pwaSync')).to_have_count(0)
            page.screenshot(path=str(ROOT / '.test-artifacts/pwa-install-mobile.png'))
            assert page.locator('#pwaPanel').evaluate('node => node.getBoundingClientRect().width') <= 390
            page.locator('.pwa-close').click()

            # Legacy stuck outbox items are purged cleanly on startup.
            page.evaluate("""async () => {
                await new Promise((resolve, reject) => {
                    const req = indexedDB.open('reloncavi-offline-v1', 3);
                    req.onsuccess = () => {
                        const db = req.result;
                        const tx = db.transaction('outbox', 'readwrite');
                        tx.objectStore('outbox').put({ key: 'legacy|1', user: appState.user.id, kind: 'live' });
                        tx.oncomplete = () => { db.close(); resolve(); };
                        tx.onerror = () => reject(tx.error);
                    };
                    req.onerror = () => reject(req.error);
                });
            }""")
            page.reload(wait_until='domcontentloaded')
            page.wait_for_function('appState.authReady && appState.user !== null && window.relOffline')
            page.wait_for_function("""async () => new Promise(resolve => {
                const req = indexedDB.open('reloncavi-offline-v1', 3);
                req.onsuccess = () => {
                    const db = req.result;
                    const countReq = db.transaction('outbox', 'readonly').objectStore('outbox').count();
                    countReq.onsuccess = () => { const c = countReq.result; db.close(); resolve(c === 0); };
                };
            })""")
            assert page.evaluate('async () => (await relOffline.state()).count') == 0

            # Importing a PDF auto-saves immediately and stores an offline read copy automatically.
            page.locator('#btnGoToPdfSection').click()
            with page.expect_response('**/api/pdf/plans/import/') as response:
                page.locator('#pdfFileInput').set_input_files(directory / 'plano_pdf_configurable.pdf')
            plan = response.value.json()
            assert plan['auto_save'] is True and plan['saved_at']
            expect(page.locator('#pdfViewport canvas').first).to_be_visible()
            page.evaluate("""async () => {
                for (let attempt=0; attempt<100; attempt++) {
                    if ((await relOffline.downloadedPlans()).length === 1) return;
                    await new Promise(resolve => setTimeout(resolve,100));
                }
                throw new Error('El plano guardado no se conservó automáticamente en el dispositivo.');
            }""")
            page.evaluate("""async url => {
                const detail = await (await fetch(url)).json();
                const source = await relOffline.planSource(detail);
                const sourceRevision = 'verified-pdf-fixture';
                await relOffline.keepPlan({...detail, project_version:'first', source_revision:sourceRevision}, source);
                const reused = await relOffline.planSource({...detail, project_version:'second',
                    source_revision:sourceRevision, source_url:detail.source_url.replace('/'+detail.id+'/', '/2147483647/')});
                if (!reused || reused.size !== source.size) throw new Error('El cambio de XLSX volvió a descargar el PDF.');
                await relOffline.keepPlan({...detail, source_revision:sourceRevision}, source);
            }""", plan['detail_url'])

            # Add sector while online -> auto-saved directly and included in offline cache.
            sector = {'id': str(uuid4()), 'name': 'Sala offline', 'shape': 'rectangle', 'color': '#ef4444',
                      'page': 1, 'x': 450, 'y': 300, 'width': 200, 'height': 100, 'rotation': 0}
            saved_sectors = page.evaluate("""async ([sectorsUrl, sector]) => {
                const r = await fetch(sectorsUrl, {method:'POST', headers:{'X-CSRFToken':csrfToken(), 'Content-Type':'application/json'},
                    body: JSON.stringify({action:'save', sector, previous:null})});
                return r.json();
            }""", [plan['sectors_url'], sector])
            assert saved_sectors['sectors'][0]['name'] == 'Sala offline'
            page.wait_for_function("projectWorkspace.active.plan.sectors.some(s => s.name === 'Sala offline')")
            page.evaluate('async url => { const d = await (await fetch(url)).json(); await relOffline.keepPlan(d); }', plan['detail_url'])

            # HTTP 500 server error must NOT trigger offline / yellow pill or queue pending items.
            page.route('**/api/pdf/workbooks/*/save/', lambda route: route.fulfill(
                status=500, content_type='application/json', body='{"error":"DB fault"}',
            ))
            page.evaluate('workbookEditor.open(projectWorkspace.active.plan.workbook)')
            page.wait_for_function('workbookEditor.tiles.size > 0 && !workbookEditor.busy')
            save_result = page.evaluate("""async () => {
                workbookEditor.setPending(workbookEditor.sheet, 1, 1, 'Falla servidor');
                return workbookEditor.save();
            }""")
            assert save_result is False
            expect(page.locator('#workbookEditorStatus')).to_contain_text('DB fault')
            assert page.evaluate('!relOffline.offline')
            expect(page.locator('#pwaOpen')).not_to_have_class('pwa-launch is-offline')
            page.unroute('**/api/pdf/workbooks/*/save/')
            page.locator('#workbookEditorClose').click()

            # Offline launch displays cached read-only copy without queuing fake edits.
            context.set_offline(True)
            page.reload(wait_until='domcontentloaded')
            page.wait_for_function('appState.authReady && appState.user !== null')
            assert page.evaluate('''async url => {
                const response = await fetch(url);
                return response.headers.get('X-Reloncavi-Offline') === '1' && await pdfWorkflow.open(await response.json());
            }''', plan['detail_url'])
            expect(page.locator('#pdfViewport canvas').first).to_be_visible()
            expect(page.locator('.plan-sector-legend')).to_contain_text('Sala offline')
            assert page.evaluate('!projectWorkspace.active.plan.permissions.can_assign')
            print('PASS: offline launch, read-only cached plan, zero false offline on HTTP 500, outbox purge', flush=True)

            # Reconnecting pulls newer cloud version automatically.
            context.set_offline(False)
            assert page.request.post(
                url.rstrip('/') + plan['sectors_url'],
                data={'action': 'save', 'sector': {**sector, 'name': 'Sala Nube Actualizada'}, 'previous': sector},
                headers={'X-CSRFToken': page.evaluate('csrfToken()')},
            ).ok
            page.evaluate('() => window.projectWorkspace.syncFromCloud({ reason: "online" })')
            page.wait_for_function("projectWorkspace.active.plan.sectors.some(s => s.name === 'Sala Nube Actualizada')")
            expect(page.locator('.plan-sector-legend')).to_contain_text('Sala Nube Actualizada')
            print('PASS: reconnect updates active plan from cloud automatically', flush=True)

            page.evaluate('switchView(viewMainMenu)')
            context.set_offline(True)
            page.locator('#btnSavedPlans').click()
            expect(page.locator('#savedDeviceFilter')).to_have_count(0)
            expect(page.locator('#savedPlansContainer')).to_contain_text('Sin conexión con la nube')
            expect(page.locator('.saved-plan-row')).to_have_count(0)
            for removed_label in (
                'Abrir versión de la nube',
                'Quitar copia de este dispositivo',
                'Quitar copia de esta instalación local',
            ):
                expect(page.get_by_role('button', name=removed_label)).to_have_count(0)
            workbook_url = page.request.get(url.rstrip('/') + plan['detail_url']).json()['workbook']['download_url']
            assert page.evaluate("""async url => {
                const response = await fetch(url);
                const bytes = new Uint8Array(await response.arrayBuffer());
                return response.headers.get('X-Reloncavi-Offline') === '1' && bytes[0] === 80 && bytes[1] === 75;
            }""", workbook_url)
            assert page.evaluate("""async () => {
                const rows = await relOffline.downloadedPlans();
                for (const row of rows) await relOffline.clearDownloadedPlan(row);
                return (await relOffline.downloadedPlans()).length;
            }""") == 0
            context.set_offline(False)
            assert page.request.get(url.rstrip('/') + plan['detail_url']).ok
            page.locator('#modalSavedPlans .btn-close').click()
            print('PASS: cloud-only saved plans hides device-only copies offline and clearing IndexedDB preserves the server plan', flush=True)

            page.goto(url)
            page.wait_for_function('appState.authReady && appState.user !== null')
            page.locator('#userMenuBtn').click()
            page.locator('#menuItemLogout').click()
            expect(page.locator('#loginForm')).to_be_visible()
            context.set_offline(True)
            page.reload(wait_until='domcontentloaded')
            page.wait_for_function('appState.authReady')
            assert page.evaluate('appState.user') is None
            print('PASS: logout removes offline access', flush=True)
            assert not errors, errors
        finally:
            browser.close()


if __name__ == '__main__':
    import scripts.browser_smoke as runner
    runner.check_browser = check_browser
    runner.main()
