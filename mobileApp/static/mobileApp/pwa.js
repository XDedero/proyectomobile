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
      <hr><h3>Sincronización en la nube</h3><p>Todos los planos usan autoguardado automático en la nube. Al abrir un plano o recuperar conexión, la aplicación actualiza automáticamente tus datos desde la nube.</p>
      <p>Si el dispositivo pierde la conexión mientras editas un plano, los cambios se guardan en segundo plano en este dispositivo y se suben automáticamente al recuperar la señal.</p>
      <hr><div id="pwaUpdateArea" hidden><p>Hay una nueva versión disponible.</p><button type="button" id="pwaUpdate" class="btn btn-primary">Actualizar app</button></div>
      <p id="pwaMessage" role="status"></p>`;
    panel.querySelector('img').src=document.querySelector('link[rel="apple-touch-icon"]').href;
    document.body.append(panel);
    const $=id=>document.getElementById(id);
    const message=text=>{$('pwaMessage').textContent=text;};
    let stateEpoch=0;
    async function refresh() {
        const epoch=++stateEpoch;
        const state=await window.relOffline.state().catch(()=>({unavailable:true}));
        if(epoch!==stateEpoch) return;
        const offline=!navigator.onLine;
        launch.textContent=offline?'Sin conexión':registration?.waiting?'Actualizar app':installed()?'App y conexión':'Instalar app';
        launch.classList.toggle('is-offline',offline);
        $('pwaConnection').textContent=state.unavailable?'El almacenamiento local no está disponible. Los cambios se guardan directamente en la nube cuando hay conexión.':offline?'Sin conexión. Se muestra la última copia disponible en este dispositivo.':'Con conexión · Sincronizado con la nube';
        $('pwaInstallHelp').hidden=installed()||Boolean(installPrompt);
        if(!ios&&!installed()&&!installPrompt) $('pwaInstallHelp').innerHTML='<p>Usa la opción «Instalar app» o «Agregar a pantalla de inicio» del menú de tu navegador.</p>';
        $('pwaInstall').hidden=!installPrompt||installed();
        $('pwaUpdateArea').hidden=!registration?.waiting&&!updateFromNotice;
        $('pwaUpdate').disabled=checkingUpdate||acceptingUpdate;
    }
    function open(){if(!panel.open)panel.showModal();refresh();}
    launch.onclick=open;panel.querySelector('.pwa-close').onclick=()=>panel.close();
    window.relPWA={open,message};
    if(updateFromNotice) open();
    $('pwaInstall').onclick=async()=>{
        if(!installPrompt) return;
        await installPrompt.prompt();await installPrompt.userChoice;installPrompt=null;refresh();
    };
    window.addEventListener('beforeinstallprompt',event=>{event.preventDefault();installPrompt=event;refresh();});
    window.addEventListener('appinstalled',()=>{installPrompt=null;refresh();});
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
            if(window.workbookEditor?.hasUnsavedChanges||window.planSectors?.editing||window.projectWorkspace?.active?.isBusy?.()) {
                message('Termina la edición abierta antes de actualizar la app.');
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
    window.addEventListener('pwa-state-changed',()=>refresh());
    window.addEventListener('online',()=>refresh());
    window.addEventListener('offline',()=>refresh());
    refresh();
})();
