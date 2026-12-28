const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const inboxJsPath = path.join(__dirname, '..', 'mobileApp', 'static', 'mobileApp', 'maintenance-inbox.js');
const inboxCssPath = path.join(__dirname, '..', 'mobileApp', 'static', 'mobileApp', 'maintenance-inbox.css');
const managementCssPath = path.join(__dirname, '..', 'mobileApp', 'static', 'mobileApp', 'management.css');

function makeNode(tag, attrs = {}) {
    const listeners = {};
    const children = [];
    const node = {
        tagName: tag.toUpperCase(),
        hidden: Boolean(attrs.hidden),
        disabled: false,
        textContent: attrs.textContent || '',
        className: '',
        dataset: { ...(attrs.dataset || {}) },
        attributes: {},
        children,
        parentElement: null,
        isConnected: true,
        open: false,
        setAttribute(k, v) { this.attributes[k] = String(v); },
        getAttribute(k) { return this.attributes[k]; },
        append(...nodes) {
            for (const child of nodes) {
                child.parentElement = this;
                children.push(child);
            }
        },
        replaceChildren(...nodes) {
            children.length = 0;
            this.append(...nodes);
        },
        remove() {
            if (!this.parentElement) return;
            const idx = this.parentElement.children.indexOf(this);
            if (idx >= 0) this.parentElement.children.splice(idx, 1);
            this.parentElement = null;
        },
        addEventListener(type, fn) {
            listeners[type] = listeners[type] || [];
            listeners[type].push(fn);
        },
        dispatch(type, event = {}) {
            const ev = {
                type,
                defaultPrevented: false,
                preventDefault() { this.defaultPrevented = true; },
                stopPropagation() {},
                ...event,
            };
            for (const fn of (listeners[type] || [])) fn(ev);
            return ev;
        },
        querySelector(sel) {
            return this.querySelectorAll(sel)[0] || null;
        },
        querySelectorAll(sel) {
            const out = [];
            const visit = (cur) => {
                for (const child of cur.children) {
                    if (matches(child, sel)) out.push(child);
                    visit(child);
                }
            };
            visit(this);
            return out;
        },
        matches(sel) { return matches(this, sel); },
        closest(sel) {
            let cur = this;
            while (cur) {
                if (matches(cur, sel)) return cur;
                cur = cur.parentElement;
            }
            return null;
        },
        focus() {},
        showModal() { this.open = true; },
        close() { this.open = false; },
    };
    return node;
}

function matches(node, selector) {
    return selector.split(',').some((part) => {
        const s = part.trim();
        if (s === 'button[type="submit"]') return node.tagName === 'BUTTON' && node.attributes.type === 'submit';
        if (s === '[data-close-dialog]') return node.attributes['data-close-dialog'] !== undefined || node.dataset.closeDialog !== undefined;
        if (s === '[data-maintenance-submit]') return node.dataset.maintenanceSubmit !== undefined;
        if (s === '[data-action-progress-form]') return node.dataset.actionProgressForm !== undefined;
        if (s === '[data-action-progress]') return node.dataset.actionProgress !== undefined;
        if (s === '[data-inbox-dismiss]') return node.dataset.inboxDismiss !== undefined;
        if (s === '[data-inbox-sync-indicator]') return node.dataset.inboxSyncIndicator !== undefined;
        if (s === '[data-inbox-status]') return node.dataset.inboxStatus !== undefined;
        if (s === '[data-inbox-error]') return node.dataset.inboxError !== undefined;
        if (s === '[data-inbox-retry]') return node.dataset.inboxRetry !== undefined;
        if (s === '[data-inbox-back]') return node.dataset.inboxBack !== undefined;
        if (s === '[data-inbox-admin]') return node.dataset.inboxAdmin !== undefined;
        if (s === '[data-inbox-body]') return node.dataset.inboxBody !== undefined;
        if (s === '[data-inbox-items]') return node.dataset.inboxItems !== undefined;
        if (s === '[data-inbox-content]') return node.dataset.inboxContent !== undefined;
        if (s === 'dialog[open]') return node.tagName === 'DIALOG' && node.open;
        if (s === 'details[open]') return node.tagName === 'DETAILS' && node.open;
        if (s.startsWith('.')) return node.className.split(/\s+/).includes(s.slice(1));
        return false;
    });
}

