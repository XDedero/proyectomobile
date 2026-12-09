# Informe Técnico y Funcional de la Aplicación (`proyectomobile`)

> **Resumen:** Aplicación web progresiva (PWA) desarrollada en **Django 5.2** orientada a la gestión industrial y técnica de **planos en formato PDF y DXF (CAD)**. Permite ubicar botones interactivos sobre equipos o motores en los planos, vincularlos a **fichas técnicas en Excel (`.xlsx`)**, delimitar **sectores**, gestionar **mantenciones preventivas con evidencia fotográfica y notificaciones Web Push**, administrar **usuarios por RUT y roles**, y operar tanto en **modo local** como en **modo nube (Supabase + Google Drive)** o **sin conexión (offline)**.

---

## 1. ¿Para qué sirve esta aplicación?

El objetivo principal de la aplicación es digitalizar y centralizar el trabajo técnico en terreno y en oficina sobre planos de planta o instalaciones:

1. **Consultar planos pesados desde celular, tablet o PC** con alto rendimiento (PDF de hasta 1.000 páginas y planos CAD DXF convertidos a SVG).
2. **Mapear equipos y motores directamente sobre el plano** mediante botones/marcadores georreferenciados en coordenadas exactas del dibujo.
3. **Centralizar la documentación técnica en Excel**: cada plano posee un único libro `.xlsx` con hojas por equipo y listados generales editables desde la misma app.
4. **Controlar mantenciones preventivas**: asignar responsables, calcular próximas fechas, alertar vencimientos por bandeja interna y notificaciones Push al dispositivo, recibir reportes con fotos y aprobarlos.
5. **Transportar y respaldar proyectos completos** mediante archivos portables `.planproj` o sincronización en la nube.
6. **Operar en terreno sin internet (PWA Offline)** guardando copias locales en el navegador (IndexedDB) y encolando borradores para sincronizarlos al recuperar señal.

---

## 2. Arquitectura y Stack Tecnológico

| Capa | Tecnología / Librería | Uso en la aplicación |
| --- | --- | --- |
| **Backend** | Python 3 + **Django 5.2** | Lógica de negocio, API REST JSON, vistas HTML, autenticación, permisos y migraciones. |
| **Servidor WSGI / Estáticos** | **Gunicorn** + **WhiteNoise** | Despliegue en producción (Render) y servicio comprimido de archivos estáticos. |
| **Procesamiento PDF / CAD** | **pypdf** + **ezdxf** | Validación y metadatos de PDF; lectura y conversión de planos DXF a SVG. |
| **Procesamiento Excel** | **openpyxl** + **defusedxml** | Lectura, edición de celdas, preservación de estilos/gráficos/logos y exportación `.xlsx`/`.csv`. |
| **Imágenes y Seguridad** | **Pillow** + **cryptography** | Procesamiento de imágenes de evidencia/logos y cifrado de credenciales. |
| **Notificaciones Push** | **pywebpush** (VAPID) | Envío de notificaciones Web Push a navegadores y dispositivos móviles. |
| **Base de Datos** | **SQLite** (local) / **PostgreSQL (Supabase)** (nube) | Persistencia relacional; en modo nube usa esquema privado (`app_runtime`) vía `psycopg`. |
| **Almacenamiento de Archivos** | Carpeta `media/` (local) / **Google Drive** (nube) | Almacenamiento de PDFs, DXFs, libros Excel, proyectos `.planproj` y fotos de mantención. |
| **Frontend** | HTML/CSS/JS modular + **Bootstrap 5** + **PDF.js 6.4.299** + **JSZip** | Visor de planos de alta eficiencia, editor de hojas Excel, dibujo de sectores y PWA offline. |

---

## 3. Módulos y Funcionalidades Detalladas

### 3.1. Importación y Visor Avanzado de Planos (PDF y DXF)
* **Importación de PDF configurable:** admite archivos PDF sin contraseña de hasta **20 MB** y **1.000 páginas**.
* **Soporte DXF (CAD):** conserva planos DXF archivados renderizados en SVG (`drawing.svg`).
* **Rendimiento del visor PDF (`PDF.js 6.4.299 legacy`):**
  * Mantiene una vista general de **1.280 px** en su lado mayor.
  * Al hacer zoom (hasta **32x**) o desplazarse, recorta y redibuja únicamente la zona visible tras una pausa de **160 ms**, liberando los lienzos de páginas anteriores para evitar consumo excesivo de memoria en celulares.
