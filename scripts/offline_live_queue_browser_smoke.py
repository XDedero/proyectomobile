"""Offline background live-plan queue and 10-second edit-outage modal E2E smoke test."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import plan_collaboration_browser_smoke as harness
from scripts.browser_smoke import login
from scripts.generate_pdf_demo import generate as generate_pdf
from playwright.sync_api import expect, sync_playwright


def check(url, directory):
    generate_pdf(directory)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel='chrome', headless=True)
        context = browser.new_context(viewport={'width': 1280, 'height': 960})
        page = context.new_page()
        errors = []
        blocked = False

        def maybe_block(route):
            if blocked:
                route.abort('internetdisconnected')
            else:
                route.continue_()

        try:
            page.on('pageerror', lambda exc: errors.append(str(exc)))
            page.goto(url)
            login(page, '22222222-2', open_import=False)
            page.wait_for_function('appState.user && window.projectWorkspace && window.relOffline')

            # Import a real PDF plan online (auto_save=True, cloud_key assigned).
            page.locator('#btnGoToPdfSection').click()
            page.locator('#pdfFileInput').set_input_files(directory / 'plano_pdf_configurable.pdf')
            page.wait_for_function(
                'projectWorkspace.active?.kind === "pdf" && projectWorkspace.active.plan.auto_save === true'
                ' && !projectWorkspace.active.plan.is_draft && !projectWorkspace.active.isBusy()'
            )
            plan = page.evaluate('projectWorkspace.active.plan')
            assert plan['cloud_key'], plan

            # Create one real button online so the workbook has a permanent sheet (not the 'Sin fichas' placeholder).
            wb_info = page.evaluate("""async (p) => {
                const createRes = await fetch(p.markers_url, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
                    body: JSON.stringify({ page: 1, x: 0.2, y: 0.2, label: 'Base Online' }),
                });
                const created = await createRes.json();
                if (!createRes.ok || !created.marker) throw new Error('Failed to create base button');
                p.markers.push(created.marker);
                projectWorkspace.active.refresh();
                let wb = created.marker.workbook || p.workbook;
                if (!wb) {
                    const fresh = await (await fetch(p.published_detail_url)).json();
                    wb = fresh.markers.find(m => m.id === created.marker.id)?.workbook || fresh.workbook;
                }
                const meta = await (await fetch(wb.metadata_url)).json();
                const sheet = created.marker.sheet_name || meta.sheets[0].name;
                if (sheet === 'Sin fichas') throw new Error('Expected a real sheet, got Sin fichas');
                const cells = await (await fetch(`/api/pdf/workbooks/${wb.id}/cells/?sheet=${encodeURIComponent(sheet)}&row=12&col=1&rows=2&cols=2`)).json();
                const existing = (cells.cells || []).find(c => c.row === 12 && c.col === 1);
                return { id: wb.id, revision: meta.revision, sheet, previous: existing ? existing.value : null };
            }""", plan)

            # Confirm manual sync button does not exist.
            expect(page.locator('#pwaSync')).to_have_count(0)

            # Intercept API and health endpoints to simulate complete loss of server signal.
            page.route('**/api/**', maybe_block)
            page.route('**/healthz/**', maybe_block)
            blocked = True

            # Trigger offline signal while idle (NOT editing) -> modal must NOT appear.
            page.evaluate("""() => {
                window.dispatchEvent(new Event('offline'));
                window.dispatchEvent(new CustomEvent('app-signal-changed', { detail: { level: 0, previous: 3, slow: true } }));
            }""")
            page.wait_for_timeout(1200)
            expect(page.locator('#offlineCloudLossDialog')).to_have_count(0)

            # Place a button right after losing connection (< 10s outage) -> queued silently, NO immediate modal.
            page.evaluate("""async () => {
                const p = projectWorkspace.active.plan;
                const resp = await fetch(p.markers_url, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
                    body: JSON.stringify({ page: 1, x: 0.35, y: 0.35, label: 'Offline Btn 1' }),
                });
                const data = await resp.json();
                if (resp.status !== 201 || !data.marker?._queued_offline) throw new Error('Expected optimistic queued button');
                p.markers.push(data.marker);
                projectWorkspace.active.refresh();
                window.tempCreatedId = data.marker.id;
            }""")
            expect(page.locator('#offlineCloudLossDialog')).to_have_count(0)
            state_before = page.evaluate('() => relOffline.state()')
            assert state_before['count'] == 1, state_before

            # Wait past the 10-second outage threshold while editing -> modal MUST appear.
            expect(page.locator('#offlineCloudLossDialog')).to_be_visible(timeout=13000)
            expect(page.locator('#offlineCloudLossDialog')).to_contain_text('Sin conexión con la nube')
            expect(page.locator('#offlineCloudLossDialog')).to_contain_text('segundo plano')
            page.locator('#offlineCloudLossDialog button[value="ok"]').click()
            expect(page.locator('#offlineCloudLossDialog')).to_have_count(0)

            # Queue follow-up edits on the temp button, a sector, and plan rename -> modal must NOT spam again.
            page.evaluate("""async () => {
                const p = projectWorkspace.active.plan;
                const tempId = window.tempCreatedId;
                await fetch(`/api/pdf/markers/${tempId}/`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
                    body: JSON.stringify({ x: 0.55, y: 0.62 }),
                });
                await fetch(`/api/buttons/pdf/${tempId}/details/`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
                    body: JSON.stringify({ name: 'Offline Movido', color: '#ef4444', show_description: false }),
                });
                await fetch(p.sectors_url, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
                    body: JSON.stringify({
                        action: 'save',
                        sector: { id: '11111111-1111-4111-8111-111111111111', name: 'Sector Offline', shape: 'rectangle', color: '#22c55e',
                                  page: 1, x: 400, y: 300, width: 150, height: 100, rotation: 0 },
                        previous: null,
                    }),
                });
                await fetch(p.update_url, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
                    body: JSON.stringify({ name: 'Plano Offline Sincronizado.pdf' }),
                });
            }""")
            expect(page.locator('#offlineCloudLossDialog')).to_have_count(0)
            state_queued = page.evaluate('() => relOffline.state()')
            assert state_queued['count'] == 5, state_queued

            # Queue an Excel edit on the real button workbook sheet while still offline.
            wb_id = wb_info['id']
            wb_rev = wb_info['revision']
            wb_sheet = wb_info['sheet']
            wb_prev = wb_info['previous']
            page.evaluate("""async ([wbId, wbRev, wbSheet, wbPrev]) => {
                const resp = await fetch(`/api/pdf/workbooks/${wbId}/save/`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
                    body: JSON.stringify({
                        revision: wbRev,
                        edits: [{ sheet: wbSheet, row: 12, col: 1, value: 'Celda Offline', previous: wbPrev }],
                        sheet: wbSheet,
                        context: 'plan',
                    }),
                });
                const data = await resp.json();
                if (!data.offline_pending) throw new Error('Expected offline_pending workbook save');
            }""", [wb_id, wb_rev, wb_sheet, wb_prev])
            assert page.evaluate('() => relOffline.state()')['count'] == 6

            # Restore server connection -> queue MUST drain automatically in FIFO order with zero manual clicks.
            blocked = False
            page.evaluate("""() => {
                window.dispatchEvent(new Event('online'));
                window.appSignalMeter?.probe?.();
            }""")
            page.wait_for_function('() => !relOffline.hasPending() && !relOffline.syncing', timeout=20000)
            state_after = page.evaluate('() => relOffline.state()')
            assert state_after['count'] == 0 and not state_after['syncing'], state_after

            # Verify every single queued edit persisted cleanly in Django with zero duplicates.
            detail = page.evaluate('async url => (await fetch(url)).json()', plan['published_detail_url'])
            assert detail['name'] == 'Plano Offline Sincronizado.pdf', detail
            assert len(detail['markers']) == 2, detail['markers']
            marker = next((m for m in detail['markers'] if m['label'] == 'Offline Movido'), None)
            assert marker is not None, detail['markers']
            assert marker['id'] > 0, marker
            assert marker['button_color'] == '#ef4444', marker
            assert abs(marker['x'] - 0.55) < 0.001 and abs(marker['y'] - 0.62) < 0.001, marker
            assert len(detail['sectors']) == 1 and detail['sectors'][0]['name'] == 'Sector Offline', detail['sectors']

            cells = page.evaluate(
                'async ([wbId, wbSheet]) => (await fetch(`/api/pdf/workbooks/${wbId}/cells/?sheet=${encodeURIComponent(wbSheet)}&row=12&col=1&rows=5&cols=5`)).json()',
                [wb_id, wb_sheet],
            )
            a1 = next((c for c in cells.get('cells', []) if c.get('row') == 12 and c.get('col') == 1), None)
            assert a1 and a1.get('value') == 'Celda Offline', cells

            # Confirm live UI plan also dropped any negative temp ID.
            live_markers = page.evaluate('projectWorkspace.active.plan.markers')
            assert all(m['id'] > 0 for m in live_markers), live_markers

            assert not errors, errors
            print('PASS: offline live queue, 10s outage modal, temp ID rewrite, FIFO auto-replay, and DB verification')
        finally:
            browser.close()


if __name__ == '__main__':
    harness.check = check
    harness.main()