function createHarness({ fetchImpl }) {
    const syncIndicator = makeNode('div', { hidden: true, dataset: { inboxSyncIndicator: '' } });
    const items = makeNode('div', { dataset: { inboxItems: '' }, textContent: 'notificaciones-previas' });
    const content = makeNode('div', { dataset: { inboxContent: '', user: '7', revision: 'rev-1' } });
    content.append(items);
    const body = makeNode('div', { dataset: { inboxBody: '' } });
    body.append(content);
    Object.defineProperty(body, 'firstElementChild', { get: () => body.children[0] || null });
    const errorEl = makeNode('p', { hidden: true, dataset: { inboxError: '' } });
    const inbox = makeNode('main', { dataset: { changesUrl: '/notificaciones/cambios/' } });
    inbox.append(syncIndicator, errorEl, body);

    const timeouts = [];
    const intervals = new Map();
    let nextTimerId = 1;
    let nowMs = 1000;
    const windowListeners = {};

    const doc = {
        hidden: false,
        activeElement: makeNode('body'),
        documentElement: { dataset: { sessionUser: '7' } },
        getElementById(id) { return id === 'maintenanceInbox' ? inbox : null; },
        querySelector() { return null; },
        createElement(tag) { return makeNode(tag); },
        addEventListener() {},
        dispatchEvent() {},
    };
    const win = {
        setInterval(fn) {
            const id = nextTimerId++;
            intervals.set(id, fn);
            return id;
        },
        clearInterval(id) { intervals.delete(id); },
        setTimeout(fn) {
            const id = nextTimerId++;
            timeouts.push({ id, fn });
            return id;
        },
        clearTimeout(id) {
            const idx = timeouts.findIndex(t => t.id === id);
            if (idx >= 0) timeouts.splice(idx, 1);
        },
        addEventListener(type, fn) {
            windowListeners[type] = windowListeners[type] || [];
            windowListeners[type].push(fn);
        },
        dispatchWindow(type, event = {}) {
            for (const fn of (windowListeners[type] || [])) fn(event);
        },
    };
    const ctx = {
        document: doc,
        window: win,
        location: { href: 'https://example.test/notificaciones/', origin: 'https://example.test' },
        URL,
        AbortController,
        CustomEvent: function (name, detail) { this.name = name; this.detail = detail; },
        performance: { now: () => nowMs },
        fetch: fetchImpl,
        BroadcastChannel: undefined,
        history: { replaceState() {}, pushState() {}, back() {} },
        Array, Boolean, Object, String, Number, Date, Promise,
    };
    const src = fs.readFileSync(inboxJsPath, 'utf8');
    vm.runInNewContext(src, ctx);
    return {
        inbox,
        body,
        items,
        syncIndicator,
        timeouts,
        intervals,
        win,
        advance(ms) {
            nowMs += ms;
            for (const fn of intervals.values()) fn();
        },
        flushTimeouts() {
            while (timeouts.length) {
                const entry = timeouts.shift();
                entry.fn();
            }
        },
    };
}

test('inbox spinner shows during cloud check, keeps existing notifications visible, and hides when unchanged', async () => {
    let resolveCheck;
    const h = createHarness({
        fetchImpl: () => new Promise((resolve) => { resolveCheck = resolve; }),
    });
    assert.equal(h.syncIndicator.hidden, false, 'spinner should show while checking for recent notifications');
    assert.equal(h.items.hidden, false, 'already-loaded notifications must stay visible');
    assert.equal(h.body.firstElementChild.children[0], h.items, 'existing notifications node must not be cleared');

    resolveCheck({ ok: true, json: async () => ({ changed: false }) });
    await new Promise(r => setImmediate(r));
    await new Promise(r => setImmediate(r));
    assert.equal(h.syncIndicator.hidden, true, 'spinner must disappear when no new notifications exist');
    assert.equal(h.items.hidden, false);
    assert.equal(h.body.firstElementChild.children[0], h.items);
});

test('inbox spinner hides cleanly on network error without hiding existing notifications', async () => {
    let rejectCheck;
    const h = createHarness({
        fetchImpl: () => new Promise((_, reject) => { rejectCheck = reject; }),
    });
    assert.equal(h.syncIndicator.hidden, false);
    rejectCheck(new Error('offline'));
    await new Promise(r => setImmediate(r));
    await new Promise(r => setImmediate(r));
    assert.equal(h.syncIndicator.hidden, true);
    assert.equal(h.items.hidden, false);
});

