"""Verify PWA sector legend collapse/expand, label hiding, zoom framing, and outside deselection in real Chrome."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def check(url, directory):
    from playwright.sync_api import sync_playwright, expect
    from scripts.browser_smoke import login, open_test_plan
    from scripts.generate_pdf_demo import generate as generate_pdf

    generate_pdf(directory)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel='chrome', headless=True)
        try:
            for mobile in (False, True):
                context = browser.new_context(
                    viewport={'width': 412 if mobile else 1360, 'height': 915 if mobile else 960},
                    is_mobile=mobile,
                    has_touch=mobile,
                )
                page = context.new_page()
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.goto(url)
                expect(page.locator('#loginForm')).to_be_visible()
                login(page, 'admin', open_import=False)
                open_test_plan(page, directory, 'pdf', fixture_index=int(mobile))
                page.wait_for_function('projectWorkspace.active?.plan.auto_save === true && !projectWorkspace.active.plan.is_draft && !projectWorkspace.active.isBusy()')

                page.evaluate('''async () => {
                    const p = projectWorkspace.active.plan;
                    const created = [
                        { id: crypto.randomUUID(), name: 'Sala Norte', color: '#22c55e', shape: 'rectangle', page: 1, x: 240, y: 210, width: 120, height: 80, rotation: 0 },
                        { id: crypto.randomUUID(), name: 'Zona Sur', color: '#3b82f6', shape: 'circle', page: 1, x: 740, y: 480, width: 90, height: 90, rotation: 20 },
                    ];
                    for (const sector of created) {
                        const res = await fetch(p.sectors_url, {
                            method: 'POST',
                            headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
                            body: JSON.stringify({ action: 'save', sector, previous: null }),
                        });
                        if (!res.ok) throw new Error(await res.text());
                        p.sectors = (await res.json()).sectors;
                    }
                    projectWorkspace.dirty();
                    planSectors.render(projectWorkspace.active);
                }''')

                legend = page.locator('.plan-sector-legend')
                toggle = legend.locator('.plan-sector-legend-toggle')
                legend_list = legend.locator('.plan-sector-legend-list')
                labels = page.locator('#pdfViewport .sector-label')
                frames = page.locator('#pdfViewport .sector-legend-frame')

                expect(legend).to_be_visible()
                expect(legend.locator('li')).to_have_count(2)
                expect(labels).to_have_count(0)
                expect(frames).to_have_count(0)

                # Minimize and maximize legend keeping "Sectores" visible in both states
                title = legend.locator('.plan-sector-legend-title')
                expect(title).to_be_visible()
                expect(title).to_have_text('Sectores')
                toggle.click()
                expect(legend).to_have_class('plan-sector-legend is-collapsed')
                expect(legend_list).to_be_hidden()
                expect(title).to_be_visible()
                expect(title).to_have_text('Sectores')
                expect(toggle).to_have_text('+')
                toggle.click()
                expect(legend_list).to_be_visible()
                expect(title).to_be_visible()
                expect(title).to_have_text('Sectores')
                expect(toggle).to_have_text('−')
                expect(toggle).to_have_attribute('aria-expanded', 'true')

                # Click first legend label -> frame + gentle zoom + visible label ONLY on selected sector
                initial_zoom = float(page.locator('#pdfViewport').get_attribute('data-pdf-zoom') or '1')
                first_item = legend.locator('.sector-legend-item').nth(0)
                first_item.click()
                expect(first_item).to_have_class('sector-legend-item is-selected')
                expect(frames).to_have_count(1)
                expect(labels).to_have_count(1)
                expect(labels.first).to_have_text('Sala Norte')
                zoom_after_first = float(page.locator('#pdfViewport').get_attribute('data-pdf-zoom') or '1')
                assert zoom_after_first > initial_zoom, f'Expected zoom increase from {initial_zoom}, got {zoom_after_first}'

                # Switch to second legend label
                second_item = legend.locator('.sector-legend-item').nth(1)
                second_item.click()
                expect(first_item).not_to_have_class('sector-legend-item is-selected')
                expect(second_item).to_have_class('sector-legend-item is-selected')
                expect(labels).to_have_count(1)
                expect(labels.first).to_have_text('Zona Sur')

                # Click outside the legend (on empty PDF viewport) -> deselects, hides frame and label
                vp_box = page.locator('#pdfViewport').bounding_box()
                page.mouse.click(vp_box['x'] + 40, vp_box['y'] + 40)
                expect(second_item).not_to_have_class('sector-legend-item is-selected')
                expect(frames).to_have_count(0)
                expect(labels).to_have_count(0)

                assert not errors, errors
                print(f'PASS: legend minimize/maximize, selection zoom, single label and outside click (mobile={mobile})', flush=True)
                context.close()
        finally:
            browser.close()


if __name__ == '__main__':
    from scripts import browser_smoke
    browser_smoke.check_browser = check
    browser_smoke.main()
