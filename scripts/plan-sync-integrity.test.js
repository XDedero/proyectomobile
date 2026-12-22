const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const staticDir = path.join(__dirname, '../mobileApp/static/mobileApp');

function extractFunction(src, header) {
    const start = src.indexOf(header);
    assert.ok(start >= 0, `${header} should exist`);
    let depth = 0;
    let opened = false;
    for (let i = start; i < src.length; i++) {
        if (src[i] === '{') { depth++; opened = true; }
        else if (src[i] === '}' && opened) {
            depth--;
            if (depth === 0) return src.slice(start, i + 1);
        }
    }
    throw new Error(`Unclosed function: ${header}`);
}

function makeFakeElement(tag) {
    return {
        tagName: String(tag || 'DIV').toUpperCase(),
        className: '',
        textContent: '',
        returnValue: '',
        disabled: false,
        children: [],
        attributes: {},
        listeners: {},
        setAttribute(k, v) { this.attributes[k] = String(v); },
        addEventListener(name, fn, opts) {
            this.listeners[name] = this.listeners[name] || [];
            this.listeners[name].push({ fn, once: Boolean(opts?.once) });
        },
        dispatchEvent(evt) {
            const list = (this.listeners[evt.type] || []).slice();
            this.listeners[evt.type] = list.filter(x => !x.once);
            for (const item of list) item.fn(evt);
        },
        append(...nodes) { this.children.push(...nodes); },
        replaceChildren(...nodes) { this.children = [...nodes]; },
        querySelector(sel) {
            if (sel === 'h2') return this._h2 || (this._h2 = makeFakeElement('H2'));
            if (sel === 'p') return this._p || (this._p = makeFakeElement('P'));
            if (sel === '[value="accept"]') return this._accept || (this._accept = makeFakeElement('BUTTON'));
            return null;
        },
        showModal() { this.open = true; },
        close(val) { this.returnValue = val; this.open = false; this.dispatchEvent({ type: 'close' }); },
        remove() { this.removed = true; },
    };
}

function collectText(node) {
    if (!node) return '';
    return [node.textContent || '', ...(node.children || []).map(collectText)].join(' ');
}

test('samePlanIdentity never confuses distinct cloud_key plans that share numeric plan_id', () => {
    const offlineSrc = fs.readFileSync(path.join(staticDir, 'pwa-offline.js'), 'utf8');
    const fnSrc = extractFunction(offlineSrc, 'function samePlanIdentity(');
    const ctx = {};
    vm.runInNewContext(fnSrc, ctx);
    const same = ctx.samePlanIdentity;

    assert.equal(same(
        { kind: 'pdf', plan_id: 10, cloud_key: 'project_a', cloud_origin: 'drv_a' },
        { kind: 'pdf', plan_id: 10, cloud_key: 'project_b', cloud_origin: 'drv_b' },
    ), false);
    assert.equal(same(
        { kind: 'pdf', plan_id: 10, cloud_key: 'project_a', cloud_origin: 'drv_a' },
        { kind: 'pdf', plan_id: 99, cloud_key: 'project_a', cloud_origin: 'drv_a' },
    ), true);
    assert.equal(same(
        { kind: 'pdf', plan_id: 10, cloud_key: '', cloud_origin: 'drv_a' },
        { kind: 'pdf', plan_id: 10, cloud_key: '', cloud_origin: 'drv_b' },
    ), false);
    assert.equal(same(
        { kind: 'pdf', plan_id: 10, cloud_key: '', cloud_origin: '' },
        { kind: 'pdf', plan_id: 10, cloud_key: '', cloud_origin: '' },
    ), true);
    assert.equal(same(
        { kind: 'pdf', plan_id: 10, cloud_key: 'project_a', cloud_origin: '' },
        { kind: 'pdf', plan_id: 10, cloud_key: '', cloud_origin: '' },
    ), false);
});

test('purgeByTombstones removes only tombstoned downloads and leaves active and unsynced local plans intact', async () => {
    const offlineSrc = fs.readFileSync(path.join(staticDir, 'pwa-offline.js'), 'utf8');
    const cleared = [];
    const owner = 'user-1';
    const rows = [
        { key: 'u|pdf|project_del', user: owner, kind: 'pdf', cloud_key: 'project_del', cloud_origin: 'drv_del' },
        { key: 'u|pdf|project_keep', user: owner, kind: 'pdf', cloud_key: 'project_keep', cloud_origin: 'drv_keep' },
        { key: 'u|pdf|project_local', user: owner, kind: 'pdf', cloud_key: 'project_local', cloud_origin: '' },
    ];
    const fnSrc = extractFunction(offlineSrc, 'async function purgeByTombstones(');
    const ctx = {
        ready: Promise.resolve(),
        account: { id: owner },
        storage: async () => rows,
        clearDownloadedPlan: async row => { cleared.push(row.key); },
        Array, Set,
    };
    vm.runInNewContext(fnSrc, ctx);
    const count = await ctx.purgeByTombstones([
        { cloud_key: 'project_del', cloud_origin: 'drv_del' },
        { cloud_key: '', cloud_origin: '' },
    ]);
    assert.equal(count, 1);
    assert.deepEqual(cleared, ['u|pdf|project_del']);
});

test('confirmPlanDeletion renders summary, duplicate warning, and handles accept/cancel', async () => {
    const confirmSrc = fs.readFileSync(path.join(staticDir, 'app-confirm.js'), 'utf8');
    const createdDialog = makeFakeElement('DIALOG');
    const ctx = {
        document: {
            body: makeFakeElement('BODY'),
            createElement: tag => tag === 'dialog' ? createdDialog : makeFakeElement(tag),
            querySelector: () => null,
        },
        window: {},
        Date, Number, String, Promise,
    };
    vm.runInNewContext(confirmSrc, ctx);

    const cancelPromise = ctx.window.confirmPlanDeletion({
        name: 'MOTORES VTI',
        date: '2026-12-21T18:55:53.266Z',
        markerCount: 12,
        cloudKey: 'project_982e4a7eb7c0485abb839b014444c825',
        duplicateWarning: true,
    });
    const text = collectText(createdDialog.querySelector('p'));
    assert.match(text, /MOTORES VTI/);
    assert.match(text, /12/);
    assert.match(text, /4444c825/);
    assert.match(text, /nombre parecido/);
    assert.equal(createdDialog.querySelector('[value="accept"]').textContent, 'Sí, eliminar este plano');
    assert.equal(createdDialog.querySelector('[value="accept"]').className, 'btn btn-danger');
    createdDialog.close('cancel');
    assert.equal(await cancelPromise, false);

    const acceptPromise = ctx.window.confirmPlanDeletion({
        name: 'MOTORES VTI',
        duplicateWarning: false,
    });
    assert.doesNotMatch(collectText(createdDialog.querySelector('p')), /nombre parecido/);
    createdDialog.close('accept');
    assert.equal(await acceptPromise, true);
});

test('project-workflow polls every 4s when saved plans modal is open and uses confirmPlanDeletion', () => {
    const wfSrc = fs.readFileSync(path.join(staticDir, 'project-workflow.js'), 'utf8');
    assert.ok(wfSrc.includes('showingLibrary ? 4000 : 15000'));
    assert.ok(wfSrc.includes('window.confirmPlanDeletion'));
    assert.ok(wfSrc.includes('pwa-catalog-changed'));
    assert.ok(wfSrc.includes('purgeByTombstones'));
    assert.ok(wfSrc.includes('notifyCatalogChanged'));
    assert.ok(wfSrc.includes('cloud_delete_url'));
});