* **Modos de vista:**
  * **Vista normal:** visor con controles, listado y barra de herramientas.
  * **Pantalla completa:** ocupa toda la pantalla con menú `⋮` y barra rápida inferior.
  * **Plano absoluto:** oculta todas las barras e indicadores dejando únicamente el plano y los botones (zoom con rueda/pellizco, desplazamiento con arrastre y botón **Volver** que se oculta tras 5 segundos de inactividad).
* **Control de Opacidad:** barra de `0%` a `100%` disponible incluso para espectadores para atenuar u ocultar botones y sectores durante la sesión actual (se reinicia al `100%` al volver a abrir).

### 3.2. Botones (Equipos/Motores) y Sectores sobre el Plano
* **Botones (`Motor` en DXF / `PdfMarker` en PDF):**
  * Se colocan tocando o haciendo clic sobre el plano, conservando sus coordenadas ante cambios de zoom, orientación o tamaño de pantalla.
  * Permiten configurar: **categoría**, **nombre**, **descripciones** personalizadas, **color**, **escala** y **área/radio** opcional (elipse o figura).
* **Sectores (`sectors`):**
  * Permiten delimitar zonas sobre el plano mediante **trazos a pincel** o **figuras geométricas** (círculo, cuadrado, rectángulo o triángulo).
  * Las figuras se pueden seleccionar, arrastrar, estirar, rotar (manteniendo proporciones con *Mayús*), cambiar de forma y **copiar**.
  * **Cálculo automático de pertenencia:** un botón pertenece a un sector si estrictamente **más del 50%** de su superficie queda dentro de la figura o zona pintada.

### 3.3. Libro Excel del Plano, Fichas y Listados
* **Un único libro por plano (`WorkbookDocument`):** todos los botones y listados de un plano viven como hojas dentro de un mismo archivo `.xlsx`.
* **Editor integrado en la aplicación:** permite editar celdas, guardar cambios (`Ctrl+S` o **Guardar cambios**), vincular un botón a una hoja existente, crear una ficha vacía, importar un Excel/CSV o incorporar una pieza guardada.
* **Listados del plano (`PlanWorkbookSheet`):**
  * Soporta múltiples listados (**Listado motores 2**, **Listado motores 3**, etc.).
  * Permite convertir hojas libres en listados, agregar filas/columnas (`+ Fila`, `+ Columna`) preservando estilos y fórmulas, y **renombrar listados** (hasta 31 caracteres según reglas de Excel).
  * Los listados originales pueden protegerse contra eliminación accidental.
* **Exportación:**
  * **Exportar `.xlsx`:** descarga el libro completo conservando formatos, ajuste de página, logos y gráficos.
  * **Exportar `.csv`:** descarga la hoja seleccionada en UTF-8 con BOM.

### 3.4. Biblioteca de Motores y Piezas Guardadas (`SavedPiece` / `SavedMotor`)
* Desde cualquier ficha rellenada se puede ejecutar **Guardar motor** para registrarla en la biblioteca reutilizable.
* Utiliza huellas digitales (`fingerprint` y `data_fingerprint`) para evitar duplicados incluso si cambia el nombre del archivo.
* Al incorporar un motor guardado en otro plano, se copia como hoja editable dentro del libro de ese plano sin alterar el original de la biblioteca.

### 3.5. Sesiones de Edición, Colaboración y Transporte (`.planproj`)
* **Borradores independientes por usuario y pestaña:** las modificaciones en botones, sectores o Excel se trabajan en un borrador de sesión (`draft_of`, `draft_user`, `draft_version`) sin afectar la copia publicada hasta pulsar **Guardar plano**.
* **Control de concurrencia:** si otro usuario guardó una versión posterior mientras editabas, el sistema bloquea la sobrescritura para evitar pérdida de datos y solicita actualizar.
* **Sincronización entre sesiones:** los visores conectados consultan cambios cada **5 segundos** para detectar planos actualizados o eliminados en otros dispositivos.
* **Exportar / Importar `.planproj` (Versión 3):**
  * Empaqueta en un ZIP versionado: el PDF o DXF original, páginas y posiciones de botones, sectores, el libro `.xlsx` completo con listados/protecciones y los vínculos a motores guardados.
  * Límites: hasta **100 MB** por proyecto (250 MB descomprimido) y hasta **5.000 botones**; compatible con versiones antiguas v1 y v2.

