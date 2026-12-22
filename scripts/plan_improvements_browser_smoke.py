"""Real Chrome E2E verification for:
1. Cloud-only saved plans modal & buttons (download + admin delete only).
2. Point-by-point editing of 8-point polygon sectors.
3. Copying colors from existing buttons onto new buttons with persistent per-plan swatches.
4. Minimizing and resuming the create-button modal without losing entered data.
"""
from pathlib import Path
import json
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts import plan_collaboration_browser_smoke as harness
from scripts.browser_smoke import login
from scripts.generate_pdf_demo import generate as generate_pdf
from playwright.sync_api import expect, sync_playwright


def check(url, directory):
    generate_pdf(directory)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel='chrome', headless=True)
        try:
            for width, height, mobile in [(1280, 900, False), (412, 915, True)]:
                admin_ctx = browser.new_context(
                    viewport={'width': width, 'height': height},
                    is_mobile=mobile,
                    has_touch=mobile,
                )
                admin = admin_ctx.new_page()
                errors = []
                admin.on('pageerror', lambda e: errors.append(str(e)))
                admin.goto(url)
                login(admin, 'admin', open_import=False)
                admin.wait_for_function('appState.user && window.projectWorkspace')

                # Import primary plan A and a secondary plan B.
                admin.locator('#btnGoToPdfSection').click()
                with admin.expect_response('**/api/pdf/plans/import/') as imp_a:
                    admin.locator('#pdfFileInput').set_input_files(directory / 'plano_pdf_configurable.pdf')
                plan_a = imp_a.value.json()
                admin.wait_for_function('projectWorkspace.active?.plan.id === %d && !projectWorkspace.active.isBusy()' % plan_a['id'])

                # ---------------------------------------------------------------
                # 1. Saved Plans modal: cloud-only, removed buttons, admin vs worker.
                # ---------------------------------------------------------------
                # Seed a fake device-only row in IndexedDB that does NOT exist in the cloud.
                admin.evaluate("""async () => {
                    await new Promise((resolve, reject) => {
                        const req = indexedDB.open('reloncavi-offline-v1', 3);
                        req.onsuccess = () => {
                            const db = req.result;
                            const tx = db.transaction(['downloads', 'downloadFiles'], 'readwrite');
                            const detailUrl = location.origin + '/api/pdf/plans/999999/';
                            tx.objectStore('downloads').put({
                                key: appState.user.id + '|pdf|999999',
                                user: appState.user.id, kind: 'pdf', plan_id: 999999,
                                name: 'Solo Dispositivo Fantasma', date: new Date().toISOString(),
                                cloud_key: 'device-only-key', cloud_origin: '', detail_url: detailUrl,
                                urls: [detailUrl], paths: ['/api/pdf/plans/999999/'], size: 10,
                            });
                            tx.objectStore('downloadFiles').put({
                                key: appState.user.id + '|pdf|999999|' + detailUrl,
                                accountUrl: appState.user.id + '|' + detailUrl,
                                time: Date.now(),
                                body: new Blob([JSON.stringify({ id: 999999, is_draft: false, has_pending_changes: false })], { type: 'application/json' }),
                            });
                            tx.oncomplete = () => { db.close(); resolve(); };
                            tx.onerror = () => reject(tx.error);
                        };
                        req.onerror = () => reject(req.error);
                    });
                }""")

                cloud_list = [{
                    'id': 'cloud-pdf-a', 'name': plan_a['name'], 'title': plan_a['name'].replace('.pdf', ''),
                    'date': plan_a['date'], 'cloud_key': plan_a['cloud_key'],
                    'open_url': '/api/projects/cloud/cloud-pdf-a/open/',
                    'delete_url': '/api/projects/cloud/cloud-pdf-a/delete/',
                }]
                admin.route('**/api/projects/cloud/*', lambda route: route.fulfill(
                    status=200, content_type='application/json', body=json.dumps({'plans': cloud_list}),
                ))
                admin.locator('#btnPdfSaved').click()
                expect(admin.locator('#modalSavedPlans')).to_be_visible()
                expect(admin.locator('#savedDeviceFilter')).to_have_count(0)
                expect(admin.locator('#savedCloudOrder option[value="device"]')).to_have_count(0)
                expect(admin.locator('.saved-plan-row')).to_have_count(1)
                expect(admin.locator('#savedPlansContainer')).not_to_contain_text('Solo Dispositivo Fantasma')
                expect(admin.locator('#savedPlansContainer')).not_to_contain_text('Guardado en este dispositivo')
                expect(admin.locator('#savedPlansContainer')).not_to_contain_text('Sin copia en este dispositivo')
                for label in ('Abrir versión de la nube', 'Quitar copia de este dispositivo', 'Quitar copia de esta instalación local'):
                    expect(admin.locator('#modalSavedPlans').get_by_role('button', name=label)).to_have_count(0)
                expect(admin.locator('#savedPlansContainer').get_by_role('button', name='Exportar proyecto')).to_have_count(1)
                expect(admin.locator('#savedPlansContainer').get_by_role('button', name='Eliminar proyecto completo')).to_have_count(1)
                admin.locator('#modalSavedPlans .btn-close').click()

                # Worker sees download (if allowed) or no delete button — NEVER delete button.
                worker_ctx = browser.new_context(viewport={'width': width, 'height': height}, is_mobile=mobile, has_touch=mobile)
                worker = worker_ctx.new_page()
                worker.on('pageerror', lambda e: errors.append(str(e)))
                worker.route('**/api/projects/cloud/*', lambda route: route.fulfill(
                    status=200, content_type='application/json', body=json.dumps({'plans': cloud_list}),
                ))
                worker.goto(url)
                login(worker, '11111111-1', open_import=False)
                worker.locator('#btnSavedPlans').click()
                expect(worker.locator('.saved-plan-row')).to_have_count(1)
                expect(worker.locator('#savedPlansContainer').get_by_role('button', name='Eliminar proyecto completo')).to_have_count(0)
                worker_ctx.close()
                admin.unroute('**/api/projects/cloud/*')

                # ---------------------------------------------------------------
                # 2. Point-by-point editing of an 8-point polygon sector.
                # ---------------------------------------------------------------
                admin.evaluate('''async () => {
                    const p = projectWorkspace.active.plan;
                    const { width, height } = projectWorkspace.active.viewer.baseViewport;
                    const unit = Math.max(width, height) / 1000;
                    const cx = width / unit / 2, cy = height / unit / 2, size = Math.min(width, height) / unit * 0.45;
                    const sector = {
                        id: crypto.randomUUID(), name: 'Poligono Editable', color: '#22c55e',
                        shape: 'polygon', page: 1, x: cx, y: cy, width: size, height: size, rotation: 0,
                        points: [[-0.5, -0.5], [0.5, -0.5], [0.5, -0.1], [0.25, -0.1], [0.25, 0], [0, 0], [0, 0.5], [-0.5, 0.5]],
                    };
                    const r = await fetch(p.sectors_url, {
                        method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
                        body: JSON.stringify({ action: 'save', sector, previous: null }),
                    });
                    if (!r.ok) throw new Error(await r.text());
                    p.sectors = (await r.json()).sectors;
                    planSectors.render(projectWorkspace.active);
                }''')
                admin.locator('#btnPdfSectors').click()
                admin.get_by_role('button', name='Poligono Editable').click()
                admin.get_by_role('button', name='Editar sector', exact=True).click()
                admin.locator('#btnStartSectorDrawing').click()
                expect(admin.locator('#sectorPolygonTools')).to_be_visible()
                expect(admin.locator('[data-sector-vertex]')).to_have_count(8)

                # Dock can be minimized/expanded and dragged cleanly without leaving the viewport.
                dock_box = admin.locator('.sector-editor-dock')
                dock_toggle = admin.locator('#btnSectorDockToggle')
                dock_header = admin.locator('.sector-editor-dock-header')
                expect(admin.locator('#sectorEditorDockBody')).to_be_visible()
                dock_toggle.click()
                expect(admin.locator('#sectorEditorDockBody')).to_be_hidden()
                expect(dock_toggle).to_have_text('+')
                expect(dock_toggle).to_have_attribute('aria-expanded', 'false')
                dock_box_before = dock_box.bounding_box()
                hdr = dock_header.bounding_box()
                drag_start_x, drag_start_y = hdr['x'] + 12, hdr['y'] + hdr['height'] / 2
                admin.mouse.move(drag_start_x, drag_start_y)
                admin.mouse.down()
                admin.mouse.move(max(20, drag_start_x - 80), 40, steps=6)
                admin.mouse.up()
                dock_box_after = dock_box.bounding_box()
                assert dock_box_after['y'] < dock_box_before['y'] - 50, (dock_box_before, dock_box_after)
                assert dock_box_after['x'] >= 0 and dock_box_after['y'] >= 0, dock_box_after
                dock_toggle.click()
                expect(admin.locator('#sectorEditorDockBody')).to_be_visible()
                expect(dock_toggle).to_have_text('−')
                # Re-expand clamps inside viewport bounds.
                expanded_box = dock_box.bounding_box()
                assert expanded_box['x'] + expanded_box['width'] <= width + 1, (expanded_box, width)
                assert expanded_box['y'] + expanded_box['height'] <= height + 1, (expanded_box, height)
                # Park dock near bottom while dragging vertex 2 so it never covers the polygon.
                hdr = dock_header.bounding_box()
                admin.mouse.move(hdr['x'] + 12, hdr['y'] + hdr['height'] / 2)
                admin.mouse.down()
                admin.mouse.move(24, height - 10, steps=4)
                admin.mouse.up()

                world_of = '''() => {
                    const layer = document.querySelector('.plan-sectors-layer');
                    return [...layer.querySelectorAll('[data-sector-vertex]')].map(el => {
                        const pt = new DOMPoint(Number(el.getAttribute('cx')), Number(el.getAttribute('cy')));
                        const g = el.closest('g.plan-sector');
                        const m = g.transform.baseVal.consolidate().matrix;
                        const w = pt.matrixTransform(m);
                        return [w.x, w.y];
                    });
                }'''
                screen_of = '''(idx) => {
                    const el = document.querySelector(`[data-sector-vertex="${idx}"]`);
                    const r = el.getBoundingClientRect();
                    return [r.left + r.width / 2, r.top + r.height / 2];
                }'''
                admin.evaluate("document.getElementById('pdfViewport').scrollIntoView({ block: 'start' })")
                before_world = admin.evaluate(world_of)
                sx, sy = admin.evaluate(screen_of, 2)
                hit = admin.evaluate('([x, y]) => { const el = document.elementFromPoint(x, y); return el?.dataset?.sectorVertex ?? (el?.tagName + "." + (el?.className?.baseVal ?? el?.className)); }', [sx, sy])
                assert hit == '2', f'Expected vertex 2 at ({sx}, {sy}), got {hit}'
                admin.mouse.move(sx, sy)
                admin.mouse.down()
                admin.mouse.move(sx + 22, sy - 14, steps=6)
                admin.mouse.up()
                after_world = admin.evaluate(world_of)
                moved_dist = ((after_world[2][0] - before_world[2][0]) ** 2 + (after_world[2][1] - before_world[2][1]) ** 2) ** 0.5
                assert moved_dist > 15, f'Vertex 2 did not move: {moved_dist}'
                for i in range(8):
                    if i == 2:
                        continue
                    drift = ((after_world[i][0] - before_world[i][0]) ** 2 + (after_world[i][1] - before_world[i][1]) ** 2) ** 0.5
                    assert drift < 0.5, f'Vertex {i} drifted by {drift}'

                # Switch to Mover / ajustar and back to Editar puntos.
                admin.locator('#btnSectorPolygonTransform').click()
                expect(admin.locator('[data-sector-vertex]')).to_have_count(0)
                expect(admin.locator('[data-sector-handle="rotate"]')).to_have_count(1)
                admin.locator('#btnSectorEditVertices').click()
                expect(admin.locator('[data-sector-vertex]')).to_have_count(8)

                with admin.expect_response('**/sectors/') as saved_poly:
                    admin.locator('#btnSectorSave').click()
                assert saved_poly.value.status == 200, saved_poly.value.text()
                persisted_poly = saved_poly.value.json()['sectors'][0]
                assert len(persisted_poly['points']) == 8

                # ---------------------------------------------------------------
                # 3. Copy color from 5 distinct buttons + persistent palette.
                # ---------------------------------------------------------------
                colors = ['#ef4444', '#f97316', '#eab308', '#22c55e', '#a855f7']
                admin.wait_for_timeout(400)
                admin.evaluate('''async (colors) => {
                    const p = projectWorkspace.active.plan;
                    for (let i = 0; i < colors.length; i++) {
                        let r;
                        for (let attempt = 0; attempt < 5; attempt++) {
                            r = await fetch(p.markers_url, {
                                method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
                                body: JSON.stringify({
                                    page: 1, x: 0.15 + i * 0.16, y: 0.22,
                                    label: 'Color ' + (i + 1), button_color: colors[i],
                                }),
                            });
                            if (r.ok || r.status !== 500) break;
                            await new Promise(res => setTimeout(res, 300));
                        }
                        if (!r.ok) throw new Error(await r.text());
                        p.markers.push((await r.json()).marker);
                    }
                    projectWorkspace.active.refresh();
                }''', colors)

                admin.locator('#btnPdfAddMarker').click()
                expect(admin.locator('#newPlanButton')).to_be_visible()
                for i, hex_color in enumerate(colors):
                    admin.locator('#btnPickButtonColor').click()
                    expect(admin.locator('#newPlanButton')).to_be_hidden()
                    expect(admin.locator('#colorPickBanner')).to_be_visible()
                    pin = admin.locator(f'#pdfViewport .pdf-plan-marker[data-hover-name="Color {i + 1}"]')
                    pin.click()
                    expect(admin.locator('#colorPickBanner')).to_be_hidden()
                    expect(admin.locator('#newPlanButton')).to_be_visible()
                    expect(admin.locator('#newButtonColor')).to_have_value(hex_color)
                    expect(admin.locator('#newButtonCopiedColors .new-button-color-swatch')).to_have_count(i + 1)

                # Test Escape cancels color picking and returns to modal cleanly.
                admin.locator('#btnPickButtonColor').click()
                expect(admin.locator('#colorPickBanner')).to_be_visible()
                admin.keyboard.press('Escape')
                expect(admin.locator('#colorPickBanner')).to_be_hidden()
                expect(admin.locator('#newPlanButton')).to_be_visible()

                # ---------------------------------------------------------------
                # 4. Minimize create-button modal without losing data & resume.
                # ---------------------------------------------------------------
                admin.locator('#newButtonCategory').select_option(label='Motores')
                admin.locator('#newButtonName').fill('Bomba Minimizada')
                admin.locator('#newButtonCopiedColors .new-button-color-swatch').nth(2).click()
                picked_swatch_color = admin.locator('#newButtonColor').input_value()
                admin.locator('#btnMinimizeNewButton').click()
                expect(admin.locator('#newPlanButton')).to_be_hidden()
                expect(admin.locator('#newButtonResumePill')).to_be_visible()

                # Resume via pill -> all entered data preserved!
                admin.locator('#btnResumeNewButton').click()
                expect(admin.locator('#newPlanButton')).to_be_visible()
                expect(admin.locator('#newButtonName')).to_have_value('Bomba Minimizada')
                expect(admin.locator('#newButtonColor')).to_have_value(picked_swatch_color)
                expect(admin.locator('#newButtonCopiedColors .new-button-color-swatch')).to_have_count(5)

                # Close with X clears draft & hides resume pill.
                admin.locator('#newPlanButton .btn-close').click()
                expect(admin.locator('#newPlanButton')).to_be_hidden()
                expect(admin.locator('#newButtonResumePill')).to_be_hidden()

                # Re-opening starts fresh, while all 5 copied colors remain saved for this plan!
                admin.locator('#btnPdfAddMarker').click()
                expect(admin.locator('#newButtonName')).to_have_value('')
                expect(admin.locator('#newButtonCopiedColors .new-button-color-swatch')).to_have_count(5)
                admin.locator('#newPlanButton .btn-close').click()

                # Verify copied colors persist across a full page reload for plan A, and do not leak to plan B.
                admin.reload()
                admin.wait_for_function('appState.user && window.projectWorkspace')
                admin.evaluate('async url => pdfWorkflow.open(await (await fetch(url)).json())', plan_a['detail_url'])
                admin.wait_for_function('projectWorkspace.active?.plan.id === %d && !projectWorkspace.active.isBusy()' % plan_a['id'])
                admin.locator('#btnPdfAddMarker').click()
                expect(admin.locator('#newButtonCopiedColors .new-button-color-swatch')).to_have_count(5)
                admin.locator('#newPlanButton .btn-close').click()

                # Fullscreen color pick also works cleanly without exiting fullscreen.
                admin.locator('#btnPdfFullscreen').click()
                admin.locator('#fullscreenAddMarker').click()
                admin.locator('#btnPickButtonColor').click()
                expect(admin.locator('#colorPickBanner')).to_be_visible()
                admin.locator('#pdfViewport .pdf-plan-marker[data-hover-name="Color 1"]').click()
                expect(admin.locator('#newPlanButton')).to_be_visible()
                expect(admin.locator('#newButtonColor')).to_have_value(colors[0])
                assert admin.evaluate('projectWorkspace.full === true')
                admin.locator('#newPlanButton .btn-close').click()
                admin.locator('#btnExitPlanFullscreen').click()

                # Import plan B and confirm palette does not leak from plan A.
                with admin.expect_response('**/api/pdf/plans/import/') as imp_b:
                    admin.locator('#pdfFileInput').set_input_files(directory / 'plano_pdf_configurable.pdf')
                plan_b = imp_b.value.json()
                admin.wait_for_function('projectWorkspace.active?.plan.id === %d && !projectWorkspace.active.isBusy()' % plan_b['id'])
                admin.locator('#btnPdfAddMarker').click()
                expect(admin.locator('#newButtonCopiedColorsWrap')).to_be_hidden()
                admin.locator('#newPlanButton .btn-close').click()

                assert not errors, errors
                print(f'PASS: cloud-only library, 8-point vertex edit, 5 copied colors + persist, minimize/resume ({width}x{height}, mobile={mobile})', flush=True)
                admin_ctx.close()
        finally:
            browser.close()


if __name__ == '__main__':
    harness.check = check
    harness.main()
