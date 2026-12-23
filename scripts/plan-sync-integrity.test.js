const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const staticDir = path.join(__dirname, '../mobileApp/static/mobileApp');

function extractFunction(src, header) {
    const start = src.indexOf(header);
    assert.ok(start >= 0, `${header} should exist`);
    let parenDepth = 0;
    let bodyStart = -1;
    for (let i = start; i < src.length; i++) {
        if (src[i] === '(') parenDepth++;
        else if (src[i] === ')') {
            parenDepth--;
            if (parenDepth === 0) {
                bodyStart = src.indexOf('{', i);
                break;
            }
        }
    }
    assert.ok(bodyStart >= 0, `Unopened function: ${header}`);
    let depth = 0;
    for (let i = bodyStart; i < src.length; i++) {
        if (src[i] === '{') depth++;
        else if (src[i] === '}') {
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

test('offline 10-second modal triggers only when actively editing after >= 10s outage and resets on reconnect', () => {
    const offlineSrc = fs.readFileSync(path.join(staticDir, 'pwa-offline.js'), 'utf8');
    const editingFn = extractFunction(offlineSrc, 'function isActivelyEditingPlan(');
    const evalFn = extractFunction(offlineSrc, 'function evaluateOfflineEditModal(');
    const markDiscFn = extractFunction(offlineSrc, 'function markDisconnected(');
    const markConnFn = extractFunction(offlineSrc, 'function markConnected(');

    let modalShows = 0;
    let modalCloses = 0;
    const scheduled = [];
    const ctx = {
        OFFLINE_MODAL_THRESHOLD_MS: 10_000,
        disconnected: false,
        offlineSince: null,
        outageModalShown: false,
        offlineEditTimer: null,
        lastPlanEditAt: 0,
        liveSending: 0,
        emit: () => {},
        showOfflineModal: () => { modalShows += 1; },
        closeOfflineModal: () => { modalCloses += 1; },
        hasPendingForPlan: () => false,
        setTimeout: (fn, ms) => {
            const handle = { fn, ms, cleared: false };
            scheduled.push(handle);
            return handle;
        },
        clearTimeout: (handle) => { if (handle) handle.cleared = true; },
        Date: { now: () => ctx._now },
        _now: 100_000,
        window: {
            projectWorkspace: { active: { plan: { id: 1, cloud_key: 'project_a' }, viewer: { placing: false, moving: false } } },
            planSectors: { editing: false },
            workbookEditor: { visible: false },
        },
        document: {
            getElementById: () => null,
        },
    };
    vm.runInNewContext(`${editingFn}\n${evalFn}\n${markDiscFn}\n${markConnFn}`, ctx);

    // 1. Offline for 12s while NOT editing -> modal must NOT show.
    ctx.markDisconnected(ctx._now);
    ctx._now += 12_000;
    assert.equal(ctx.evaluateOfflineEditModal({ fromMutation: false, now: ctx._now }), false);
    assert.equal(modalShows, 0);

    // 2. Reconnect resets outage; new outage of only 5s while editing -> does NOT open immediately, schedules remaining 5s.
    ctx.markConnected();
    assert.equal(modalCloses, 1);
    ctx._now = 200_000;
    ctx.markDisconnected(ctx._now);
    ctx._now += 5_000;
    assert.equal(ctx.evaluateOfflineEditModal({ fromMutation: true, now: ctx._now }), false);
    assert.equal(modalShows, 0);
    assert.equal(scheduled.length, 1);
    assert.equal(scheduled[0].ms, 5_000);

    // 3. After timer reaches >= 10s while still editing/offline -> modal opens once.
    ctx._now += 5_500;
    scheduled[0].fn();
    assert.equal(modalShows, 1);

    // 4. Subsequent edits during same outage do NOT re-open modal.
    ctx._now += 2_000;
    assert.equal(ctx.evaluateOfflineEditModal({ fromMutation: true, now: ctx._now }), false);
    assert.equal(modalShows, 1);

    // 5. Reconnect closes modal and allows triggering again on a later >= 10s outage.
    ctx.markConnected();
    assert.equal(modalCloses, 2);
    ctx._now = 300_000;
    ctx.markDisconnected(ctx._now);
    ctx._now += 10_500;
    assert.equal(ctx.evaluateOfflineEditModal({ fromMutation: true, now: ctx._now }), true);
    assert.equal(modalShows, 2);

    // 6. No open plan -> never opens even after >10s offline.
    ctx.markConnected();
    ctx.window.projectWorkspace.active = null;
    ctx._now = 400_000;
    ctx.markDisconnected(ctx._now);
    ctx._now += 20_000;
    assert.equal(ctx.evaluateOfflineEditModal({ fromMutation: true, now: ctx._now }), false);
    assert.equal(modalShows, 2);
});

test('buildOptimisticLiveResponse and rewriteTempMarkerIdInValue support all live plan edits', async () => {
    const offlineSrc = fs.readFileSync(path.join(staticDir, 'pwa-offline.js'), 'utf8');
    const respFn = extractFunction(offlineSrc, 'function buildOptimisticLiveResponse(');
    const rewriteFn = extractFunction(offlineSrc, 'function rewriteTempMarkerIdInValue(');
    const ctx = {
        Response,
        window: { workbookEditor: { metadata: { id: 7, revision: 4, name: 'Libro.xlsx', sheets: [] } } },
        Array, Number, Boolean, String, JSON,
    };
    vm.runInNewContext(`${respFn}\n${rewriteFn}`, ctx);

    const plan = {
        id: 10,
        name: 'Plano Original.pdf',
        button_categories: [{ id: 3, name: 'Motores', maintenance_required: true }],
        markers: [{ id: 5, page: 1, x: 0.2, y: 0.3, label: 'M1', button_color: '#111111', show_description: false }],
        sectors: [{ id: 'sec-1', name: 'Norte' }],
    };

    const createdResp = ctx.buildOptimisticLiveResponse(
        new URL('http://localhost/api/pdf/plans/10/markers/'),
        plan,
        { page: 1, x: 0.4, y: 0.5, label: 'Nuevo', category_id: 3, button_color: '#ff0000' },
        { tempMarkerId: -999001 },
    );
    assert.equal(createdResp.status, 201);
    const createdJson = await createdResp.json();
    assert.equal(createdJson.marker.id, -999001);
    assert.equal(createdJson.marker.category_name, 'Motores');
    assert.equal(createdJson.marker._queued_offline, true);

    const moveJson = await ctx.buildOptimisticLiveResponse(
        new URL('http://localhost/api/pdf/markers/5/'),
        plan,
        { x: 0.8, y: 0.9 },
        {},
    ).json();
    assert.equal(moveJson.marker.x, 0.8);
    assert.equal(moveJson.marker.y, 0.9);
    assert.equal(moveJson.marker._queued_offline, true);

    const sectorJson = await ctx.buildOptimisticLiveResponse(
        new URL('http://localhost/api/projects/pdf/10/sectors/'),
        plan,
        { action: 'save', sector: { id: 'sec-2', name: 'Sur' } },
        {},
    ).json();
    assert.deepEqual(sectorJson.sectors.map(s => s.id), ['sec-1', 'sec-2']);

    const detailsJson = await ctx.buildOptimisticLiveResponse(
        new URL('http://localhost/api/buttons/pdf/5/details/'),
        plan,
        { name: 'Motor A', color: '#222222', show_description: true },
        {},
    ).json();
    assert.equal(detailsJson.name, 'Motor A');
    assert.equal(detailsJson.button.label, 'Motor A');
    assert.equal(detailsJson.button._queued_offline, true);

    const wbJson = await ctx.buildOptimisticLiveResponse(
        new URL('http://localhost/api/pdf/workbooks/7/save/'),
        plan,
        { edits: [] },
        {},
    ).json();
    assert.equal(wbJson.offline_pending, true);
    assert.equal(wbJson.id, 7);

    const renameJson = await ctx.buildOptimisticLiveResponse(
        new URL('http://localhost/api/pdf/plans/10/update/'),
        plan,
        { name: 'Renombrado.pdf' },
        {},
    ).json();
    assert.equal(renameJson.name, 'Renombrado.pdf');

    assert.equal(ctx.rewriteTempMarkerIdInValue('/api/pdf/markers/-999001/', -999001, 42), '/api/pdf/markers/42/');
    assert.equal(ctx.rewriteTempMarkerIdInValue('/api/buttons/pdf/-999001/details/', -999001, 42), '/api/buttons/pdf/42/details/');
});

test('workflow and workbook editors protect plans with queued background live ops', () => {
    const wfSrc = fs.readFileSync(path.join(staticDir, 'project-workflow.js'), 'utf8');
    const wbSrc = fs.readFileSync(path.join(staticDir, 'workbook-editor.js'), 'utf8');
    const offlineSrc = fs.readFileSync(path.join(staticDir, 'pwa-offline.js'), 'utf8');

    assert.ok(wfSrc.includes('window.relOffline?.hasPendingForPlan?.(plan)'));
    assert.ok(wfSrc.includes('window.relOffline?.hasPendingForPlan?.(currentPlan)'));
    assert.ok(wbSrc.includes('window.relOffline?.hasPendingForPlan?.(plan)'));
    assert.ok(offlineSrc.includes("row.kind !== 'live-op'"));
    assert.ok(offlineSrc.includes("dialog.id = 'offlineCloudLossDialog'"));
    for (const forbidden of ['pwaSync', 'Sincronizar pendientes', 'btnPdfSavePlan', 'planUpdateDialog']) {
        assert.ok(!offlineSrc.includes(forbidden), `Forbidden token leaked into pwa-offline.js: ${forbidden}`);
    }
});
