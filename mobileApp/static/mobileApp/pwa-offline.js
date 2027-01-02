/* Account-scoped offline read-only cache and direct cloud mutation transport. */
(() => {
    const nativeFetch = window.fetch.bind(window), DB = 'reloncavi-offline-v1';
    const MiB = 1024 * 1024, maxFile = 40 * MiB, maxDownloads = 240 * MiB;
    const OFFLINE_ERROR = 'Sin conexión con la nube. Verifica tu señal e intenta nuevamente.';
    const channel = typeof BroadcastChannel === 'function' ? new BroadcastChannel('reloncavi-account') : null;
    let account = null, unavailable = false, disconnected = !navigator.onLine, liveSending = 0;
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

    async function purgeLegacyOutbox() {
        const db = await opening;
        if (!db || !db.objectStoreNames.contains('outbox')) return;
        await updateStores(['outbox'], tx => {
            tx.objectStore('outbox').clear();
        }).catch(() => {});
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
    }).catch(() => {});

    channel?.addEventListener('message', event => {
        if (event.data === 'downloads') window.dispatchEvent(new Event('pwa-downloads-changed'));
        else if (event.data && typeof event.data === 'object' && event.data.type === 'catalog-changed') {
            window.dispatchEvent(new CustomEvent('pwa-catalog-changed', { detail: event.data }));
        } else get('meta', 'session').then(row => { account = row?.user || null; emit(); }).catch(() => {});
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
        await updateStores(['meta', 'reads', 'readinfo', 'downloads', 'downloadFiles', 'outbox'], tx => {
            tx.objectStore('outbox').clear();
            if (account) tx.objectStore('meta').put({ key: 'session', user: account });
            else tx.objectStore('meta').delete('session');
            if (!account || (previous && previous !== account.id)) {
                for (const store of ['reads', 'readinfo', 'downloads', 'downloadFiles']) tx.objectStore(store).clear();
            }
        });
        channel?.postMessage('session');
        emit();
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
                        can_edit: false,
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

    async function sendLive(url, options, inputRequest, plan) {
        const owner = appState.user?.id;
        if (!owner) throw new Error('Inicia sesión para guardar los cambios en la nube.');
        const token = newToken();
        const headers = new Headers(options.headers || (inputRequest ? inputRequest.headers : undefined));
        headers.set('X-CSRFToken', csrfToken());
        headers.set('X-Reloncavi-Expected-User', String(owner));
        headers.set('X-Live-Plan', `${plan.kind}/${plan.cloud_key}`);
        headers.set('X-Live-Token', token);
        // Send FormData/string/Blob bodies directly instead of round-tripping through
        // new Request(...).blob(), which in Firefox can emit Content-Length: 0 for FormData.
        let body = null;
        if (options.body !== undefined) {
            body = options.body;
            if (typeof FormData === 'function' && body instanceof FormData) {
                headers.delete('content-type');
            }
        } else if (inputRequest) {
            const clone = inputRequest.clone();
            const contentType = (clone.headers.get('content-type') || '').toLowerCase();
            if (contentType.startsWith('multipart/form-data')) {
                body = await clone.formData();
                headers.delete('content-type');
            } else {
                body = clone.body ? await clone.blob() : null;
            }
        }
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), 45_000);
        try {
            const response = await nativeFetch(url.pathname + url.search, {
                method: 'POST', credentials: 'same-origin', headers,
                body, signal: controller.signal,
            });
            if (proxyUnavailable(response)) {
                throw Object.assign(new Error(OFFLINE_ERROR), { isNetworkError: true });
            }
            if (response.ok && response.headers.get('X-Live-Applied') !== token) {
                throw new Error('No se recibió la confirmación del guardado en la nube.');
            }
            return response;
        } finally { clearTimeout(timer); }
    }

    async function liveRequest(url, options, plan, inputRequest = null) {
        await ready;
        if (!navigator.onLine) {
            disconnected = true;
            emit();
            throw new Error(OFFLINE_ERROR);
        }
        liveSending++;
        emit();
        const started = performance.now();
        try {
            const response = await sendLive(url, options, inputRequest, plan);
            disconnected = false;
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
            if (error instanceof TypeError || error?.name === 'AbortError' || error?.name === 'NetworkError' || error?.isNetworkError || !navigator.onLine) {
                disconnected = true;
                throw new Error(OFFLINE_ERROR);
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
        if (method === 'POST' && plan?.auto_save === true && plan.cloud_key && !plan.is_draft && !standaloneBook
                && !isInspectRequest(options) && livePaths.test(url.pathname)) {
            return liveRequest(url, options, plan, input instanceof Request ? input : null);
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
                    disconnected = proxyUnavailable(response);
                    emit();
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
                    disconnected = true;
                    emit();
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
            disconnected = true;
            emit();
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

    async function sectorRequest(context, body, send) {
        if (!navigator.onLine) throw new Error(OFFLINE_ERROR);
        try { return await send(); }
        catch (error) {
            if (transportFailure(error)) throw new Error(OFFLINE_ERROR);
            throw error;
        }
    }

    async function workbookRequest(metadata, body, send) {
        if (!navigator.onLine) throw new Error(OFFLINE_ERROR);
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
        draftsFor: async () => null,
        planSource, keepPlan, downloadedPlans, clearDownloadedPlan,
        samePlanIdentity, purgeByTombstones, notifyCatalogChanged,
        purgeLegacyOutbox,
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
        get syncing() { return false; },
        async state() {
            await ready;
            return { user: account, count: 0, rows: [], syncing: false, unavailable };
        },
        async sync() {
            if (!navigator.onLine) return;
            await ready;
            await window.projectWorkspace?.syncFromCloud?.({ reason: 'sync' });
        },
        async exportDrafts() { return JSON.stringify({ app: 'Reloncaví', exported: new Date().toISOString(), changes: [] }, null, 2); },
        async discard() { await purgeLegacyOutbox(); emit(); },
        async canLogout() { return true; },
    };

    window.addEventListener('online', () => {
        disconnected = false;
        emit();
        window.projectWorkspace?.syncFromCloud?.({ reason: 'online' });
    });
    window.addEventListener('offline', () => {
        disconnected = true;
        emit();
    });
    window.addEventListener('focus', () => {
        if (navigator.onLine) window.projectWorkspace?.syncFromCloud?.({ reason: 'focus' });
    });
    document.addEventListener('visibilitychange', () => {
        if (!document.hidden && navigator.onLine) window.projectWorkspace?.syncFromCloud?.({ reason: 'visibility' });
    });
})();