### 3.6. Sistema de Mantenciones, Evidencias y Notificaciones Push
* **Programación por botón (`ButtonSource`):**
  * Cada botón puede tener última fecha de mantención (`last_maintenance`), intervalo y unidad (`days`, `weeks`, `months`, `years`), calculando su próxima fecha (`next_maintenance`).
  * Se asignan **responsables** y **supervisores**, y las categorías (`ButtonCategory`) definen si la mantención es obligatoria.
* **Alertas automáticas (`MaintenanceNotification`):**
  * Genera avisos de **Mantención próxima** (`reminder`, 2 días antes), **Mantención vencida** (`alert`), **Mantención por completar** (`retry`), **Mantención confirmada** (`confirmed`) y **Notificación general / mensaje de administración** (`general`, `reply`).
* **Flujo de evidencia y revisión (`MaintenanceSubmission`):**
  * El responsable reporta la mantención realizada adjuntando título, descripción e **imágenes de evidencia** (subidas a Google Drive).
  * Un administrador revisa el reporte en `/notificaciones/` y aprueba (actualizando la fecha de última/próxima mantención) o solicita completarlo.
* **Notificaciones Web Push (`DevicePushSubscription` / `DevicePushDelivery`):**
  * Envía notificaciones push reales al navegador o celular instalado (FCM, Mozilla, Apple Push, Windows WNS) usando claves VAPID derivadas de `SECRET_KEY`.

### 3.7. Usuarios, Autenticación, Roles y Multi-Empresa
* **Acceso por RUT y contraseña:** valida el dígito verificador del RUT chileno y aplica las políticas de contraseña de Django.
* **Roles globales (`UserProfile`):**
  * **Espectador (`viewer`):** consulta planos guardados e importa PDF para visualización temporal.
  * **Trabajador (`worker`):** crea y edita sus planos, guarda proyectos y gestiona fichas y categorías.
  * **Administrador (`administrator`):** gestiona usuarios, roles, categorías y puede editar o eliminar cualquier plano.
  * **Administrador principal (`is_primary_administrator`):** único autorizado para crear cuentas y administrar a otros administradores.
* **Permisos granulares (`PlanRole`, `PlanRoleGroup`, `PlanEditGrant`):**
  * Permite definir roles por plano (`can_view`, `can_export`, `can_create`, `all_plans`) y que el creador de un plano delegue permisos de edición específicos a otros trabajadores.
* **Multi-empresa (`Company`, `CompanyBrand`, `CompanyDriveConnection`):**
  * Soporta empresas aisladas con su propio logo (`/marca/logo.png`), color de tema (`/empresa/`), conexión dedicada a Google Drive, auditoría (`CompanyAudit`) y cuentas compartidas en Supabase (`APP_SHARED_ACCOUNTS=1`).

### 3.8. PWA y Trabajo Sin Conexión (Offline)
* Instalable en iOS (Safari → *Agregar a pantalla de inicio*) y Android/Desktop sin pasar por tiendas de aplicaciones.
* **Service Worker (`/service-worker.js`):** cachea la interfaz, estilos, scripts y dependencias de PDF.js.
* **Almacenamiento en IndexedDB separado por cuenta:**
  * Guarda copias locales de planos PDF/SVG, botones, sectores y libros Excel para consulta sin internet.
  * Permite editar sectores y celdas offline encolando los cambios en IndexedDB, con recuperación de borradores (**Continuar edición**), **Sincronizar pendientes** al recuperar señal y **Exportar borradores** en JSON como respaldo manual.
* **Preparación para Android local (`PLANOS_DATA_DIR`):** la interfaz fue limpiada de marcos ficticios para integrarse en una futura WebView Android empaquetada con runtime Python local.

---

## 4. Mapa de Rutas y Endpoints Principales

