/* Account-scoped offline reads and an explicit, version-checked edit outbox. */
(() => {
    const nativeFetch=window.fetch.bind(window), DB='reloncavi-offline-v1';
    const MiB=1024*1024, maxFile=40*MiB, maxDownloads=240*MiB;
    const channel=typeof BroadcastChannel==='function'?new BroadcastChannel('reloncavi-account'):null;
    let account=null, unavailable=false, syncing=false, disconnected=!navigator.onLine, seq=0;
    const emit=()=>window.dispatchEvent(new Event('pwa-state-changed'));
    const opening=new Promise((resolve,reject)=>{
        const request=indexedDB.open(DB,3);
        request.onupgradeneeded=()=>{
            const db=request.result;
            for(const name of ['meta','reads','readinfo','outbox']) if(!db.objectStoreNames.contains(name)) db.createObjectStore(name,{keyPath:'key'});
            if(!db.objectStoreNames.contains('downloads')) {
                db.createObjectStore('downloads',{keyPath:'key'}).createIndex('user','user');
                db.createObjectStore('downloadFiles',{keyPath:'key'}).createIndex('accountUrl','accountUrl');
            }
        };
        request.onsuccess=()=>{
            request.result.onversionchange=()=>{request.result.close();unavailable=true;emit();};
            resolve(request.result);
        };
        request.onerror=()=>reject(request.error);
        request.onblocked=()=>reject(new Error('Cierra las otras pestañas para preparar el almacenamiento local.'));
    }).catch(()=>{unavailable=true;emit();return null;});
    async function storage(store,mode,action) {
        const db=await opening;
        if(!db) throw new Error('No se puede guardar en este dispositivo. Comprueba el espacio disponible.');
        return new Promise((resolve,reject)=>{
            const tx=db.transaction(store,mode), request=action(tx.objectStore(store));
            tx.oncomplete=()=>resolve(request?.result);
            tx.onerror=tx.onabort=()=>reject(tx.error||new Error('No se pudo conservar el cambio en el dispositivo.'));
        });
    }
    const get=(store,key)=>storage(store,'readonly',s=>s.get(key));
    const put=(store,value)=>storage(store,'readwrite',s=>s.put(value));
    const remove=(store,key)=>storage(store,'readwrite',s=>s.delete(key));
    const all=store=>storage(store,'readonly',s=>s.getAll());
    async function updateStores(names,action) {
        const db=await opening;
        if(!db) throw new Error('No se puede guardar en este dispositivo.');
        return new Promise((resolve,reject)=>{
            const tx=db.transaction(names,'readwrite');
            let failure;
            tx.oncomplete=resolve;
            tx.onabort=()=>reject(failure||tx.error||new Error('No se pudo actualizar el almacenamiento local.'));
            action(tx,message=>{failure=new Error(message);tx.abort();});
        });
    }
    async function writeRead(row) {
        const db=await opening;
        if(!db) throw new Error('No se puede guardar en este dispositivo.');
        return new Promise((resolve,reject)=>{
            const tx=db.transaction(['reads','readinfo'],'readwrite');
            tx.objectStore('reads').put(row);
            tx.objectStore('readinfo').put({key:row.key,type:row.type,time:row.time,size:row.body.byteLength});
            tx.oncomplete=resolve;tx.onerror=tx.onabort=()=>reject(tx.error);
        });
    }
    function removeRead(key) {
        return updateStores(['reads','readinfo'],tx=>{
            tx.objectStore('reads').delete(key);tx.objectStore('readinfo').delete(key);
        });
    }
    async function purgeTransientCaches(owner) {
        if(!owner) return;
        const paths=new Set(), obsolete=[];
        function include(plan) {
            for(const url of [plan.detail_url,plan.source_url,plan.sectors_url,plan.version_url,
                ...[plan.workbook,...(plan.markers||[]).map(row=>row.workbook)]
                    .filter(Boolean).flatMap(book=>[book.metadata_url,book.cells_url,book.download_url])]) {
                if(url) paths.add(new URL(url,location.href).pathname);
            }
        }
        for(const copy of await all('downloads')) if(copy.user===owner) {
            const file=await downloadedFile(owner,copy.detail_url);
            const data=file?await file.body.text().then(JSON.parse).catch(()=>null):null;
            if(data?.is_draft) {include(data);obsolete.push(copy);}
        }
        const reads=(await all('readinfo')).filter(row=>row.key.startsWith(owner+'|'));
        for(const row of reads) {
            const path=new URL(row.key.slice(String(owner).length+1)).pathname;
            if(!/^\/api\/pdf\/plans\/\d+\/$/.test(path)) continue;
            const cached=await get('reads',row.key);
            const data=cached?await Promise.resolve().then(()=>JSON.parse(new TextDecoder().decode(cached.body))).catch(()=>null):null;
            if(data?.is_draft) include(data);
        }
        if(!paths.size&&!obsolete.length) return;
        await updateStores(['reads','readinfo','downloads','downloadFiles'],tx=>{
            for(const row of reads) {
                const path=new URL(row.key.slice(String(owner).length+1)).pathname;
                if([...paths].some(prefix=>path===prefix||(prefix.endsWith('/')&&path.startsWith(prefix)))) {
                    tx.objectStore('reads').delete(row.key);tx.objectStore('readinfo').delete(row.key);
                }
            }
            for(const copy of obsolete) {
                tx.objectStore('downloads').delete(copy.key);
                for(const url of copy.urls) tx.objectStore('downloadFiles').delete(copy.key+'|'+url);
            }
        });
    }
    const ready=get('meta','session').then(async row=>{
        account=row?.user||null;
        await purgeTransientCaches(account?.id);
    }).catch(()=>{});
    channel?.addEventListener('message',event=>{
        if(event.data==='downloads') window.dispatchEvent(new Event('pwa-downloads-changed'));
        else get('meta','session').then(row=>{account=row?.user||null;emit();}).catch(()=>{});
    });
    const key=url=>`${account.id}|${new URL(url,location.href).href}`;
    const eligible=path=>/^\/api\/(?:pdf\/plans\/(?:\d+\/(?:source\.pdf)?)?|pdf\/workbooks\/(?:\d+\/(?:metadata\/|cells\/|download\/))?|projects\/|projects\/pdf\/\d+\/(?:sectors\/|version\/)|buttons\/pdf\/-?\d+\/details\/)$/u.test(path);
    const proxyUnavailable=response=>[500,502,503,504].includes(response.status)&&!response.headers.has('X-Reloncavi-User');
    const pending=async()=>account?(await all('outbox')).filter(row=>row.user===account.id):[];
    const isProject=row=>row.kind==='project'||row.kind==='project-save';
    const projectUnavailable=error=>transportFailure(error)||[500,502,503,504].includes(error.status);
    function newToken() {
        const bytes=crypto.getRandomValues(new Uint8Array(16));
        bytes[6]=(bytes[6]&15)|64;
        bytes[8]=(bytes[8]&63)|128;
        const hex=Array.from(bytes,value=>value.toString(16).padStart(2,'0')).join('');
        return [hex.slice(0,8),hex.slice(8,12),hex.slice(12,16),hex.slice(16,20),hex.slice(20)].join('-');
    }

    function projectOwner() {
        if(!account||account.id!==appState.user?.id) throw new Error('Inicia sesión con la cuenta del borrador para guardarlo en este dispositivo.');
        return account.id;
    }

    async function createProjectDraft(file, format) {
        await ready;
        const user=projectOwner(), token=newToken();
        const row={
            key:`${user}|project|${token}`,user,token,time:Date.now(),seq:++seq,revision:0,kind:'project',
            url:'/api/projects/sync-new/',format,file,name:file.name,markers:[],sectors:[],
            editing:format==='pdf',
        };
        await put('outbox',row);
        emit();
        return row;
    }

    async function updateProjectDraft(row, fields) {
        const owner=projectOwner();
        const next={...row,...fields,revision:row.revision+1};
        await updateStores(['outbox'],(tx,abort)=>{
            const store=tx.objectStore('outbox'), request=store.get(row.key);
            request.onsuccess=()=>{
                const latest=request.result;
                if(latest?.user!==owner||latest.revision!==row.revision||(!latest.editing&&!latest.conflict)) {
                    abort('El borrador cambió en otra pestaña. Vuelve a abrirlo desde los pendientes.');
                    return;
                }
                store.put(next);
            };
        });
        emit();
        return next;
    }

    async function queuePlanMutation(plan, mutation) {
        await ready;
        const user=projectOwner(), projectDetail=plan.detail_url;
        if(mutation.op==='delete-marker'&&mutation.markerId<0) {
            const rows=(await pending()).filter(row=>
                row.kind==='plan-mutation'&&row.projectDetail===projectDetail&&
                (row.mutation.tempId===mutation.markerId||row.mutation.markerId===mutation.markerId)
            );
            for(const row of rows) await remove('outbox',row.key);
            emit();
            return null;
        }
        const row={
            key:`${user}|plan-mutation|${projectDetail}|${newToken()}`,
            user,time:Date.now(),seq:++seq,kind:'plan-mutation',projectDetail,mutation,
        };
        await put('outbox',row);
        emit();
        return row;
    }

    async function queueProjectSave(plan, token, fallback=null) {
        await ready;
        const user=projectOwner(), key=`${user}|project-save|${plan.save_project_url}`;
        const base={
            key,user,time:Date.now(),seq:++seq,kind:'project-save',url:plan.save_project_url,
            name:plan.name,detail:plan.detail_url,previouslySaved:Boolean(plan.saved_at),
            publishedDetail:plan.published_detail_url||plan.detail_url,conflict:null,
        };
        await updateStores(['outbox'],tx=>{
            const store=tx.objectStore('outbox'), request=store.get(key);
            request.onsuccess=()=>{
                const existing=request.result;
                store.put({
                    ...base,
                    token:existing&&!existing.conflict?existing.token:token,
                    fallback:fallback||existing?.fallback||null,
                });
            };
        });
        emit();
    }

    function buildDraftFormData(token, data) {
        const body=new FormData();
        body.append('file',data.file);
        body.append('format',data.format||'pdf');
        body.append('sync_token',token);
        const payload={
            name:data.name,sectors:data.sectors||[],
            ...(data.display_settings?{display_settings:data.display_settings}:{}),
            markers:(data.markers||[]).map(({sheet,...marker},index)=>{
                if(sheet) body.append(`marker_${index}`,sheet);
                return marker;
            }),
        };
        body.append('draft',JSON.stringify(payload));
        if(data.listing) body.append('listing',data.listing);
        return body;
    }

    function syncProject(row, headers) {
        headers.set('X-Project-Sync-Token',row.token);
        const body=row.kind==='project'?buildDraftFormData(row.token,row):undefined;
        return nativeFetch(row.url,{method:'POST',credentials:'same-origin',headers,body});
    }
    const downloadedFile=(owner,url)=>storage('downloadFiles','readonly',
        store=>store.index('accountUrl').get(owner+'|'+new URL(url,location.href).href));
    async function downloadedPlans() {
        await ready;
        const owner=account?.id;
        if(!owner) return [];
        const rows=await storage('downloads','readonly',store=>store.index('user').getAll(owner));
        // Older releases downloaded private editing copies. They must not be
        // presented as saved drawings or revive buttons that were never saved.
        const published=[];
        for(const row of rows) {
            const detail=await downloadedFile(owner,row.detail_url);
            const data=detail?await detail.body.text().then(JSON.parse).catch(()=>null):null;
            if(data && !data.is_draft && !data.has_pending_changes) published.push(row);
        }
        return account?.id===owner?published:[];
    }
    async function writeDownload(plan,files,{keepKeys=null}={}) {
        await updateStores(['meta','downloads','downloadFiles'],(tx,abort)=>{
            const session=tx.objectStore('meta').get('session');
            session.onsuccess=()=>{
                if(session.result?.user.id!==plan.user) {
                    abort('La sesión cambió durante la descarga.');return;
                }
                const downloads=tx.objectStore('downloads'), objects=tx.objectStore('downloadFiles');
                const listing=downloads.getAll();
                listing.onsuccess=()=>{
                    const samePlan=row=>row.user===plan.user&&row.kind===plan.kind&&(
                        row.key===plan.key||row.plan_id===plan.plan_id||(row.cloud_key&&row.cloud_key===plan.cloud_key)
                    );
                    const previous=listing.result.filter(samePlan);
                    if(previous.some(row=>row.time>plan.time)) {
                        abort('Ya hay una descarga más reciente de este plano.');return;
                    }
                    const total=listing.result.reduce((bytes,row)=>bytes+(samePlan(row)?0:row.size),plan.size);
                    if(total>maxDownloads) {
                        abort('Libera espacio quitando una copia descargada antes de guardar este plano.');return;
                    }
                    for(const copy of previous) {
                        for(const url of copy.urls) {
                            const fileKey=copy.key+'|'+url;
                            if(keepKeys && copy.key===plan.key && keepKeys.has(fileKey)) continue;
                            objects.delete(fileKey);
                        }
                        downloads.delete(copy.key);
                    }
                    for(const {url,body} of files) {
                        const fileKey=plan.key+'|'+url;
                        if(keepKeys && keepKeys.has(fileKey)) continue;
                        objects.put({key:fileKey,accountUrl:plan.user+'|'+url,time:plan.time,body});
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
        const owner=account?.id;
        if(!owner||copy.user!==owner) throw new Error('Abre la sesión de esta copia para quitarla.');
        const pending=copiesInProgress.get(copy.key);
        if(pending) pending.cancelled=true;
        await updateStores(['downloads','downloadFiles','reads','readinfo'],tx=>{
            const downloads=tx.objectStore('downloads'), query=downloads.get(copy.key);
            query.onsuccess=()=>{
                const row=query.result;
                if(!row||row.user!==owner) return;
                const objects=tx.objectStore('downloadFiles');
                for(const url of row.urls) objects.delete(row.key+'|'+url);
                downloads.delete(row.key);
                const info=tx.objectStore('readinfo'), reads=tx.objectStore('reads');
                const cursor=info.openCursor(IDBKeyRange.bound(owner+'|',owner+'|\uffff'));
                cursor.onsuccess=()=>{
                    const item=cursor.result;
                    if(!item) return;
                    const pathname=new URL(item.key.slice(String(owner).length+1)).pathname;
                    if(row.paths.some(path=>pathname===path||(path.endsWith('/')&&pathname.startsWith(path)))) {
                        reads.delete(item.key);item.delete();
                    }
                    item.continue();
                };
            };
        });
        channel?.postMessage('downloads');
        window.dispatchEvent(new Event('pwa-downloads-changed'));
    }
    async function forgetUnavailable(owner,url) {
        const rows=await downloadedPlans();
        for(const row of rows) {
            if(row.user===owner && [row.detail_url,row.source_url].some(item=>new URL(item,location.href).pathname===url.pathname)) {
                await clearDownloadedPlan(row);
            }
        }
    }
    async function rememberSession(response) {
        const data=await response.clone().json();
        const previous=account?.id;
        account=data.user||null;
        await updateStores(['meta','reads','readinfo','downloads','downloadFiles'],tx=>{
            if(account) tx.objectStore('meta').put({key:'session',user:account});
            else tx.objectStore('meta').delete('session');
            if(!account||(previous&&previous!==account.id)) {
                for(const store of ['reads','readinfo','downloads','downloadFiles']) tx.objectStore(store).clear();
            }
        });
        channel?.postMessage('session');
        emit();
    }
    async function remember(url,response,owner) {
        if(!account||account.id!==owner||!response.ok||response.status===206||response.headers.get('X-Reloncavi-Transient')==='1') return;
        if(/^\/api\/(?:pdf\/)?plans\/\d+\/$/.test(new URL(url).pathname) && (await response.clone().json()).is_draft) return;
        const body=await response.clone().arrayBuffer();
        if(body.byteLength>maxFile) return;
        // Inspect only lightweight metadata; never load every PDF to cache one cell tile.
        const rows=await all('readinfo');
        let total=rows.reduce((sum,row)=>sum+row.size,0);
        for(const row of rows.sort((a,b)=>a.time-b.time)) {
            if(total+body.byteLength<=80*MiB) break;
            await removeRead(row.key);total-=row.size;
        }
        await writeRead({key:`${owner}|${url}`,body,type:response.headers.get('Content-Type')||'',time:Date.now()});
    }
    function offlineResponse(data) {
        return new Response(JSON.stringify(data),{headers:{'Content-Type':'application/json','X-Reloncavi-Offline':'1'}});
    }
    async function offlineRead(owner,url) {
        const saved=await downloadedFile(owner,url);
        const row=saved||await get('reads',owner+'|'+url.href);
        if(!row && account?.id===owner) {
            const detailMatch=/^\/api\/buttons\/pdf\/(-?\d+)\/details\/$/.exec(url.pathname);
            const activePlan=window.projectWorkspace?.active?.plan;
            if(detailMatch && activePlan?.kind==='pdf') {
                const buttonId=Number(detailMatch[1]);
                const btn=(activePlan.markers||[]).find(item=>item.id===buttonId);
                if(btn) {
                    const editableOffline=buttonId<0 || activePlan.auto_save===true;
                    return offlineResponse({
                        name:btn.label||'', color:btn.button_color||'',
                        can_edit:editableOffline && Boolean(btn.can_edit),
                        show_description:Boolean(btn.show_description),
                        maintenance:btn.maintenance||null, maintenance_required:Boolean(btn.maintenance_required),
                        descriptions:btn.descriptions||[], latest_maintenance:null,
                        maintenance_defects:btn.maintenance_defects||[],
                        defect_recipient_options:[], locked_repairs:[],
                    });
                }
            }
        }
        if(!row||account?.id!==owner) return null;
        let response=new Response(row.body,{headers:{
            'Content-Type':row.type||row.body.type,'X-Reloncavi-Offline':'1',
        }});
        const planDetail=/^\/api\/pdf\/plans\/\d+\/$/.test(url.pathname);
        const workbookMetadata=/^\/api\/pdf\/workbooks\/\d+\/metadata\/$/.test(url.pathname);
        if(planDetail || workbookMetadata) {
            const data=await response.clone().json();
            if(data.is_draft) return null;
            if(planDetail) {
                if(data.auto_save!==true) {
                    // Offline copies of manual plans are confirmed read-only snapshots.
                    data.permissions={...data.permissions};
                    for(const key of new Set([...Object.keys(data.permissions),'can_assign','can_change_excel','can_save_plan','can_save_pdf_plan','can_copy_button'])) {
                        if(key.startsWith('can_') && !['can_view','can_export'].includes(key)) data.permissions[key]=false;
                    }
                }
                response=offlineResponse(data);
            } else {
                const activePlan=window.projectWorkspace?.active?.plan;
                const allowLiveBook=Boolean(activePlan?.auto_save===true && (
                    activePlan.workbook?.id===data.id || activePlan.listing?.id===data.id ||
                    (activePlan.markers||[]).some(button=>button.workbook?.id===data.id)
                ));
                response=offlineResponse(allowLiveBook ? data : {...data,can_edit:false,can_export:data.can_export===true});
            }
        }
        return overlay(url,response);
    }
    async function overlay(url,response) {
        if(!account||!response.headers.get('Content-Type')?.includes('json')) return response;
        const rows=await pending();
        const sectorRows=rows.filter(row=>row.kind==='sector' && (url.pathname===row.url || url.pathname===row.detail));
        const workbook=rows.find(row=>row.kind==='workbook' && url.pathname===row.metadataUrl);
        const livePlanRows=rows.filter(row=>row.kind==='live' && (url.pathname===row.projectDetail || url.pathname===row.url))
            .sort((a,b)=>a.time-b.time||(a.seq||0)-(b.seq||0));
        const liveWorkbookRows=rows.filter(row=>row.kind==='live' && row.metadataUrl
            && (url.pathname===row.metadataUrl || url.pathname===row.metadataUrl.replace('metadata/','cells/')))
            .sort((a,b)=>a.time-b.time||(a.seq||0)-(b.seq||0));
        if(!sectorRows.length&&!workbook&&!livePlanRows.length&&!liveWorkbookRows.length) return response;
        const data=await response.json();
        if(Array.isArray(data.sectors)) {
            for(const row of sectorRows) {
                const id=row.body.sector?.id||row.body.id;
                data.sectors=data.sectors.filter(sector=>sector.id!==id);
                if(row.body.action==='save') data.sectors.push(row.body.sector);
                else clearSectorAssignments(data,id);
            }
        }
        if(workbook) data.offline_pending=true;
        for(const row of liveWorkbookRows) {
            if(url.pathname===row.metadataUrl) data.offline_pending=true;
            else if(url.pathname===row.metadataUrl.replace('metadata/','cells/')) {
                const body=row.payload?await row.payload.text().then(JSON.parse).catch(()=>({})):{};
                for(const edit of body.edits||[]) {
                    if(edit.sheet!==url.searchParams.get('sheet')) continue;
                    const firstRow=Number(url.searchParams.get('row')),firstCol=Number(url.searchParams.get('col'));
                    if(edit.row<firstRow||edit.row>=firstRow+Number(url.searchParams.get('rows'))||edit.col<firstCol||edit.col>=firstCol+Number(url.searchParams.get('cols'))) continue;
                    let cell=data.cells?.find(item=>item.row===edit.row&&item.col===edit.col);
                    if(!cell) {cell={row:edit.row,col:edit.col};(data.cells||=[]).push(cell);}
                    cell.value=edit.value;cell.display=edit.value==null?'':String(edit.value);
                }
            }
        }
        for(const row of livePlanRows) {
            const body=row.bodyData || (row.contentType?.includes('json') && row.payload ? await row.payload.text().then(JSON.parse).catch(()=>({})) : {});
            if(row.url.endsWith('/sectors/') && Array.isArray(data.sectors)) {
                const id=body.sector?.id||body.id;
                data.sectors=data.sectors.filter(sector=>sector.id!==id);
                if(body.action==='save') data.sectors.push(body.sector);
                else clearSectorAssignments(data,id);
                continue;
            }
            if(!data.detail_url) continue;
            const buttons=data.markers;
            if(!Array.isArray(buttons)) continue;
            if(row.url===data.update_url && typeof body.name==='string') {
                data.name=body.name.trim()||data.name;
            } else if(row.url===data.display_url && body.button_id!=null) {
                const button=buttons.find(item=>item.id===body.button_id);
                if(button && 'button_scale' in body) button.button_scale=body.button_scale;
            } else if(row.url===data.markers_url && row.tempButtonId!=null) {
                if(!buttons.some(item=>item.id===row.tempButtonId)) {
                    buttons.push(buildSyntheticButton(data,row.tempButtonId,body));
                }
            } else {
                const detailMatch=/^\/api\/buttons\/pdf\/(-?\d+)\/details\/$/.exec(row.url);
                if(detailMatch) {
                    const targetId=Number(detailMatch[1]);
                    const idx=buttons.findIndex(item=>item.id===targetId);
                    if(idx>=0) buttons[idx]=applyButtonDetails(buttons[idx],body);
                } else {
                    const marker=buttons.find(m=>m.update_url===row.url||m.delete_url===row.url);
                    if(marker) {
                        if(row.url===marker.delete_url) data.markers=buttons.filter(m=>m.id!==marker.id);
                        else Object.assign(marker,body);
                    }
                }
            }
        }
        return offlineResponse(data);
    }
    function clearSectorAssignments(data,id) {
        for(const button of data.markers||[]) if(button.sector_id===id) button.sector_id='';
    }
    const livePaths = /^\/api\/(?:projects\/pdf\/\d+\/(?:sectors|display|listing|workbook)|buttons\/pdf\/-?\d+\/details|pdf\/plans\/\d+\/(?:update|markers)|pdf\/markers\/-?\d+(?:\/(?:delete|workbook))?|pdf\/workbooks\/\d+\/save)\/$/;
    let liveSending = 0;
    let localWrites = Promise.resolve();
    function withOutboxLock(task) {
        if (navigator.locks) return navigator.locks.request('reloncavi-outbox', task);
        const result = localWrites.then(task);
        localWrites = result.catch(() => {});
        return result;
    }

    function isInspectRequest(options) {
        const body=options?.body;
        if(body instanceof FormData) return body.get('action')==='inspect';
        if(typeof body==='string') {
            try {return JSON.parse(body)?.action==='inspect';} catch {return false;}
        }
        return false;
    }

    function parseRequestBody(options) {
        const body=options?.body;
        if(!body) return {};
        if(typeof body==='string') {
            try {return JSON.parse(body)||{};} catch {return {};}
        }
        if(body instanceof FormData) {
            const placement=body.get('placement');
            if(typeof placement==='string') {
                try {return JSON.parse(placement)||{};} catch {}
            }
            const data={};
            for(const [k,v] of body.entries()) if(typeof v==='string') data[k]=v;
            return data;
        }
        return {};
    }

    function applyButtonDetails(button, body) {
        const updated={...button};
        if('name' in body) updated.label=String(body.name||'').trim();
        if('color' in body) updated.button_color=body.color||'';
        if('show_description' in body) updated.show_description=Boolean(body.show_description);
        if('descriptions' in body) updated.descriptions=body.descriptions;
        if('maintenance' in body) updated.maintenance=body.maintenance;
        if('maintenance_defects' in body) updated.maintenance_defects=body.maintenance_defects;
        if('has_maintenance_defects' in body) updated.has_maintenance_defects=Boolean(body.has_maintenance_defects);
        else if(Array.isArray(body.maintenance_defects)) updated.has_maintenance_defects=Boolean(body.maintenance_defects.length);
        return updated;
    }

    function buildSyntheticButton(plan, tempId, body) {
        const categories=plan.button_categories||[];
        const category=categories.find(item=>String(item.id)===String(body.category_id));
        const base={
            id:tempId, sector_id:body.sector_id??'', category_id:body.category_id||null,
            category_name:category?.name||'', button_color:body.button_color||'', button_scale:1,
            show_description:Boolean(body.show_description), descriptions:body.descriptions||null,
            maintenance:body.maintenance||null, maintenance_required:Boolean(category?.maintenance_required),
            maintenance_defects:[], has_area:false, area_shape:'ellipse',
            area_radius_x:null, area_radius_y:null, area_color:'rgba(59, 130, 246, 0.25)',
            can_edit:Boolean(plan.permissions?.can_change_plan),
            details_url:`/api/buttons/pdf/${tempId}/details/`,
        };
        return {
            ...base, page:Number(body.page)||1, x:body.x??0.5, y:body.y??0.5,
            label:body.label||body.name||'', workbook:null,
            update_url:`/api/pdf/markers/${tempId}/`, delete_url:`/api/pdf/markers/${tempId}/delete/`,
            assign_url:`/api/pdf/markers/${tempId}/workbook/`,
        };
    }

    async function sendLive(row, csrf) {
        if (appState.user?.id !== row.user || (account && account.id !== row.user)) throw new Error('Cambió la cuenta activa.');
        const headers = new Headers({
            'X-CSRFToken': csrf, 'X-Reloncavi-Expected-User': String(row.user),
            'X-Live-Plan': row.planKey, 'X-Live-Token': row.token,
        });
        if (row.contentType) headers.set('Content-Type',row.contentType);
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), 20000);
        try {
            const response = await nativeFetch(row.url, {method:'POST', credentials:'same-origin', headers,
                body:row.payload, signal:controller.signal});
            if (response.ok && response.headers.get('X-Live-Applied') !== row.token) {
                throw new Error('No se recibió la confirmación del guardado.');
            }
            return response;
        } finally { clearTimeout(timer); }
    }

    async function queuedResponse(row, plan, options) {
        const body = parseRequestBody(options);
        const message = 'Cambio guardado en este dispositivo. Pendiente de sincronizar.';
        window.projectWorkspace?.reportStatus(message);
        if (row.url === plan.sectors_url) {
            const sectors = (plan.sectors || []).filter(s => s.id !== (body.sector?.id || body.id));
            if (body.action === 'save') sectors.push(body.sector);
            return offlineResponse({sectors, offline_pending:true});
        }
        if (row.url === plan.markers_url) {
            const tempId = -(Date.now() * 1000 + (++seq % 1000));
            row.tempButtonId = tempId;
            row.bodyData = body;
            await put('outbox', row);
            const created = buildSyntheticButton(plan, tempId, body);
            return new Response(JSON.stringify({marker:created}),
                {status:201, headers:{'Content-Type':'application/json','X-Reloncavi-Offline':'1'}});
        }
        const marker = plan.markers?.find(m => m.update_url === row.url || m.delete_url === row.url);
        if (marker) return offlineResponse(row.url === marker.delete_url ? {deleted:true} : {marker:{...marker,...body}});
        if (row.url === plan.update_url) return offlineResponse({...plan,...body});
        if (row.url === plan.display_url) {
            return offlineResponse('button_scale' in body
                ? {button_scale:body.button_scale, offline_pending:true}
                : {display_settings:body.display_settings||plan.display_settings, offline_pending:true});
        }
        const buttons = plan.markers || [];
        const detailMatch = buttons.find(b => b.details_url === row.url);
        if (detailMatch) {
            const updated = applyButtonDetails(detailMatch, body);
            return offlineResponse({
                name:updated.label ?? '',
                color:updated.button_color ?? '',
                show_description:Boolean(updated.show_description),
                descriptions:updated.descriptions || [],
                maintenance:updated.maintenance || null,
                maintenance_required:Boolean(updated.maintenance_required),
                maintenance_defects:updated.maintenance_defects || [],
                defect_recipient_options:[], locked_repairs:[],
                can_edit:true, button:updated, offline_pending:true,
            });
        }
        const editor = window.workbookEditor;
        if (editor?.visible && row.url === editor.metadata?.save_url && !body.operations) {
            row.metadataUrl = editor.metadata.metadata_url || row.url.replace(/\/save\/$/, '/metadata/');
            await put('outbox', row);
            return offlineResponse({...editor.metadata, offline_pending:true});
        }
        await remove('outbox', row.key);
        return new Response(JSON.stringify({error:'Esta acción requiere conexión para aplicarse.'}), {status:423, headers:{'Content-Type':'application/json'}});
    }

    async function liveRequest(url, options, plan) {
        await ready;
        const owner = unavailable ? appState.user?.id : projectOwner();
        const request = new Request(url,options);
        const token = newToken();
        const row = {key:owner+'|live|'+token, user:owner, token, kind:'live', time:Date.now(), seq:++seq,
            url:url.pathname, projectDetail:plan.detail_url, planKey:plan.kind+'/'+plan.cloud_key,
            metadataUrl:url.pathname.endsWith('/save/') ? url.pathname.replace(/\/save\/$/, '/metadata/') : null,
            contentType:request.headers.get('Content-Type'), payload:request.body ? await request.blob() : null};
        if (unavailable && navigator.onLine) return sendLive(row,csrfToken());
        return withOutboxLock(async () => {
            const waiting = (await pending()).some(item=>item.kind==='live' && item.planKey===row.planKey && !item.conflict);
            await put('outbox',row);
            liveSending++;
            try {
                if (!waiting && navigator.onLine) {
                    let response;
                    const liveStarted = performance.now();
                    try { response = await sendLive(row,csrfToken()); } catch (_) {}
                    if (response && response.status < 500 && ![401,408,429].includes(response.status)) {
                        await remove('outbox',row.key);
                        disconnected=false;
                        const latencyMs = Math.round(performance.now() - liveStarted);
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
                    }
                }
                disconnected=true;
                plan._queuedOfflineSave = true;
                window.dispatchEvent(new CustomEvent('live-operation-response', {
                    detail: { url: url.pathname, revision: 0, offline: true, ok: true },
                }));
                return await queuedResponse(row,plan,options);
            } finally { liveSending--; emit(); }
        });
    }
    window.fetch=async (input,options={})=>{
        const url=new URL(input instanceof Request?input.url:input,location.href);
        if(url.origin!==location.origin) return nativeFetch(input,options);
        const method=(options.method||(input instanceof Request?input.method:'GET')).toUpperCase();
        const auth=/^\/api\/auth\/(?:session|login|logout)\/$/.test(url.pathname);
        const expectedUser=!auth&&url.pathname.startsWith('/api/')?appState.user?.id:null;
        if(expectedUser!=null) {
            const headers=new Headers(options.headers||(input instanceof Request?input.headers:undefined));
            headers.set('X-Reloncavi-Expected-User',String(expectedUser));
            options={...options,headers};
        }
        const plan = window.projectWorkspace?.active?.plan;
        const editor = window.workbookEditor;
        const standaloneBook = url.pathname.includes('/workbooks/') && (editor?.pieceEdit || editor?.context === 'piece-import');
        if (method === 'POST' && plan?.auto_save === true && plan.cloud_key && !plan.is_draft && !standaloneBook
                && !isInspectRequest(options) && livePaths.test(url.pathname)) {
            return liveRequest(url,options,plan);
        }
        const send=async()=>{
            const response=await nativeFetch(input,options);
            const actual=response.headers.get('X-Reloncavi-User');
            if(expectedUser!=null&&actual!==null&&actual!==String(expectedUser)) {
                window.dispatchEvent(new Event('app-session-changed'));
                const error=new Error('La sesión cambió en otra pestaña. Se está actualizando su cuenta.');
                error.status=409;
                throw error;
            }
            return response;
        };
        const statusOnly=url.pathname==='/api/projects/'&&url.searchParams.get('status')==='1';
        if(!navigator.onLine && !auth && method!=='GET') throw new TypeError('Esta acción requiere conexión. Los sectores y las celdas de Excel pueden conservarse como borradores.');
        if(!auth && (method!=='GET'||statusOnly||!eligible(url.pathname))) {
            const started = performance.now();
            try {
                const response=await send();
                if(url.pathname.startsWith('/api/')) {disconnected=proxyUnavailable(response);emit();}
                if(url.pathname!=='/healthz/' && !proxyUnavailable(response) && response.status < 500 && !response.headers.get('X-Reloncavi-Offline')) {
                    disconnected=false;
                    window.dispatchEvent(new CustomEvent('app-server-reachable', {
                        detail: { latencyMs: Math.round(performance.now() - started), status: response.status },
                    }));
                }
                return response;
            } catch(error) {
                if(error.name!=='AbortError' && !error.status && url.pathname.startsWith('/api/')) {disconnected=true;emit();}
                throw error;
            }
        }
        // The home page can start its first request before loading any modules.
        // Wait for the cached identity before applying it or falling back offline.
        const sessionRequest=url.pathname==='/api/auth/session/'&&method==='GET'
            ? (window.appStartupSession?.take()||send()) : null;
        sessionRequest?.catch(()=>{});
        await ready;
        const owner=account?.id;
        let response;
        const mainStarted = performance.now();
        try {
            response=await (sessionRequest||send());
            if(proxyUnavailable(response)) throw new TypeError('La aplicación está temporalmente sin conexión.');
        }
        catch(error) {
            if(error.name==='AbortError'||error.status) throw error;
            disconnected=true;emit();
            if(auth && url.pathname==='/api/auth/session/' && account) return offlineResponse({user:account,csrf_token:'',offline:true});
            if(method==='GET' && owner && account?.id===owner && eligible(url.pathname)) {
                const cached=await offlineRead(owner,url);
                if(cached) return cached;
                throw new Error('Este contenido aún no está descargado. Ábrelo con conexión antes de consultarlo sin señal.');
            }
            throw error;
        }
        disconnected=false;
        if(url.pathname!=='/healthz/' && !response.headers.get('X-Reloncavi-Offline') && response.status < 500) {
            window.dispatchEvent(new CustomEvent('app-server-reachable', {
                detail: { latencyMs: Math.round(performance.now() - mainStarted), status: response.status },
            }));
        }
        if(auth && response.ok) await rememberSession(response).catch(()=>{unavailable=true;emit();});
        else if(account && owner===account.id) {
            if([401,403,404].includes(response.status)) {
                await removeRead(key(url)).catch(()=>{});
                if(response.status!==401) await forgetUnavailable(owner,url).catch(()=>{});
            }
            if(response.status===401) await rememberSession(offlineResponse({user:null})).catch(()=>{});
            if(response.ok && !url.pathname.endsWith('/download/') && response.headers.get('X-Reloncavi-User')===String(owner)) await remember(url.href,response,owner).catch(()=>{unavailable=true;emit();});
        }
        emit();
        return response.ok && method==='GET' && !auth?overlay(url,response):response;
    };
    async function queue(kind,url,body,extra={}) {
        await ready;
        if(!account) throw new Error('Inicia sesión con conexión antes de guardar cambios sin señal.');
        const identifier=kind==='sector'?(body.sector?.id||body.id):'cells';
        const entryKey=`${account.id}|${url}|${identifier}`;
        const old=await get('outbox',entryKey);
        if(old?.conflict) throw new Error('Hay un conflicto pendiente. Exporta el borrador antes de continuar.');
        if(old && kind==='sector') body={...body,previous:old.body.previous};
        if(old && kind==='workbook') {
            if(old.body.revision!==body.revision) throw new Error('La versión del Excel cambió. Revisa los cambios pendientes.');
            const cells=new Map([...old.body.edits,...body.edits].map(edit=>[`${edit.sheet}:${edit.row}:${edit.col}`,edit]));
            body={...body,edits:[...cells.values()]};
        }
        await put('outbox',{key:entryKey,user:account.id,kind,url,body,time:old?.time||Date.now(),seq:++seq,...extra});
        emit();return body;
    }
    function transportFailure(error) {return error instanceof TypeError||error?.name==='NetworkError'||Boolean(error?.isNetworkError)||!navigator.onLine||(disconnected&&!error?.status);}
    const enqueue=(...args)=>navigator.locks?navigator.locks.request('reloncavi-outbox',()=>queue(...args)):queue(...args);
    async function sectorRequest(context,body,send) {
        if (context.plan.auto_save === true && context.plan.cloud_key && !context.plan.is_draft) return send();
        const draftPlan=Boolean(context.plan.is_draft);
        const rows=await pending();
        const alreadyQueued=rows.some(row=>row.url===context.plan.sectors_url && row.kind==='sector');
        if(!alreadyQueued) {
            try {return await send();} catch(error) {if(!(draftPlan?projectUnavailable(error):transportFailure(error))) throw error;}
        }
        const path=new URL(context.plan.sectors_url,location.href).pathname;
        await enqueue('sector',path,body,{detail:new URL(context.plan.detail_url,location.href).pathname,
            projectDetail:draftPlan?context.plan.detail_url:null});
        const sectors=(context.plan.sectors||[]).filter(sector=>sector.id!==(body.sector?.id||body.id));
        if(body.action==='save') sectors.push(body.sector);
        disconnected=true;emit();
        return {sectors,offline_pending:true};
    }
    async function workbookRequest(metadata,body,send) {
        const plan=window.projectWorkspace?.active?.plan;
        if (plan?.auto_save === true && plan.cloud_key && !plan.is_draft && !metadata.is_draft) return send();
        const draftPlan=Boolean(metadata.is_draft&&plan?.is_draft);
        if(metadata.is_draft&&!draftPlan) {
            try {return await send();} catch(error) {
                if(!transportFailure(error)) throw error;
                throw new Error('Se requiere conexión para editar este Excel. Sus cambios siguen abiertos.');
            }
        }
        const url=metadata.save_url||`/api/pdf/workbooks/${metadata.id}/save/`;
        const rows=await pending();
        if(!rows.some(row=>row.url===url)) {
            try {return await send();} catch(error) {if(!(draftPlan?projectUnavailable(error):transportFailure(error))) throw error;}
        }
        await enqueue('workbook',url,body,{metadataUrl:metadata.metadata_url||`/api/pdf/workbooks/${metadata.id}/metadata/`,
            projectDetail:draftPlan?plan.detail_url:null});
        disconnected=true;emit();
        return {...metadata,offline_pending:true};
    }
    async function applyResult(row,result) {
        if(row.kind==='sector') {
            const detail=await downloadedFile(row.user,row.detail);
            if(detail) {
                const data=JSON.parse(await detail.body.text());
                data.sectors=result.sectors;
                if(row.body.action==='delete') clearSectorAssignments(data,row.body.id);
                await updateStores(['downloadFiles'],tx=>{
                    const files=tx.objectStore('downloadFiles');
                    for(const [url,value] of [[row.detail,data],[row.url,{sectors:result.sectors}]]) {
                        const query=files.index('accountUrl').get(row.user+'|'+new URL(url,location.href).href);
                        query.onsuccess=()=>{
                            if(query.result?.time===detail.time) {
                                files.put({...query.result,body:new Blob([JSON.stringify(value)],{type:'application/json'})});
                            }
                        };
                    }
                });
            }
        }
        for(const info of await all('readinfo')) {
            if(!info.key.startsWith(`${row.user}|`) || !info.type.includes('json')) continue;
            const url=new URL(info.key.slice(info.key.indexOf('|')+1));
            const relevant=row.kind==='sector'?[row.detail,row.url].includes(url.pathname):[row.metadataUrl,row.metadataUrl.replace('metadata/','cells/')].includes(url.pathname);
            if(!relevant) continue;
            const cached=await get('reads',info.key);
            if(!cached) continue;
            let value;
            if(row.kind==='sector' && [row.detail,row.url].includes(url.pathname)) {
                value=JSON.parse(new TextDecoder().decode(cached.body));value.sectors=result.sectors;
                if(row.body.action==='delete') clearSectorAssignments(value,row.body.id);
            } else if(row.kind==='workbook' && url.pathname===row.metadataUrl) value=result;
            else if(row.kind==='workbook' && url.pathname===row.metadataUrl.replace('metadata/','cells/')) {
                value=JSON.parse(new TextDecoder().decode(cached.body));value.revision=result.revision;
                for(const edit of row.body.edits) {
                    if(edit.sheet!==url.searchParams.get('sheet')) continue;
                    const firstRow=Number(url.searchParams.get('row')),firstCol=Number(url.searchParams.get('col'));
                    if(edit.row<firstRow||edit.row>=firstRow+Number(url.searchParams.get('rows'))||edit.col<firstCol||edit.col>=firstCol+Number(url.searchParams.get('cols'))) continue;
                    let cell=value.cells?.find(cell=>cell.row===edit.row&&cell.col===edit.col);
                    if(!cell) {cell={row:edit.row,col:edit.col};(value.cells||=[]).push(cell);}
                    cell.value=edit.value;cell.display=edit.value==null?'':String(edit.value);
                }
            }
            if(value) {cached.body=new TextEncoder().encode(JSON.stringify(value)).buffer;cached.time=Date.now();await writeRead(cached);}
        }
    }
    async function canRecoverProject(allRows, projectDetail) {
        if(!projectDetail) return false;
        const saveRow=allRows.find(item=>item.kind==='project-save'&&item.detail===projectDetail);
        if(!saveRow?.fallback?.file) return false;
        if(!saveRow.previouslySaved) return true;
        if(!saveRow.publishedDetail) return false;
        const pub=await nativeFetch(saveRow.publishedDetail,{credentials:'same-origin',cache:'no-store'});
        return pub.status===404;
    }
    async function clearProjectChanges(projectDetail) {
        for(const item of (await pending()).filter(change=>!isProject(change)&&change.projectDetail===projectDetail)) {
            await remove('outbox',item.key);
        }
    }
    async function resolvePendingMarkerLinks(projectDetail, tempId, serverMarker) {
        for(const item of await pending()) {
            if(item.kind!=='plan-mutation'||item.projectDetail!==projectDetail||item.mutation.markerId!==tempId) continue;
            const url=item.mutation.op==='delete-marker'?serverMarker.delete_url:serverMarker.update_url;
            await put('outbox',{...item,mutation:{...item.mutation,markerId:serverMarker.id,url}});
        }
    }
    function sendPlanMutation(row, headers, createdMarkers) {
        const mutation=row.mutation;
        if(mutation.op==='create-marker') {
            if(mutation.file) {
                const body=new FormData();
                body.append('file',mutation.file);
                const payload={...mutation.position,...(mutation.options||{})};
                if(payload.origin==='upload') body.append('placement',JSON.stringify(payload));
                else for(const [key,value] of Object.entries(payload)) if(value!==undefined) body.append(key,value);
                return nativeFetch(mutation.url,{method:'POST',credentials:'same-origin',headers,body});
            }
            headers.set('Content-Type','application/json');
            return nativeFetch(mutation.url,{method:'POST',credentials:'same-origin',headers,
                body:JSON.stringify({...mutation.position,...(mutation.options||{})})});
        }
        headers.set('Content-Type','application/json');
        let targetUrl=mutation.url;
        if(mutation.markerId<0) {
            const created=createdMarkers.get(mutation.markerId);
            if(!created) return Promise.resolve(new Response(JSON.stringify({error:'No se encontró el botón creado localmente.'}),{status:404,headers:{'Content-Type':'application/json'}}));
            targetUrl=mutation.op==='delete-marker'?created.delete_url:created.update_url;
        }
        return nativeFetch(targetUrl,{method:'POST',credentials:'same-origin',headers,body:JSON.stringify(mutation.data||{})});
    }
    async function resolvePendingLiveButton(planKey, tempId, serverButton) {
        const token=`/${tempId}/`, next=`/${serverButton.id}/`;
        for(const item of await pending()) {
            if(item.kind!=='live'||item.planKey!==planKey) continue;
            let updated=null;
            if(item.url.includes(token)) updated={...item,url:item.url.replaceAll(token,next)};
            if(item.contentType?.includes('json')&&item.payload) {
                const payload=await item.payload.text().then(JSON.parse).catch(()=>null);
                if(payload&&payload.button_id===tempId) {
                    payload.button_id=serverButton.id;
                    updated={...(updated||item),payload:new Blob([JSON.stringify(payload)],{type:item.contentType})};
                }
            }
            if(updated) await put('outbox',updated);
        }
    }
    async function sync() {
        if(syncing||!navigator.onLine) return;
        await ready;
        if(!account||!(await pending()).some(row=>!row.editing&&!row.conflict)) return;
        const owner=account.id;
        syncing=true;emit();
        try {
            const session=await nativeFetch('/api/auth/session/',{credentials:'same-origin',cache:'no-store'});
            if(!session.ok) return;
            const data=await session.json();
            if(!account||data.user?.id!==account.id) throw new Error('Inicia sesión con la misma cuenta para sincronizar los borradores.');
            const createdMarkers=new Map(), missingDrafts=new Set();
            const rows=(await pending()).sort((a,b)=>Number(isProject(a))-Number(isProject(b))||a.time-b.time||(a.seq||0)-(b.seq||0));
            for(const row of rows) {
                if(row.conflict||row.editing) continue;
                if(account?.id!==owner) break;
                const currentRow=await get('outbox',row.key);
                if(!currentRow) continue;
                if (row.kind === 'live') {
                    const response = await sendLive(currentRow,data.csrf_token);
                    if (response.ok) {
                        const result = currentRow.tempButtonId ? await response.json().catch(()=>null) : null;
                        if (currentRow.tempButtonId && result?.marker) {
                            await resolvePendingLiveButton(currentRow.planKey, currentRow.tempButtonId, result.marker);
                        }
                        await remove('outbox',currentRow.key);
                        window.dispatchEvent(new CustomEvent('live-plan-synced',{detail:currentRow.projectDetail}));
                    } else if ([400,403,404,409,413,422].includes(response.status)) {
                        const result = await response.json().catch(()=>({}));
                        await put('outbox',{...currentRow,conflict:result.error || 'Revisa este cambio pendiente.'});
                    } else { disconnected=true; return; }
                    continue;
                }
                if(row.kind==='plan-mutation') {
                    if(missingDrafts.has(row.projectDetail)) { await remove('outbox',row.key); continue; }
                    const headers=new Headers({'X-CSRFToken':data.csrf_token,'X-Reloncavi-Expected-User':String(owner)});
                    const response=await sendPlanMutation(row,headers,createdMarkers);
                    if(response.status===404 && await canRecoverProject(rows,row.projectDetail)) {
                        missingDrafts.add(row.projectDetail);
                        await remove('outbox',row.key);
                        continue;
                    }
                    if(!response.ok) {
                        const result=await response.json().catch(()=>({}));
                        if([400,403,404,409].includes(response.status)) {
                            row.conflict=result.error||'El contenido cambió o ya no tienes permiso. Conservamos tu borrador.';
                            await put('outbox',row);continue;
                        }
                        throw new Error(result.error||'La sincronización no se completó. El borrador se conserva.');
                    }
                    const result=await response.json();
                    if(row.mutation.op==='create-marker'&&result.marker) {
                        createdMarkers.set(row.mutation.tempId,result.marker);
                        await resolvePendingMarkerLinks(row.projectDetail,row.mutation.tempId,result.marker);
                    }
                    await remove('outbox',row.key);
                    continue;
                }
                let recovered=false;
                if(row.kind==='project-save') {
                    if(missingDrafts.has(row.detail)) await clearProjectChanges(row.detail);
                    else {
                        const blockers=(await pending()).filter(change=>!isProject(change)&&change.projectDetail===row.detail);
                        const conflicted=blockers.find(change=>change.conflict);
                        if(conflicted) {
                            row.conflict=conflicted.conflict;
                            await put('outbox',row);continue;
                        }
                        if(blockers.length) continue;
                    }
                } else if(row.projectDetail&&missingDrafts.has(row.projectDetail)) {
                    await remove('outbox',row.key);continue;
                }
                const headers=new Headers({'X-CSRFToken':data.csrf_token,'X-Reloncavi-Expected-User':String(owner)});
                if(!isProject(row)) headers.set('Content-Type','application/json');
                let response;
                if(row.kind==='project-save'&&missingDrafts.has(row.detail)&&row.fallback?.file) {
                    recovered=true;
                    headers.set('X-Project-Sync-Token',row.token);
                    response=await nativeFetch('/api/projects/sync-new/',{method:'POST',credentials:'same-origin',headers,body:buildDraftFormData(row.token,row.fallback)});
                } else {
                    response=await (isProject(row)?syncProject(row,headers):
                        nativeFetch(row.url,{method:'POST',credentials:'same-origin',headers,body:JSON.stringify(row.body)}));
                    if(response.status===404&&row.kind==='project-save'&&await canRecoverProject(rows,row.detail)) {
                        missingDrafts.add(row.detail);
                        await clearProjectChanges(row.detail);
                        recovered=true;
                        const retryHeaders=new Headers({'X-CSRFToken':data.csrf_token,'X-Reloncavi-Expected-User':String(owner),'X-Project-Sync-Token':row.token});
                        response=await nativeFetch('/api/projects/sync-new/',{method:'POST',credentials:'same-origin',headers:retryHeaders,body:buildDraftFormData(row.token,row.fallback)});
                    } else if(response.status===404&&!isProject(row)&&await canRecoverProject(rows,row.projectDetail)) {
                        missingDrafts.add(row.projectDetail);
                        await remove('outbox',row.key);
                        continue;
                    }
                }
                if(!response.ok) {
                    const result=await response.json().catch(()=>({}));
                    if([400,403,404,409].includes(response.status)) {
                        row.conflict=result.error||'El contenido cambió o ya no tienes permiso. Conservamos tu borrador.';
                        await put('outbox',row);continue;
                    }
                    throw new Error(result.error||'La sincronización no se completó. El borrador se conserva.');
                }
                const result=await response.json();
                if(isProject(row)) {
                    if(!result.plan_id||result.kind!=='pdf') throw new Error('No se pudo confirmar el plano en el servidor. El borrador se conserva.');
                    const latest=await get('outbox',row.key);
                    if(!latest||(latest.seq||0)===(row.seq||0)) await remove('outbox',row.key);
                    window.dispatchEvent(new CustomEvent('offline-project-synced',{detail:{row,result,recovered}}));
                    continue;
                }
                await applyResult(row,result).catch(()=>{unavailable=true;});
                // Remove only the sent revision, never a newer edit from another tab.
                const latest=await get('outbox',row.key);
                if(JSON.stringify(latest?.body)===JSON.stringify(row.body)) await remove('outbox',row.key);
            }
            disconnected=false;
        } finally {syncing=false;emit();}
    }
    async function draftsFor(metadata) {
        const url=metadata.save_url||('/api/pdf/workbooks/'+metadata.id+'/save/');
        let rows;
        try { rows=(await pending()).filter(row=>row.url===url); }
        catch { return null; }
        const cells=new Map();
        for(const row of rows.sort((a,b)=>a.time-b.time||a.seq-b.seq)) {
            let body;
            if(row.kind==='live') {
                try { body=row.payload ? JSON.parse(await row.payload.text()) : null; }
                catch { body=null; }
            } else {
                body=row.body;
            }
            for(const edit of body?.edits||[]) cells.set(JSON.stringify([edit.sheet,edit.row,edit.col]),edit);
        }
        return cells.size ? {body:{edits:[...cells.values()]}} : null;

    }
    async function checkedDownload(url,owner,{optionalExport=false}={}) {
        const target=new URL(url,location.href);
        if(target.origin!==location.origin||!eligible(target.pathname)) throw new Error('El archivo no pertenece a este plano.');
        const response=await nativeFetch(target,{credentials:'same-origin',cache:'no-store'});
        if(optionalExport&&response.status===403&&response.headers.get('X-Reloncavi-User')===String(owner)) return null;
        if(!response.ok||response.status===206||response.headers.get('X-Reloncavi-User')!==String(owner)) {
            throw new Error('No se pudo descargar el plano completo. Comprueba tu conexión y sesión.');
        }
        return response;
    }
    async function fileBody(response) {
        if(Number(response.headers.get('Content-Length'))>maxFile) {
            await response.body?.cancel();
            throw new Error('La copia admite archivos de hasta 40 MiB.');
        }
        if(!response.body) throw new Error('El archivo descargado está vacío.');
        const reader=response.body.getReader(), chunks=[];
        let size=0;
        for(;;) {
            const {done,value}=await reader.read();
            if(done) break;
            size+=value.byteLength;
            if(size>maxFile) {
                await reader.cancel();
                throw new Error('La copia admite archivos de hasta 40 MiB.');
            }
            chunks.push(value);
        }
        if(!size) throw new Error('El archivo descargado está vacío.');
        return new Blob(chunks,{type:response.headers.get('Content-Type')||''});
    }
    const savedPlan=plan=>Boolean(plan.saved_at||plan.cloud_origin||plan.auto_save);
    const copyKey=(owner,plan)=>[owner,plan.kind,plan.cloud_origin||plan.cloud_key||plan.id].join('|');
    const copyRevision=plan=>JSON.stringify([plan.id,plan.project_version,plan.workbook?.revision,plan.permissions?.can_export,Boolean(plan.auto_save),plan._liveRevision||'']);
    const copiesInProgress=new Map();

    async function currentCopy(owner,plan) {
        const copy=await get('downloads',copyKey(owner,plan));
        return copy?.revision===copyRevision(plan) ? copy : null;
    }

    async function cachedSource(owner,plan) {
        const copy=await get('downloads',copyKey(owner,plan));
        if(!copy || copy.user!==owner) return null;
        // A new workbook or marker revision need not invalidate the immutable PDF bytes.
        const sourceUrl=plan.source_url||'';
        const sameSourcePath=Boolean(copy.source_url && sourceUrl &&
            new URL(copy.source_url,location.href).pathname===new URL(sourceUrl,location.href).pathname);
        const samePdf=sameSourcePath && (!plan.source_revision || !copy.source_revision || copy.source_revision===plan.source_revision);
        if(copy.revision!==copyRevision(plan)&&!samePdf) return null;
        const file=await get('downloadFiles',copy.key+'|'+new URL(copy.source_url,location.href).href);
        return account?.id===owner ? file?.body : null;
    }

    async function planSource(plan) {
        if(!savedPlan(plan)) return null;
        const owner=appState.user?.id;
        await ready;
        if(!owner||owner!==account?.id) return null;
        const source=plan.source_url;
        const cached=await cachedSource(owner,plan);
        if(cached) return cached;
        if(!navigator.onLine||disconnected||account?.id!==owner) return null;
        const running=copiesInProgress.get(copyKey(owner,plan));
        if(!running?.cancelled && running?.revision===copyRevision(plan) && running.sourceBody) return running.sourceBody;
        return fileBody(await checkedDownload(source,owner));
    }

    async function keepPlan(plan,sourceBody) {
        if(plan.is_draft||plan.has_pending_changes||plan._projectDirty||!savedPlan(plan)||!navigator.onLine||disconnected) return;
        const owner=appState.user?.id;
        const detail=JSON.parse(JSON.stringify(plan));
        await ready;
        if(!owner||owner!==account?.id||await currentCopy(owner,detail)) return;
        if((await pending()).some(row=>row.detail===detail.detail_url)) return;
        const key=copyKey(owner,detail), revision=copyRevision(detail);
        const running=copiesInProgress.get(key);
        if(running?.revision===revision) return running.result;
        if(running) running.cancelled=true;
        const copy={revision,sourceBody,cancelled:false};
        copiesInProgress.set(key,copy);
        copy.result=storePlan(owner,detail,sourceBody,copy);
        try { return await copy.result; }
        finally { if(copiesInProgress.get(key)===copy) copiesInProgress.delete(key); }
    }

    async function storePlan(owner,detail,sourceBody,copy) {
        navigator.storage?.persist?.().catch(()=>{});
        const started=Date.now();
        const key=copyKey(owner,detail);
        const existingCopy=await get('downloads',key);
        const urls=[], files=[], keepKeys=new Set();
        let keptBytes=0;
        function append(url,body) {
            const absolute=new URL(url,location.href).href;
            urls.push(absolute);files.push({url:absolute,body});
        }
        const json=data=>new Blob([JSON.stringify(data)],{type:'application/json'});
        const source=detail.source_url;
        append(detail.detail_url,json(detail));
        append(detail.sectors_url,json({sectors:detail.sectors||[]}));
        const absSource=new URL(source,location.href).href;
        const sameSourcePath=Boolean(existingCopy?.user===owner && existingCopy.source_url &&
            new URL(existingCopy.source_url,location.href).pathname===new URL(absSource).pathname);
        const samePdf=sameSourcePath && (!detail.source_revision || !existingCopy.source_revision || existingCopy.source_revision===detail.source_revision);
        const existingSourceRecord=samePdf ? await get('downloadFiles',existingCopy.key+'|'+absSource) : null;
        if(existingSourceRecord?.body && existingCopy.key===key) {
            urls.push(absSource);
            keepKeys.add(key+'|'+absSource);
            keptBytes+=existingSourceRecord.body.size||0;
        } else {
            append(source,sourceBody||await cachedSource(owner,detail)||await fileBody(await checkedDownload(source,owner)));
        }
        const book=detail.workbook;
        let workbookUrl;
        let workbookRevision;
        if(book?.download_url&&detail.permissions?.can_export===true) {
            const absBook=new URL(book.download_url,location.href).href;
            const existingWorkbookUrl=existingCopy?.user===owner && existingCopy.workbook_url===book.download_url &&
                existingCopy.workbook_revision!=null && existingCopy.workbook_revision===book.revision
                ? existingCopy.workbook_url : null;
            const existingFile=existingWorkbookUrl ? await get('downloadFiles',existingCopy.key+'|'+new URL(existingWorkbookUrl,location.href).href) : null;
            if(existingFile?.body) {
                if(existingCopy.key===key && new URL(existingWorkbookUrl,location.href).href===absBook) {
                    urls.push(absBook);
                    keepKeys.add(key+'|'+absBook);
                    keptBytes+=existingFile.body.size||0;
                } else {
                    append(book.download_url,existingFile.body);
                }
                workbookUrl=book.download_url;
                workbookRevision=book.revision;
            } else {
                const response=await checkedDownload(book.download_url,owner,{optionalExport:true}).catch(()=>null);
                if(response?.headers.get('X-Reloncavi-Workbook-Revision')===String(book.revision)) {
                    const body=await fileBody(response).catch(()=>null);
                    if(body) {
                        append(book.download_url,body);
                        workbookUrl=book.download_url;
                        workbookRevision=book.revision;
                    }
                } else await response?.body?.cancel().catch(()=>{});
            }
        }
        const buttons=detail.markers||[];
        const paths=[detail.detail_url,detail.sectors_url,detail.version_url,source,
            ...(book?[book.metadata_url,book.cells_url,book.download_url]:[]),
            ...buttons.flatMap(button=>[button.details_url,button.workbook?.metadata_url,button.workbook?.cells_url])];
        const download={
            key,revision:copy.revision,
            user:owner,kind:detail.kind,plan_id:detail.id,name:detail.name,version:detail.project_version,
            date:detail.saved_at||detail.date,time:started,cloud_key:detail.cloud_key,cloud_origin:detail.cloud_origin,
            detail_url:detail.detail_url,source_url:source,workbook_url:workbookUrl,workbook_name:book?.name,
            workbook_revision:workbookRevision??null,
            source_revision:detail.source_revision,
            urls,paths:[...new Set(paths.filter(Boolean).map(url=>new URL(url,location.href).pathname))],
            size:keptBytes+files.reduce((size,file)=>size+file.body.size,0),
        };
        if(copy.cancelled) return;
        try {
            await writeDownload(download,files,{keepKeys});
        } catch(error) {
            if(error.name==='QuotaExceededError') throw new Error('El navegador se quedó sin espacio. Quita una copia de este dispositivo y vuelve a abrir el plano.');
            throw error;
        }
    }
    window.relOffline={
        nativeFetch,sectorRequest,workbookRequest,draftsFor,planSource,keepPlan,downloadedPlans,clearDownloadedPlan,
        createProjectDraft,updateProjectDraft:(row,fields)=>withOutboxLock(()=>updateProjectDraft(row,fields)),queuePlanMutation,queueProjectSave,projectUnavailable,isProject,newToken,
        async discardProject(row) {
            if(projectOwner()!==row.user||syncing) return;
            await remove('outbox',row.key);
            emit();
        },
        get liveSending(){return liveSending > 0;},
        get offline(){return disconnected||!navigator.onLine;},
        get unavailable(){return unavailable;},get syncing(){return syncing;},
        async state(){
            await ready;
            const rows=await pending();
            return {user:account,count:rows.length,rows,syncing,unavailable};
        },
        sync:()=>withOutboxLock(sync),
        async exportDrafts(){return JSON.stringify({app:'Reloncaví',exported:new Date().toISOString(),changes:(await pending()).filter(row=>!isProject(row))},null,2);},
        async discard(){for(const row of (await pending()).filter(row=>!isProject(row))) await remove('outbox',row.key);emit();},
        async canLogout(){
            if((await pending()).some(row=>!isProject(row))){window.relPWA?.open();window.relPWA?.message('Hay cambios pendientes. Sincronízalos o exporta y descarta los borradores antes de cerrar sesión.');return false;}
            return true;
        },
    };
    window.addEventListener('online',()=>{disconnected=false;window.relOffline.sync().catch(error=>window.relPWA?.message(error.message));});
    window.addEventListener('offline',()=>{disconnected=true;emit();});
    window.addEventListener('focus',()=>{if(navigator.onLine) window.relOffline.sync().catch(()=>{});});
    window.addEventListener('pageshow',()=>{if(navigator.onLine) window.relOffline.sync().catch(()=>{});});
    document.addEventListener('visibilitychange',()=>{if(!document.hidden && navigator.onLine) window.relOffline.sync().catch(()=>{});});
    window.addEventListener('load',()=>window.relOffline.sync().catch(()=>{}));
    // PostgreSQL can come back while the browser remains connected to the network.
    setInterval(()=>{if(navigator.onLine) window.relOffline.sync().catch(()=>{});},15000);
})();