test('action progress bar shows for maintenance/repair forms, preserves submitter until next tick, and restores on pageshow', async () => {
    const h = createHarness({
        fetchImpl: async () => ({ ok: true, json: async () => ({ changed: false }) }),
    });
    await new Promise(r => setImmediate(r));

    // Decide maintenance (accept button carries decision=accept)
    const decideForm = makeNode('form', { dataset: { actionProgressForm: '', actionProgressLabel: 'Procesando mantención…' } });
    const acceptBtn = makeNode('button', { textContent: 'Aceptar mantención', dataset: { actionProgressLabel: 'Confirmando mantención…' } });
    acceptBtn.setAttribute('type', 'submit');
    const rejectBtn = makeNode('button', { textContent: 'Rechazar y volver a avisar', dataset: { actionProgressLabel: 'Rechazando mantención…' } });
    rejectBtn.setAttribute('type', 'submit');
    decideForm.append(acceptBtn, rejectBtn);
    h.items.append(decideForm);

    const first = h.inbox.dispatch('submit', { target: decideForm, submitter: acceptBtn });
    assert.equal(first.defaultPrevented, false, 'form submission must proceed natively');
    assert.equal(acceptBtn.disabled, false, 'submitter must NOT be disabled synchronously so name/value POSTs');
    const bar = decideForm.querySelector('[data-action-progress]');
    assert.ok(bar, 'progress bar must appear inside submitted form');
    assert.equal(bar.querySelector('.inbox-action-progress-label').textContent, 'Confirmando mantención…');
    assert.equal(bar.querySelector('.inbox-action-progress-timer').textContent, '0,0 s');

    h.advance(1200);
    assert.equal(bar.querySelector('.inbox-action-progress-timer').textContent, '1,2 s');

    h.flushTimeouts();
    assert.equal(acceptBtn.disabled, true, 'buttons disable on next tick after submit starts');
    assert.equal(rejectBtn.disabled, true);

    const dup = h.inbox.dispatch('submit', { target: decideForm, submitter: rejectBtn });
    assert.equal(dup.defaultPrevented, true, 'double submits must remain blocked');

    // bfcache restore resets bar and buttons
    h.win.dispatchWindow('pageshow', { persisted: true });
    assert.equal(decideForm.querySelector('[data-action-progress]'), null);
    assert.equal(acceptBtn.disabled, false);
    assert.equal(rejectBtn.disabled, false);

    // Review repair dynamic label based on repair_decision select
    const reviewForm = makeNode('form', { dataset: { actionProgressForm: '', actionProgressLabel: 'Confirmando revisión…' } });
    reviewForm.elements = { repair_decision: { value: 'reject' }, maintenance_decision: { value: '' } };
    const confirmBtn = makeNode('button', { textContent: 'Confirmar revisión' });
    confirmBtn.setAttribute('type', 'submit');
    reviewForm.append(confirmBtn);
    h.items.append(reviewForm);

    h.inbox.dispatch('submit', { target: reviewForm, submitter: confirmBtn });
    assert.equal(reviewForm.querySelector('.inbox-action-progress-label').textContent, 'Rechazando arreglo…');

    h.win.dispatchWindow('pageshow', { persisted: true });
    reviewForm.elements.repair_decision.value = 'accept';
    h.inbox.dispatch('submit', { target: reviewForm, submitter: confirmBtn });
    assert.equal(reviewForm.querySelector('.inbox-action-progress-label').textContent, 'Confirmando arreglo…');

    // Submit maintenance form preserves 'Enviando…' and restores label on pageshow
    h.win.dispatchWindow('pageshow', { persisted: true });
    const submitMaint = makeNode('form', { dataset: { maintenanceSubmit: '', actionProgressForm: '', actionProgressLabel: 'Enviando mantención a revisión…' } });
    const sendBtn = makeNode('button', { textContent: 'Enviar a revisión' });
    sendBtn.setAttribute('type', 'submit');
    submitMaint.append(sendBtn);
    h.items.append(submitMaint);
    h.inbox.dispatch('submit', { target: submitMaint, submitter: sendBtn });
    assert.equal(sendBtn.textContent, 'Enviando…');
    assert.equal(submitMaint.querySelector('.inbox-action-progress-label').textContent, 'Enviando mantención a revisión…');
    h.win.dispatchWindow('pageshow', { persisted: true });
    assert.equal(sendBtn.textContent, 'Enviar a revisión');
});

test('both inbox stylesheets define the spinner and action progress bar styles', () => {
    for (const cssPath of [inboxCssPath, managementCssPath]) {
        const css = fs.readFileSync(cssPath, 'utf8');
        assert.ok(css.includes('.inbox-sync-spinner'), `${cssPath} missing .inbox-sync-spinner`);
        assert.ok(css.includes('.inbox-spinner-ring'), `${cssPath} missing .inbox-spinner-ring`);
        assert.ok(css.includes('.inbox-action-progress'), `${cssPath} missing .inbox-action-progress`);
        assert.ok(css.includes('.inbox-action-progress-fill'), `${cssPath} missing .inbox-action-progress-fill`);
    }
});
