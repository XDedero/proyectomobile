"""Chrome E2E smoke test for button list ascending numeric sorting, search, category filter, and simplified rows."""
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
        try:
            page.on('pageerror', lambda exc: errors.append(str(exc)))
            page.goto(url)
            login(page, '22222222-2', open_import=False)
            page.wait_for_function('appState.user && window.projectWorkspace')

            # Create a second category alongside 'Motores'.
            created_cat = page.evaluate("""async () => {
                const r = await fetch('/api/administration/categories/', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
                    body: JSON.stringify({ action: 'create', name: 'Válvulas', maintenance_required: false }),
                });
                const data = await r.json();
                if (!r.ok) throw new Error(data.error || String(r.status));
                return data;
            }""")
            assert created_cat['name'] == 'Válvulas', created_cat

            # Import a PDF plan.
            page.locator('#btnGoToPdfSection').click()
            page.locator('#pdfFileInput').set_input_files(directory / 'plano_pdf_configurable.pdf')
            page.wait_for_function('projectWorkspace.active?.kind === "pdf" && !projectWorkspace.active.isBusy()')

            # Refresh plan detail so button_categories includes 'Válvulas'.
            categories = page.evaluate("""async () => {
                const p = projectWorkspace.active.plan;
                const fresh = await (await fetch(p.published_detail_url)).json();
                p.button_categories = fresh.button_categories;
                return fresh.button_categories;
            }""")
            cat_map = {c['name']: c['id'] for c in categories}
            assert 'Motores' in cat_map and 'Válvulas' in cat_map, cat_map

            # Create buttons intentionally out of order.
            specs = [
                ('30', 'Motores', '#ef4444', 0.20, 0.20),
                ('48', 'Válvulas', '#22c55e', 0.30, 0.20),
                ('24', 'Motores', '#3b82f6', 0.40, 0.20),
                ('5', 'Válvulas', '#eab308', 0.50, 0.20),
                ('100', 'Motores', '#a855f7', 0.60, 0.20),
                ('Bomba 10', 'Motores', '#ec4899', 0.70, 0.20),
                ('Bomba 2', 'Válvulas', '#14b8a6', 0.80, 0.20),
            ]
            page.evaluate("""async ([specs, catMap]) => {
                const p = projectWorkspace.active.plan;
                for (const [label, catName, color, x, y] of specs) {
                    const r = await fetch(p.markers_url, {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
                        body: JSON.stringify({ page: 1, x, y, label, category_id: catMap[catName], button_color: color, origin: 'blank' }),
                    });
                    const data = await r.json();
                    if (!r.ok || !data.marker) throw new Error(data.error || String(r.status));
                    p.markers.push(data.marker);
                }
                projectWorkspace.active.refresh();
            }""", [specs, cat_map])

            def visible_names():
                return page.locator('#pdfMarkerList button .pdf-marker-item-name').all_inner_texts()

            # 1. Ascending numeric order first, then natural alphanumeric text.
            assert visible_names() == ['5', '24', '30', '48', '100', 'Bomba 2', 'Bomba 10'], visible_names()

            # 2. Each row shows ONLY color dot + name + category (never sheet name or 'Sin hoja').
            items_info = page.evaluate("""() => {
                return [...document.querySelectorAll('#pdfMarkerList button')].map(btn => ({
                    hasDot: Boolean(btn.querySelector('.plan-button-color-dot')),
                    name: btn.querySelector('.pdf-marker-item-name')?.textContent || '',
                    category: btn.querySelector('.pdf-marker-item-category')?.textContent || '',
                    fullText: btn.textContent || '',
                }));
            }""")
            assert len(items_info) == 7, items_info
            for info in items_info:
                assert info['hasDot'], info
                assert info['name'] and info['category'], info
                assert 'Sin hoja' not in info['fullText'], info
                assert '·' not in info['fullText'], info
                assert info['fullText'].strip() == f"{info['name']}{info['category']}", info

            # 3. Search box filters by number and text.
            search = page.locator('#pdfMarkerSearch')
            cat_filter = page.locator('#pdfMarkerCategoryFilter')
            expect(search).to_be_visible()
            expect(cat_filter).to_be_visible()

            search_box = search.bounding_box()
            cat_box = cat_filter.bounding_box()
            assert cat_box['y'] >= search_box['y'] + search_box['height'] - 1, (search_box, cat_box)

            search.fill('48')
            assert visible_names() == ['48'], visible_names()
            search.fill('2')
            assert visible_names() == ['24', 'Bomba 2'], visible_names()
            search.fill('bomba')
            assert visible_names() == ['Bomba 2', 'Bomba 10'], visible_names()
            search.fill('')
            assert visible_names() == ['5', '24', '30', '48', '100', 'Bomba 2', 'Bomba 10'], visible_names()

            # 4. Category filter works alone and combined with search.
            cat_filter.select_option(label='Motores')
            assert visible_names() == ['24', '30', '100', 'Bomba 10'], visible_names()
            cat_filter.select_option(label='Válvulas')
            assert visible_names() == ['5', '48', 'Bomba 2'], visible_names()
            cat_filter.select_option(label='Motores')
            search.fill('2')
            assert visible_names() == ['24'], visible_names()
            search.fill('noexiste')
            expect(page.locator('#pdfMarkerList')).to_contain_text('No se encontraron botones con ese filtro.')
            cat_filter.select_option(value='')
            search.fill('')
            assert visible_names() == ['5', '24', '30', '48', '100', 'Bomba 2', 'Bomba 10'], visible_names()

            # 5. Sidebar ⋮ toggle collapses and expands filters together with the list.
            toggle = page.locator('.plan-button-list-toggle')
            toggle.click()
            expect(page.locator('#pdfMarkerFilters')).to_be_hidden()
            expect(page.locator('#pdfMarkerList')).to_be_hidden()
            toggle.click()
            expect(page.locator('#pdfMarkerFilters')).to_be_visible()
            expect(page.locator('#pdfMarkerList')).to_be_visible()

            # 6. Fullscreen mode keeps filters working and Escape inside search clears query without exiting fullscreen.
            page.locator('#btnPdfFullscreen').click()
            page.wait_for_function('projectWorkspace.full === true')
            expect(page.locator('.plan-button-sidebar #pdfMarkerSearch')).to_be_visible()
            expect(page.locator('.plan-button-sidebar #pdfMarkerCategoryFilter')).to_be_visible()
            search.fill('48')
            assert visible_names() == ['48'], visible_names()
            search.press('Escape')
            assert search.input_value() == ''
            assert page.evaluate('projectWorkspace.full === true')
            assert visible_names() == ['5', '24', '30', '48', '100', 'Bomba 2', 'Bomba 10'], visible_names()
            page.locator('#btnExitPlanFullscreen').click()

            assert not errors, errors
            print('PASS: button list ascending numeric sorting, search, category filter, simplified rows, collapse, and fullscreen Escape')
        finally:
            browser.close()


if __name__ == '__main__':
    harness.check = check
    harness.main()
