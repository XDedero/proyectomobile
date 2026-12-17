"""Check auto-save upload progress timer (auto_save only) and connection signal meter levels."""
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import plan_collaboration_browser_smoke as harness
from scripts.browser_smoke import login
from scripts.generate_pdf_demo import generate as generate_pdf
from playwright.sync_api import expect, sync_playwright


def check(url, directory):
    generate_pdf(directory)
    pdf = directory / 'plano_pdf_configurable.pdf'
    from openpyxl import Workbook
    xlsx_path = directory / 'ficha_motor.xlsx'
    wb = Workbook()
    ws = wb.active
    ws.title = 'Datos'
    ws['A1'] = 'Motor'
    ws['B1'] = 10
    ws['C1'] = '=B1*2'
    wb.save(xlsx_path)
    wb.close()

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel='chrome', headless=True)
        context = browser.new_context(viewport={'width': 1360, 'height': 900})
        page = context.new_page()
        errors = []
        page.on('pageerror', lambda exc: errors.append(str(exc)))

        page.goto(url)
        login(page, 'admin', open_import=False)
        page.wait_for_function('appState.user && window.projectWorkspace && window.appSignalMeter')

        # 1. Connection signal meter checks: 3 (green), 2 (yellow), 1 (red), 0 (black + red slash)
        meter = page.locator('#viewMainMenu [data-signal-meter]')
        expect(meter).to_be_visible()
        page.evaluate('() => window.appSignalMeter.probe()')
        page.wait_for_function('window.appSignalMeter.level === 3')
        expect(meter).to_have_attribute('data-level', '3')

        # Simulated 500ms latency -> level 2 (yellow)
        def route_delay(delay_sec):
            def handler(route):
                time.sleep(delay_sec)
                route.fulfill(status=204, body='')
            return handler

        page.route('**/healthz/', route_delay(0.5))
        page.evaluate('() => window.appSignalMeter.probe()')
        page.wait_for_function('window.appSignalMeter.level === 2')
        expect(meter).to_have_attribute('data-level', '2')
        page.unroute('**/healthz/')

        # Simulated 1200ms latency -> level 1 (red)
        page.route('**/healthz/', route_delay(1.2))
        page.evaluate('() => window.appSignalMeter.probe()')
        page.wait_for_function('window.appSignalMeter.level === 1')
        expect(meter).to_have_attribute('data-level', '1')
        page.unroute('**/healthz/')

        # Simulated connection failure -> level 0 (black + red slash)
        page.route('**/healthz/', lambda route: route.abort())
        page.evaluate('() => window.appSignalMeter.probe()')
        page.wait_for_function('window.appSignalMeter.level === 0')
        expect(meter).to_have_attribute('data-level', '0')
        expect(meter.locator('.sig-slash')).to_be_visible()
        page.unroute('**/healthz/')

        page.evaluate('() => window.appSignalMeter.probe()')
        page.wait_for_function('window.appSignalMeter.level === 3')

        # Real server API response must recover meter immediately if it had fallen to level 0
        page.evaluate('() => window.appSignalMeter.applyLevel(0, null)')
        expect(meter).to_have_attribute('data-level', '0')
        page.evaluate("() => fetch('/api/projects/?status=1', { credentials: 'same-origin' })")
        page.wait_for_function('window.appSignalMeter.level === 3')
        expect(meter).to_have_attribute('data-level', '3')

        # 2. Import PDF -> mandatory auto_save=True immediately without toggle or manual Save button.
        expect(page.locator('#pwaSync')).to_have_count(0)
        expect(page.locator('#planUpdateDialog')).to_have_count(0)
        expect(page.locator('#pdfAutoSaveWrap')).to_have_count(0)
        expect(page.locator('#btnPdfSavePlan')).to_have_count(0)
        page.locator('#btnGoToPdfSection').click()
        with page.expect_response('**/api/pdf/plans/import/') as imported:
            page.locator('#pdfFileInput').set_input_files(pdf)
        assert imported.value.ok
        page.wait_for_function("projectWorkspace.active?.kind === 'pdf' && projectWorkspace.active.plan.auto_save === true && !projectWorkspace.active.plan.is_draft && !projectWorkspace.active.isBusy()")

        page.locator('#btnPdfFullscreen').click()
        expect(page.locator('[data-signal-meter].is-fullscreen')).to_be_visible()
        page.locator('#btnExitPlanFullscreen').click()

        # 3. Adding button with Excel and saving sector MUST show #autoSaveUploadBar BELOW the button with timer and auto-hide
        page.wait_for_function('projectWorkspace.active.plan.auto_save === true && !projectWorkspace.active.plan.is_draft')

        def assert_bar_below_marker(marker_id):
            marker_loc = page.locator(f'#pdfViewport .pdf-plan-marker[data-pdf-marker-id="{marker_id}"]')
            expect(marker_loc).to_be_visible()
            bar = page.locator('#autoSaveUploadBar')
            expect(bar).to_be_visible()
            page.evaluate('() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))')
            marker_box = marker_loc.bounding_box()
            bar_box = bar.bounding_box()
            assert marker_box and bar_box, (marker_box, bar_box)
            assert bar.get_attribute('data-placement') == 'below', bar.get_attribute('data-placement')
            assert bar_box['y'] >= marker_box['y'] + marker_box['height'] - 1, (marker_box, bar_box)
            viewport_size = page.viewport_size
            assert 0 <= bar_box['x'] and bar_box['x'] + bar_box['width'] <= viewport_size['width'], bar_box
            expect(bar).to_have_attribute('data-state', 'done', timeout=15000)
            expect(bar.locator('.autosave-upload-timer')).to_contain_text('s')
            expect(bar).to_be_hidden(timeout=6000)

        page.locator('#btnPdfAddMarker').click()
        page.locator('#newButtonCategory').select_option(label='Motores')
        page.locator('#newButtonOrigin').select_option('upload')
        page.locator('#newButtonFile').set_input_files(xlsx_path)
        page.locator('#btnConfirmNewButton').click()
        page.wait_for_function('projectWorkspace.active.viewer.placing')
        page.locator('#pdfViewport').scroll_into_view_if_needed()
        box = page.locator('#pdfViewport .pdf-plan-page').bounding_box()
        with page.expect_response('**/markers/') as created_live:
            page.mouse.click(box['x'] + box['width'] * .55, box['y'] + box['height'] * .35)
        assert created_live.value.ok
        live_marker_id = created_live.value.json()['marker']['id']
        assert_bar_below_marker(live_marker_id)

        # 4. Also verify in mobile viewport + fullscreen mode below the placed button
        page.set_viewport_size({'width': 390, 'height': 844})
        page.locator('#btnPdfFullscreen').click()
        page.wait_for_function('projectWorkspace.full === true')
        page.locator('#fullscreenAddMarker').click()
        page.locator('#newButtonCategory').select_option(label='Motores')
        page.locator('#newButtonOrigin').select_option('upload')
        page.locator('#newButtonFile').set_input_files(xlsx_path)
        page.locator('#btnConfirmNewButton').click()
        page.wait_for_function('projectWorkspace.active.viewer.placing')
        full_box = page.locator('#pdfViewport .pdf-plan-page').bounding_box()
        with page.expect_response('**/markers/') as created_full:
            page.mouse.click(full_box['x'] + full_box['width'] * .5, full_box['y'] + full_box['height'] * .35)
        assert created_full.value.ok
        full_marker_id = created_full.value.json()['marker']['id']
        assert_bar_below_marker(full_marker_id)
        page.locator('#btnExitPlanFullscreen').click()
        page.set_viewport_size({'width': 1360, 'height': 900})

        # 5. Create sector in auto_save mode -> #autoSaveUploadBar MUST stay hidden until clicking #btnSectorSave
        bar = page.locator('#autoSaveUploadBar')
        page.locator('#btnPdfCreateSector').click()
        page.locator('#sectorName').fill('Zona Bombas')
        page.locator('#sectorShape').select_option('rectangle')
        page.locator('#btnStartSectorDrawing').click()
        expect(page.locator('#btnSectorSave')).to_be_visible()
        expect(bar).to_be_hidden()
        page.locator('#sectorEditShape').select_option('circle')
        page.evaluate("""() => {
            const c = document.getElementById('sectorEditColor');
            c.value = '#3b82f6';
            c.dispatchEvent(new Event('change', { bubbles: true }));
        }""")
        page.wait_for_timeout(150)
        expect(bar).to_be_hidden()
        page.locator('#btnSectorSave').click()
        expect(bar).to_be_visible()
        expect(bar).to_have_attribute('data-state', 'done', timeout=15000)
        expect(bar).to_be_hidden(timeout=6000)

        # 6. Move button mode: drag marker, stay in move mode, then double-click outside to exit (normal & fullscreen)
        page.locator('#pdfViewport').scroll_into_view_if_needed()
        page.locator('#btnPdfMoveMarker').click()
        page.wait_for_function('projectWorkspace.active.viewer.moving === true')
        expect(page.locator('#btnPdfMoveMarker')).to_have_attribute('aria-pressed', 'true')
        marker_loc = page.locator(f'#pdfViewport .pdf-plan-marker[data-pdf-marker-id="{live_marker_id}"]')
        m_box = marker_loc.bounding_box()
        page.mouse.move(m_box['x'] + m_box['width'] / 2, m_box['y'] + m_box['height'] / 2)
        page.mouse.down()
        page.mouse.move(m_box['x'] + m_box['width'] / 2 + 24, m_box['y'] + m_box['height'] / 2 + 12, steps=4)
        page.mouse.up()
        # Still in move mode after moving marker; clicking marker does NOT open details/workbook
        marker_loc.click()
        assert page.evaluate('!window.workbookEditor?.visible && !document.getElementById("buttonDetailsModal")?.classList.contains("show")')
        page.wait_for_function('projectWorkspace.active.viewer.moving === true')
        # Double-click outside on empty plan surface exits move mode
        empty_box = page.locator('#pdfViewport .pdf-plan-page').bounding_box()
        page.mouse.dblclick(empty_box['x'] + empty_box['width'] * .85, empty_box['y'] + empty_box['height'] * .2)
        page.wait_for_function('projectWorkspace.active.viewer.moving === false')
        expect(page.locator('#btnPdfMoveMarker')).to_have_attribute('aria-pressed', 'false')
        # Now clicking the selected marker opens its details/workbook normally
        marker_loc.click()
        page.wait_for_function('window.workbookEditor?.visible === true || document.getElementById("buttonDetailsModal")?.classList.contains("show")')
        if page.evaluate('Boolean(window.workbookEditor?.visible)'):
            page.wait_for_function('!window.workbookEditor.busy')
            page.locator('#workbookEditorClose').click()
        else:
            page.locator('#buttonDetailsModal .btn-close').click()
        page.wait_for_function('!window.workbookEditor?.visible && !document.getElementById("buttonDetailsModal")?.classList.contains("show")')

        # Repeat Move mode exit via double-click outside in fullscreen mode
        page.locator('#btnPdfFullscreen').click()
        page.wait_for_function('projectWorkspace.full === true')
        page.locator('#fullscreenMoveMarkerQuick').click()
        page.wait_for_function('projectWorkspace.active.viewer.moving === true')
        expect(page.locator('#fullscreenMoveMarkerQuick')).to_have_attribute('aria-pressed', 'true')
        full_empty_box = page.locator('#pdfViewport .pdf-plan-page').bounding_box()
        page.mouse.dblclick(full_empty_box['x'] + full_empty_box['width'] * .85, full_empty_box['y'] + full_empty_box['height'] * .2)
        page.wait_for_function('projectWorkspace.active.viewer.moving === false')
        expect(page.locator('#fullscreenMoveMarkerQuick')).to_have_attribute('aria-pressed', 'false')
        page.locator('#btnExitPlanFullscreen').click()
        page.wait_for_function('projectWorkspace.full === false')

        # 7. Button details -> "Ver más detalles" (#buttonDetailsExcel) MUST open Excel reliably
        #    even on rapid click during modal entrance animation, /details/ 500, draftsFor failure, and live updates.
        page.locator('#pdfViewport').scroll_into_view_if_needed()
        page.locator('#btnPdfAddMarker').click()
        page.locator('#newButtonSector').select_option('none')
        page.locator('#newButtonCategory').select_option(label='Motores')
        page.locator('#newButtonDescriptionEnabled').check()
        page.locator('#newButtonOrigin').select_option('upload')
        page.locator('#newButtonFile').set_input_files(xlsx_path)
        page.locator('#btnConfirmNewButton').click()
        page.wait_for_function('projectWorkspace.active.viewer.placing')
        page.locator('#pdfViewport').scroll_into_view_if_needed()
        empty_box = page.locator('#pdfViewport .pdf-plan-page').bounding_box()
        with page.expect_response('**/markers/') as created_details:
            page.mouse.click(empty_box['x'] + empty_box['width'] * .15, empty_box['y'] + empty_box['height'] * .15)
        assert created_details.value.ok
        details_marker = created_details.value.json()['marker']
        details_marker_id = details_marker['id']
        details_sheet = details_marker['sheet_name']
        expect(page.locator('#autoSaveUploadBar')).to_have_attribute('data-state', 'done', timeout=15000)
        expect(page.locator('#autoSaveUploadBar')).to_be_hidden(timeout=6000)

        details_pin = page.locator(f'#pdfViewport .pdf-plan-marker[data-pdf-marker-id="{details_marker_id}"]')
        # (a) Rapid click right while #buttonDetailsModal opens
        details_pin.click()
        page.wait_for_function('!document.getElementById("buttonDetailsExcel").disabled', timeout=5000)
        page.evaluate('document.getElementById("buttonDetailsExcel").click()')
        page.wait_for_function('window.workbookEditor?.visible === true && !window.workbookEditor.busy', timeout=8000)
        assert details_sheet in page.evaluate('window.workbookEditor.metadata?.sheets?.map(s => s.name) || []')
        page.locator('#workbookEditorClose').click()
        page.wait_for_function('!window.workbookEditor?.visible && !document.getElementById("buttonDetailsModal")?.classList.contains("show")')

        # (b) Backend /details/ HTTP 500 still allows opening linked Excel
        page.route('**/buttons/pdf/*/details/', lambda route: route.fulfill(
            status=500, content_type='application/json', body='{"error": "Drive temporary error"}',
        ))
        details_pin.click()
        page.locator('#buttonDetailsModal.show').wait_for(timeout=5000)
        expect(page.locator('#buttonDetailsExcel')).to_be_enabled()
        page.locator('#buttonDetailsExcel').click()
        page.wait_for_function('window.workbookEditor?.visible === true && !window.workbookEditor.busy', timeout=8000)
        page.unroute('**/buttons/pdf/*/details/')
        page.locator('#workbookEditorClose').click()
        page.wait_for_function('!window.workbookEditor?.visible && !document.getElementById("buttonDetailsModal")?.classList.contains("show")')

        # (c) Failure in relOffline.draftsFor must not block opening Excel in PWA
        page.evaluate("""() => {
            window.__origDraftsFor = window.relOffline?.draftsFor;
            if (window.relOffline) window.relOffline.draftsFor = () => Promise.reject(new Error('IndexedDB failed'));
        }""")
        details_pin.click()
        page.locator('#buttonDetailsModal.show').wait_for(timeout=5000)
        expect(page.locator('#buttonDetailsExcel')).to_be_enabled()
        page.locator('#buttonDetailsExcel').click()
        page.wait_for_function('window.workbookEditor?.visible === true && !window.workbookEditor.busy', timeout=8000)
        page.evaluate("""() => {
            if (window.relOffline && window.__origDraftsFor) window.relOffline.draftsFor = window.__origDraftsFor;
            delete window.__origDraftsFor;
        }""")
        page.locator('#workbookEditorClose').click()
        page.wait_for_function('!window.workbookEditor?.visible && !document.getElementById("buttonDetailsModal")?.classList.contains("show")')

        # (d) Live update attaching workbook enables #buttonDetailsExcel dynamically
        page.route('**/changes/**', lambda route: route.fulfill(status=204, body=''))
        page.evaluate("""(markerId) => {
            const m = projectWorkspace.active.plan.markers.find(item => item.id === markerId);
            window.__savedMarkerState = { workbook: m.workbook, sheet_name: m.sheet_name, source_sheet: m.source_sheet };
            m.workbook = null;
            m.sheet_name = '';
            m.source_sheet = '';
        }""", details_marker_id)
        details_pin.click()
        page.locator('#buttonDetailsModal.show').wait_for(timeout=5000)
        page.wait_for_function('!bootstrap.Modal.getInstance(document.getElementById("buttonDetailsModal"))?._isTransitioning')
        expect(page.locator('#buttonDetailsExcel')).to_be_disabled()
        page.evaluate("""(markerId) => {
            const plan = projectWorkspace.active.plan;
            const saved = window.__savedMarkerState;
            delete window.__savedMarkerState;
            window.buttonDetails.refreshLive({
                ...plan,
                markers: plan.markers.map(item => item.id === markerId ? { ...item, ...saved } : item),
            });
        }""", details_marker_id)
        page.wait_for_function('!document.getElementById("buttonDetailsExcel").disabled', timeout=5000)
        page.locator('#buttonDetailsExcel').click()
        page.wait_for_function('window.workbookEditor?.visible === true && !window.workbookEditor.busy', timeout=8000)
        page.locator('#workbookEditorClose').click()
        page.wait_for_function('!window.workbookEditor?.visible && !document.getElementById("buttonDetailsModal")?.classList.contains("show")')

        # (e) Marker with sheet_name intact and marker.workbook === null still resolves plan.workbook
        page.evaluate("""(markerId) => {
            const m = projectWorkspace.active.plan.markers.find(item => item.id === markerId);
            window.__savedMarkerWb = m.workbook;
            m.workbook = null;
        }""", details_marker_id)
        details_pin.click()
        page.locator('#buttonDetailsModal.show').wait_for(timeout=5000)
        page.wait_for_function('!bootstrap.Modal.getInstance(document.getElementById("buttonDetailsModal"))?._isTransitioning')
        expect(page.locator('#buttonDetailsStatus')).not_to_contain_text('todavía no tiene una hoja vinculada')
        expect(page.locator('#buttonDetailsAssign')).to_be_hidden()
        expect(page.locator('#buttonDetailsExcel')).to_be_enabled()
        page.locator('#buttonDetailsExcel').click()
        page.wait_for_function('window.workbookEditor?.visible === true && !window.workbookEditor.busy', timeout=8000)
        assert details_sheet in page.evaluate('window.workbookEditor.metadata?.sheets?.map(s => s.name) || []')
        page.evaluate("""(markerId) => {
            const m = projectWorkspace.active.plan.markers.find(item => item.id === markerId);
            if (m && window.__savedMarkerWb) m.workbook = window.__savedMarkerWb;
            delete window.__savedMarkerWb;
        }""", details_marker_id)
        page.unroute('**/changes/**')
        page.locator('#workbookEditorClose').click()
        page.wait_for_function('!window.workbookEditor?.visible && !document.getElementById("buttonDetailsModal")?.classList.contains("show")')

        # 8. Slow connection + stale local version automatically loads cloud plan & shows slow-signal banner
        def slow_version_route(route):
            time.sleep(0.25)
            route.continue_()

        page.route('**/version/**', slow_version_route)
        page.evaluate('() => window.appSignalMeter.applyLevel(1, 1200)')
        slow_sync_promise = page.evaluate("""async () => {
            const copy = {...projectWorkspace.active.plan, project_version: '1999-01-01T00:00:00Z', live_revision: 'stale-rev'};
            window.__slowBeforeOpenPromise = planVersions.beforeOpen(copy);
            return true;
        }""")
        assert slow_sync_promise
        expect(page.locator('#cloudSlowSyncBanner')).to_be_visible(timeout=5000)
        expect(page.locator('#cloudSlowSyncBanner')).to_contain_text('Señal lenta')
        resolved_plan = page.evaluate('() => window.__slowBeforeOpenPromise')
        assert resolved_plan['auto_save'] is True and resolved_plan['project_version'] != '1999-01-01T00:00:00Z', resolved_plan
        page.unroute('**/version/**')

        assert not errors, errors
        print('PASS: signal meter (3,2,1,0), auto-save upload bar (sector save only), double-tap move mode exit, and button details Excel viewer')


if __name__ == '__main__':
    harness.check = check
    harness.main()
