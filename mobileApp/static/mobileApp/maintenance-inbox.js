(() => {
    const inbox = document.getElementById('maintenanceInbox');
    const panel = document.getElementById('inboxPanel');
    const opener = document.querySelector('[data-open-inbox]');
    const body = inbox.querySelector('[data-inbox-body]');
    const error = inbox.querySelector('[data-inbox-error]');
    const status = inbox.querySelector('[data-inbox-status]');
    const retry = inbox.querySelector('[data-inbox-retry]');
    const back = inbox.querySelector('[data-inbox-back]');
    const adminLink = inbox.querySelector('[data-inbox-admin]');
    const returnUrl = location.href;
    const directUser = body.firstElementChild?.dataset.user;
    const userId = () => typeof appState === 'undefined'
        ? document.documentElement.dataset.sessionUser || directUser || ''
        : String(appState.user?.id || '');
    const visible = () => !document.hidden && (!panel || panel.open);
    const plainClick = event => !event.defaultPrevented && event.button === 0 &&
        !event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey;
    let submitting = false;
    let pending = 0;
    let version = 0;
    let reading;
    let lightboxOpener = null;

    const lightbox = document.createElement('dialog');
    lightbox.className = 'evidence-lightbox';
    lightbox.dataset.evidenceLightbox = '';
    lightbox.setAttribute('aria-labelledby', 'evidenceLightboxTitle');
    lightbox.innerHTML = `
      <div class="evidence-lightbox-bar">
        <button type="button" class="btn btn-light btn-sm" data-evidence-close>← Volver</button>
        <span id="evidenceLightboxTitle" class="evidence-lightbox-title" data-evidence-caption></span>
        <button type="button" class="btn-close btn-close-white" data-evidence-close aria-label="Cerrar imagen" title="Cerrar imagen"></button>
      </div>
      <div class="evidence-lightbox-stage" data-evidence-stage>
        <p class="evidence-lightbox-status" data-evidence-status role="status" hidden></p>
        <img class="evidence-lightbox-img" data-evidence-img alt="">
      </div>`;
    inbox.append(lightbox);
    const lightboxTitle = lightbox.querySelector('[data-evidence-caption]');
    const lightboxStage = lightbox.querySelector('[data-evidence-stage]');
    const lightboxStatus = lightbox.querySelector('[data-evidence-status]');
    const lightboxImg = lightbox.querySelector('[data-evidence-img]');

    function openEvidenceLightbox(link) {
        lightboxOpener = link;
        const label = link.dataset.evidenceTitle || link.querySelector('img')?.alt || 'Imagen adjunta';
        lightboxTitle.textContent = label;
        lightboxImg.alt = label;
        lightboxImg.hidden = true;
        lightboxImg.removeAttribute('src');
        lightboxStatus.textContent = 'Cargando imagen…';
        lightboxStatus.hidden = false;
        lightboxImg.onload = () => {
            if (!lightbox.open) return;
            lightboxStatus.hidden = true;
            lightboxImg.hidden = false;
        };
        lightboxImg.onerror = () => {
            if (!lightbox.open) return;
            lightboxImg.hidden = true;
            lightboxStatus.textContent = 'No se pudo cargar la imagen.';
            lightboxStatus.hidden = false;
        };
        if (!lightbox.open) lightbox.showModal();
        lightboxImg.src = link.href;
    }

    lightbox.addEventListener('click', event => {
        if (event.target.closest('[data-evidence-close]') || event.target === lightbox || event.target === lightboxStage) {
            lightbox.close();
        }
    });
    lightbox.addEventListener('cancel', event => {
        event.stopPropagation();
    });
    lightbox.addEventListener('close', () => {
        lightboxImg.onload = null;
        lightboxImg.onerror = null;
        lightboxImg.hidden = true;
        lightboxImg.removeAttribute('src');
        lightboxStatus.hidden = true;
        lightboxStatus.textContent = '';
        if (lightboxOpener?.isConnected) lightboxOpener.focus();
        lightboxOpener = null;
    });

    inbox.addEventListener('click', event => {
        const link = event.target.closest('a[data-evidence-preview]');
        if (!link || !plainClick(event)) return;
        event.preventDefault();
        openEvidenceLightbox(link);
    });

    function showError(message = '') {
        error.textContent = message;
        error.hidden = !message;
    }

    function showStatus(message = '', failed = false) {
        if (!status) return;
        status.textContent = message;
        status.hidden = !message;
        retry.hidden = !failed;
    }

    function prepareDevice() {
        document.dispatchEvent(new CustomEvent('inbox-device-ready', {
            detail: body.querySelector('#deviceNotifications'),
        }));
    }

    function writing() {
        return Boolean(inbox.querySelector('dialog[open], details[open]')) || Array.from(body.querySelectorAll(
            '[data-maintenance-submit] input:not([type="hidden"]), [data-maintenance-submit] textarea'
        )).some(field => field.value);
    }

    async function refreshInbox({ preload = false, force = false } = {}) {
        const user = userId();
        if (!user || reading || pending || submitting || (!preload && !visible()) || writing()) return;
        const content = body.firstElementChild;
        const request = reading = new AbortController();
        const originalVersion = version;
        const current = () => version === originalVersion && userId() === user;
        const options = { cache: 'no-store', credentials: 'same-origin', signal: request.signal };
        if (!content) showStatus('Cargando notificaciones…');
        try {
            if (content && !force) {
                const changesUrl = new URL(inbox.dataset.changesUrl, location.origin);
                changesUrl.searchParams.set('revision', content.dataset.revision);
                const check = await fetch(changesUrl, options);
                if (!check.ok) throw new Error();
                if (!(await check.json()).changed || !current() || writing()) return;
            }
            const url = new URL(panel ? opener.href : location.href);
            url.searchParams.set('partial', '1');
            const response = await fetch(url, options);
            if (!response.ok || response.redirected) throw new Error();
            const template = document.createElement('template');
            template.innerHTML = await response.text();
            const next = template.content.querySelector('[data-inbox-content]');
            if (!current() || submitting || writing()) return;
            if (next?.dataset.user !== user) throw new Error();
            if (content) {
                const focused = document.activeElement.closest('[data-inbox-dismiss]');
                content.querySelector('[data-inbox-items]').replaceWith(next.querySelector('[data-inbox-items]'));
                content.dataset.revision = next.dataset.revision;
                if (focused) {
                    const replacement = Array.from(content.querySelectorAll('[data-inbox-dismiss]'))
                        .find(form => form.action === focused.action);
                    (replacement?.querySelector('button') || inbox.querySelector('nav a')).focus();
                }
            } else {
                body.append(next);
                if (visible()) prepareDevice();
            }
            if (adminLink) adminLink.hidden = next.dataset.canReply !== 'true';
            showStatus();
            document.dispatchEvent(new CustomEvent('inbox-content-updated'));
        } catch {
            if (current() && !content) showStatus('No se pudo cargar el buzón.', true);
        } finally {
            if (reading === request) reading = null;
        }
    }

    async function dismiss(form) {
        const item = form.closest('[data-inbox-item]');
        const list = item.parentElement;
        const emptyMessage = list.querySelector('[data-inbox-empty]');
        const firstVisible = () => list.querySelector('[data-inbox-item]:not([hidden])');
        const hasVisibleItems = () => Boolean(firstVisible() || body.querySelector('[data-review-item]'));
        showError();
        pending += 1;
        version += 1;
        reading?.abort();
        const wasFocused = item.contains(document.activeElement);
        item.hidden = true;
        emptyMessage.hidden = hasVisibleItems();
        if (wasFocused) {
            (list.querySelector('[data-inbox-item]:not([hidden]) [data-inbox-dismiss] button') ||
                inbox.querySelector('nav a')).focus();
        }
        try {
            const response = await fetch(form.action, {
                method: 'POST', credentials: 'same-origin', cache: 'no-store', keepalive: true,
                redirect: 'error', headers: {
                    'Accept': 'application/json',
                    'X-CSRFToken': form.elements.csrfmiddlewaretoken.value,
                },
            });
            // A second device may have already removed this item.
            if (response.status !== 204 && response.status !== 404) throw new Error();
            item.remove();
        } catch {
            item.hidden = false;
            if (item.isConnected) showError('No se pudo eliminar la notificación. Puedes volver a intentarlo.');
        } finally {
            pending -= 1;
            emptyMessage.hidden = hasVisibleItems();
            if (!firstVisible() && item.parentElement !== list && list.isConnected &&
                    inbox.querySelector('[data-inbox-pages]')) refreshInbox({ force: true });
        }
    }

    inbox.addEventListener('submit', event => {
        if (event.defaultPrevented || event.target.method === 'dialog') return;
        const form = event.target;
        if (form.matches('[data-inbox-dismiss]')) {
            event.preventDefault();
            if (!submitting && !form.closest('[data-inbox-item]').hidden) dismiss(form);
        } else if (submitting) {
            event.preventDefault();
        } else {
            submitting = true;
            if (form.matches('[data-maintenance-submit]') && event.submitter) {
                event.submitter.disabled = true;
                event.submitter.textContent = 'Enviando…';
            }
        }
    });
    inbox.addEventListener('change', ({ target }) => {
        if (!target.matches('[data-maintenance-submit] input[type="file"]')) return;
        const files = Array.from(target.files);
        target.setCustomValidity(files.length > 3 ? 'Puedes adjuntar hasta 3 imágenes.'
            : files.some(file => file.size > 5 * 1024 * 1024) ? 'Cada imagen debe pesar hasta 5 MB.' : '');
        target.reportValidity();
    });

    function resetInbox() {
        if (lightbox.open) lightbox.close();
        version += 1;
        reading?.abort();
        reading = null;
        body.replaceChildren();
        if (!panel) {
            location.replace(inbox.querySelector('nav a').href);
            return;
        }
        if (adminLink) adminLink.hidden = true;
        showStatus();
        showError();
        if (panel.open) {
            panel.close();
            history.replaceState(null, '', returnUrl);
        }
    }

    if (panel && opener) {
        const showPanel = () => {
            if (!panel.open) panel.showModal();
            prepareDevice();
            refreshInbox();
        };
        opener.addEventListener('click', event => {
            if (!plainClick(event) || !userId()) return;
            event.preventDefault();
            history.pushState({ notificationInbox: true }, '', opener.href);
            showPanel();
        });
        const preload = () => {
            if (!body.firstElementChild && !panel.open) refreshInbox({ preload: true });
        };
        opener.addEventListener('pointerenter', preload);
        opener.addEventListener('focus', preload);
        back.addEventListener('click', event => {
            if (!plainClick(event)) return;
            event.preventDefault();
            history.back();
        });
        panel.addEventListener('cancel', event => {
            event.preventDefault();
            history.back();
        });
        window.addEventListener('popstate', () => {
            if (history.state?.notificationInbox && userId()) {
                if (!panel.open) showPanel();
            } else if (panel.open) panel.close();
        });
        retry.addEventListener('click', () => refreshInbox({ force: true }));
        window.addEventListener('app-user-changed', resetInbox);
    } else {
        prepareDevice();
    }

    const channel = window.appStartupSession?.channel ||
        (typeof BroadcastChannel === 'function' ? new BroadcastChannel('planos-auth-session') : null);
    channel?.addEventListener('message', resetInbox);
    window.addEventListener('storage', event => {
        if (event.key === 'planos.auth.change') resetInbox();
    });
    window.addEventListener('pageshow', event => {
        if (!event.persisted) return;
        submitting = false;
        refreshInbox();
    });
    document.addEventListener('visibilitychange', refreshInbox);
    window.addEventListener('online', refreshInbox);
    window.setInterval(refreshInbox, 4000);
})();
