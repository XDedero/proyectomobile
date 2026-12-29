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
        { key: 'u|pdf|project_del', user: owner, kind: 'pdf', plan_id: 1, cloud_key: 'project_del', cloud_origin: 'drv_del', detail_url: '/api/pdf/plans/1/' },
        { key: 'u|pdf|project_keep', user: owner, kind: 'pdf', plan_id: 2, cloud_key: 'project_keep', cloud_origin: 'drv_keep', detail_url: '/api/pdf/plans/2/' },
        { key: 'u|pdf|project_local', user: owner, kind: 'pdf', plan_id: 3, cloud_key: 'project_local', cloud_origin: '', detail_url: '/api/pdf/plans/3/' },
    ];
    const fnSrc = extractFunction(offlineSrc, 'async function purgeByTombstones(');
    const ctx = {
        ready: Promise.resolve(),
        account: { id: owner },
        storage: async () => rows,
        clearDownloadedPlan: async row => { cleared.push(row.key); },
        window: { relOffline: { state: async () => ({ rows: [] }) } },
        all: async () => [],
        location: { href: 'http://localhost/' },
        URL, Array, Set, String, Promise,
    };
    vm.runInNewContext(fnSrc, ctx);
    const count = await ctx.purgeByTombstones([
        { cloud_key: 'project_del', cloud_origin: 'drv_del' },
        { cloud_key: '', cloud_origin: '' },
    ]);
    assert.equal(count, 1);
    assert.deepEqual(cleared, ['u|pdf|project_del']);
});

test('purgeByTombstones skips copies with pending/error/conflict work and only counts successful removals', async () => {
    const offlineSrc = fs.readFileSync(path.join(staticDir, 'pwa-offline.js'), 'utf8');
    const owner = 'user-1';
    const rows = [
        { key: 'flag_dirty', user: owner, kind: 'pdf', plan_id: 10, cloud_key: 'project_flag_dirty', cloud_origin: 'drv_1', has_pending_changes: true },
        { key: 'st_pending', user: owner, kind: 'pdf', plan_id: 11, cloud_key: 'project_st_pending', cloud_origin: 'drv_2', cloud_status: 'pending' },
        { key: 'st_uploaded', user: owner, kind: 'pdf', plan_id: 12, cloud_key: 'project_st_uploaded', cloud_origin: 'drv_3', cloud_status: 'uploaded' },
        { key: 'st_partial', user: owner, kind: 'pdf', plan_id: 13, cloud_key: 'project_st_partial', cloud_origin: 'drv_4', cloud_status: 'partial' },
        { key: 'st_error', user: owner, kind: 'pdf', plan_id: 14, cloud_key: 'project_st_error', cloud_origin: 'drv_5', cloud_status: 'error' },
        { key: 'op_entity', user: owner, kind: 'pdf', plan_id: 15, cloud_key: 'project_op_entity', cloud_origin: 'drv_6', detail_url: '/api/pdf/plans/15/' },
        { key: 'op_plan_id', user: owner, kind: 'pdf', plan_id: 16, cloud_key: 'project_op_pid', cloud_origin: 'drv_7', detail_url: '/api/pdf/plans/16/' },
        { key: 'op_detail', user: owner, kind: 'pdf', plan_id: 17, cloud_key: 'project_op_detail', cloud_origin: 'drv_8', detail_url: '/api/pdf/plans/17/' },
        { key: 'op_outbox', user: owner, kind: 'pdf', plan_id: 18, cloud_key: 'project_op_outbox', cloud_origin: 'drv_9', detail_url: '/api/pdf/plans/18/' },
        { key: 'clean_done', user: owner, kind: 'pdf', plan_id: 19, cloud_key: 'project_clean_done', cloud_origin: 'drv_10', cloud_status: 'synced', detail_url: '/api/pdf/plans/19/' },
        { key: 'clean_fail', user: owner, kind: 'pdf', plan_id: 20, cloud_key: 'project_clean_fail', cloud_origin: 'drv_11', cloud_status: 'synced', detail_url: '/api/pdf/plans/20/' },
    ];
    const attempted = [];
    const fnSrc = extractFunction(offlineSrc, 'async function purgeByTombstones(');
    const ctx = {
        ready: Promise.resolve(),
        account: { id: owner },
        storage: async () => rows,
        clearDownloadedPlan: async row => {
            attempted.push(row.key);
            if (row.key === 'clean_fail') throw new Error('IndexedDB write failed');
        },
        window: {
            relOffline: {
                state: async () => ({
                    rows: [
                        { entity: 'pdf/project_op_entity', state: 'conflict' },
                        { plan_id: 16, state: 'pending' },
                        { detail: 'http://localhost/api/pdf/plans/17/?x=1', state: 'error' },
                        { entity: 'project_clean_done', state: 'done' },
                    ],
                }),
            },
        },
        all: async () => [
            { entity: 'project_op_outbox', state: 'pending' },
            { entity: 'project_clean_fail', state: 'done' },
        ],
        location: { href: 'http://localhost/' },
        URL, Array, Set, String, Promise,
    };
    vm.runInNewContext(fnSrc, ctx);
    const tombstones = rows.map(row => ({ cloud_key: row.cloud_key, cloud_origin: row.cloud_origin }));
    const count = await ctx.purgeByTombstones(tombstones);
    assert.deepEqual(attempted, ['clean_done', 'clean_fail']);
    assert.equal(count, 1);
});

