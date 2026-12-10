"""Exercise navigation and optimistic inbox dismissal with delayed responses."""
from base64 import b64encode
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts import browser_smoke as runner


def check_browser(url, directory):
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as playwright:
        use_webkit = '--webkit' in sys.argv
        browser = (playwright.webkit.launch(headless=True) if use_webkit
                   else playwright.chromium.launch(channel='chrome', headless=True))
        try:
            device = playwright.devices['iPhone 13'] if use_webkit else {}
            context = browser.new_context(**device)
            page = context.new_page()
            held_scripts = []
            page.route('**/mobileApp/auth.js?*', lambda route: held_scripts.append(route), times=1)
            page.add_init_script(r'''
                if (location.pathname === '/') {
                    window.sessionChecks = 0;
                    window.loginWasVisible = false;
                    window.releaseInboxDeletes = [];
                    const originalFetch = window.fetch.bind(window);
                    window.fetch = async (input, options) => {
                        const url = new URL(input, location.href);
                        if (window.holdInboxLoad && url.pathname === '/notificaciones/' && url.searchParams.has('partial')) {
                            await new Promise(resolve => { window.releaseInboxLoad = resolve; });
                        }
                        if (window.holdInboxDeletes && /^\/notificaciones\/\d+\/eliminar\/$/.test(url.pathname)) {
                            const failure = await new Promise(resolve => window.releaseInboxDeletes.push(resolve));
                            if (failure) return new Response(null, {status: failure});
                        }
                        const response = await originalFetch(input, options);
                        if (url.pathname === '/api/auth/session/') {
                            await new Promise(resolve => {
                                window.releaseSessionCheck = resolve;
                                window.sessionChecks += 1;
                            });
                        }
                        return response;
                    };
                    const observeLogin = () => {
                        const login = document.getElementById('loginForm');
                        if (login?.getClientRects().length && getComputedStyle(login).visibility === 'visible') {
                            window.loginWasVisible = true;
                        }
                        requestAnimationFrame(observeLogin);
                    };
                    requestAnimationFrame(observeLogin);
                }
            ''')
            loading = page.locator('#sessionLoading')
            login = page.locator('#loginForm')
            menu = page.locator('#viewMainMenu')

            def assert_loading(check_number):
                page.wait_for_function('count => window.sessionChecks === count', arg=check_number)
                expect(loading).to_be_visible()
                expect(menu).to_be_hidden()
                expect(login).to_be_hidden()
                assert loading.locator('.spinner-border').evaluate('''async spinner => {
                    const start = getComputedStyle(spinner).transform;
                    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
                    return getComputedStyle(spinner).transform !== start;
                }'''), 'The loading circle did not rotate.'
                assert not page.evaluate('window.loginWasVisible')

            page.goto(url, wait_until='commit')
            page.wait_for_function('window.sessionChecks === 1', polling=50)
            assert held_scripts and not page.evaluate('Boolean(window.appAuth)')
            # An account change before the auth module loads must supersede the early response.
            page.evaluate("window.dispatchEvent(new StorageEvent('storage', {key: 'planos.auth.change'}))")
            page.evaluate('window.releaseSessionCheck()')
            held_scripts.pop().continue_()
            assert_loading(2)
            page.evaluate('window.releaseSessionCheck()')
            expect(login).to_be_visible()
            expect(loading).to_be_hidden()
            runner.login(page, 'admin', open_import=False)
            expect(menu).to_be_visible()

            for title in ('Prueba de eliminación', 'Otro aviso'):
                response = page.request.post(url + 'administracion/notificaciones/', form={
                    'title': title, 'message': 'Aviso de prueba', 'all_users': 'on',
                    'csrfmiddlewaretoken': page.evaluate('csrfToken()'),
                })
                assert response.ok

            page.evaluate('window.holdInboxLoad = true')
            menu.locator('[data-open-inbox]').click()
            expect(page).to_have_url(url + 'notificaciones/')
            inbox = page.locator('#inboxPanel')
            expect(inbox.get_by_role('heading', name='Buzón de notificaciones')).to_be_visible()
            expect(inbox.get_by_text('Cargando notificaciones…')).to_be_visible()
            page.wait_for_function('Boolean(window.releaseInboxLoad)')
            page.evaluate('window.holdInboxLoad = false; window.releaseInboxLoad()')
            first = inbox.locator('[data-inbox-item]').filter(has_text='Prueba de eliminación')
            second = inbox.locator('[data-inbox-item]').filter(has_text='Otro aviso')
            expect(first).to_be_visible()
            expect(second).to_be_visible()

            page.evaluate('window.holdInboxDeletes = true')
            first.get_by_role('button', name='Eliminar de mi buzón').click()
            expect(first).to_be_hidden()
            page.wait_for_function('window.releaseInboxDeletes.length === 1')
            page.evaluate('window.releaseInboxDeletes.pop()(503)')
            expect(first).to_be_visible()
            expect(inbox.get_by_role('alert')).to_contain_text('No se pudo eliminar')

            first.get_by_role('button', name='Eliminar de mi buzón').click()
            second.get_by_role('button', name='Eliminar de mi buzón').click()
            expect(inbox.get_by_text('Aún no tienes notificaciones.')).to_be_visible()
            page.wait_for_function('window.releaseInboxDeletes.length === 2')
            page.evaluate('window.releaseInboxDeletes.reverse().forEach(release => release())')
            expect(inbox.locator('[data-inbox-item]')).to_have_count(0)
            inbox.get_by_role('link', name='← Volver a los planos').click()
            expect(inbox).to_be_hidden()
            expect(menu).to_be_visible()
            expect(loading).to_be_hidden()
            page.go_forward()
            expect(inbox.get_by_text('Aún no tienes notificaciones.')).to_be_visible()
            page.go_back()
            expect(inbox).to_be_hidden()
            assert 'Prueba de eliminación' not in page.request.get(url + 'notificaciones/').text()

            menu.locator('#btnAdminister').click()
            expect(page).to_have_url(url + 'administracion/')
            page.locator('[data-open-inbox]').click()
            expect(inbox.get_by_text('Aún no tienes notificaciones.')).to_be_visible()
            inbox.get_by_role('link', name='← Volver a Administración').click()
            expect(page).to_have_url(url + 'administracion/')
            expect(inbox).to_be_hidden()
            page.get_by_role('link', name='← Volver a los planos').click()
            assert_loading(1)
            page.evaluate("window.dispatchEvent(new Event('app-session-changed'))")
            page.evaluate('window.releaseSessionCheck()')
            assert_loading(2)
            page.evaluate('window.releaseSessionCheck()')
            expect(menu).to_be_visible()
            expect(loading).to_be_hidden()
            assert not page.evaluate('window.loginWasVisible')

            page.wait_for_function('navigator.serviceWorker.controller !== null')
            context.set_offline(True)
            page.reload(wait_until='domcontentloaded')
            expect(menu).to_be_visible()
            expect(loading).to_be_hidden()
            assert not page.evaluate('window.loginWasVisible')
            assert page.evaluate('typeof window.JSZip') == 'undefined'
            workbook = b64encode((ROOT / 'examples' / 'motor_01.xlsx').read_bytes()).decode('ascii')
            assert page.evaluate('''async data => {
                const bytes = Uint8Array.from(atob(data), char => char.charCodeAt(0));
                const file = await workbookFields.normalizeUpload(new File([bytes], 'motor.xlsx'));
                const zip = await window.JSZip.loadAsync(await file.arrayBuffer());
                return Boolean(zip.file('xl/workbook.xml'));
            }''', workbook), 'The on-demand XLSX library was not available from the offline shell.'
            print('PASS: immediate inbox and dismissal with slow responses, rollback, history, and offline startup')
        finally:
            browser.close()


if __name__ == '__main__':
    runner.check_browser = check_browser
    runner.main()
