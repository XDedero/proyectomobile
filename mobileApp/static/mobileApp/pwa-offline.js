/* Account-scoped offline read-only cache, persistent live outbox, and 10s edit-outage dialog. */
(() => {
    const nativeFetch = window.fetch.bind(window), DB = 'reloncavi-offline-v1';
    const MiB = 1024 * 1024, maxFile = 40 * MiB, maxDownloads = 240 * MiB;
    const OFFLINE_ERROR = 'Sin conexión con la nube. Verifica tu señal e intenta nuevamente.';
    const OFFLINE_MODAL_THRESHOLD_MS = 10_000;
    const LIVE_JSON_TIMEOUT_MS = 12_000;
    const LIVE_UPLOAD_TIMEOUT_MS = 45_000;
    const REPLAY_JSON_TIMEOUT_MS = 30_000;
    const REPLAY_UPLOAD_TIMEOUT_MS = 60_000;
    const OUTBOX_RETRY_MS = 5_000;
    const channel = typeof BroadcastChannel === 'function' ? new BroadcastChannel('reloncavi-account') : null;
    let account = null, unavailable = false, disconnected = !navigator.onLine, liveSending = 0;
    let offlineSince = navigator.onLine ? null : Date.now();
    let outageModalShown = false;
    let offlineEditTimer = null;
    let lastPlanEditAt = 0;
    let pendingOpsCache = [];
    let flushingOutbox = false;
    let outboxFlushTimer = null;
    let outboxSeq = 0;
    let tempMarkerCounter = 0;
    const emit = () => window.dispatchEvent(new Event('pwa-state-changed'));
    const opening = new Promise((resolve, reject) => {
        const request = indexedDB.open(DB, 3);
        request.onupgradeneeded = () => {
            const db = request.result;
            for (const name of ['meta', 'reads', 'readinfo', 'outbox']) {
                if (!db.objectStoreNames.contains(name)) db.createObjectStore(name, { keyPath: 'key' });
            }
            if (!db.objectStoreNames.contains('downloads')) {
                db.createObjectStore('downloads', { keyPath: 'key' }).createIndex('user', 'user');
                db.createObjectStore('downloadFiles', { keyPath: 'key' }).createIndex('accountUrl', 'accountUrl');
            }
        };
        request.onsuccess = () => {
            request.result.onversionchange = () => { request.result.close(); unavailable = true; emit(); };
            resolve(request.result);
        };
        request.onerror = () => reject(request.error);
        request.onblocked = () => reject(new Error('Cierra las otras pestañas para preparar el almacenamiento local.'));
    }).catch(() => { unavailable = true; emit(); return null; });

    async function storage(store, mode, action) {
        const db = await opening;
        if (!db) throw new Error('No se puede guardar en este dispositivo. Comprueba el espacio disponible.');
        return new Promise((resolve, reject) => {
            const tx = db.transaction(store, mode), request = action(tx.objectStore(store));
            tx.oncomplete = () => resolve(request?.result);
            tx.onerror = tx.onabort = () => reject(tx.error || new Error('No se pudo actualizar el almacenamiento local.'));
        });
    }
    const get = (store, key) => storage(store, 'readonly', s => s.get(key));
    const all = store => storage(store, 'readonly', s => s.getAll());
    async function updateStores(names, action) {
        const db = await opening;
        if (!db) throw new Error('No se puede actualizar el almacenamiento local.');
        return new Promise((resolve, reject) => {
            const tx = db.transaction(names, 'readwrite');
            let failure;
            tx.oncomplete = resolve;
            tx.onabort = () => reject(failure || tx.error || new Error('No se pudo actualizar el almacenamiento local.'));
            action(tx, message => { failure = new Error(message); tx.abort(); });
        });
    }
    async function writeRead(row) {
        const db = await opening;
        if (!db) throw new Error('No se puede guardar en este dispositivo.');
        return new Promise((resolve, reject) => {
            const tx = db.transaction(['reads', 'readinfo'], 'readwrite');
            tx.objectStore('reads').put(row);
            tx.objectStore('readinfo').put({ key: row.key, type: row.type, time: row.time, size: row.body.byteLength });
            tx.oncomplete = resolve;
            tx.onerror = tx.onabort = () => reject(tx.error);
        });
    }
    function removeRead(key) {
        return updateStores(['reads', 'readinfo'], tx => {
            tx.objectStore('reads').delete(key);
            tx.objectStore('readinfo').delete(key);
        });
    }

    function summarizeOutboxRow(row) {
        return {
            key: row.key,
            seq: row.seq || 0,
            user: row.user,
            kind: row.kind,
            token: row.token,
            entity: row.entity || row.cloud_key || '',
            cloud_key: row.cloud_key || '',
            cloud_origin: row.cloud_origin || '',
            plan_id: row.plan_id ?? null,
            original_plan_id: row.original_plan_id ?? row.plan_id ?? null,
            detail_url: row.detail_url || '',
            workbook_id: row.workbook_id ?? null,
            tempMarkerId: row.tempMarkerId ?? null,
            edits: Array.isArray(row.edits) ? row.edits : null,
            operations: Array.isArray(row.operations) ? row.operations : null,
            state: row.state || 'pending',
            createdAt: row.createdAt || 0,
        };
    }

    async function refreshPendingOpsCache() {
        const db = await opening;
        if (!db || !db.objectStoreNames.contains('outbox')) {
            pendingOpsCache = [];
            return pendingOpsCache;
        }
        try {
            const rows = await all('outbox');
            const live = (Array.isArray(rows) ? rows : [])
                .filter(row => row && row.kind === 'live-op' && row.state !== 'done')
                .sort((a, b) => (a.seq || 0) - (b.seq || 0));
            outboxSeq = live.reduce((max, row) => Math.max(max, Number(row.seq) || 0), outboxSeq);
            pendingOpsCache = live.map(summarizeOutboxRow);
        } catch (_) {
            // Preserve the last known pending operations on transient IndexedDB errors.
        }
        return pendingOpsCache;
    }

    function hasPendingForAccount() {
        return Boolean(account && pendingOpsCache.some(op => op.user === account.id && op.state !== 'done'));
    }

    function hasPendingForPlan(plan) {
        if (!plan || !account) return false;
        const planKey = plan.cloud_key || '';
        const planId = plan.original_plan_id ?? plan.id;
        return pendingOpsCache.some(op => {
            if (op.user !== account.id || op.state === 'done') return false;
            if (planKey && op.cloud_key && op.cloud_key === planKey) return true;
            if (!planKey && planId != null && op.original_plan_id != null && String(op.original_plan_id) === String(planId)) return true;
            return false;
        });
    }

    async function purgeLegacyOutbox() {
        const db = await opening;
        if (!db || !db.objectStoreNames.contains('outbox')) return;
        const rows = await all('outbox').catch(() => []);
        const staleKeys = (Array.isArray(rows) ? rows : [])
            .filter(row => row && row.kind !== 'live-op')
            .map(row => row.key);
        if (staleKeys.length) {
            await updateStores(['outbox'], tx => {
                const store = tx.objectStore('outbox');
                for (const rowKey of staleKeys) store.delete(rowKey);
            }).catch(() => {});
        }
        await refreshPendingOpsCache();
    }

    async function purgeTransientCaches(owner) {
        if (!owner) return;
        const paths = new Set(), obsolete = [];
        function include(plan) {
            for (const url of [plan.detail_url, plan.source_url, plan.sectors_url, plan.version_url,
                ...[plan.workbook, ...(plan.markers || []).map(row => row.workbook)]
                    .filter(Boolean).flatMap(book => [book.metadata_url, book.cells_url, book.download_url])]) {
                if (url) paths.add(new URL(url, location.href).pathname);
            }
        }
        for (const copy of await all('downloads')) {
            if (copy.user !== owner) continue;
            const file = await downloadedFile(owner, copy.detail_url);
            const data = file ? await file.body.text().then(JSON.parse).catch(() => null) : null;
            if (data?.is_draft) { include(data); obsolete.push(copy); }
        }
        const reads = (await all('readinfo')).filter(row => row.key.startsWith(owner + '|'));
        for (const row of reads) {
            const path = new URL(row.key.slice(String(owner).length + 1)).pathname;
            if (!/^\/api\/pdf\/plans\/\d+\/$/.test(path)) continue;
            const cached = await get('reads', row.key);
            const data = cached ? await Promise.resolve().then(() => JSON.parse(new TextDecoder().decode(cached.body))).catch(() => null) : null;
            if (data?.is_draft) include(data);
        }
        if (!paths.size && !obsolete.length) return;
        await updateStores(['reads', 'readinfo', 'downloads', 'downloadFiles'], tx => {
            for (const row of reads) {
                const path = new URL(row.key.slice(String(owner).length + 1)).pathname;
                if ([...paths].some(prefix => path === prefix || (prefix.endsWith('/') && path.startsWith(prefix)))) {
                    tx.objectStore('reads').delete(row.key);
                    tx.objectStore('readinfo').delete(row.key);
                }
            }
            for (const copy of obsolete) {
                tx.objectStore('downloads').delete(copy.key);
                for (const url of copy.urls) tx.objectStore('downloadFiles').delete(copy.key + '|' + url);
            }
        });
    }

    const ready = get('meta', 'session').then(async row => {
        account = row?.user || null;
        await purgeLegacyOutbox();
        await purgeTransientCaches(account?.id);
        emit();
        if (navigator.onLine && hasPendingForAccount()) scheduleOutboxFlush(500);
    }).catch(() => {});

    channel?.addEventListener('message', event => {
        if (event.data === 'downloads') window.dispatchEvent(new Event('pwa-downloads-changed'));
        else if (event.data === 'outbox') {
            refreshPendingOpsCache().then(() => {
                emit();
                if (navigator.onLine && hasPendingForAccount()) scheduleOutboxFlush(800);
            }).catch(() => {});
        } else if (event.data && typeof event.data === 'object' && event.data.type === 'catalog-changed') {
            window.dispatchEvent(new CustomEvent('pwa-catalog-changed', { detail: event.data }));
        } else get('meta', 'session').then(async row => {
            account = row?.user || null;
            await refreshPendingOpsCache();
            emit();
        }).catch(() => {});
    });

    function samePlanIdentity(a, b) {
        if (!a || !b) return false;
        if (a.kind && b.kind && a.kind !== b.kind) return false;
        const keyA = a.cloud_key || '', keyB = b.cloud_key || '';
        const origA = a.cloud_origin || '', origB = b.cloud_origin || '';
        if (keyA && keyB) return keyA === keyB;
        if (origA && origB) return origA === origB;
        if (keyA || origA || keyB || origB) return false;
        return a.plan_id != null && b.plan_id != null && a.plan_id === b.plan_id;
    }

    const key = url => `${account.id}|${new URL(url, location.href).href}`;
    const eligible = path => /^\/api\/(?:pdf\/plans\/(?:\d+\/(?:source\.pdf)?)?|pdf\/workbooks\/(?:\d+\/(?:metadata\/|cells\/|download\/))?|projects\/|projects\/pdf\/\d+\/(?:sectors\/|version\/)|buttons\/pdf\/-?\d+\/details\/)$/u.test(path);
    const proxyUnavailable = response => [502, 503, 504].includes(response.status) && !response.headers.has('X-Reloncavi-User');

    function newToken() {
        const bytes = crypto.getRandomValues(new Uint8Array(16));
        bytes[6] = (bytes[6] & 15) | 64;
        bytes[8] = (bytes[8] & 63) | 128;
        const hex = Array.from(bytes, value => value.toString(16).padStart(2, '0')).join('');
        return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join('-');
    }

    const downloadedFile = (owner, url) => storage('downloadFiles', 'readonly',
        store => store.index('accountUrl').get(owner + '|' + new URL(url, location.href).href));

    async function downloadedPlans() {
        await ready;
        const owner = account?.id;
        if (!owner) return [];
        const rows = await storage('downloads', 'readonly', store => store.index('user').getAll(owner));
        const published = [];
        for (const row of rows) {
            const detail = await downloadedFile(owner, row.detail_url);
            const data = detail ? await detail.body.text().then(JSON.parse).catch(() => null) : null;
            if (data && !data.is_draft && !data.has_pending_changes) published.push(row);
        }
        return account?.id === owner ? published : [];
    }
    async function writeDownload(plan, files, { keepKeys = null } = {}) {
        await updateStores(['meta', 'downloads', 'downloadFiles'], (tx, abort) => {
            const session = tx.objectStore('meta').get('session');
            session.onsuccess = () => {
                if (session.result?.user.id !== plan.user) {
                    abort('La sesión cambió durante la descarga.');
                    return;
                }
                const downloads = tx.objectStore('downloads'), objects = tx.objectStore('downloadFiles');
                const listing = downloads.getAll();
                listing.onsuccess = () => {
                    const samePlan = row => row.user === plan.user && (row.key === plan.key || samePlanIdentity(row, plan));
                    const previous = listing.result.filter(samePlan);
                    if (previous.some(row => row.time > plan.time)) {
                        abort('Ya hay una descarga más reciente de este plano.');
                        return;
                    }
                    const total = listing.result.reduce((bytes, row) => bytes + (samePlan(row) ? 0 : row.size), plan.size);
                    if (total > maxDownloads) {
                        abort('Libera espacio quitando una copia descargada antes de guardar este plano.');
                        return;
                    }
                    for (const copy of previous) {
                        for (const url of copy.urls) {
                            const fileKey = copy.key + '|' + url;
                            if (keepKeys && copy.key === plan.key && keepKeys.has(fileKey)) continue;
                            objects.delete(fileKey);
                        }
                        downloads.delete(copy.key);
                    }
                    for (const { url, body } of files) {
                        const fileKey = plan.key + '|' + url;
                        if (keepKeys && keepKeys.has(fileKey)) continue;
                        objects.put({ key: fileKey, accountUrl: plan.user + '|' + url, time: plan.time, body });
                    }
                    downloads.put(plan);
                };
            };
        });
        channel?.postMessage('downloads');
        window.dispatchEvent(new Event('pwa-downloads-changed'));
    }

    async function clearDownloadedPlan(copy) {
        await ready;
        const owner = account?.id;
        if (!owner || copy.user !== owner) throw new Error('Abre la sesión de esta copia para quitarla.');
        const pendingCopy = copiesInProgress.get(copy.key);
        if (pendingCopy) pendingCopy.cancelled = true;
        await updateStores(['downloads', 'downloadFiles', 'reads', 'readinfo'], tx => {
            const downloads = tx.objectStore('downloads'), query = downloads.get(copy.key);
            query.onsuccess = () => {
                const row = query.result;
                if (!row || row.user !== owner) return;
                const objects = tx.objectStore('downloadFiles');
                for (const url of row.urls) objects.delete(row.key + '|' + url);
                downloads.delete(row.key);
                const info = tx.objectStore('readinfo'), reads = tx.objectStore('reads');
                const cursor = info.openCursor(IDBKeyRange.bound(owner + '|', owner + '|\uffff'));
                cursor.onsuccess = () => {
                    const item = cursor.result;
                    if (!item) return;
                    const pathname = new URL(item.key.slice(String(owner).length + 1)).pathname;
                    if (row.paths.some(path => pathname === path || (path.endsWith('/') && pathname.startsWith(path)))) {
                        reads.delete(item.key);
                        item.delete();
                    }
                    item.continue();
                };
            };
        });
        channel?.postMessage('downloads');
        window.dispatchEvent(new Event('pwa-downloads-changed'));
    }

    async function purgeByTombstones(tombstones) {
        if (!Array.isArray(tombstones) || !tombstones.length) return 0;
        await ready;
        const owner = account?.id;
        if (!owner) return 0;
        const deletedKeys = new Set();
        const deletedOrigins = new Set();
        for (const item of tombstones) {
            if (!item || typeof item !== 'object') continue;
            if (item.cloud_key) deletedKeys.add(item.cloud_key);
            if (item.cloud_origin) deletedOrigins.add(item.cloud_origin);
        }
        if (!deletedKeys.size && !deletedOrigins.size) return 0;
        const rows = await storage('downloads', 'readonly', store => store.index('user').getAll(owner));
        const stateData = (typeof window !== 'undefined' && typeof window.relOffline?.state === 'function')
            ? await window.relOffline.state().catch(() => null)
            : null;
        const stateRows = Array.isArray(stateData?.rows) ? stateData.rows : [];
        const outboxRows = typeof all === 'function'
            ? await all('outbox').catch(() => [])
            : [];
        const pendingOps = [...stateRows, ...(Array.isArray(outboxRows) ? outboxRows : [])].filter(op =>
            op && typeof op === 'object' && op.state !== 'done' && (op.user == null || op.user === owner)
        );
        const normalizePath = (value) => {
            if (typeof value !== 'string' || !value) return '';
            try {
                const base = typeof location !== 'undefined' && location?.href ? location.href : 'http://localhost';
                return new URL(value, base).pathname;
            } catch (_) {
                return value;
            }
        };
        const isProtectedCopy = (row) => {
            if (row.has_pending_changes === true) return true;
            if (['pending', 'uploaded', 'partial', 'error'].includes(row.cloud_status)) return true;
            const rowDetailPath = normalizePath(row.detail_url);
            return pendingOps.some(op => {
                const opKey = op.cloud_key || op.entity || '';
                if (row.cloud_key && opKey && (opKey === row.cloud_key || opKey.endsWith('/' + row.cloud_key))) {
                    return true;
                }
                const opPlanId = op.original_plan_id ?? op.plan_id;
                if (row.plan_id != null && opPlanId != null && String(opPlanId) === String(row.plan_id)) {
                    return true;
                }
                const opDetail = op.detail_url || op.detail || '';
                if (row.detail_url && opDetail && (opDetail === row.detail_url || normalizePath(opDetail) === rowDetailPath)) {
                    return true;
                }
                return false;
            });
        };
        let removed = 0;
        for (const row of rows || []) {
            const matched = (row.cloud_key && deletedKeys.has(row.cloud_key))
                || (row.cloud_origin && deletedOrigins.has(row.cloud_origin));
            if (!matched || isProtectedCopy(row)) continue;
            try {
                await clearDownloadedPlan(row);
                removed++;
            } catch (_) {
                // Do not count failed removals.
            }
        }
        return removed;
    }

    function notifyCatalogChanged(detail = {}) {
        channel?.postMessage({ type: 'catalog-changed', ...detail });
        window.dispatchEvent(new CustomEvent('pwa-catalog-changed', { detail: { type: 'catalog-changed', ...detail } }));
    }

    async function forgetUnavailable(owner, url) {
        const rows = await downloadedPlans();
        for (const row of rows) {
            if (row.user === owner && [row.detail_url, row.source_url].some(item => new URL(item, location.href).pathname === url.pathname)) {
                await clearDownloadedPlan(row);
            }
        }
    }

    async function rememberSession(response) {
        const data = await response.clone().json();
        const previous = account?.id;
        account = data.user || null;
        const resetUser = !account || (previous && previous !== account.id);
        const stores = resetUser ? ['meta', 'reads', 'readinfo', 'downloads', 'downloadFiles', 'outbox'] : ['meta'];
        await updateStores(stores, tx => {
            if (resetUser) tx.objectStore('outbox').clear();
            if (account) tx.objectStore('meta').put({ key: 'session', user: account });
            else tx.objectStore('meta').delete('session');
            if (resetUser) {
                for (const store of ['reads', 'readinfo', 'downloads', 'downloadFiles']) tx.objectStore(store).clear();
            }
        });
        await refreshPendingOpsCache();
        channel?.postMessage('session');
        emit();
        if (account && navigator.onLine && hasPendingForAccount()) scheduleOutboxFlush(400);
    }

    async function remember(url, response, owner) {
        if (!account || account.id !== owner || !response.ok || response.status === 206 || response.headers.get('X-Reloncavi-Transient') === '1') return;
        if (/^\/api\/(?:pdf\/)?plans\/\d+\/$/.test(new URL(url).pathname) && (await response.clone().json()).is_draft) return;
        const body = await response.clone().arrayBuffer();
        if (body.byteLength > maxFile) return;
        const rows = await all('readinfo');
        let total = rows.reduce((sum, row) => sum + row.size, 0);
        for (const row of rows.sort((a, b) => a.time - b.time)) {
            if (total + body.byteLength <= 80 * MiB) break;
            await removeRead(row.key);
            total -= row.size;
        }
        await writeRead({ key: `${owner}|${url}`, body, type: response.headers.get('Content-Type') || '', time: Date.now() });
    }

    function offlineResponse(data) {
        return new Response(JSON.stringify(data), { headers: { 'Content-Type': 'application/json', 'X-Reloncavi-Offline': '1' } });
    }

    async function offlineRead(owner, url) {
        const saved = await downloadedFile(owner, url);
        const row = saved || await get('reads', owner + '|' + url.href);
        if (!row && account?.id === owner) {
            const detailMatch = /^\/api\/buttons\/pdf\/(-?\d+)\/details\/$/.exec(url.pathname);
            const activePlan = window.projectWorkspace?.active?.plan;
            if (detailMatch && activePlan?.kind === 'pdf') {
                const buttonId = Number(detailMatch[1]);
                const btn = (activePlan.markers || []).find(item => item.id === buttonId);
                if (btn) {
                    return offlineResponse({
                        name: btn.label || '', color: btn.button_color || '',
                        can_edit: Boolean(btn.can_edit && activePlan.permissions?.can_change_plan && !activePlan._fromOfflineCache),
                        show_description: Boolean(btn.show_description),
                        maintenance: btn.maintenance || null, maintenance_required: Boolean(btn.maintenance_required),
                        descriptions: btn.descriptions || [], latest_maintenance: null,
                        maintenance_defects: btn.maintenance_defects || [],
                        defect_recipient_options: [], locked_repairs: [],
                    });
                }
            }
        }
        if (!row || account?.id !== owner) return null;
        let response = new Response(row.body, {
            headers: { 'Content-Type': row.type || row.body.type, 'X-Reloncavi-Offline': '1' },
        });
        const planDetail = /^\/api\/pdf\/plans\/\d+\/$/.test(url.pathname);
        const workbookMetadata = /^\/api\/pdf\/workbooks\/\d+\/metadata\/$/.test(url.pathname);
        if (planDetail || workbookMetadata) {
            const data = await response.clone().json();
            if (data.is_draft) return null;
            if (planDetail) {
                data.permissions = { ...data.permissions };
                for (const prop of new Set([
                    ...Object.keys(data.permissions),
                    'can_assign', 'can_change_excel', 'can_save_plan', 'can_save_pdf_plan',
                    'can_change_plan', 'can_change_pdf_plan', 'can_edit_sectors', 'can_create_sectors',
                    'can_delete_plan', 'can_delete_pdf_plan', 'can_delete_pdf_marker', 'can_copy_button',
                ])) {
                    if (prop.startsWith('can_') && !['can_view', 'can_export'].includes(prop)) data.permissions[prop] = false;
                }
                if (Array.isArray(data.markers)) {
                    data.markers = data.markers.map(marker => ({ ...marker, can_edit: false }));
                }
                data._fromOfflineCache = true;
                response = offlineResponse(data);
            } else {
                response = offlineResponse({ ...data, can_edit: false, can_export: data.can_export === true });
            }
        }
        return response;
    }

    const livePaths = /^\/api\/(?:projects\/pdf\/\d+\/(?:sectors|display|listing|workbook)|buttons\/pdf\/-?\d+\/details|pdf\/plans\/\d+\/(?:update|markers)|pdf\/markers\/-?\d+(?:\/(?:delete|workbook))?|pdf\/workbooks\/\d+\/save)\/$/;

    function isInspectRequest(options) {
        const body = options?.body;
        if (body instanceof FormData) return body.get('action') === 'inspect';
        if (typeof body === 'string') {
            try { return JSON.parse(body)?.action === 'inspect'; } catch { return false; }
        }
        return false;
    }

    function ensureOfflineModal() {
        let dialog = document.getElementById('offlineCloudLossDialog');
        if (dialog) return dialog;
        dialog = document.createElement('dialog');
        dialog.id = 'offlineCloudLossDialog';
        dialog.className = 'app-confirm offline-cloud-loss-dialog';
        dialog.setAttribute('aria-labelledby', 'offlineCloudLossTitle');
        dialog.setAttribute('aria-describedby', 'offlineCloudLossBody');
        dialog.innerHTML = `<h2 id="offlineCloudLossTitle">Sin conexión con la nube</h2>
            <div id="offlineCloudLossBody">
                <p>La aplicación lleva más de 10 segundos sin conexión con el servidor. Los cambios que estás realizando en este plano se guardarán en segundo plano en este dispositivo y se subirán automáticamente a la nube apenas se recupere la señal.</p>
                <p class="small text-secondary mb-0">Mantén esta pestaña o vuelve a abrir la app cuando tengas señal para completar el envío.</p>
            </div>
            <form method="dialog" class="app-confirm-actions">
                <button type="submit" class="btn btn-primary" value="ok" autofocus>Entendido</button>
            </form>`;
        dialog.addEventListener('close', () => {
            dialog.remove();
        });
        return dialog;
    }

    function showOfflineModal() {
        const dialog = ensureOfflineModal();
        const parent = document.querySelector('.modal.show') || document.body;
        if (dialog.parentElement !== parent) parent.append(dialog);
        if (!dialog.open) dialog.showModal();
    }

    function closeOfflineModal() {
        const dialog = document.getElementById('offlineCloudLossDialog');
        if (dialog?.open) dialog.close('reconnected');
    }

    function isActivelyEditingPlan(now = Date.now()) {
        const active = window.projectWorkspace?.active;
        if (!active?.plan) return false;
        if (now - lastPlanEditAt <= 15_000) return true;
        if (liveSending > 0) return true;
        if (active.viewer?.placing || active.viewer?.moving) return true;
        if (window.planSectors?.editing) return true;
        const editor = window.workbookEditor;
        if (editor?.visible && editor?.canEdit && (editor.hasUnsavedChanges || editor.activeEdit || editor.formulaDirty)) return true;
        const detailsModal = document.getElementById('buttonDetailsModal');
        const detailsSave = document.getElementById('buttonDetailsSave');
        if (detailsModal?.classList?.contains('show') && detailsSave && !detailsSave.hidden) return true;
        const newBtnModal = document.getElementById('newPlanButtonModal');
        if (newBtnModal?.classList?.contains('show')) return true;
        return false;
    }

    function evaluateOfflineEditModal({ fromMutation = false, now = Date.now() } = {}) {
        if (fromMutation) lastPlanEditAt = now;
        if (outageModalShown || offlineSince === null) return false;
        const activePlan = window.projectWorkspace?.active?.plan;
        if (!activePlan) return false;
        if (!fromMutation && !isActivelyEditingPlan(now)) return false;
        const elapsed = now - offlineSince;
        if (elapsed >= OFFLINE_MODAL_THRESHOLD_MS) {
            if (offlineEditTimer) { clearTimeout(offlineEditTimer); offlineEditTimer = null; }
            outageModalShown = true;
            showOfflineModal();
            return true;
        }
        if (!offlineEditTimer) {
            const waitMs = Math.max(0, OFFLINE_MODAL_THRESHOLD_MS - elapsed);
            offlineEditTimer = setTimeout(() => {
                offlineEditTimer = null;
                const currentPlan = window.projectWorkspace?.active?.plan;
                if (offlineSince !== null && (Date.now() - offlineSince) >= OFFLINE_MODAL_THRESHOLD_MS
                        && !outageModalShown && currentPlan
                        && (isActivelyEditingPlan(Date.now()) || hasPendingForPlan(currentPlan))) {
                    outageModalShown = true;
                    showOfflineModal();
                }
            }, waitMs);
        }
        return false;
    }

    function markDisconnected(sinceTs = Date.now()) {
        disconnected = true;
        offlineSince = offlineSince === null ? sinceTs : Math.min(offlineSince, sinceTs);
        emit();
        evaluateOfflineEditModal({ fromMutation: false });
    }

    function markConnected() {
        disconnected = false;
        offlineSince = null;
        outageModalShown = false;
        if (offlineEditTimer) { clearTimeout(offlineEditTimer); offlineEditTimer = null; }
        closeOfflineModal();
        emit();
    }

    function parseMutationPayload(body, contentType) {
        if (!body) return null;
        if (typeof body === 'string') {
            if (contentType.includes('application/json') || /^[\s]*[\[{]/.test(body)) {
                try { return JSON.parse(body); } catch (_) { return null; }
            }
            return null;
        }
        if (typeof FormData !== 'undefined' && body instanceof FormData) {
            const placement = body.get('placement');
            if (typeof placement === 'string') {
                try { return JSON.parse(placement); } catch (_) { return null; }
            }
            const obj = {};
            for (const [k, v] of body.entries()) {
                if (typeof v === 'string') obj[k] = v;
            }
            return obj;
        }
        return null;
    }

    function nextTempMarkerId() {
        return -(Date.now() * 1000 + (++tempMarkerCounter % 1000));
    }

    function buildOptimisticLiveResponse(url, plan, payload, op) {
        const pathname = url.pathname;
        let match;
        if ((match = /^\/api\/pdf\/plans\/(\d+)\/markers\/$/.exec(pathname))) {
            const tempId = op.tempMarkerId;
            const categoryId = payload?.category_id ? Number(payload.category_id) : null;
            const category = (plan.button_categories || []).find(item => String(item.id) === String(payload?.category_id));
            const marker = {
                id: tempId,
                page: Number(payload?.page) || 1,
                x: Number(payload?.x) || 0.5,
                y: Number(payload?.y) || 0.5,
                label: payload?.label || payload?.name || '',
                sector_id: payload?.sector_id ?? '',
                category_id: categoryId || null,
                category_name: category?.name || '',
                button_color: payload?.button_color || '',
                button_scale: 1,
                show_description: Boolean(payload?.show_description),
                descriptions: Array.isArray(payload?.descriptions) ? payload.descriptions : null,
                maintenance: payload?.maintenance || null,
                maintenance_required: Boolean(category?.maintenance_required),
                has_maintenance_defects: Boolean(payload?.maintenance_defects?.length),
                has_unscheduled_maintenance_result: false,
                has_area: false,
                area_shape: 'ellipse',
                area_radius_x: null,
                area_radius_y: null,
                area_color: 'rgba(59, 130, 246, 0.25)',
                sheet_name: payload?.sheet || '',
                source_sheet: payload?.source_sheet || '',
                workbook: null,
                can_edit: true,
                details_url: `/api/buttons/pdf/${tempId}/details/`,
                update_url: `/api/pdf/markers/${tempId}/`,
                delete_url: `/api/pdf/markers/${tempId}/delete/`,
                assign_url: `/api/pdf/markers/${tempId}/workbook/`,
                _queued_offline: true,
            };
            return new Response(JSON.stringify({ marker, _queued_offline: true }), {
                status: 201,
                headers: { 'Content-Type': 'application/json', 'X-Reloncavi-Offline-Queued': '1' },
            });
        }
        if ((match = /^\/api\/pdf\/markers\/(-?\d+)\/$/.exec(pathname))) {
            const id = Number(match[1]);
            const existing = (plan.markers || []).find(item => item.id === id) || { id };
            const merged = { ...existing, ...(payload || {}), id, _queued_offline: true };
            return new Response(JSON.stringify({ marker: merged, _queued_offline: true }), {
                status: 200,
                headers: { 'Content-Type': 'application/json', 'X-Reloncavi-Offline-Queued': '1' },
            });
        }
        if (/^\/api\/pdf\/markers\/(-?\d+)\/delete\/$/.test(pathname)) {
            return new Response(JSON.stringify({ deleted: true, _queued_offline: true }), {
                status: 200,
                headers: { 'Content-Type': 'application/json', 'X-Reloncavi-Offline-Queued': '1' },
            });
        }
        if ((match = /^\/api\/pdf\/markers\/(-?\d+)\/workbook\/$/.exec(pathname))) {
            const id = Number(match[1]);
            const existing = (plan.markers || []).find(item => item.id === id) || { id };
            return new Response(JSON.stringify({ marker: { ...existing, _queued_offline: true }, _queued_offline: true }), {
                status: 200,
                headers: { 'Content-Type': 'application/json', 'X-Reloncavi-Offline-Queued': '1' },
            });
        }
        if ((match = /^\/api\/buttons\/pdf\/(-?\d+)\/details\/$/.exec(pathname))) {
            const id = Number(match[1]);
            const existing = (plan.markers || []).find(item => item.id === id) || { id };
            const merged = { ...existing, id, _queued_offline: true };
            if (payload && 'name' in payload) merged.label = String(payload.name ?? '').trim();
            if (payload && 'color' in payload) merged.button_color = payload.color || '';
            if (payload && 'show_description' in payload) merged.show_description = Boolean(payload.show_description);
            if (payload && 'descriptions' in payload) merged.descriptions = payload.descriptions;
            if (payload && 'maintenance' in payload) merged.maintenance = payload.maintenance;
            if (payload && 'maintenance_defects' in payload) {
                merged.has_maintenance_defects = Boolean(payload.maintenance_defects?.length);
            }
            return new Response(JSON.stringify({
                name: merged.label || '',
                color: merged.button_color || '',
                can_edit: true,
                show_description: Boolean(merged.show_description),
                maintenance: merged.maintenance ?? null,
                maintenance_required: Boolean(merged.maintenance_required),
                descriptions: Array.isArray(merged.descriptions) ? merged.descriptions : existing.descriptions || [],
                latest_maintenance: null,
                maintenance_defects: Array.isArray(payload?.maintenance_defects) ? payload.maintenance_defects : (existing.maintenance_defects || []),
                locked_repairs: [],
                defect_recipient_options: [],
                button: merged,
                _queued_offline: true,
            }), {
                status: 200,
                headers: { 'Content-Type': 'application/json', 'X-Reloncavi-Offline-Queued': '1' },
            });
        }
        if (/^\/api\/projects\/pdf\/\d+\/sectors\/$/.test(pathname)) {
            const current = Array.isArray(plan.sectors) ? [...plan.sectors] : [];
            let nextSectors = current;
            if (payload?.action === 'save' && payload.sector) {
                const idx = current.findIndex(item => item.id === payload.sector.id);
                if (idx >= 0) nextSectors[idx] = payload.sector;
                else nextSectors.push(payload.sector);
            } else if (payload?.action === 'delete' && payload.id) {
                nextSectors = current.filter(item => item.id !== payload.id);
            }
            return new Response(JSON.stringify({ sectors: nextSectors, _queued_offline: true }), {
                status: 200,
                headers: { 'Content-Type': 'application/json', 'X-Reloncavi-Offline-Queued': '1' },
            });
        }
        if (/^\/api\/projects\/pdf\/\d+\/display\/$/.test(pathname)) {
            return new Response(JSON.stringify({
                display_settings: payload?.display_settings || plan.display_settings || {},
                ...(payload && 'button_scale' in payload ? { button_scale: payload.button_scale } : {}),
                _queued_offline: true,
            }), {
                status: 200,
                headers: { 'Content-Type': 'application/json', 'X-Reloncavi-Offline-Queued': '1' },
            });
        }
        if (/^\/api\/pdf\/plans\/\d+\/update\/$/.test(pathname)) {
            return new Response(JSON.stringify({
                name: String(payload?.name ?? plan.name ?? '').trim(),
                _queued_offline: true,
            }), {
                status: 200,
                headers: { 'Content-Type': 'application/json', 'X-Reloncavi-Offline-Queued': '1' },
            });
        }
        if ((match = /^\/api\/pdf\/workbooks\/(\d+)\/save\/$/.exec(pathname))) {
            const workbookId = Number(match[1]);
            const meta = window.workbookEditor?.metadata || {};
            return new Response(JSON.stringify({
                ...meta,
                id: workbookId,
                offline_pending: true,
                _queued_offline: true,
            }), {
                status: 200,
                headers: { 'Content-Type': 'application/json', 'X-Reloncavi-Offline-Queued': '1' },
            });
        }
        return new Response(JSON.stringify({
            workbook: plan.workbook || null,
            workbook_mode: plan.workbook_mode || '',
            sheet_options: plan.sheet_options || [],
            button_categories: plan.button_categories || [],
            listings: plan.listings || [],
            listing: plan.listing || null,
            binding_counts: plan.binding_counts || {},
            _queued_offline: true,
        }), {
            status: 200,
            headers: { 'Content-Type': 'application/json', 'X-Reloncavi-Offline-Queued': '1' },
        });
    }

    async function enqueueLiveOp({ url, bodyBlob, contentType, plan, token, payload }) {
        const owner = appState.user?.id || account?.id;
        if (!owner) throw new Error('Inicia sesión para guardar los cambios en la nube.');
        const isCreateMarker = /^\/api\/pdf\/plans\/\d+\/markers\/$/.test(url.pathname);
        const wbMatch = /^\/api\/pdf\/workbooks\/(\d+)\/save\/$/.exec(url.pathname);
        const seq = ++outboxSeq;
        const tempMarkerId = isCreateMarker ? nextTempMarkerId() : null;
        const op = {
            key: `live|${owner}|${seq}|${token}`,
            seq,
            kind: 'live-op',
            user: owner,
            token,
            url: url.pathname + url.search,
            contentType: contentType || '',
            body: bodyBlob,
            live_plan: `${plan.kind}/${plan.cloud_key}`,
            entity: plan.cloud_key,
            cloud_key: plan.cloud_key,
            cloud_origin: plan.cloud_origin || '',
            plan_id: plan.id,
            original_plan_id: plan.original_plan_id || plan.id,
            detail_url: plan.published_detail_url || plan.detail_url || '',
            workbook_id: wbMatch ? Number(wbMatch[1]) : null,
            tempMarkerId,
            edits: wbMatch && Array.isArray(payload?.edits) ? payload.edits : null,
            operations: wbMatch && Array.isArray(payload?.operations) ? payload.operations : null,
            markerHint: isCreateMarker && payload ? {
                page: Number(payload.page) || 1,
                x: Number(payload.x) || 0,
                y: Number(payload.y) || 0,
            } : null,
            state: 'pending',
            createdAt: Date.now(),
        };
        await storage('outbox', 'readwrite', store => store.put(op));
        pendingOpsCache.push(summarizeOutboxRow(op));
        channel?.postMessage('outbox');
        emit();
        return op;
    }

    async function removeOutboxOp(opKey) {
        await storage('outbox', 'readwrite', store => store.delete(opKey)).catch(() => {});
        pendingOpsCache = pendingOpsCache.filter(item => item.key !== opKey);
        channel?.postMessage('outbox');
        emit();
    }

    function rewriteTempMarkerIdInValue(value, oldId, newId) {
        if (typeof value === 'string') {
            return value
                .replaceAll(`/markers/${oldId}/`, `/markers/${newId}/`)
                .replaceAll(`/buttons/pdf/${oldId}/details/`, `/buttons/pdf/${newId}/details/`);
        }
        return value;
    }

    function rewriteTempMarkerInLivePlan(cloudKey, oldId, newId, serverMarker = null) {
        const activePlan = window.projectWorkspace?.active?.plan;
        if (!activePlan || activePlan.cloud_key !== cloudKey) return;
        const marker = (activePlan.markers || []).find(item => item.id === oldId);
        if (!marker) return;
        if (serverMarker && typeof serverMarker === 'object') {
            Object.assign(marker, serverMarker, { _queued_offline: false });
        } else {
            marker.id = newId;
            marker.details_url = `/api/buttons/pdf/${newId}/details/`;
            marker.update_url = `/api/pdf/markers/${newId}/`;
            marker.delete_url = `/api/pdf/markers/${newId}/delete/`;
            marker.assign_url = `/api/pdf/markers/${newId}/workbook/`;
            marker._queued_offline = false;
        }
        window.projectWorkspace?.active?.refresh?.();
    }

    async function rewriteTempMarkerInOutbox(cloudKey, oldId, newId, serverMarker = null) {
        const db = await opening;
        if (!db || !oldId || !newId || oldId === newId) return;
        const rows = (await all('outbox').catch(() => []))
            .filter(row => row && row.kind === 'live-op' && row.cloud_key === cloudKey);
        const updatedRows = [];
        for (const row of rows) {
            let changed = false;
            const nextUrl = rewriteTempMarkerIdInValue(row.url, oldId, newId);
            if (nextUrl !== row.url) { row.url = nextUrl; changed = true; }
            if (row.body instanceof Blob && (row.contentType || '').includes('application/json')) {
                try {
                    const text = await row.body.text();
                    const parsed = JSON.parse(text);
                    if (parsed && Number(parsed.button_id) === Number(oldId)) {
                        parsed.button_id = newId;
                        row.body = new Blob([JSON.stringify(parsed)], { type: row.contentType });
                        changed = true;
                    }
                } catch (_) {}
            }
            if (changed) updatedRows.push(row);
        }
        if (updatedRows.length) {
            await updateStores(['outbox'], tx => {
                const store = tx.objectStore('outbox');
                for (const row of updatedRows) store.put(row);
            }).catch(() => {});
            await refreshPendingOpsCache();
        }
        rewriteTempMarkerInLivePlan(cloudKey, oldId, newId, serverMarker);
    }

    async function rewriteWorkbookRevisionInOutbox(workbookId, nextRevision) {
        if (!workbookId || typeof nextRevision !== 'number') return;
        const rows = (await all('outbox').catch(() => []))
            .filter(row => row && row.kind === 'live-op' && row.workbook_id === workbookId);
        const changed = [];
        for (const row of rows) {
            if (!(row.body instanceof Blob)) continue;
            try {
                const parsed = JSON.parse(await row.body.text());
                if (parsed && typeof parsed.revision === 'number' && parsed.revision !== nextRevision) {
                    parsed.revision = nextRevision;
                    row.body = new Blob([JSON.stringify(parsed)], { type: row.contentType || 'application/json' });
                    changed.push(row);
                }
            } catch (_) {}
        }
        if (changed.length) {
            await updateStores(['outbox'], tx => {
                const store = tx.objectStore('outbox');
                for (const row of changed) store.put(row);
            }).catch(() => {});
        }
    }

    async function rewritePlanIdInOutbox(cloudKey, oldPlanId, newPlanId, newWorkbookId = null) {
        const rows = (await all('outbox').catch(() => []))
            .filter(row => row && row.kind === 'live-op' && row.cloud_key === cloudKey);
        const changed = [];
        for (const row of rows) {
            let dirty = false;
            if (oldPlanId && newPlanId && oldPlanId !== newPlanId) {
                const nextUrl = row.url
                    .replace(`/api/pdf/plans/${oldPlanId}/`, `/api/pdf/plans/${newPlanId}/`)
                    .replace(`/api/projects/pdf/${oldPlanId}/`, `/api/projects/pdf/${newPlanId}/`);
                if (nextUrl !== row.url) { row.url = nextUrl; dirty = true; }
                row.plan_id = newPlanId;
                row.original_plan_id = newPlanId;
                row.detail_url = `/api/pdf/plans/${newPlanId}/`;
                dirty = true;
            }
            if (newWorkbookId && row.workbook_id && row.workbook_id !== newWorkbookId) {
                const nextUrl = row.url.replace(`/api/pdf/workbooks/${row.workbook_id}/`, `/api/pdf/workbooks/${newWorkbookId}/`);
                if (nextUrl !== row.url) {
                    row.url = nextUrl;
                    row.workbook_id = newWorkbookId;
                    dirty = true;
                }
            }
            if (dirty) changed.push(row);
        }
        if (changed.length) {
            await updateStores(['outbox'], tx => {
                const store = tx.objectStore('outbox');
                for (const row of changed) store.put(row);
            }).catch(() => {});
            await refreshPendingOpsCache();
        }
    }

    function scheduleOutboxFlush(delayMs = OUTBOX_RETRY_MS) {
        if (outboxFlushTimer || !hasPendingForAccount()) return;
        outboxFlushTimer = setTimeout(() => {
            outboxFlushTimer = null;
            if (navigator.onLine && hasPendingForAccount()) flushOutbox().catch(() => {});
        }, delayMs);
    }

    async function ensureCsrfCookie() {
        if (typeof csrfToken === 'function' && csrfToken()) return;
        await nativeFetch('/api/auth/session/', { credentials: 'same-origin', cache: 'no-store' }).catch(() => null);
    }

    async function sendLive(url, bodyBlob, contentType, livePlan, token, { timeoutMs = LIVE_JSON_TIMEOUT_MS, extraHeaders = null } = {}) {
        const owner = appState.user?.id || account?.id;
        if (!owner) throw new Error('Inicia sesión para guardar los cambios en la nube.');
        const headers = new Headers(extraHeaders || undefined);
        if (contentType) headers.set('Content-Type', contentType);
        headers.set('X-CSRFToken', typeof csrfToken === 'function' ? csrfToken() : '');
        headers.set('X-Reloncavi-Expected-User', String(owner));
        headers.set('X-Live-Plan', livePlan);
        headers.set('X-Live-Token', token);
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), timeoutMs);
        try {
            const response = await nativeFetch(url.pathname + url.search, {
                method: 'POST', credentials: 'same-origin', headers,
                body: bodyBlob, signal: controller.signal,
            });
            if (proxyUnavailable(response)) {
                throw Object.assign(new Error(OFFLINE_ERROR), { isNetworkError: true });
            }
            if (response.ok && response.headers.get('X-Live-Applied') !== token) {
                throw Object.assign(new Error('No se recibió la confirmación del guardado en la nube.'), { isNetworkError: true });
            }
            return response;
        } finally { clearTimeout(timer); }
    }

    async function flushOutbox() {
        await ready;
        if (flushingOutbox || !account || !navigator.onLine) return;
        const rows = (await all('outbox').catch(() => []))
            .filter(row => row && row.kind === 'live-op' && row.user === account.id && row.state !== 'done')
            .sort((a, b) => (a.seq || 0) - (b.seq || 0));
        if (!rows.length) {
            await refreshPendingOpsCache();
            return;
        }
        flushingOutbox = true;
        emit();
        const syncedPlans = new Map();
        const failedPlanKeys = new Set();
        try {
            await ensureCsrfCookie();
            for (const op of rows) {
                if (!account || op.user !== account.id || !navigator.onLine) break;
                if (failedPlanKeys.has(op.cloud_key)) continue;
                const latest = await get('outbox', op.key).catch(() => null);
                if (!latest || latest.state === 'done') continue;
                const targetUrl = new URL(latest.url, location.href);
                const isMultipart = String(latest.contentType || '').startsWith('multipart/form-data');
                const timeoutMs = isMultipart ? REPLAY_UPLOAD_TIMEOUT_MS : REPLAY_JSON_TIMEOUT_MS;
                let response;
                try {
                    const started = performance.now();
                    response = await sendLive(targetUrl, latest.body, latest.contentType, latest.live_plan, latest.token, { timeoutMs });
                    if (response.status === 403) {
                        const errJson = await response.clone().json().catch(() => null);
                        if (!errJson?.error) {
                            await nativeFetch('/api/auth/session/', { credentials: 'same-origin', cache: 'no-store' }).catch(() => null);
                            response = await sendLive(targetUrl, latest.body, latest.contentType, latest.live_plan, latest.token, { timeoutMs });
                        }
                    }
                    if (response.status === 404 || response.status === 409) {
                        const params = new URLSearchParams({
                            status: '1',
                            pdf: String(latest.original_plan_id || latest.plan_id || ''),
                            pdf_key: latest.cloud_key || '',
                            pdf_origin: latest.cloud_origin || '',
                        });
                        const check = await nativeFetch(`/api/projects/?${params}`, { credentials: 'same-origin', cache: 'no-store' }).catch(() => null);
                        const info = check?.ok ? await check.json().catch(() => null) : null;
                        const replacedBy = info?.availability?.pdf?.replaced_by;
                        if (replacedBy) {
                            let newWbId = null;
                            if (latest.workbook_id && info.availability.pdf.detail_url) {
                                const detResp = await nativeFetch(info.availability.pdf.detail_url, { credentials: 'same-origin', cache: 'no-store' }).catch(() => null);
                                const detJson = detResp?.ok ? await detResp.json().catch(() => null) : null;
                                newWbId = detJson?.workbook?.id || null;
                            }
                            await rewritePlanIdInOutbox(latest.cloud_key, latest.original_plan_id || latest.plan_id, replacedBy, newWbId);
                            const updatedOp = await get('outbox', latest.key).catch(() => latest);
                            response = await sendLive(
                                new URL(updatedOp.url, location.href),
                                updatedOp.body, updatedOp.contentType, updatedOp.live_plan, updatedOp.token, { timeoutMs },
                            );
                        }
                    }
                    if (response.status === 401 || response.status >= 500) {
                        failedPlanKeys.add(latest.cloud_key);
                        if (response.status >= 500) markDisconnected(Date.now());
                        continue;
                    }
                    const latencyMs = Math.round(performance.now() - started);
                    markConnected();
                    window.dispatchEvent(new CustomEvent('app-server-reachable', {
                        detail: { latencyMs, status: response.status },
                    }));
                    if (response.ok) {
                        const data = await response.clone().json().catch(() => ({}));
                        await removeOutboxOp(latest.key);
                        if (latest.tempMarkerId) {
                            if (data?.marker?.id > 0) {
                                await rewriteTempMarkerInOutbox(latest.cloud_key, latest.tempMarkerId, data.marker.id, data.marker);
                            } else if (data?.already_applied && latest.markerHint) {
                                const detResp = await nativeFetch(latest.detail_url || `/api/pdf/plans/${latest.original_plan_id || latest.plan_id}/`, { credentials: 'same-origin', cache: 'no-store' }).catch(() => null);
                                const detJson = detResp?.ok ? await detResp.json().catch(() => null) : null;
                                const match = (detJson?.markers || []).find(m =>
                                    m.page === latest.markerHint.page
                                    && Math.abs(m.x - latest.markerHint.x) < 1e-4
                                    && Math.abs(m.y - latest.markerHint.y) < 1e-4
                                );
                                if (match?.id > 0) await rewriteTempMarkerInOutbox(latest.cloud_key, latest.tempMarkerId, match.id, match);
                            }
                        }
                        if (latest.workbook_id && typeof data?.revision === 'number') {
                            await rewriteWorkbookRevisionInOutbox(latest.workbook_id, data.revision);
                        }
                        syncedPlans.set(latest.cloud_key, {
                            detailUrl: latest.detail_url,
                            cloudKey: latest.cloud_key,
                            planId: latest.original_plan_id || latest.plan_id,
                        });
                    } else {
                        console.warn('Operación en cola rechazada por el servidor:', latest.url, response.status);
                        await removeOutboxOp(latest.key);
                    }
                } catch (error) {
                    if (transportFailure(error)) {
                        markDisconnected(Date.now());
                        break;
                    }
                    failedPlanKeys.add(latest.cloud_key);
                }
            }
        } finally {
            flushingOutbox = false;
            await refreshPendingOpsCache();
            emit();
            for (const info of syncedPlans.values()) {
                if (!hasPendingForPlan({ cloud_key: info.cloudKey })) {
                    window.dispatchEvent(new CustomEvent('live-plan-synced', { detail: info }));
                    notifyCatalogChanged({ action: 'synced', cloud_key: info.cloudKey });
                }
            }
            if (hasPendingForAccount()) scheduleOutboxFlush(OUTBOX_RETRY_MS);
        }
    }

    async function liveRequest(url, options, plan) {
        await ready;
        const request = new Request(url, options);
        const contentType = request.headers.get('Content-Type') || '';
        const parsedPayload = parseMutationPayload(options.body, contentType);
        const bodyBlob = request.body ? await request.blob() : null;
        const token = newToken();
        const livePlan = `${plan.kind}/${plan.cloud_key}`;
        const isMultipart = contentType.startsWith('multipart/form-data');
        const timeoutMs = isMultipart ? LIVE_UPLOAD_TIMEOUT_MS : LIVE_JSON_TIMEOUT_MS;
        const extraHeaders = new Headers();
        const accept = request.headers.get('Accept');
        if (accept) extraHeaders.set('Accept', accept);

        const queueAndRespond = async (outageStartedAt = null) => {
            if (outageStartedAt !== null) markDisconnected(outageStartedAt);
            else if (!navigator.onLine) markDisconnected(Date.now());
            const op = await enqueueLiveOp({ url, bodyBlob, contentType, plan, token, payload: parsedPayload });
            evaluateOfflineEditModal({ fromMutation: true });
            window.dispatchEvent(new CustomEvent('live-operation-response', {
                detail: { url: url.pathname, revision: 0, offline: true, queued: true, ok: true },
            }));
            if (navigator.onLine) scheduleOutboxFlush(500);
            else scheduleOutboxFlush(OUTBOX_RETRY_MS);
            return buildOptimisticLiveResponse(url, plan, parsedPayload, op);
        };

        if (!navigator.onLine || disconnected || hasPendingForPlan(plan)) {
            return queueAndRespond();
        }
        liveSending++;
        emit();
        const attemptStartedAt = Date.now();
        const started = performance.now();
        try {
            const response = await sendLive(url, bodyBlob, contentType, livePlan, token, { timeoutMs, extraHeaders });
            markConnected();
            plan._queuedOfflineSave = false;
            const latencyMs = Math.round(performance.now() - started);
            window.dispatchEvent(new CustomEvent('app-server-reachable', {
                detail: { latencyMs, status: response.status },
            }));
            window.dispatchEvent(new CustomEvent('live-operation-response', {
                detail: {
                    url: url.pathname,
                    revision: Number(response.headers.get('X-Live-Revision')) || 0,
                    offline: false,
                    ok: response.ok,
                    latencyMs,
                },
            }));
            return response;
        } catch (error) {
            if (transportFailure(error)) {
                return await queueAndRespond(attemptStartedAt);
            }
            throw error;
        } finally {
            liveSending--;
            emit();
        }
    }

    function transportFailure(error) {
        return error instanceof TypeError || error?.name === 'AbortError' || error?.name === 'NetworkError' || Boolean(error?.isNetworkError) || !navigator.onLine;
    }

    window.fetch = async (input, options = {}) => {
        const url = new URL(input instanceof Request ? input.url : input, location.href);
        if (url.origin !== location.origin) return nativeFetch(input, options);
        const method = (options.method || (input instanceof Request ? input.method : 'GET')).toUpperCase();
        const auth = /^\/api\/auth\/(?:session|login|logout)\/$/.test(url.pathname);
        const expectedUser = !auth && url.pathname.startsWith('/api/') ? appState.user?.id : null;
        if (expectedUser != null) {
            const headers = new Headers(options.headers || (input instanceof Request ? input.headers : undefined));
            headers.set('X-Reloncavi-Expected-User', String(expectedUser));
            options = { ...options, headers };
        }
        const plan = window.projectWorkspace?.active?.plan;
        const editor = window.workbookEditor;
        const standaloneBook = url.pathname.includes('/workbooks/') && (editor?.pieceEdit || editor?.context === 'piece-import');
        if (method === 'POST' && plan?.auto_save === true && plan.cloud_key && !plan.is_draft && !plan._fromOfflineCache && !standaloneBook
                && !isInspectRequest(options) && livePaths.test(url.pathname)) {
            return liveRequest(url, options, plan);
        }
        const send = async () => {
            const response = await nativeFetch(input, options);
            const actual = response.headers.get('X-Reloncavi-User');
            if (expectedUser != null && actual !== null && actual !== String(expectedUser)) {
                window.dispatchEvent(new Event('app-session-changed'));
                const error = new Error('La sesión cambió en otra pestaña. Se está actualizando su cuenta.');
                error.status = 409;
                throw error;
            }
            return response;
        };
        const statusOnly = url.pathname === '/api/projects/' && url.searchParams.get('status') === '1';
        if (!navigator.onLine && !auth && method !== 'GET') throw new TypeError(OFFLINE_ERROR);
        if (!auth && (method !== 'GET' || statusOnly || !eligible(url.pathname))) {
            const started = performance.now();
            try {
                const response = await send();
                if (url.pathname.startsWith('/api/')) {
                    if (proxyUnavailable(response)) markDisconnected(Date.now());
                    else { disconnected = false; emit(); }
                }
                if (url.pathname !== '/healthz/' && !proxyUnavailable(response) && response.status < 500 && !response.headers.get('X-Reloncavi-Offline')) {
                    disconnected = false;
                    window.dispatchEvent(new CustomEvent('app-server-reachable', {
                        detail: { latencyMs: Math.round(performance.now() - started), status: response.status },
                    }));
                }
                return response;
            } catch (error) {
                if (error.name !== 'AbortError' && !error.status && url.pathname.startsWith('/api/')) {
                    markDisconnected(Date.now());
                }
                throw error;
            }
        }
        const sessionRequest = url.pathname === '/api/auth/session/' && method === 'GET'
            ? (window.appStartupSession?.take() || send()) : null;
        sessionRequest?.catch(() => {});
        await ready;
        const owner = account?.id;
        let response;
        const mainStarted = performance.now();
        try {
            response = await (sessionRequest || send());
            if (proxyUnavailable(response)) throw new TypeError(OFFLINE_ERROR);
        } catch (error) {
            if (error.name === 'AbortError' || error.status) throw error;
            markDisconnected(Date.now());
            if (auth && url.pathname === '/api/auth/session/' && account) return offlineResponse({ user: account, csrf_token: '', offline: true });
            if (method === 'GET' && owner && account?.id === owner && eligible(url.pathname)) {
                const cached = await offlineRead(owner, url);
                if (cached) return cached;
                throw new Error('Este contenido aún no está descargado. Ábrelo con conexión antes de consultarlo sin señal.');
            }
            throw error;
        }
        disconnected = false;
        if (url.pathname !== '/healthz/' && !response.headers.get('X-Reloncavi-Offline') && response.status < 500) {
            window.dispatchEvent(new CustomEvent('app-server-reachable', {
                detail: { latencyMs: Math.round(performance.now() - mainStarted), status: response.status },
            }));
        }
        if (auth && response.ok) await rememberSession(response).catch(() => { unavailable = true; emit(); });
        else if (account && owner === account.id) {
            if ([401, 403, 404].includes(response.status)) {
                await removeRead(key(url)).catch(() => {});
                if (response.status !== 401) await forgetUnavailable(owner, url).catch(() => {});
            }
            if (response.status === 401) await rememberSession(offlineResponse({ user: null })).catch(() => {});
            if (response.ok && !url.pathname.endsWith('/download/') && response.headers.get('X-Reloncavi-User') === String(owner)) {
                await remember(url.href, response, owner).catch(() => { unavailable = true; emit(); });
            }
        }
        emit();
        return response;
    };

    function isLivePlanActive() {
        const plan = window.projectWorkspace?.active?.plan;
        return Boolean(plan?.auto_save === true && plan.cloud_key && !plan.is_draft && !plan._fromOfflineCache);
    }

    async function sectorRequest(context, body, send) {
        if (!navigator.onLine && !isLivePlanActive()) throw new Error(OFFLINE_ERROR);
        try { return await send(); }
        catch (error) {
            if (transportFailure(error)) throw new Error(OFFLINE_ERROR);
            throw error;
        }
    }

    async function workbookRequest(metadata, body, send) {
        if (!navigator.onLine && !isLivePlanActive()) throw new Error(OFFLINE_ERROR);
        try { return await send(); }
        catch (error) {
            if (transportFailure(error)) throw new Error(OFFLINE_ERROR);
            throw error;
        }
    }

    const savedPlan = plan => Boolean(plan.saved_at || plan.cloud_origin || plan.auto_save);
    const copyKey = (owner, plan) => [owner, plan.kind, plan.cloud_origin || plan.cloud_key || plan.id].join('|');
    const copyRevision = plan => JSON.stringify([
        plan.id, plan.project_version, plan.workbook?.revision, plan.permissions?.can_export,
        Boolean(plan.auto_save), plan._liveRevision || plan.live_revision || '',
    ]);
    const copiesInProgress = new Map();

    async function currentCopy(owner, plan) {
        const copy = await get('downloads', copyKey(owner, plan));
        return copy?.revision === copyRevision(plan) ? copy : null;
    }

    async function cachedSource(owner, plan) {
        const copy = await get('downloads', copyKey(owner, plan));
        if (!copy || copy.user !== owner) return null;
        const sourceUrl = plan.source_url || '';
        const sameSourcePath = Boolean(copy.source_url && sourceUrl &&
            new URL(copy.source_url, location.href).pathname === new URL(sourceUrl, location.href).pathname);
        const sameVerifiedPdf = Boolean(copy.source_revision && plan.source_revision && copy.source_revision === plan.source_revision);
        const sameLocalPdf = sameSourcePath && (!plan.source_revision || !copy.source_revision);
        const samePdf = sameVerifiedPdf || sameLocalPdf;
        if (copy.revision !== copyRevision(plan) && !samePdf) return null;
        const file = await get('downloadFiles', copy.key + '|' + new URL(copy.source_url, location.href).href);
        return account?.id === owner ? file?.body : null;
    }

    async function checkedDownload(url, owner, { optionalExport = false } = {}) {
        const target = new URL(url, location.href);
        if (target.origin !== location.origin || !eligible(target.pathname)) throw new Error('El archivo no pertenece a este plano.');
        const response = await nativeFetch(target, { credentials: 'same-origin', cache: 'no-store' });
        if (optionalExport && response.status === 403 && response.headers.get('X-Reloncavi-User') === String(owner)) return null;
        if (!response.ok || response.status === 206 || response.headers.get('X-Reloncavi-User') !== String(owner)) {
            throw new Error('No se pudo descargar el plano completo. Comprueba tu conexión y sesión.');
        }
        return response;
    }

    async function fileBody(response) {
        if (Number(response.headers.get('Content-Length')) > maxFile) {
            await response.body?.cancel();
            throw new Error('La copia admite archivos de hasta 40 MiB.');
        }
        if (!response.body) throw new Error('El archivo descargado está vacío.');
        const reader = response.body.getReader(), chunks = [];
        let size = 0;
        for (;;) {
            const { done, value } = await reader.read();
            if (done) break;
            size += value.byteLength;
            if (size > maxFile) {
                await reader.cancel();
                throw new Error('La copia admite archivos de hasta 40 MiB.');
            }
            chunks.push(value);
        }
        if (!size) throw new Error('El archivo descargado está vacío.');
        return new Blob(chunks, { type: response.headers.get('Content-Type') || '' });
    }

    async function planSource(plan) {
        if (!savedPlan(plan)) return null;
        const owner = appState.user?.id;
        await ready;
        if (!owner || owner !== account?.id) return null;
        const source = plan.source_url;
        const cached = await cachedSource(owner, plan);
        if (cached) return cached;
        if (!navigator.onLine || disconnected || account?.id !== owner) return null;
        const running = copiesInProgress.get(copyKey(owner, plan));
        if (!running?.cancelled && running?.revision === copyRevision(plan) && running.sourceBody) return running.sourceBody;
        return fileBody(await checkedDownload(source, owner));
    }

    async function keepPlan(plan, sourceBody) {
        if (!plan || plan.is_draft || !savedPlan(plan) || !navigator.onLine || disconnected) return;
        const owner = appState.user?.id;
        const detail = JSON.parse(JSON.stringify(plan));
        await ready;
        if (!owner || owner !== account?.id || await currentCopy(owner, detail)) return;
        const keyName = copyKey(owner, detail), revision = copyRevision(detail);
        const running = copiesInProgress.get(keyName);
        if (running?.revision === revision) return running.result;
        if (running) running.cancelled = true;
        const copy = { revision, sourceBody, cancelled: false };
        copiesInProgress.set(keyName, copy);
        copy.result = storePlan(owner, detail, sourceBody, copy);
        try { return await copy.result; }
        finally { if (copiesInProgress.get(keyName) === copy) copiesInProgress.delete(keyName); }
    }

    async function storePlan(owner, detail, sourceBody, copy) {
        navigator.storage?.persist?.().catch(() => {});
        const started = Date.now();
        const key = copyKey(owner, detail);
        const existingCopy = await get('downloads', key);
        const urls = [], files = [], keepKeys = new Set();
        let keptBytes = 0;
        function append(url, body) {
            const absolute = new URL(url, location.href).href;
            urls.push(absolute);
            files.push({ url: absolute, body });
        }
        const json = data => new Blob([JSON.stringify(data)], { type: 'application/json' });
        const source = detail.source_url;
        append(detail.detail_url, json(detail));
        append(detail.sectors_url, json({ sectors: detail.sectors || [] }));
        const absSource = new URL(source, location.href).href;
        const sameSourcePath = Boolean(existingCopy?.user === owner && existingCopy.source_url &&
            new URL(existingCopy.source_url, location.href).pathname === new URL(absSource).pathname);
        const sameVerifiedPdf = Boolean(detail.source_revision && existingCopy?.source_revision &&
            existingCopy.source_revision === detail.source_revision);
        const sameLocalPdf = Boolean(existingCopy?.user === owner && sameSourcePath &&
            (!detail.source_revision || !existingCopy.source_revision));
        const existingSourceRecord = (sameVerifiedPdf || sameLocalPdf)
            ? await get('downloadFiles', existingCopy.key + '|' + new URL(existingCopy.source_url, location.href).href)
            : null;
        if (existingSourceRecord?.body && existingCopy?.key === key && new URL(existingCopy.source_url, location.href).href === absSource) {
            urls.push(absSource);
            keepKeys.add(key + '|' + absSource);
            keptBytes += existingSourceRecord.body.size || 0;
        } else {
            append(source, sourceBody || existingSourceRecord?.body || await cachedSource(owner, detail) || await fileBody(await checkedDownload(source, owner)));
        }
        const book = detail.workbook;
        let workbookUrl;
        let workbookRevision;
        if (book?.download_url && detail.permissions?.can_export === true) {
            const absBook = new URL(book.download_url, location.href).href;
            const existingWorkbookUrl = existingCopy?.user === owner && existingCopy.workbook_url === book.download_url &&
                existingCopy.workbook_revision != null && existingCopy.workbook_revision === book.revision
                ? existingCopy.workbook_url : null;
            const existingFile = existingWorkbookUrl ? await get('downloadFiles', existingCopy.key + '|' + new URL(existingWorkbookUrl, location.href).href) : null;
            if (existingFile?.body) {
                if (existingCopy.key === key && new URL(existingWorkbookUrl, location.href).href === absBook) {
                    urls.push(absBook);
                    keepKeys.add(key + '|' + absBook);
                    keptBytes += existingFile.body.size || 0;
                } else {
                    append(book.download_url, existingFile.body);
                }
                workbookUrl = book.download_url;
                workbookRevision = book.revision;
            } else {
                const response = await checkedDownload(book.download_url, owner, { optionalExport: true }).catch(() => null);
                if (response?.headers.get('X-Reloncavi-Workbook-Revision') === String(book.revision)) {
                    const body = await fileBody(response).catch(() => null);
                    if (body) {
                        append(book.download_url, body);
                        workbookUrl = book.download_url;
                        workbookRevision = book.revision;
                    }
                } else await response?.body?.cancel().catch(() => {});
            }
        }
        const buttons = detail.markers || [];
        const paths = [detail.detail_url, detail.sectors_url, detail.version_url, source,
            ...(book ? [book.metadata_url, book.cells_url, book.download_url] : []),
            ...buttons.flatMap(button => [button.details_url, button.workbook?.metadata_url, button.workbook?.cells_url])];
        const download = {
            key, revision: copy.revision,
            user: owner, kind: detail.kind, plan_id: detail.id, name: detail.name, version: detail.project_version,
            date: detail.saved_at || detail.date, time: started, cloud_key: detail.cloud_key, cloud_origin: detail.cloud_origin,
            cloud_status: detail.cloud_status || '', has_pending_changes: Boolean(detail.has_pending_changes),
            detail_url: detail.detail_url, source_url: source, workbook_url: workbookUrl, workbook_name: book?.name,
            workbook_revision: workbookRevision ?? null,
            source_revision: detail.source_revision,
            urls, paths: [...new Set(paths.filter(Boolean).map(url => new URL(url, location.href).pathname))],
            size: keptBytes + files.reduce((size, file) => size + file.body.size, 0),
        };
        if (copy.cancelled) return;
        try {
            await writeDownload(download, files, { keepKeys });
        } catch (error) {
            if (error.name === 'QuotaExceededError') throw new Error('El navegador se quedó sin espacio. Quita una copia de este dispositivo y vuelve a abrir el plano.');
            throw error;
        }
    }

    window.relOffline = {
        nativeFetch, sectorRequest, workbookRequest,
        async draftsFor(metadata) {
            await ready;
            if (!account || !metadata?.id) return null;
            const rows = pendingOpsCache.filter(op =>
                op.user === account.id && op.state !== 'done'
                && op.workbook_id === Number(metadata.id) && Array.isArray(op.edits)
            );
            if (!rows.length) return null;
            const merged = new Map();
            for (const row of rows) {
                for (const edit of row.edits) {
                    merged.set(`${edit.sheet}:${edit.row}:${edit.col}`, edit);
                }
            }
            return { body: { edits: [...merged.values()] } };
        },
        planSource, keepPlan, downloadedPlans, clearDownloadedPlan,
        samePlanIdentity, purgeByTombstones, notifyCatalogChanged,
        purgeLegacyOutbox,
        hasPending: hasPendingForAccount,
        hasPendingForPlan,
        flushPending: () => flushOutbox(),
        notifyPlanEditActivity: () => evaluateOfflineEditModal({ fromMutation: true }),
        createProjectDraft: async () => { throw new Error(OFFLINE_ERROR); },
        updateProjectDraft: async () => { throw new Error(OFFLINE_ERROR); },
        queuePlanMutation: async () => { throw new Error(OFFLINE_ERROR); },
        queueProjectSave: async () => { throw new Error(OFFLINE_ERROR); },
        projectUnavailable: () => false,
        isProject: () => false,
        newToken,
        discardProject: async () => {},
        get liveSending() { return liveSending > 0; },
        get offline() { return disconnected || !navigator.onLine; },
        get unavailable() { return unavailable; },
        get syncing() { return flushingOutbox; },
        async state() {
            await ready;
            const rows = await refreshPendingOpsCache();
            const userRows = account ? rows.filter(row => row.user === account.id) : [];
            return { user: account, count: userRows.length, rows: userRows, syncing: flushingOutbox, unavailable };
        },
        async sync() {
            if (!navigator.onLine) return;
            await ready;
            await flushOutbox();
            await window.projectWorkspace?.syncFromCloud?.({ reason: 'sync' });
        },
        async exportDrafts() {
            await ready;
            const rows = await refreshPendingOpsCache();
            return JSON.stringify({
                app: 'Reloncaví',
                exported: new Date().toISOString(),
                changes: rows.filter(row => row.user === account?.id),
            }, null, 2);
        },
        async discard() {
            await updateStores(['outbox'], tx => tx.objectStore('outbox').clear()).catch(() => {});
            pendingOpsCache = [];
            emit();
        },
        async canLogout() { return true; },
    };

    window.addEventListener('online', () => {
        flushOutbox().catch(() => {});
        window.appSignalMeter?.probe?.();
        window.projectWorkspace?.syncFromCloud?.({ reason: 'online' });
    });
    window.addEventListener('offline', () => {
        markDisconnected(Date.now());
    });
    window.addEventListener('app-signal-changed', ({ detail }) => {
        if (detail?.level === 0) markDisconnected(Date.now());
        else if (detail?.level > 0) {
            markConnected();
            if (hasPendingForAccount()) flushOutbox().catch(() => {});
        }
    });
    window.addEventListener('app-server-reachable', () => {
        markConnected();
        if (hasPendingForAccount()) flushOutbox().catch(() => {});
    });
    window.addEventListener('focus', () => {
        if (navigator.onLine) {
            if (hasPendingForAccount()) flushOutbox().catch(() => {});
            window.projectWorkspace?.syncFromCloud?.({ reason: 'focus' });
        }
    });
    document.addEventListener('visibilitychange', () => {
        if (!document.hidden && navigator.onLine) {
            if (hasPendingForAccount()) flushOutbox().catch(() => {});
            window.projectWorkspace?.syncFromCloud?.({ reason: 'visibility' });
        }
    });
})();
