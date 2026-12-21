"""Trace a sector and verify exclusive button placement in the PDF viewer."""
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def check(url, directory):
    from playwright.sync_api import expect, sync_playwright
    from scripts.browser_smoke import login
    from scripts.generate_pdf_demo import generate as generate_pdf

    generate_pdf(directory)
    with sync_playwright() as playwright:
        with playwright.chromium.launch(channel='chrome', headless=True) as browser:
            for touch in (False, True):
                with browser.new_context(viewport={'width': 412, 'height': 915} if touch else
                                         {'width': 1360, 'height': 960}, is_mobile=touch, has_touch=touch) as context:
                    page = context.new_page()
                    errors = []
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.goto(url)
                    login(page, 'admin', open_import=False)
                    page.locator('#btnGoToPdfSection').click()
                    with page.expect_response('**/api/pdf/plans/import/') as imported:
                        page.locator('#pdfFileInput').set_input_files(directory / 'plano_pdf_configurable.pdf')
                    plan_id = imported.value.json()['id']
                    page.wait_for_function('projectWorkspace.active?.plan.is_draft && !projectWorkspace.active.isBusy()')
                    page.locator('#btnPdfFullscreen').click()
                    page.locator('#btnPlanFullscreenMenu').click()
                    page.locator('#fullscreenPermissions').click()
                    expect(page.locator('.plan-permission-users label', has_text='worker').locator('select option[value="sector"]')).to_be_disabled()
                    page.locator('[data-permission-close]').click()
                    viewport = page.locator('#pdfViewport')
                    layer = viewport.locator('.plan-sectors-layer')
                    expect(layer).to_be_attached()
                    page.locator('#fullscreenPage').select_option('2')
                    page.wait_for_function('projectWorkspace.active.viewer.pageNumber === 2')
                    dimensions = page.evaluate('''() => {
                        const {viewer} = projectWorkspace.active;
                        const {width, height} = viewer.baseViewport;
                        const unit = Math.max(width, height) / 1000;
                        return {x: width / unit / 2, y: height / unit / 2, size: Math.min(width, height) / unit * .25};
                    }''')
                    page.evaluate('''async ({x,y,size}) => {
                        const plan = projectWorkspace.active.plan;
                        const sector = {id:crypto.randomUUID(), name:'Sector exterior', color:'#22c55e',
                            shape:'rectangle', page:2, x, y, width:size*2, height:size*2, rotation:0};
                        const response = await fetch(plan.sectors_url, {method:'POST',
                            headers:{'Content-Type':'application/json','X-CSRFToken':csrfToken()},
                            body:JSON.stringify({action:'save',sector})});
                        if(!response.ok) throw new Error(await response.text());
                        plan.sectors = (await response.json()).sectors;
                        projectWorkspace.update();
                    }''', dimensions)

                    def tap(u, v):
                        xy = [dimensions['x'] + u * dimensions['size'], dimensions['y'] + v * dimensions['size']]
                        x, y = layer.evaluate('''(layer, [x,y]) => {
                            const point = new DOMPoint(x,y).matrixTransform(layer.getScreenCTM());
                            return [point.x,point.y];
                        }''', xy)
                        (page.touchscreen.tap if touch else page.mouse.click)(x, y)

                    page.locator('#btnPlanFullscreenMenu').click()
                    page.locator('#fullscreenCreateSector').click()
                    page.locator('#sectorName').fill('Sector interior')
                    page.locator('#sectorShape').select_option('polygon')
                    page.locator('#btnStartSectorDrawing').click()
                    expect(page.locator('#sectorDrawingHint')).to_contain_text('0 de 8 puntos')
                    for point in [(-.5, -.5), (.5, -.5), (.5, -.1), (.25, -.1), (.25, 0), (0, 0), (0, .5), (-.5, .5)]:
                        tap(*point)
                    expect(page.locator('#sectorDrawingHint')).to_contain_text('8 de 8 puntos')
                    page.locator('#btnSectorUndoPoint').click()
                    expect(page.locator('#sectorDrawingHint')).to_contain_text('7 de 8 puntos')
                    tap(-.5, .5)
                    with page.expect_response('**/sectors/') as saved:
                        page.locator('#btnSectorSave').click()
                    polygon = next(sector for sector in saved.value.json()['sectors'] if sector['shape'] == 'polygon')
                    assert len(polygon['points']) == 8
                    expect(layer.locator(f'[data-sector-id="{polygon["id"]}"] polygon')).to_be_attached()
                    page.locator('#fullscreenPage').select_option('1')
                    page.wait_for_function('projectWorkspace.active.viewer.pageNumber === 1')
                    page.locator('#fullscreenAddMarker').click()
                    expect(page.locator('#newButtonSector option')).to_have_count(4)
                    page.locator('#newButtonSector').select_option(polygon['id'])
                    page.locator('#newButtonCategory').select_option(label='Motores')
                    page.locator('#newButtonName').fill('Botón asignado')
                    page.locator('#btnConfirmNewButton').click()
                    expect(page.locator('#newPlanButton')).to_be_hidden()
                    expect(viewport).to_have_class(re.compile('placing-marker'))
                    expect(page.locator('#fullscreenPage')).to_have_value('2')
                    tap(.25, .25)
                    expect(page.locator('#fullscreenPlanStatus.has-error')).to_contain_text('Coloca el botón dentro del sector')
                    expect(viewport).to_have_class(re.compile('placing-marker'))
                    with page.expect_response('**/markers/') as created:
                        tap(-.25, .25)
                    assert created.value.status == 201, created.value.text()
                    assert created.value.json()['marker']['sector_id'] == polygon['id']
                    expect(viewport.locator('.pdf-plan-marker').last).to_have_text('')
                    page.wait_for_function('!projectWorkspace.active.isBusy()')
                    page.locator('#fullscreenAddMarker').click()
                    page.locator('#newButtonSector').select_option(polygon['id'])
                    page.locator('#newButtonCategory').select_option(label='Motores')
                    page.locator('#btnConfirmNewButton').click()
                    expect(page.locator('#newPlanButton')).to_be_hidden()
                    expect(viewport).to_have_class(re.compile('placing-marker'))
                    with page.expect_response('**/markers/') as unnamed_created:
                        tap(-.25, -.15)
                    assert unnamed_created.value.status == 201, unnamed_created.value.text()
                    unnamed_data = unnamed_created.value.json()['marker']
                    assert unnamed_data['label'] == ''
                    expected_number = str(len(page.evaluate('projectWorkspace.active.plan.markers')))
                    expect(viewport.locator('.pdf-plan-marker').last).to_have_text(expected_number)
                    page.locator('#btnPlanFullscreenMenu').click()
                    page.locator('#fullscreenSectors').click()
                    page.get_by_role('button', name='Sector exterior').click()
                    expect(page.locator('#planSectorMembers')).not_to_contain_text('Botón asignado')
                    page.locator('#btnSectorBack').click()
                    page.get_by_role('button', name='Sector interior').click()
                    expect(page.locator('#planSectorMembers')).to_contain_text('Botón asignado')
                    page.locator('#planSectorMembers').get_by_role('button', name=re.compile('Botón asignado')).click()
                    exterior = page.evaluate('''async ({x,y,size}) => {
                        const plan = projectWorkspace.active.plan;
                        const sector = {id:crypto.randomUUID(), name:'Sector destino', color:'#3b82f6',
                            shape:'rectangle', page:2, x:x+size*.75, y:y-size*.25,
                            width:size*.35, height:size*.35, rotation:0};
                        const response = await fetch(plan.sectors_url, {method:'POST',
                            headers:{'Content-Type':'application/json','X-CSRFToken':csrfToken()},
                            body:JSON.stringify({action:'save',sector})});
                        if(!response.ok) throw new Error(await response.text());
                        plan.sectors = (await response.json()).sectors;
                        projectWorkspace.update();
                        return sector.id;
                    }''', dimensions)
                    page.locator('.plan-button-sidebar [data-button-action="assign"]:visible').click()
                    page.locator('#buttonSector').select_option(exterior)
                    page.locator('#btnChangeButtonSector').click()
                    expect(viewport).to_have_class(re.compile('placing-marker'))
                    tap(-.25, .25)
                    expect(page.locator('#fullscreenPlanStatus.has-error')).to_contain_text('Sector destino')
                    with page.expect_response('**/api/pdf/markers/*/') as reassigned:
                        tap(.75, -.25)
                    assert reassigned.value.status == 200, reassigned.value.text()
                    assert reassigned.value.json()['marker']['sector_id'] == exterior
                    expect(viewport).not_to_have_class(re.compile('placing-marker'))
                    page.locator('#btnPlanFullscreenMenu').click()
                    page.locator('#fullscreenSectors').click()
                    page.get_by_role('button', name='Sector interior').click()
                    expect(page.locator('#planSectorMembers')).not_to_contain_text('Botón asignado')
                    page.locator('#btnSectorBack').click()
                    page.get_by_role('button', name='Sector destino').click()
                    expect(page.locator('#planSectorMembers')).to_contain_text('Botón asignado')
                    page.locator('#planSectorsModal').get_by_role('button', name='Cerrar').click()
                    page.locator('#btnPlanFullscreenMenu').click()
                    page.locator('#fullscreenPermissions').click()
                    worker_row = page.locator('.plan-permission-users .plan-permission-user-row', has_text='worker')
                    worker = worker_row.locator('select[data-user-id]')
                    expect(worker.locator('option[value="sector"]')).to_be_enabled()
                    worker.select_option('sector')
                    worker_row.locator('[data-sector-for]').select_option(exterior)
                    with page.expect_response('**/permissions/') as permission:
                        page.locator('[data-permission-save]').click()
                    assert permission.value.status == 200
                    worker_grant = next(row for row in permission.value.json()['users'] if row['username'] == 'worker')
                    assert (worker_grant['level'], worker_grant['sector_id']) == ('sector', exterior)
                    page.locator('#fullscreenSavePlan').click()
                    page.wait_for_function('!projectWorkspace.active.plan._projectDirty')
                    with browser.new_context(viewport={'width': 412, 'height': 915} if touch else {'width': 1360, 'height': 960},
                                             is_mobile=touch, has_touch=touch) as wctx:
                        wpage = wctx.new_page()
                        wpage.on('pageerror', lambda error: errors.append(str(error)))
                        wpage.goto(url)
                        login(wpage, '11111111-1', open_import=False)
                        wpage.wait_for_function('appState.user?.username === "worker"')
                        plans_list = wpage.request.get(url + 'api/projects/').json()['plans']
                        row = next(item for item in plans_list if item['plan_id'] == plan_id)
                        assert row['permissions']['allowed_sector_id'] == exterior
                        assert not row['permissions']['can_create_sectors']
                        wpage.evaluate("async url => { const r = await fetch(url); const p = await r.json(); await pdfWorkflow.open(p); }", row['detail_url'])
                        wpage.wait_for_function('projectWorkspace.active?.plan.is_draft && !projectWorkspace.active.isBusy()')
                        wpage.locator('#btnPdfFullscreen').click()
                        expect(wpage.locator('#fullscreenCreateSector')).to_be_hidden()
                        expect(wpage.locator('#fullscreenEditSectors')).to_be_hidden()
                        wpage.locator('#fullscreenAddMarker').click()
                        expect(wpage.locator('#newButtonSector')).to_be_disabled()
                        expect(wpage.locator('#newButtonSector')).to_have_value(exterior)
                        expect(wpage.locator('#newButtonSector option')).to_have_count(1)
                        wpage.locator('#newButtonCategory').select_option(label='Motores')
                        wpage.locator('#btnConfirmNewButton').click()
                        expect(wpage.locator('#newPlanButton')).to_be_hidden()
                        wviewport = wpage.locator('#pdfViewport')
                        expect(wviewport).to_have_class(re.compile('placing-marker'))
                        wpage.wait_for_function('projectWorkspace.active.viewer.pageNumber === 2')
                        wxy = wviewport.locator('.plan-sectors-layer').evaluate('''(layer, [x,y]) => {
                            const point = new DOMPoint(x,y).matrixTransform(layer.getScreenCTM());
                            return [point.x,point.y];
                        }''', [dimensions['x'] + .75 * dimensions['size'], dimensions['y'] - .25 * dimensions['size']])
                        outxy = wviewport.locator('.plan-sectors-layer').evaluate('''(layer, [x,y]) => {
                            const point = new DOMPoint(x,y).matrixTransform(layer.getScreenCTM());
                            return [point.x,point.y];
                        }''', [dimensions['x'] - .25 * dimensions['size'], dimensions['y'] + .25 * dimensions['size']])
                        (wpage.touchscreen.tap if touch else wpage.mouse.click)(*outxy)
                        expect(wpage.locator('#fullscreenPlanStatus.has-error')).to_contain_text('Sector destino')
                        with wpage.expect_response('**/markers/') as wcreated:
                            (wpage.touchscreen.tap if touch else wpage.mouse.click)(*wxy)
                        assert wcreated.value.status == 201, wcreated.value.text()
                        assert wcreated.value.json()['marker']['sector_id'] == exterior
                        wpage.locator('#fullscreenSavePlan').click()
                        wpage.wait_for_function('!projectWorkspace.active.plan._projectDirty')
                    assert not errors, errors
                    print(f'PASS: pdf button numbers only when unnamed, exclusive sector placement, reassignment and sector-only permission', flush=True)


if __name__ == '__main__':
    from scripts import plan_collaboration_browser_smoke as harness
    harness.check = check
    harness.main()
