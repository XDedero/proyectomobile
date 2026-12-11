/* Install and update controls work in Safari without beforeinstallprompt. */
(() => {
    const installed=()=>window.matchMedia('(display-mode: standalone)').matches||navigator.standalone===true;
    const ios=/iPad|iPhone|iPod/.test(navigator.userAgent)||(navigator.platform==='MacIntel'&&navigator.maxTouchPoints>1);
    let installPrompt=null,registration=null,acceptingUpdate=false,checkingUpdate=false;
    const updateFromNotice=new URL(location.href).searchParams.get('actualizar')==='1';
    const launch=document.createElement('button');
    launch.id='pwaOpen';launch.type='button';launch.className='pwa-launch';launch.textContent='Instalar app';
    launch.setAttribute('aria-label','Instalación y conexión de planimetry cl');
    document.querySelector('.app-shell').prepend(launch);
    const panel=document.createElement('dialog');panel.className='pwa-panel';panel.id='pwaPanel';
    panel.setAttribute('aria-labelledby','pwaTitle');
    panel.innerHTML=`<div class="pwa-panel-heading"><img alt="" width="48" height="48"><h2 id="pwaTitle">planimetry cl en tu dispositivo</h2><button type="button" class="pwa-close" aria-label="Cerrar">×</button></div>
      <p id="pwaConnection" role="status"></p>
      <div id="pwaInstallHelp"><p>Instala la app para abrir tus planos desde la pantalla de inicio.</p><ol><li>Abre esta dirección en Safari.</li><li>Toca Compartir y luego <strong>Agregar a pantalla de inicio</strong>.</li><li>Activa <strong>Abrir como app</strong> si aparece y toca Agregar.</li></ol></div>
      <button type="button" id="pwaInstall" class="btn btn-primary" hidden>Instalar planimetry cl</button>
      <hr><h3>Trabajo sin conexión</h3><p>Al abrir un plano guardado, la app conserva una copia en este dispositivo. Puedes quitarla en «Planos guardados». Abre las hojas de Excel que vayas a consultar antes de perder la conexión.</p>
      <p>Si el servidor no responde al importar un PDF, puedes preparar el plano en este dispositivo. Pulsa «Guardar plano» para que se publique automáticamente cuando el servidor vuelva a responder y la app esté abierta.</p>
      <p id="pwaPending"></p><div class="pwa-actions"><button type="button" id="pwaSync" class="btn btn-primary">Sincronizar pendientes</button><button type="button" id="pwaExport" class="btn btn-outline-secondary">Exportar borradores</button><button type="button" id="pwaDiscard" class="btn btn-outline-danger">Descartar borradores</button></div>
      <ul id="pwaProjects"></ul><ul id="pwaConflicts"></ul><hr><div id="pwaUpdateArea" hidden><p>Hay una nueva versión disponible.</p><button type="button" id="pwaUpdate" class="btn btn-primary">Actualizar app</button></div>
      <p id="pwaMessage" role="status"></p>`;
    panel.querySelector('img').src=document.querySelector('link[rel="apple-touch-icon"]').href;
    document.body.append(panel);
    const $=id=>document.getElementById(id);
    const message=text=>{$('pwaMessage').textContent=text;};
    function projectAction(label, action) {
        const button=document.createElement('button');
        button.type='button';
        button.className='btn btn-sm btn-outline-secondary';
        button.textContent=label;
        button.onclick=()=>Promise.resolve().then(action).catch(error=>message(error.message));
        return button;
    }
    function renderProject(row, syncing) {
        const item=document.createElement('li'), actions=document.createElement('div');
        actions.className='pwa-actions';
        const state=row.conflict|| (row.editing?'Borrador en este dispositivo':'Pendiente de sincronizar');
        item.textContent=`${row.name} · ${state}`;
        if(row.format==='pdf'&&(row.editing||row.conflict)) {
            actions.append(projectAction('Abrir borrador',()=>window.offlineProjectEditor.open(row)));
        }
        const file=row.file||row.fallback?.file;
        if(file) actions.append(projectAction('Descargar archivo original',()=>{
            const url=URL.createObjectURL(file), link=document.createElement('a');
            link.href=url;link.download=file.name||`${row.name}.pdf`;link.click();
            setTimeout(()=>URL.revokeObjectURL(url),30000);
        }));
        const discard=projectAction('Descartar plano',async()=>{
            if(confirm(`¿Descartar el borrador local de «${row.name}»?`)) await window.relOffline.discardProject(row);
        });
        discard.disabled=syncing;
        actions.append(discard);item.append(actions);
        return item;
    }
    let stateEpoch=0;
    async function refresh() {
        const epoch=++stateEpoch;
        const state=await window.relOffline.state().catch(()=>({count:0,rows:[],unavailable:true}));
        if(epoch!==stateEpoch) return;
        const offline=window.relOffline.offline;
        launch.textContent=offline?'Sin conexión':state.count?`${state.count} pendientes`:registration?.waiting?'Actualizar app':installed()?'App y conexión':'Instalar app';
        launch.classList.toggle('is-offline',offline);launch.classList.toggle('has-pending',Boolean(state.count));
        $('pwaConnection').textContent=state.unavailable?'El almacenamiento local no está disponible. Los cambios necesitan conexión.':offline?'Sin conexión. Se muestra la última copia disponible.':'Con conexión';
        const changes=state.rows.filter(row=>!window.relOffline.isProject(row));
        const projects=state.rows.filter(window.relOffline.isProject);
        $('pwaPending').textContent=state.count?`${state.count} elementos guardados en este dispositivo.`:'No hay cambios pendientes de sincronizar.';
        $('pwaSync').disabled=!state.rows.some(row=>!row.editing&&!row.conflict)||!navigator.onLine||state.syncing;
        $('pwaExport').disabled=$('pwaDiscard').disabled=!changes.length||state.syncing;
        $('pwaProjects').replaceChildren(...projects.map(row=>renderProject(row,state.syncing)));
        $('pwaInstallHelp').hidden=installed()||Boolean(installPrompt);
        if(!ios&&!installed()&&!installPrompt) $('pwaInstallHelp').innerHTML='<p>Usa la opción «Instalar app» o «Agregar a pantalla de inicio» del menú de tu navegador.</p>';
        $('pwaInstall').hidden=!installPrompt||installed();
        $('pwaUpdateArea').hidden=!registration?.waiting&&!updateFromNotice;
        $('pwaUpdate').disabled=checkingUpdate||acceptingUpdate;
        $('pwaConflicts').replaceChildren();
        for(const row of changes.filter(row=>row.conflict)) {
            const label=row.kind==='sector'?'Sector':row.kind==='plan-mutation'?'Plano':row.kind==='live'?'Auto guardado':'Excel';
            const item=document.createElement('li');item.textContent=`${label}: ${row.conflict} Exporta el borrador para revisarlo antes de descartarlo.`;$('pwaConflicts').append(item);
        }
    }
    function open(){panel.showModal();refresh();}
    launch.onclick=open;panel.querySelector('.pwa-close').onclick=()=>panel.close();
    window.relPWA={open,message};
    if(updateFromNotice) open();
    $('pwaInstall').onclick=async()=>{
        if(!installPrompt) return;
        await installPrompt.prompt();await installPrompt.userChoice;installPrompt=null;refresh();
    };
    window.addEventListener('beforeinstallprompt',event=>{event.preventDefault();installPrompt=event;refresh();});
    window.addEventListener('appinstalled',()=>{installPrompt=null;refresh();});
    $('pwaSync').onclick=async()=>{
        try {await window.relOffline.sync();message('Revisión de pendientes terminada. Si no hay conflictos, vuelve a abrir el plano para ver los datos sincronizados.');}
        catch(error){message(error.message);}
    };
    $('pwaExport').onclick=async()=>{
        const text=await window.relOffline.exportDrafts(),file=new File([text],'reloncavi-borradores.json',{type:'application/json'});
        if(navigator.canShare?.({files:[file]})) {
            try {await navigator.share({files:[file],title:'Borradores de planimetry cl'});} catch(error){if(error.name!=='AbortError') message(error.message);}
        } else {
            const url=URL.createObjectURL(file),link=document.createElement('a');link.href=url;link.download=file.name;link.click();setTimeout(()=>URL.revokeObjectURL(url),30000);
        }
    };
    $('pwaDiscard').onclick=async()=>{
        if(confirm('¿Descartar los borradores locales? Exporta primero los que quieras conservar.')) {await window.relOffline.discard();message('Borradores descartados. Vuelve a abrir el plano para cargar los datos del servidor.');}
    };
    function untilInstalled(worker) {
        const finished=()=>['installed','activating','activated','redundant'].includes(worker.state);
        if(finished()) return Promise.resolve();
        return new Promise(resolve=>{
            function onState() {
                if(!finished()) return;
                worker.removeEventListener('statechange',onState);
                resolve();
            }
            worker.addEventListener('statechange',onState);
            onState();
        });
    }
    function clearUpdateLink() {
        if(!updateFromNotice) return;
        const url=new URL(location.href);
        url.searchParams.delete('actualizar');
        history.replaceState(null,'',url);
    }
    async function applyUpdate() {
        if(checkingUpdate||acceptingUpdate) return;
        checkingUpdate=true;
        refresh();
        try {
            if(!navigator.onLine) {message('Conéctate a internet para actualizar la app.');return;}
            if(registration&&!registration.waiting) {
                message('Buscando la nueva versión…');
                await registration.update();
                const worker=registration.installing;
                if(worker) {
                    await untilInstalled(worker);
                    if(worker.state==='redundant'&&!registration.waiting) throw new Error('Service worker installation failed');
                }
            }
            const state=await window.relOffline.state();
            if(state.count||window.workbookEditor?.hasUnsavedChanges||window.planSectors?.editing||window.projectWorkspace?.active?.isBusy?.()||window.projectWorkspace?.active?.plan._projectDirty) {
                message('Guarda el plano, sincroniza tus cambios y termina la edición antes de actualizar.');
                return;
            }
            if(registration?.waiting) {
                acceptingUpdate=true;
                message('Aplicando la actualización…');
                registration.waiting.postMessage({type:'ACTIVATE_UPDATE'});
            } else {
                clearUpdateLink();
                message('La app está al día.');
            }
        } catch(error) {
            message('No se pudo comprobar la actualización. Vuelve a intentarlo cuando el servidor esté disponible.');
        } finally {
            checkingUpdate=false;
            refresh();
        }
    }
    $('pwaUpdate').onclick=applyUpdate;
    if('serviceWorker' in navigator && window.isSecureContext) {
        window.addEventListener('load',async()=>{
            try {
                registration=await navigator.serviceWorker.register('/service-worker.js',{scope:'/',updateViaCache:'none'});
                registration.addEventListener('updatefound',()=>{
                    registration.installing?.addEventListener('statechange',()=>refresh());
                });
                await navigator.serviceWorker.ready;refresh();
                if(updateFromNotice) await applyUpdate();
            } catch(error) {message('No se pudo preparar la instalación sin conexión. Revisa la conexión y vuelve a abrir la app.');console.warn('PWA:',error);}
        });
        navigator.serviceWorker.addEventListener('controllerchange',()=>{
            if(!acceptingUpdate) return;
            clearUpdateLink();
            location.reload();
        });
    } else if(!window.isSecureContext) {
        message('Para instalar y habilitar la apertura sin conexión, abre la app desde una dirección HTTPS.');
    }
    if(updateFromNotice&&(!('serviceWorker' in navigator)||!window.isSecureContext)) {
        window.addEventListener('load',applyUpdate,{once:true});
    }
    window.addEventListener('pwa-state-changed',()=>refresh());refresh();
    window.addEventListener('offline-project-synced',({detail:{row}})=>message(`Plano «${row.name}» guardado en la base de datos.`));
})();