| Área | Rutas destacadas | Propósito |
| --- | --- | --- |
| **Salud y PWA** | `/healthz/`, `/manifest.webmanifest`, `/service-worker.js` | Health check para Render/UptimeRobot y registro de la PWA. |
| **Autenticación y Cuenta** | `/`, `/api/auth/session/`, `/api/auth/login/`, `/api/auth/logout/`, `/mi-cuenta/contrasena/` | Inicio/cierre de sesión por RUT y cambio de contraseña. |
| **Administración y Empresa** | `/administracion/`, `/api/administration/...`, `/empresa/`, `/administracion/empresa/`, `/marca/logo.png` | Gestión de usuarios, roles, grupos, categorías y marca de empresa. |
| **Planos DXF/CAD** | `/api/plans/`, `/api/plans/<id>/drawing.svg`, `/api/plans/<id>/markers/`, `/api/motors/<id>/...` | Gestión de planos CAD antiguos, marcadores y sus fichas. |
| **Planos PDF y Botones** | `/api/pdf/plans/`, `/api/pdf/plans/import/`, `/api/pdf/plans/<id>/source.pdf`, `/api/pdf/plans/<id>/markers/`, `/api/pdf/markers/<id>/` | Importación de PDF, renderizado, creación/edición/movimiento de botones. |
| **Sectores y Permisos** | `/api/projects/<kind>/<id>/sectors/`, `/api/projects/<kind>/<id>/permissions/`, `/api/projects/<kind>/<id>/draft/` | Guardado de sectores, delegación de edición y borradores por sesión. |
| **Libro Excel y Listados** | `/api/pdf/workbooks/...`, `/api/projects/<kind>/<id>/workbook/`, `/api/projects/<kind>/<id>/listing/` | Edición de celdas, carga/descarga de `.xlsx`, exportación `.csv` y listados. |
| **Proyectos y Nube** | `/api/projects/`, `/api/projects/cloud/`, `/api/projects/<kind>/<id>/save/`, `/api/projects/<kind>/<id>/download/`, `/api/projects/import/` | Biblioteca local/nube, guardado, detección de versiones y `.planproj`. |
| **Biblioteca de Motores/Piezas** | `/api/motor-library/`, `/api/piece-library/` | Registro, búsqueda e importación de fichas reutilizables. |
| **Mantenciones y Push** | `/notificaciones/`, `/administracion/notificaciones/`, `/api/notificaciones/dispositivo/`, `/api/buttons/maintenance-assignment/` | Bandeja de alertas, subida/revisión de evidencias, anuncios y suscripción Push. |

---

## 5. Modos de Operación y Despliegue

### Modo Local (Windows / SQLite)
* Se ejecuta mediante **`ejecutar_debug.bat`** (prepara el entorno `.venv`, instala dependencias, aplica migraciones y abre `http://127.0.0.1:8000/`).
* Guarda la base de datos en `db.sqlite3` y los archivos en `media/` (o en la ruta definida por `PLANOS_DATA_DIR`).

### Modo Nube Gratuito (Render + Supabase + Google Drive)
* Configurado con `PLANOS_CLOUD_MODE=1`, `build.sh` y `start.sh` (Gunicorn + `WEB_CONCURRENCY=1`, `GUNICORN_THREADS=2`).
* **Supabase PostgreSQL:** almacena las tablas principales de Django en el esquema privado `app_runtime` (usando el *Session pooler* en puerto 5432) y soporta el registro compartido de cuentas (`APP_SHARED_ACCOUNTS=1`).
* **Google Drive:** almacena los archivos originales pesados (PDF, DXF, Excel, proyectos publicados y evidencias de mantención) usando el token configurado (`gdrive-token-seed.json`).
* **Monitoreo (`/healthz/`):** endpoint ligero (`GET`/`HEAD`, respuesta HTTP `204`) diseñado para health checks de Render y monitores como UptimeRobot.

### Comandos de Administración (`manage.py`)
* `generate_maintenance_alerts`: genera y actualiza las alertas de mantención y dispara notificaciones.
* `migrate_local_to_cloud`: transfiere una instalación SQLite + `media/` local hacia Supabase y Google Drive con validación previa.
* `setup_shared_accounts` / `sync_shared_accounts`: inicializa y sincroniza el registro compartido de cuentas en Supabase.
* `prepare_company_workspaces`: prepara los espacios de trabajo para empresas registradas.