test('project-workflow tombstone handling preserves open plans with unsynced local work', async () => {
    const wfSrc = fs.readFileSync(path.join(staticDir, 'project-workflow.js'), 'utf8');
    const helperSrc = extractFunction(wfSrc, 'async function isOpenPlanProtectedFromDeletion(');
    const listStart = wfSrc.indexOf('async function listSaved({ quiet = false, statusOnly = false } = {}) {');
    assert.ok(listStart >= 0, 'listSaved should exist');
    const bodyStart = wfSrc.indexOf(') {', listStart) + 2;
    let depth = 0;
    let listEnd = -1;
    for (let i = bodyStart; i < wfSrc.length; i++) {
        if (wfSrc[i] === '{') depth++;
        else if (wfSrc[i] === '}') {
            depth--;
            if (depth === 0) { listEnd = i + 1; break; }
        }
    }
    assert.ok(listEnd > bodyStart, 'listSaved body should close');
    const listSavedSrc = wfSrc.slice(listStart, listEnd);

    async function runScenario({ plan, liveSending = false, stateRows = [] }) {
        let removedCount = 0;
        let excelResetCount = 0;
        const statuses = [];
        const tombstones = [{ cloud_key: 'project_tomb', cloud_origin: 'drv_tomb' }];
        const ctx = {
            appState: { user: { id: 1 } },
            libraryRequestVersion: 0,
            ownHistory: false,
            localRows: [],
            cloudRows: [],
            deviceRows: [],
            librarySignature: null,
            libraryLoading: false,
            deleting: false,
            active: null,
            saving: false,
            lastCatalogRevision: '',
            navigator: { onLine: true },
            window: {
                pdfWorkflow: {
                    currentPlan: plan,
                    removeDeleted() { removedCount++; },
                },
                planExcel: {
                    reset() { excelResetCount++; },
                },
                relOffline: {
                    liveSending,
                    purgeByTombstones: async () => 0,
                    state: async () => ({ rows: stateRows }),
                },
            },
            byId: () => ({ textContent: '', classList: { contains: () => false } }),
            appendPlanIdentity: () => {},
            request: async () => ({ plans: [], cached: [], availability: {}, deleted: tombstones, can_delete_plans: false, catalog_revision: '1' }),
            syncUserDeletePermission: () => {},
            canApplyReplacement: () => false,
            refreshReplacedPlan: async () => false,
            writeCachedCloudRows: () => {},
            isBusy: () => false,
            removeMatchingDownloads: async () => {},
            matchesDevice: () => false,
            status: (msg) => { statuses.push(msg); },
            applyCloudState: () => {},
            update: () => {},
            renderLibrary: () => {},
            showCloudProjects: () => {},
            renderUploadProgress: () => {},
            URLSearchParams, Array, Set, String, Boolean, Object, Date, Promise,
        };
        vm.runInNewContext(`${helperSrc}\n${listSavedSrc}`, ctx);
        await ctx.listSaved({ quiet: true, statusOnly: true });
        return { removedCount, excelResetCount, statuses };
    }

    const basePlan = { id: 42, original_plan_id: 42, cloud_key: 'project_tomb', cloud_origin: 'drv_tomb', cloud_status: 'synced' };

    for (const [label, opts] of [
        ['pending status', { plan: { ...basePlan, cloud_status: 'pending' } }],
        ['error status', { plan: { ...basePlan, cloud_status: 'error' } }],
        ['_projectDirty', { plan: { ...basePlan, _projectDirty: true } }],
        ['_fromOfflineCache', { plan: { ...basePlan, _fromOfflineCache: true } }],
        ['liveSending', { plan: { ...basePlan }, liveSending: true }],
        ['state conflict by entity', { plan: { ...basePlan }, stateRows: [{ entity: 'pdf/project_tomb', state: 'conflict' }] }],
        ['state pending by original_plan_id', { plan: { ...basePlan, id: 99, original_plan_id: 42 }, stateRows: [{ plan_id: 42, state: 'pending' }] }],
    ]) {
        const res = await runScenario(opts);
        assert.equal(res.removedCount, 0, `${label} must not close the open plan`);
        assert.equal(res.excelResetCount, 0, `${label} must not reset the Excel editor`);
    }

    const cleanRes = await runScenario({
        plan: { ...basePlan },
        stateRows: [{ entity: 'project_tomb', state: 'done' }],
    });
    assert.equal(cleanRes.removedCount, 1);
    assert.equal(cleanRes.excelResetCount, 1);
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

test('project-workflow polls faster when saved plans modal is open and maintenance inbox polls every 4s', () => {
    const wfSrc = fs.readFileSync(path.join(staticDir, 'project-workflow.js'), 'utf8');
    const inboxSrc = fs.readFileSync(path.join(staticDir, 'maintenance-inbox.js'), 'utf8');
    assert.ok(wfSrc.includes('showingLibrary ? 2500 : 15000'));
    assert.ok(wfSrc.includes('Date.now() - cloudCheckedAt > 5000'));
    assert.ok(inboxSrc.includes('window.setInterval(refreshInbox, 4000)'));
    assert.ok(wfSrc.includes('window.confirmPlanDeletion'));
    assert.ok(wfSrc.includes('pwa-catalog-changed'));
    assert.ok(wfSrc.includes('purgeByTombstones'));
    assert.ok(wfSrc.includes('notifyCatalogChanged'));
    assert.ok(wfSrc.includes('cloud_delete_url'));
});

test('upsertFileToProjectFolder never overwrites another plan by filename when associationKey differs', async () => {
    const { GoogleDriveService: drive } = require('../google-drive');
    const oldList = drive.listFilesInFolder;
    const oldFetch = drive._fetchWithAuth;
    const calls = [];
    try {
        drive.listFilesInFolder = async () => [
            { id: 'other-plan-file', name: 'MOTORES VTI.pdf', appProperties: { associationKey: 'project_other' } },
        ];
        drive._fetchWithAuth = async (url, options) => {
            calls.push({ url, method: options.method });
            return { ok: true, json: async () => ({ id: 'created-file', name: 'MOTORES VTI.pdf' }) };
        };
        await drive.upsertFileToProjectFolder({
            fileName: 'MOTORES VTI.pdf',
            content: Buffer.from('%PDF-1.4'),
            associationKey: 'project_mine',
        });
        assert.equal(calls.length, 1);
        assert.equal(calls[0].method, 'POST');

        calls.length = 0;
        drive.listFilesInFolder = async () => [
            { id: 'legacy-untagged', name: 'MOTORES VTI.pdf', appProperties: {} },
        ];
        await drive.upsertFileToProjectFolder({
            fileName: 'MOTORES VTI.pdf',
            content: Buffer.from('%PDF-1.4'),
            associationKey: 'project_mine',
        });
        assert.equal(calls.length, 1);
        assert.equal(calls[0].method, 'PATCH');
    } finally {
        drive.listFilesInFolder = oldList;
        drive._fetchWithAuth = oldFetch;
    }
});

test('libraryRows never flashes deleted ghost plans while cloud loads or after cloud fails in cloud mode', () => {
    const wfSrc = fs.readFileSync(path.join(staticDir, 'project-workflow.js'), 'utf8');
    const fnSrc = extractFunction(wfSrc, 'function libraryRows(');
    const localRows = [
        { kind: 'pdf', plan_id: 1, name: 'Ghost With Origin', cloud_key: 'project_ghost_1', cloud_origin: 'drv-gone', cloud_status: 'synced', date: '2026-12-22T10:00:00Z' },
        { kind: 'pdf', plan_id: 2, name: 'Ghost Synced No Origin', cloud_key: 'project_ghost_2', cloud_origin: '', cloud_status: 'synced', date: '2026-12-22T10:05:00Z' },
        { kind: 'pdf', plan_id: 3, name: 'Uploading Now', cloud_key: 'project_up', cloud_origin: '', cloud_status: 'pending', date: '2026-12-22T11:00:00Z' },
    ];
    const run = (opts) => {
        const ctx = {
            cloudRows: [],
            localRows,
            ownHistory: false,
            cloudLoaded: false,
            cloudFailed: false,
            serverCloudMode: true,
            byId: (id) => ({ value: id === 'savedCloudOrder' ? 'newest' : '' }),
            Intl, Date, Set, Number, Boolean,
            ...opts,
        };
        vm.runInNewContext(fnSrc, ctx);
        return Array.from(ctx.libraryRows(), item => item.name);
    };

    // While waiting for Google Drive response: zero ghost plans flash.
    assert.deepEqual(run({ cloudLoaded: false, cloudFailed: false, serverCloudMode: true }), ['Uploading Now']);
    // When Google Drive returns 0 active plans: still zero ghosts (even synced row without cloud_origin).
    assert.deepEqual(run({ cloudLoaded: true, cloudFailed: false, serverCloudMode: true }), ['Uploading Now']);
    // When Google Drive fails in cloud mode: still do not show deleted/unverified ghosts.
    assert.deepEqual(run({ cloudLoaded: false, cloudFailed: true, serverCloudMode: true }), ['Uploading Now']);
    // In local-only mode when Drive is unavailable: keep local plans accessible.
    assert.deepEqual(run({ cloudLoaded: false, cloudFailed: true, serverCloudMode: false }).sort(), ['Ghost Synced No Origin', 'Ghost With Origin', 'Uploading Now']);
    // showSaved always forces a fresh cloud list instead of flashing stale sessionStorage rows.
    const showStart = wfSrc.indexOf('function showSaved({ mine = false } = {}) {');
    assert.ok(showStart >= 0, 'showSaved should exist');
    const showBodyStart = wfSrc.indexOf(') {', showStart) + 2;
    let showDepth = 0, showEnd = -1;
    for (let i = showBodyStart; i < wfSrc.length; i++) {
        if (wfSrc[i] === '{') showDepth++;
        else if (wfSrc[i] === '}') {
            showDepth--;
            if (showDepth === 0) { showEnd = i + 1; break; }
        }
    }
    const showSavedSrc = wfSrc.slice(showStart, showEnd);
    assert.ok(!showSavedSrc.includes('readCachedCloudRows('));
    assert.ok(showSavedSrc.includes('showCloudProjects({ quiet: false, force: true })'));
});

test('libraryRows keeps unsynced error plans without cloud_origin visible and receiveChanges guards 404 closure', () => {
    const wfSrc = fs.readFileSync(path.join(staticDir, 'project-workflow.js'), 'utf8');
    const fnSrc = extractFunction(wfSrc, 'function libraryRows(');
    const ctx = {
        cloudRows: [{ id: 'drv-1', title: 'Cloud A', cloud_key: 'project_cloud_a', date: '2026-12-22T10:00:00Z' }],
        localRows: [
            { kind: 'pdf', plan_id: 1, name: 'Pending Err', cloud_key: 'project_err', cloud_origin: '', cloud_status: 'error', date: '2026-12-22T11:00:00Z' },
            { kind: 'pdf', plan_id: 2, name: 'Deleted Cloud', cloud_key: 'project_del', cloud_origin: 'drv-del', cloud_status: 'synced', date: '2026-12-22T09:00:00Z' },
        ],
        ownHistory: false,
        cloudLoaded: true,
        byId: (id) => ({ value: id === 'savedCloudOrder' ? 'newest' : '' }),
        Intl, Date, Set, Number,
    };
    vm.runInNewContext(fnSrc, ctx);
    const rows = ctx.libraryRows();
    assert.ok(rows.some(r => r.name === 'Pending Err'));
    assert.ok(!rows.some(r => r.name === 'Deleted Cloud'));
    assert.match(wfSrc, /if \(response\.status === 404\)\s*\{\s*if \(\['pending', 'error'\]\.includes\(plan\.cloud_status\)\s*\|\| window\.relOffline\?\.liveSending \|\| plan\._fromOfflineCache\)/);
});

test('pdf-workflow sorts button list numerically ascending then natural text and omits sheet name', () => {
    const pdfWfSrc = fs.readFileSync(path.join(staticDir, 'pdf-workflow.js'), 'utf8');
    const normSrc = extractFunction(pdfWfSrc, 'function normalizeSearchText(');
    const parseSrc = extractFunction(pdfWfSrc, 'function parseNumericLabel(');
    const compareSrc = extractFunction(pdfWfSrc, 'function compareMarkers(');
    const renderSrc = extractFunction(pdfWfSrc, 'function renderMarkerList(');
    const ctx = { Number, String };
    vm.runInNewContext(`${normSrc}\n${parseSrc}\n${compareSrc}`, ctx);
    const sample = [
        { id: 1, label: '30' },
        { id: 2, label: '' },
        { id: 3, label: 'Bomba 10' },
        { id: 4, label: '48' },
        { id: 5, label: '24' },
        { id: 6, label: 'Bomba 2' },
        { id: 7, label: '100' },
        { id: 8, label: '5' },
        { id: 9, label: '' },
    ];
    const sorted = [...sample].sort(ctx.compareMarkers).map(m => `${m.id}:${m.label}`);
    assert.deepEqual(sorted, [
        '8:5',
        '5:24',
        '1:30',
        '4:48',
        '7:100',
        '6:Bomba 2',
        '3:Bomba 10',
        '2:',
        '9:',
    ]);
    assert.doesNotMatch(renderSrc, /Sin hoja/);
    assert.doesNotMatch(renderSrc, /sheet_name/);
    assert.doesNotMatch(renderSrc, /source_sheet/);
    assert.match(renderSrc, /pdf-marker-item-category/);
});

test('listSaved statusOnly never overwrites global can_delete_pdf_plan with false or null', async () => {
    const wfSrc = fs.readFileSync(path.join(staticDir, 'project-workflow.js'), 'utf8');
    const helperSrc = extractFunction(wfSrc, 'async function isOpenPlanProtectedFromDeletion(');
    const listStart = wfSrc.indexOf('async function listSaved({ quiet = false, statusOnly = false } = {}) {');
    assert.ok(listStart >= 0, 'listSaved should exist');
    const bodyStart = wfSrc.indexOf(') {', listStart) + 2;
    let depth = 0;
    let listEnd = -1;
    for (let i = bodyStart - 1; i < wfSrc.length; i++) {
        if (wfSrc[i] === '{') depth++;
        else if (wfSrc[i] === '}') {
            depth--;
            if (depth === 0) { listEnd = i + 1; break; }
        }
    }
    const listSavedSrc = wfSrc.slice(listStart, listEnd);
    const syncFnSrc = extractFunction(wfSrc, 'function syncUserDeletePermission(');

    async function run({ statusOnly, response }) {
        const appState = { user: { id: 1, permissions: { can_delete_plan: true, can_delete_pdf_plan: true } } };
        const active = {
            kind: 'pdf',
            plan: { id: 10, original_plan_id: 10, saved_at: '2026-12-27T10:00:00Z', permissions: { can_delete_plan: true, can_delete_pdf_plan: true }, markers: [] },
            refresh() {},
        };
        const badge = { textContent: '' };
        const ctx = {
            appState,
            active,
            saving: false,
            deleting: false,
            ownHistory: false,
            libraryRequestVersion: 0,
            libraryLoading: false,
            librarySignature: null,
            localRows: [],
            cloudRows: [],
            deviceRows: [],
            lastCatalogRevision: '',
            serverCloudMode: true,
            cloudLoaded: false,
            cloudFailed: false,
            navigator: { onLine: true },
            window: { pdfWorkflow: { currentPlan: active.plan, permissionsChanged() {} }, relOffline: {} },
            byId: (id) => (id === 'savedCountBadge' ? badge : { textContent: '', classList: { contains: () => false } }),
            appendPlanIdentity: () => {},
            request: async () => response,
            canApplyReplacement: () => false,
            refreshReplacedPlan: async () => false,
            applyCloudState: () => {},
            update: () => {},
            renderLibrary: () => {},
            showCloudProjects: () => {},
            libraryRows: () => [],
            isBusy: () => false,
            writeCachedCloudRows: () => {},
            status: () => {},
            removeMatchingDownloads: async () => {},
            matchesDevice: () => false,
            URLSearchParams, Array, Set, String, Boolean, Object, Date, Promise,
        };
        vm.runInNewContext(`${syncFnSrc}\n${helperSrc}\n${listSavedSrc}`, ctx);
        await ctx.listSaved({ quiet: true, statusOnly });
        return { appState, active };
    }

    // statusOnly with null or false must NOT revoke global or active delete permission.
    for (const badVal of [null, false]) {
        const res = await run({
            statusOnly: true,
            response: { plans: [], cached: [], availability: {}, deleted: [], can_delete_plans: badVal, catalog_revision: '' },
        });
        assert.equal(res.appState.user.permissions.can_delete_pdf_plan, true);
        assert.equal(res.active.plan.permissions.can_delete_pdf_plan, true);
    }

    // statusOnly with currentSaved.permissions propagates an actual revocation cleanly.
    const revoked = await run({
        statusOnly: true,
        response: {
            plans: [{ kind: 'pdf', plan_id: 10, date: '2026-12-27T10:05:00Z', cloud_status: 'synced', permissions: { can_delete_plan: false, can_delete_pdf_plan: false } }],
            cached: [], availability: {}, deleted: [], can_delete_plans: null, catalog_revision: '',
        },
    });
    assert.equal(revoked.appState.user.permissions.can_delete_pdf_plan, false);
    assert.equal(revoked.active.plan.permissions.can_delete_pdf_plan, false);

    // Full listSaved syncs data.can_delete_plans boolean normally.
    const fullSync = await run({
        statusOnly: false,
        response: { plans: [], cached: [], availability: {}, deleted: [], can_delete_plans: false, catalog_revision: '2' },
    });
    assert.equal(fullSync.appState.user.permissions.can_delete_pdf_plan, false);
});

test('exportProjectWithProgress shows #planExportProgressBar, guards double clicks, downloads blob, and handles errors', async () => {
    const wfSrc = fs.readFileSync(path.join(staticDir, 'project-workflow.js'), 'utf8');
    const cssSrc = fs.readFileSync(path.join(staticDir, 'project-workflow.css'), 'utf8');
    const exportFnSrc = extractFunction(wfSrc, 'async function exportProjectWithProgress(');
    const clearFnSrc = extractFunction(wfSrc, 'function clearExportTimers(');

    assert.match(cssSrc, /\.plan-export-progress-bar\s*\{[^}]*z-index:\s*2850/);
    assert.match(wfSrc, /planExportBar\.id\s*=\s*'planExportProgressBar'/);
    assert.match(wfSrc, /await exportProjectWithProgress\(current\.plan\.export_project_url,\s*current\.plan\.name\)/);
    assert.match(wfSrc, /exportProjectWithProgress\(local\.export_url,\s*name\)/);

    function createBar() {
        return { hidden: true, dataset: {} };
    }
    const label = { textContent: '' };
    const timer = { textContent: '' };
    const progress = { value: 0 };
    const detail = { textContent: '' };
    const bar = createBar();
    const clicked = [];
    const statusMessages = [];
    let fetchCalls = 0;
    let resolveFetch;
    let fetchMode = 'ok';
    const ctx = {
        planExportBar: bar,
        planExportLabel: label,
        planExportTimerEl: timer,
        planExportProgressEl: progress,
        planExportDetailEl: detail,
        exporting: false,
        exportJobId: 0,
        exportTickTimer: null,
        exportHideTimer: null,
        active: { plan: { name: 'Planta.pdf' } },
        formatElapsed: (ms) => `${(ms / 1000).toFixed(1).replace('.', ',')} s`,
        status: (msg, err) => statusMessages.push({ msg, err }),
        performance: { now: () => 1000 },
        setInterval: () => 1,
        clearInterval: () => {},
        setTimeout: () => 1,
        clearTimeout: () => {},
        URL: { createObjectURL: () => 'blob:test', revokeObjectURL: () => {} },
        document: {
            body: { append: () => {} },
            createElement: () => ({
                href: '', download: '',
                click() { clicked.push({ href: this.href, download: this.download }); },
                remove() {},
            }),
        },
        fetch: () => {
            fetchCalls++;
            if (fetchMode === 'pending') {
                return new Promise((resolve) => { resolveFetch = resolve; });
            }
            if (fetchMode === 'error') {
                return Promise.resolve({ ok: false, json: async () => ({ error: 'Fallo al empaquetar' }) });
            }
            return Promise.resolve({ ok: true, blob: async () => ({ size: 12 }) });
        },
        Promise, String, Math, Error,
    };
    vm.runInNewContext(`${clearFnSrc}\n${exportFnSrc}`, ctx);

    // Double-click guard while pending.
    fetchMode = 'pending';
    const first = ctx.exportProjectWithProgress('/api/projects/pdf/1/download/', 'Planta.pdf');
    assert.equal(bar.hidden, false);
    assert.equal(bar.dataset.state, 'uploading');
    assert.equal(label.textContent, 'Actualizando .planproj…');
    assert.equal(detail.textContent, 'Empaquetando plano, botones y Excel…');
    await ctx.exportProjectWithProgress('/api/projects/pdf/1/download/', 'Planta.pdf');
    assert.equal(fetchCalls, 1);
    resolveFetch({ ok: true, blob: async () => ({ size: 12 }) });
    await first;
    assert.equal(bar.dataset.state, 'done');
    assert.equal(label.textContent, '.planproj actualizado');
    assert.equal(progress.value, 100);
    assert.deepEqual(clicked, [{ href: 'blob:test', download: 'Planta.planproj' }]);

    // Error handling clears exporting flag and surfaces message.
    fetchMode = 'error';
    await ctx.exportProjectWithProgress('/api/projects/pdf/1/download/', 'Planta.pdf');
    assert.equal(bar.dataset.state, 'error');
    assert.equal(detail.textContent, 'Fallo al empaquetar');
    assert.equal(ctx.exporting, false);
    assert.equal(statusMessages[0].err, true);

    // Session-expiry redirect returning HTTP 200 HTML must never download a fake .planproj.
    clicked.length = 0;
    fetchMode = 'pending';
    const htmlExport = ctx.exportProjectWithProgress('/api/projects/pdf/1/download/', 'Planta: Norte/Sur.pdf');
    resolveFetch({
        ok: true,
        redirected: true,
        headers: { get: (k) => (k.toLowerCase() === 'content-type' ? 'text/html; charset=utf-8' : '') },
        blob: async () => ({ size: 500 }),
    });
    await htmlExport;
    assert.equal(bar.dataset.state, 'error');
    assert.match(detail.textContent, /sesión expiró/i);
    assert.equal(clicked.length, 0);
    assert.equal(ctx.exporting, false);

    // Non-ZIP 200 response (without redirect flag) must also fail cleanly.
    fetchMode = 'pending';
    const badMimeExport = ctx.exportProjectWithProgress('/api/projects/pdf/1/download/', 'Planta.pdf');
    resolveFetch({
        ok: true,
        redirected: false,
        headers: { get: (k) => (k.toLowerCase() === 'content-type' ? 'application/json' : '') },
        blob: async () => ({ size: 20 }),
    });
    await badMimeExport;
    assert.equal(bar.dataset.state, 'error');
    assert.match(detail.textContent, /no corresponde a un archivo \.planproj/i);
    assert.equal(clicked.length, 0);
    assert.equal(ctx.exporting, false);

    // Filename sanitizes reserved filesystem characters and accepts application/zip.
    fetchMode = 'pending';
    const zipExport = ctx.exportProjectWithProgress('/api/projects/pdf/1/download/', 'Planta: Norte/Sur*?.pdf');
    resolveFetch({
        ok: true,
        redirected: false,
        headers: { get: (k) => (k.toLowerCase() === 'content-type' ? 'application/zip' : '') },
        blob: async () => ({ size: 12 }),
    });
    await zipExport;
    assert.equal(bar.dataset.state, 'done');
    assert.deepEqual(clicked, [{ href: 'blob:test', download: 'Planta Norte Sur.planproj' }]);
});

test('button-details.js never auto-saves maintenance edits on change until Guardar cambios is clicked', async () => {
    const src = fs.readFileSync(path.join(staticDir, 'button-details.js'), 'utf8');
    const dialogListeners = {};
    const byIdMap = {};
    const ensureEl = (id) => {
        if (!byIdMap[id]) {
            byIdMap[id] = makeFakeElement(id === 'buttonDetailsSave' ? 'BUTTON' : 'INPUT');
            byIdMap[id].value = '';
            byIdMap[id].checked = false;
            byIdMap[id].disabled = false;
            byIdMap[id].hidden = false;
            byIdMap[id].focus = () => {};
            byIdMap[id].replaceChildren = () => {};
            byIdMap[id].classList = { toggle() {}, add() {}, remove() {}, contains: () => false };
            byIdMap[id].querySelector = () => {
                const sub = makeFakeElement('DL');
                sub.replaceChildren = () => {};
                return sub;
            };
            byIdMap[id].querySelectorAll = () => [];
        }
        return byIdMap[id];
    };
    const fakeDialog = makeFakeElement('DIV');
    fakeDialog.addEventListener = (type, fn) => {
        dialogListeners[type] = dialogListeners[type] || [];
        dialogListeners[type].push(fn);
    };
    fakeDialog.querySelector = () => makeFakeElement('DIV');
    fakeDialog.querySelectorAll = () => [];
    const fetchCalls = [];
    const modalInstance = {
        _isShown: true,
        _isTransitioning: false,
        show() { this._isShown = true; },
        hide() { this._isShown = false; },
    };
    const noopForm = {
        fields: () => '',
        assignmentFields: () => '',
        connect: () => ({ set() {}, setRequired() {}, read: () => ({ last_date: '2026-11-01', interval: 1, unit: 'months' }) }),
        connectAssignment: () => ({ set() {}, read: () => ({ responsibles: ['worker1'], supervisors: ['admin1'] }) }),
        formatDate: (d) => d || '',
        frequency: () => 'Cada 1 mes',
    };
    const ctx = {
        defaultPlanButtonColor: '#0d6efd',
        appState: { user: { id: 1 } },
        csrfToken: () => 'test-token',
        bootstrap: { Modal: { getOrCreateInstance: () => modalInstance } },
        document: {
            cookie: 'csrftoken=test',
            body: makeFakeElement('BODY'),
            createElement: (tag) => (tag === 'div' && !byIdMap._dialogCreated ? (byIdMap._dialogCreated = true, fakeDialog) : makeFakeElement(tag)),
            getElementById: (id) => ensureEl(id),
        },
        window: {
            buttonMaintenanceForm: noopForm,
            workbookEditor: { requestClose: async () => true },
            projectWorkspace: { active: { plan: { auto_save: true, is_draft: false } } },
            pdfWorkflow: { currentPlan: { auto_save: true, markers: [] } },
        },
        Intl,
        JSON, Object, Array, Set, String, Boolean, Number, Math, Promise, queueMicrotask,
        fetch: async (url, opts = {}) => {
            fetchCalls.push({ url, method: opts.method || 'GET', body: opts.body });
            return {
                ok: true,
                status: 200,
                json: async () => ({
                    name: 'Bomba 1', color: '', can_edit: true, show_description: false,
                    maintenance: { last_date: '2026-11-01', interval: 1, unit: 'months', next_date: '2026-12-01', overdue: false },
                    maintenance_required: false,
                    maintenance_assignment: { responsibles: ['worker1'], supervisors: ['admin1'], responsible_options: [], supervisor_options: [], primary_supervisor: 'admin1' },
                    maintenance_defects: [],
                    descriptions: [],
                    latest_maintenance: null,
                    can_assign_repair: true,
                    locked_repairs: [],
                    defect_recipient_options: [],
                    button: { id: 10 },
                }),
            };
        },
    };
    vm.runInNewContext(src, ctx);
    await ctx.window.buttonDetails.open(
        { id: 10, details_url: '/api/buttons/pdf/10/details/' },
        { edit: 'maintenance', assign: () => {}, onSaved: () => {} },
    );
    const getCalls = fetchCalls.filter(c => c.method === 'GET').length;
    assert.equal(getCalls, 1);
    assert.equal(fetchCalls.filter(c => c.method === 'POST').length, 0);

    // Firing change events in maintenance mode must NOT trigger any POST.
    for (const fn of (dialogListeners.change || [])) fn({ target: ensureEl('buttonDetailsMaintenanceDate') });
    for (const fn of (dialogListeners.change || [])) fn({ target: ensureEl('buttonDetailsDefectRows') });
    await Promise.resolve();
    assert.equal(fetchCalls.filter(c => c.method === 'POST').length, 0, 'maintenance mode must not auto-save on change');

    // Explicit click on Save persists once.
    ensureEl('buttonDetailsSave').onclick();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(fetchCalls.filter(c => c.method === 'POST').length, 1, 'clicking Guardar cambios must POST once');

    // Description mode keeps live auto-save on change.
    fetchCalls.length = 0;
    await ctx.window.buttonDetails.open(
        { id: 10, details_url: '/api/buttons/pdf/10/details/' },
        { edit: 'description', assign: () => {}, onSaved: () => {} },
    );
    for (const fn of (dialogListeners.change || [])) fn({ target: ensureEl('buttonDetailsEnabled') });
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(fetchCalls.filter(c => c.method === 'POST').length, 1, 'description mode should still auto-save on change');
});

test('audit fixes: workbook-editor, button-details pendingFinish, project-workflow guards, and spare-part-picker', () => {
    const wbeSrc = fs.readFileSync(path.join(staticDir, 'workbook-editor.js'), 'utf8');
    const bdSrc = fs.readFileSync(path.join(staticDir, 'button-details.js'), 'utf8');
    const wfSrc = fs.readFileSync(path.join(staticDir, 'project-workflow.js'), 'utf8');
    const pickerSrc = fs.readFileSync(path.join(staticDir, 'spare-part-picker.js'), 'utf8');
    const pushSrc = fs.readFileSync(path.join(staticDir, 'device-push.js'), 'utf8');

    // WorkbookEditor: requestClose escape hatch, 409 clears busy before markStale, orphan editor removed, clearCache exposed.
    assert.match(wbeSrc, /clearCache\(\)/);
    assert.match(wbeSrc, /Descartar y cerrar/);
    assert.match(wbeSrc, /error\.status === 409[\s\S]{0,60}this\.setBusy\(false\)[\s\S]{0,40}this\.markStale\(\)/);
    assert.match(wbeSrc, /markStale\(\)[\s\S]{0,200}this\.cancelCellEditor\(\)/);

    // button-details: pendingFinish re-runs saveDetails(true) when Save clicked mid-request.
    assert.match(bdSrc, /if \(finish\) context\.pendingFinish = true;/);
    assert.match(bdSrc, /saveDetails\(nextFinish\);/);

    // project-workflow: orphaned sector sentinel preserved & targetRevision checked before stale error.
    assert.match(wfSrc, /__deleted_sector__/);
    const archivedIdx = wfSrc.indexOf('if (targetRevision && archived < targetRevision)');
    const errorIdx = wfSrc.indexOf("if (saved.cloud_status === 'error')", wfSrc.indexOf('async function awaitAutoSaveCloud('));
    assert.ok(archivedIdx > 0 && errorIdx > archivedIdx, 'targetRevision check must precede stale cloud_status error check');

    // spare-part-picker: epoch guard & stock sync; device-push: clears ready flag on error.
    assert.match(pickerSrc, /requestEpoch !== state\.epoch/);
    assert.match(pushSrc, /delete control\.dataset\.ready;/);
});
