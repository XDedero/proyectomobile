# planimetry cl como PWA en iPhone

La app incorpora manifiesto, iconos PNG opacos, modo `standalone`, guía de instalación,
service worker en la raíz, caché de la interfaz, aviso de conexión, actualización manual
y almacenamiento IndexedDB separado por cuenta. No se necesita publicar en App Store.

## Publicación

1. Configurar el servidor con las variables de [.env.production.example](../.env.production.example).
   El archivo es una referencia: establecer las variables en el panel de hosting o proceso.
   Generar una clave secreta nueva y privada. `DJANGO_DEBUG=false` exige esa clave y prohíbe
   el comodín `*` en los dominios. Configurar `DJANGO_TRUST_PROXY` solamente si el proxy
   elimina cabeceras de origen no confiable y fija `X-Forwarded-Proto`.
2. Usar un dominio HTTPS con certificado válido y un volumen persistente para
   `PLANOS_DATA_DIR`. Antes de cambiar esa ruta, respaldar y copiar allí la base existente
   y su carpeta `media`; una ruta vacía corresponde a una instalación nueva.
3. Ejecutar `python manage.py migrate`, `python manage.py collectstatic --noinput`
   y `python manage.py check --deploy` en el entorno de producción. Iniciar el servidor
   WSGI detrás del proxy HTTPS. Mantener respaldos de la base y archivos.
4. Abrir la URL en Safari de un iPhone, tocar el control «Instalar app» y seguir la guía:
   Compartir → Agregar a pantalla de inicio → Abrir como app, si aparece → Agregar.
5. En el iPhone instalado comprobar inicio de sesión, teclado, notch, cambio de orientación,
   planos grandes, importación desde Archivos, descargas y Compartir. Probar también una
   actualización con otra pestaña abierta y recuperación tras cerrar completamente la app.

En desarrollo `http://localhost` permite service workers. Una IP de la red local por HTTP
no permite validar la instalación offline desde otro dispositivo: usar HTTPS también para
esa prueba. Las pruebas automatizadas usan Chromium con pantalla y controles táctiles
móviles; no sustituyen una validación en Safari/iPhone físico.

## Avisos de actualización

Cada despliegue compara el código publicado y las migraciones aplicadas con las versiones
ya anunciadas. Cuando hay una nueva versión, los usuarios activos reciben un aviso en el
buzón. Los dispositivos con notificaciones activadas también reciben un aviso push.
**Actualizar** abre la app y comprueba la versión disponible. Si el sistema omite los
botones del aviso push, basta con tocar la notificación. El botón **Actualizar app** del
panel de instalación sigue disponible y la app pide resolver los cambios pendientes
antes de activar la nueva versión. Reiniciar con la misma versión no duplica los avisos.

## Uso sin conexión y límites

- Iniciar sesión con conexión y abrir el plano guardado. La app conserva automáticamente
  el PDF o la vista SVG del DXF, sus botones y sectores en IndexedDB. Si el rol permite
  exportar y el XLSX está disponible para la misma versión, también lo conserva. Para usar
  el editor de Excel sin conexión, abrir previamente las hojas y zonas que se van a consultar.
- En «Planos guardados», filtrar por «Guardados en este dispositivo» para encontrar las copias.
  Al reabrir la misma versión, el visor reutiliza el archivo local. «Quitar copia de este
  dispositivo» elimina la copia del navegador y conserva el plano compartido
  y los borradores. La limpieza de una copia de la instalación local y el borrado completo
  siguen siendo acciones distintas.
- La consulta offline usa la última copia descargada. El visor avisa que no hay conexión.
  Los recursos auxiliares de PDFs (por ejemplo fuentes especiales) se conservan al usarlos;
  comprobar el plano que se va a llevar a terreno antes de desconectarse.
- Si el servidor no responde al importar un PDF nuevo, la app conserva el original en
  IndexedDB y abre el editor local. Puedes poner, mover y nombrar botones, dibujar sectores
  rectangulares y asociar fichas o un listado Excel desde el dispositivo. Los borradores
  quedan en «Trabajo sin conexión» y se pueden retomar tras recargar con la misma cuenta.
  «Guardar plano» lo deja pendiente de publicación. También se puede encolar un archivo
  .planproj completo al importarlo durante la caída.
- Si la caída empieza después de abrir un plano nuevo con el servidor disponible,
  «Guardar plano» pone en cola su primera publicación. Se reintenta el guardado de la
  sesión de trabajo del servidor junto con sus cambios pendientes de sectores y celdas.
  Las demás operaciones del editor en línea requieren que el servidor responda.
- La app abierta revisa periódicamente los proyectos pendientes aunque el navegador
  mantenga conexión a internet durante la caída de la base de datos. Un proyecto sale
  de la cola cuando el servidor confirma que lo guardó. Un conflicto conserva el borrador.
- Al reconectar, reabrir o volver a la app, se intenta enviar los borradores con la app
  abierta. También existe «Sincronizar pendientes». iOS no garantiza ejecución en segundo
  plano: no se depende de Background Sync ni de procesos cuando la app está cerrada.
