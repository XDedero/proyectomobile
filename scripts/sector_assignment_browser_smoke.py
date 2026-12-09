"""Trace a sector and verify exclusive button placement in the PDF and DXF viewers."""
import os
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def save_dxf_fixture(directory):
    # DXF plans are opened from the library in the current UI.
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
    from playwright.sync_api import expect, sync_playwright
    from scripts.browser_smoke import login
    from scripts.generate_demo import generate
    from scripts.generate_pdf_demo import generate as generate_pdf

    generate(directory)
    generate_pdf(directory)
    save_dxf_fixture(directory)
    with sync_playwright() as playwright:
        with playwright.chromium.launch(channel='chrome', headless=True) as browser:
            for kind, touch in [('pdf', False), ('dxf', True)]:
                with browser.new_context(viewport={'width': 412, 'height': 915} if touch else
                                         {'width': 1360, 'height': 960}, is_mobile=touch, has_touch=touch) as context:
                    page = context.new_page()
                    errors = []
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.goto(url)
                    login(page, 'admin', open_import=False)
                    pdf = kind == 'pdf'
                    prefix = 'Pdf' if pdf else 'Cad'
                    if pdf:
                        page.locator('#btnGoToPdfSection').click()
                        page.locator('#pdfFileInput').set_input_files(directory / 'plano_pdf_configurable.pdf')
                    else:
                        page.locator('#btnSavedPlans').click()
                        page.locator('#savedPlansContainer').get_by_role('button', name=re.compile('motores_demo')).click()
                    page.wait_for_function('projectWorkspace.active?.plan.is_draft && !projectWorkspace.active.isBusy()')
                    page.locator(f'#btn{prefix}Fullscreen').click()
                    viewport = page.locator('#pdfViewport' if pdf else '#dxfViewport')
                    layer = viewport.locator('.plan-sectors-layer')
                    expect(layer).to_be_attached()
                    if pdf:
                        page.locator('#fullscreenPage').select_option('2')
                        page.wait_for_function('projectWorkspace.active.viewer.pageNumber === 2')
                    dimensions = page.evaluate('''() => {
                        const {kind, viewer} = projectWorkspace.active;
                        const {width, height} = kind === 'pdf' ? viewer.baseViewport : viewer.initial;
                        const unit = Math.max(width, height) / 1000;
                        return {x: width / unit / 2, y: height / unit / 2, size: Math.min(width, height) / unit * .25};
                    }''')
                    page.evaluate('''async ({x,y,size}) => {
                        const plan = projectWorkspace.active.plan;
                        const sector = {id:crypto.randomUUID(), name:'Sector exterior', color:'#22c55e',
                            shape:'rectangle', page:plan.kind==='pdf'?2:1, x, y, width:size*2, height:size*2, rotation:0};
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
                    expect(page.locator('#sectorDrawingHint')).to_contain_text('0 de 6 puntos')
                    for point in [(-.5, -.5), (.5, -.5), (.5, 0), (0, 0), (0, .5), (-.5, .5)]:
                        tap(*point)
                    expect(page.locator('#sectorDrawingHint')).to_contain_text('6 de 6 puntos')
                    page.locator('#btnSectorUndoPoint').click()
                    expect(page.locator('#sectorDrawingHint')).to_contain_text('5 de 6 puntos')
                    tap(-.5, .5)
                    with page.expect_response('**/sectors/') as saved:
                        page.locator('#btnSectorSave').click()
                    polygon = next(sector for sector in saved.value.json()['sectors'] if sector['shape'] == 'polygon')
                    assert len(polygon['points']) == 6
                    expect(layer.locator(f'[data-sector-id="{polygon["id"]}"] polygon')).to_be_attached()
                    if pdf:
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
                    if pdf:
                        expect(page.locator('#fullscreenPage')).to_have_value('2')
                    tap(.25, .25)
                    expect(page.locator('#fullscreenPlanStatus.has-error')).to_contain_text('Coloca el botón dentro del sector')
                    expect(viewport).to_have_class(re.compile('placing-marker'))
                    with page.expect_response('**/markers/') as created:
                        tap(-.25, .25)
                    assert created.value.status == 201, created.value.text()
                    assert created.value.json()['marker' if pdf else 'motor']['sector_id'] == polygon['id']
                    page.locator('#btnPlanFullscreenMenu').click()
                    page.locator('#fullscreenSectors').click()
                    page.get_by_role('button', name='Sector exterior', exact=not pdf).click()
                    expect(page.locator('#planSectorMembers')).not_to_contain_text('Botón asignado')
                    page.locator('#btnSectorBack').click()
                    page.get_by_role('button', name='Sector interior', exact=not pdf).click()
                    expect(page.locator('#planSectorMembers')).to_contain_text('Botón asignado')
                    page.locator('#planSectorMembers').get_by_role('button', name=re.compile('Botón asignado')).click()
                    exterior = page.evaluate('''async ({x,y,size}) => {
                        const plan = projectWorkspace.active.plan;
                        const sector = {id:crypto.randomUUID(), name:'Sector destino', color:'#3b82f6',
                            shape:'rectangle', page:plan.kind==='pdf'?2:1, x:x+size*.75, y:y-size*.25,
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
                    move_pattern = '**/api/pdf/markers/*/' if pdf else '**/api/motors/*/position/'
                    with page.expect_response(move_pattern) as reassigned:
                        tap(.75, -.25)
                    assert reassigned.value.status == 200, reassigned.value.text()
                    assert reassigned.value.json()['marker' if pdf else 'motor']['sector_id'] == exterior
                    expect(viewport).not_to_have_class(re.compile('placing-marker'))
                    page.locator('#btnPlanFullscreenMenu').click()
                    page.locator('#fullscreenSectors').click()
                    page.get_by_role('button', name='Sector interior', exact=not pdf).click()
                    expect(page.locator('#planSectorMembers')).not_to_contain_text('Botón asignado')
                    page.locator('#btnSectorBack').click()
                    page.get_by_role('button', name='Sector destino', exact=not pdf).click()
                    expect(page.locator('#planSectorMembers')).to_contain_text('Botón asignado')
                    page.locator('#planSectorsModal').get_by_role('button', name='Cerrar').click()
                    page.locator('#btnPlanFullscreenMenu').click()
                    page.locator('#fullscreenPermissions').click()
                    worker = page.locator('.plan-permission-users label', has_text='worker').locator('select')
                    worker.select_option('add')
                    with page.expect_response('**/permissions/') as permission:
                        page.locator('[data-permission-save]').click()
                    assert permission.value.status == 200
                    assert next(row for row in permission.value.json()['users'] if row['username'] == 'worker')['level'] == 'add'
                    assert not errors, errors
                    print(f'PASS: {kind} exclusive sector placement, reassignment and delegated permission', flush=True)


if __name__ == '__main__':
    from scripts import plan_collaboration_browser_smoke as harness
    harness.check = check
    harness.main()