- Sectores conservan su valor anterior y Excel conserva su revisión original. El servidor
  comprueba ambos y los permisos actuales. Un conflicto, eliminación o permiso revocado
  conserva el borrador y lo muestra para revisión; nunca fuerza una sobrescritura.
- «Exportar borradores» produce JSON con todos los valores pendientes; puede guardarse en
  Archivos mediante Compartir. Es una copia para recuperación manual, no un importador
  automático. Después de sincronizar o descartar, reabrir el plano para renovar sus datos.
- El cierre de sesión exige resolver, o exportar y descartar, los pendientes. Cerrar sesión
  elimina la identidad offline y las copias consultables del dispositivo. Las copias no se
  comparten entre cuentas; cada respuesta se asocia con la cuenta comprobada por el servidor.
- iOS puede eliminar almacenamiento local. La app solicita persistencia al guardar la copia.
  La caché automática tiene un presupuesto de 80 MiB y expulsa lecturas antiguas. Las
  copias de planos tienen un presupuesto aparte de 240 MiB y un límite de 40 MiB por
  archivo. La app conserva esas copias y los borradores cuando vence la caché de lecturas.
  Si falta espacio, avisa y conserva la copia anterior. El navegador separa los datos por
  dirección: al pasar de la app local a la URL de Render se descargan de nuevo los planos.
- Las actualizaciones se aceptan manualmente y se bloquean mientras hay sectores en edición,
  celdas sin guardar o borradores pendientes. La interfaz pública se almacena aparte; el
  service worker no guarda APIs privadas, archivos de usuario ni administración.

## Icono

La instalación se identifica como `planimetry cl` durante toda la sesión.
El icono de la pantalla de inicio proviene de `logo_app.jpeg`. El original y sus
versiones PNG para iOS (180 px) y el manifiesto (192 y 512 px) están en
`mobileApp/static/mobileApp/img/pwa/`. La variante `icon-512-maskable.png` deja
margen para las formas que aplica Android. Antes de entrar se muestra la marca
general. Al iniciar sesión se aplican el nombre, el logo y los colores de la
empresa. Un acceso directo existente puede conservar el icono anterior hasta que
el navegador actualice su instalación.

## Validación

Ejecutar con el Python del entorno del proyecto:

```text
python manage.py test mobileApp.test_pwa --noinput
python scripts/pwa_browser_smoke.py
python scripts/pwa_browser_smoke.py --webkit
```

La prueba de navegador usa base, usuarios y documentos temporales. Comprueba shell offline,
PDF, leyenda condicional, borradores de sectores/Excel tras recargar, sincronización real,
conflictos, exportación recuperable y limpieza al cerrar sesión.

En esta implementación pasaron los 12 tests de `mobileApp.test_pwa` y
`mobileApp.test_sectors`, además del flujo PWA en Chromium y WebKit. El script general
preexistente `scripts/browser_smoke.py` se detiene en el selector antiguo
`#btnAssignExcelCorner`, ausente en la interfaz actual; no se considera una validación
completada de ese flujo general.

## Notificaciones del dispositivo

Desde el buzón, cada usuario puede activar las notificaciones en su dispositivo. En iPhone
y iPad se requiere iOS o iPadOS 16.4 o posterior y abrir Reloncaví desde su icono en la
pantalla de inicio. En Android y Windows se puede conceder el permiso desde un navegador
compatible. Tras cerrar sesión o al caducar, el usuario puede volver a activarlas al entrar.

En **Administración → Crear notificación**, el administrador puede elegir usuarios activos de
su empresa o enviar a todos. Cada destinatario recibe el aviso en su buzón y en sus dispositivos
suscritos. Al activar las notificaciones, recibe también los avisos que siguen en su buzón y
aún no se han enviado a un dispositivo. La X retira los avisos del buzón de ese destinatario,
incluidos «Botón borrado», mensajes y confirmaciones. Las mantenciones pendientes se resuelven
mediante el flujo de revisión.

Gunicorn usa el proceso de mantención para enviar Web Push. El proceso revisa la cola cada
30 segundos o al activarse un dispositivo, y conserva la revisión de vencimientos cada cinco minutos. Render instala la
dependencia desde `requirements.txt`; la identidad VAPID se deriva de la clave secreta de Django.
Si se cambia esa clave, los usuarios deben volver a activar las notificaciones. Para probar,
envía un aviso a tu propia cuenta y cierra la ventana de Reloncaví antes de que llegue.

Referencias de plataforma: [instalación en Safari 26](https://webkit.org/blog/17333/webkit-features-in-safari-26-0/),
[persistencia y cuotas de WebKit](https://webkit.org/blog/14403/updates-to-storage-policy/)
y [configuración HTTPS de Django](https://docs.djangoproject.com/en/5.2/ref/settings/#secure-proxy-ssl-header).
El chequeo de despliegue puede avisar de HSTS en subdominios y de preload: ambas opciones
quedan desactivadas por defecto porque dependen del resto de los dominios del operador.
