# Persistencia local de DesktopKioskCenter

## Ubicación de los datos

En Windows, los datos persistentes se guardan en:

`%APPDATA%\DesktopKioskCenter`

En esa carpeta se encuentran:

- `desktopkioskcenter.sqlite3`: base de datos SQLite de usuarios, catálogos, equipos administrados, heartbeats y registros.
- `sync_config.json`: identidad del nodo, rol, grupo y parámetros de emparejamiento. El secreto de sincronización se conserva en el perfil de Windows de la instalación.
- `kiosks.json`: archivo heredado; se conserva como respaldo después de importarlo a SQLite y ya no es la fuente activa de la lista de equipos.

El código de la aplicación y sus estilos siguen en el directorio de instalación. En otros sistemas, la aplicación respeta `XDG_DATA_HOME` o utiliza `~/.local/share/DesktopKioskCenter`.

## Migración desde versiones anteriores

En el primer inicio de la nueva versión:

1. Si el archivo AppData `kiosks.json` no existe, se intenta copiar el que estaba junto al programa o dentro del paquete.
2. SQLite importa los equipos a `managed_kiosks`, asignando un identificador estable a cada entrada.
3. SQLite busca `internal_students.json` y `external_users.json` en el directorio de la versión anterior e importa sus filas.
4. `schema_migrations` guarda los marcadores `legacy_kiosks_json_to_sqlite_v1` y `legacy_user_json_to_sqlite_v1`, para impedir importaciones repetidas.
5. Los archivos JSON originales se conservan; la lista activa de equipos se consulta y modifica desde SQLite.

Si una fila de alumno tiene un expediente que ya existe, la restricción UNIQUE impide duplicarla. Las filas no válidas se omiten y se registran en el log de Python.

## Esquema

### `internal_students`

| Campo | Uso |
|---|---|
| `id` | Clave primaria autoincremental; se muestra como índice en la tabla |
| `nombres`, `apellidos` | Datos descriptivos del alumno; no se utilizan para iniciar sesión |
| `email` | Correo obligatorio y único entre todas las tablas de usuarios; para alumnos UAQ puede ser institucional o personal, sin restricción de dominio |
| `facultad` | Facultad elegida del catálogo UAQ |
| `expediente` | Expediente numérico, único y aceptado como identificador alternativo para alumnos |
| `created_at` | Fecha de creación local |

### `external_users`

Contiene `id`, `nombres`, `apellidos`, `email`, `tipo_usuario`, `universidad` y `created_at`. Email es obligatorio y único entre alumnos internos, estudiantes externos, trabajadores internos y público en general. Debe tener formato válido y la comparación de unicidad no distingue mayúsculas. El tipo de usuario determina si corresponde guardar una universidad. Para `Trabajador Interno` y `Público en general`, el backend limpia ese campo.

Al abrir una base existente, `Database.initialize()` añade `email TEXT NOT NULL DEFAULT ''` a ambas tablas si la columna aún no existe, por lo que los registros anteriores conservan sus datos y reciben email vacío. Los registros heredados deben completarse con un email válido desde su panel de edición. Los índices y triggers de SQLite impiden reutilizar un correo entre ambas tablas.

### Catálogos administrables de usuarios externos

- `external_user_types`: nombre del tipo de usuario y bandera `requires_university`.
- `universities`: nombres disponibles en el combo de universidad.

En Windows ambos catálogos se guardan en `%APPDATA%\\DesktopKioskCenter\\desktopkioskcenter.sqlite3`, junto con alumnos, usuarios y logs. Los valores predeterminados se insertan una sola vez mediante `schema_migrations`; eliminar una opción no provoca que reaparezca al iniciar. La inicialización también importa tipos y universidades que ya estén presentes en registros anteriores.

Desde **Usuarios Externos Registrados > Administrar tipos y universidades** se pueden agregar, renombrar y eliminar opciones. Cada tipo indica si requiere universidad, lo que controla la visibilidad y validación del combo en DesktopKiosk. Renombrar propaga el cambio a los usuarios y logs; eliminar queda bloqueado mientras haya registros o historial dependiente de la opción. El servidor publica los catálogos mediante `GET /api/v1/catalog/external-users`; el kiosco los consulta al abrir el formulario de externos.

### `received_logins` — Logs de peticiones

Almacena eventos de las solicitudes funcionales procesadas por la API actual del Centro: login, registro de alumno, registro de personal y registro externo. Incluye fecha y hora, equipo, IP cliente, identificador, tipo de usuario, acción, resultado, mensaje e identificador de petición cuando está disponible. La pestaña **Logs de peticiones** lee esta tabla y **Contar Totales** hace conteos SQL por total, tipo de usuario y resultado. No se guarda la contraseña ni el cuerpo completo de la solicitud.

### `access_logs` — Logs de accesos

Guarda los accesos y registros aceptados por las rutas funcionales de la API, con fecha y hora, equipo, nombres, apellidos, expediente o número de empleado, facultad, universidad externa y tipo de usuario. La pestaña **Logs de accesos** muestra los datos disponibles y **Contar totales** consulta el total, los subtotales por tipo de usuario y los subtotales por equipo. El backend llama a `Database.record_access_log(...)` después de que la operación se guardó correctamente; los rechazos y duplicados no se contabilizan como accesos aceptados.

Las pestañas **Alumnos Internos Registrados** y **Usuarios Externos Registrados** disponen de un panel lateral para editar el registro seleccionado. Los cambios se guardan mediante los métodos `update_...`; las acciones de eliminación usan `delete_...` y solicitan confirmación. **Revertir Cambios** restaura los valores de la selección actual.

### `managed_kiosks` — Configuración replicable de equipos

Almacena la identidad estable, nombre, hostname/IP, puerto, token y orden de presentación de cada DesktopKiosk. La interfaz ya no utiliza `kiosks.json` como fuente activa. Las altas, modificaciones y eliminaciones se escriben en SQLite y quedan dentro del diario de sincronización; el otro centro recibe los mismos equipos.

La tabla conserva los datos de configuración y es la fuente activa de la lista de kioscos. El archivo `kiosks.json` se conserva solo como archivo heredado para importación/compatibilidad; no es la fuente de escritura de la interfaz. Los estados de ejecución y heartbeats son temporales y permanecen en `kiosk_heartbeats`.

### Sincronización bidireccional entre dos centros

Cada instalación mantiene su propia base de datos SQLite y su propio archivo `sync_config.json`. La configuración contiene la identidad local (`node_id`), el grupo (`cluster_id`), el rol con el que se inició el emparejamiento, la identidad y URL del centro par y el secreto HMAC. Los valores internos `primary` y `replica` distinguen al centro que inició el emparejamiento del que se vinculó después; **ambos roles pueden escribir en su SQLite local**.

No existe una SQLite compartida ni una autoridad exclusiva de escritura. Una operación local se confirma en la transacción del centro que la recibió. Los triggers insertan el evento en `sync_outbox`; el replicador de ese centro entrega el evento al par mediante el endpoint autenticado `/api/v1/sync/pull`. En paralelo, el otro centro hace lo mismo en dirección inversa.

El motor utiliza estas tablas:

- `sync_outbox`: diario local de inserciones, actualizaciones y eliminaciones pendientes de confirmación.
- `sync_inbox`: identificadores de eventos remotos ya procesados; evita aplicar dos veces el mismo `event_id`.
- `sync_peer_state`: cursor confirmado por el centro par y hora del último contacto.
- `sync_nonces`: nonces de peticiones HMAC recientes para rechazar repeticiones.
- `sync_conflicts`: payload completo y metadatos de cambios que no pudieron aplicarse por una restricción de identidad o unicidad.
- `sync_record_versions`: versión lógica de cada registro, nodo de origen, evento y marca de eliminación.
- `sync_meta`: cursor recibido, estado de bootstrap, último error y reloj lógico local.

Las tablas de usuarios y catálogos sincronizables disponen de `sync_uid`, un identificador lógico estable que permite reconocer el mismo registro aunque sus identificadores SQLite locales sean distintos. El reloj lógico y el nodo de origen permiten que los dos centros resuelvan de forma determinista las actualizaciones concurrentes. Los eventos repetidos se descartan por `event_id`.

#### Bootstrap y conservación de datos

En el emparejamiento inicial, la PC que se vincula solicita un snapshot. La aplicación combina los registros recibidos con sus datos locales; no reemplaza toda la base ni borra los registros ya existentes. Las colisiones con restricciones de unicidad se conservan en `sync_conflicts` con su payload y motivo para revisión. El bootstrap se marca completo cuando el snapshot se ha aplicado correctamente.

Los datos locales y la outbox del centro inicial permanecen intactos. La PC nueva recibe el snapshot del centro al que se conecta y después continúa con el diario incremental. No se copia ni se comparte el archivo SQLite por red.

#### Sustitución de un centro no disponible

Al olvidar un centro emparejado, el centro que permanece invalida la identidad y el secreto HMAC del equipo anterior y emite un PIN nuevo. Conserva su base SQLite, sus eventos pendientes, versiones y conflictos. El estado de cursor del antiguo par se reinicia porque la PC sustituta tendrá una identidad nueva; no se eliminan los eventos locales de la outbox.

El nuevo equipo se vincula como par y realiza su propio bootstrap. El centro anterior deja de estar autenticado y ya no puede entregar eventos. Cualquier cambio que solo estuviera en la SQLite del equipo perdido permanece inaccesible hasta recuperar físicamente esa PC y consolidar sus datos por un procedimiento separado.

#### Disponibilidad y límites

Los dos centros aceptan escrituras durante una desconexión y sincronizan cuando se recupera la comunicación. El estado en línea representa contacto reciente; no confirma que ambas colas estén vacías. Para considerar que están al día deben coincidir las tablas replicadas, no debe haber outbox pendiente ni conflictos sin resolver y ambos cursores deben confirmar el intercambio.

No se utiliza promoción de roles ni transferencia de autoridad para permitir que un centro escriba: ambos son escritores activos. Los roles almacenados identifican la dirección inicial del emparejamiento, no un permiso de escritura. DesktopKiosk puede recurrir a la IP alternativa para reconectarse, pero esa selección de dirección no cambia el rol ni la autoridad de ningún centro. Con solo dos nodos tampoco es posible garantizar consenso durante una partición; cada centro conserva sus escrituras locales y la convergencia se realiza al reconectar.

El estado de kioscos se intercambia como información temporal en los mensajes de sincronización. `kiosk_status_codes` es el catálogo compartido de códigos; `kiosk_heartbeats` conserva en cada instalación el último heartbeat observado por equipo.

#### Integración de direcciones de los kioscos

La acción **Enviar direcciones de los centros a todas las PCs** distribuye, desde cada instalación, su propia IP como preferida y la IP del centro emparejado como alternativa. Este orden es una preferencia de conexión del cliente; no modifica la autoridad de escritura de los centros ni los roles internos de emparejamiento. El payload incluye `primary_center_ip`, `secondary_center_ip` y el alias heredado `server_control_ip`. La lista de equipos a los que se envía se obtiene de `managed_kiosks`; sus altas, modificaciones y eliminaciones se registran en el diario de sincronización.

### `kiosk_status_codes` — Catálogo de estados

Es la tabla de referencia de los estados de los equipos. `status_code` es la clave y `label` es la etiqueta que se muestra en la UI. La inicialización siembra los cuatro valores predeterminados con `INSERT OR IGNORE`, por lo que las etiquetas se pueden mantener en SQLite sin hardcodearlas en la interfaz.

| Código | Etiqueta predeterminada |
|---:|---|
| 0 | Sin conexión |
| 1 | Disponible |
| 2 | En uso |
| 3 | Inactividad |

### `kiosk_heartbeats` — Último estado recibido por equipo

Cada IP de origen tiene un registro con clave primaria `client_ip`, la referencia `status_code` al catálogo, `time_string` y la marca de tiempo `last_seen_at`. Cada petición heartbeat hace un upsert de la fila correspondiente. El servidor utiliza `request.remote_addr`; no espera la IP dentro del JSON. Cuando pasan 4 segundos sin un heartbeat, un monitor del servicio cambia el código a 0 sin depender de nuevas peticiones.

### Reportes de estadísticas

La pestaña **Estadísticas** consulta `access_logs` por un rango inclusivo de fechas y permite agrupar por día, semana (lunes a domingo) o mes. Cada periodo se desglosa por procedencia: universidad externa, público en general o UAQ; para universidades se conserva el nombre de la institución y para UAQ se presenta la facultad o el tipo de usuario. El panel derecho representa la evolución de accesos por periodo y el desglose de procedencias. El reporte tabular se exporta a CSV y el panel gráfico se exporta como PNG compuesto, junto con cada una de las tres gráficas en PNG independiente.

### Gráficas de procedencia y exportación PDF

El panel de gráficas de **Estadísticas** se divide en dos pestañas:

- **Procedencia General**: agrega todos los accesos de las facultades y del personal interno en una sola categoría llamada `Universidad Autónoma de Querétaro`. Las universidades externas se mantienen separadas por institución y el público general aparece como otra categoría.
- **Procedencia Facultades**: muestra todas las facultades con accesos de alumnos internos UAQ. Las instituciones y facultades con actividad se muestran completas, sin un límite de categorías; las que tienen cero accesos se enumeran en bloques separados.
- El catálogo de ceros combina entidades de `internal_students`, `external_users` y el historial en `access_logs`, por lo que no depende de que hayan iniciado sesión durante el rango elegido.
- Las gráficas utilizan tema oscuro en la interfaz y fondo blanco en PDF. En la interfaz se desplazan según el número de categorías; no se descartan universidades, facultades ni periodos. El PDF usa hojas A4 horizontales con tres gráficas y el catálogo de ceros distribuidos en una cuadrícula por página, y divide los datos en bloques cuando es necesario. Todas las imágenes y tablas se limitan al área imprimible dentro de los márgenes.

El botón **Exportar PDF** permite marcar uno o varios periodos (día, semana y mes), confirmar la ruta y el nombre del archivo y decidir si se abre el documento al terminar. También permite elegir el tamaño de papel **A4** o **Carta**, en orientación horizontal. Cancelar el selector de destino conserva abierto el diálogo de opciones; cancelar el diálogo principal sí cancela la exportación. El PDF pagina las gráficas por bloques para mantener su escala dentro del área imprimible, incluye listas de instituciones y facultades sin accesos únicamente cuando existen, y dibuja las tablas a todo el ancho disponible respetando los márgenes. El detalle se agrupa por universidad y conserva el orden ascendente de fechas dentro de cada grupo.

La generación de PDF utiliza `QPdfWriter` y `QPainter` de Qt; no agrega dependencias de terceros.

### Desbloqueo administrativo atribuido a un alumno

Desde el panel de edición de **Alumnos Internos Registrados** y de **Usuarios Externos Registrados** de tipo **Público en general**, el administrador puede seleccionar un equipo configurado y asignarlo a la persona seleccionada. La petición inicia una sesión real en DesktopKiosk y muestra el nombre de esa persona en el panel flotante de sesión. Solo después de que el kiosco acepte la petición se guarda un acceso en `access_logs` y dos eventos de auditoría en `received_logins`: registro atribuido e inicio de sesión atribuido. Los eventos identifican la asignación como simulación administrativa para distinguirla de un registro/autenticación ejecutado directamente por la persona. El registro original no se vuelve a insertar.

Al borrar todas las PCs configuradas, se vacía `managed_kiosks` mediante SQLite y se eliminan de `kiosk_heartbeats` únicamente las IP asociadas a esos equipos. No se utiliza `kiosks.json` como lista activa.

### Datos de demostración de estadísticas

El script local `devtools/seed_fake_statistics.py` genera accesos y logs de peticiones de demostración para estudiantes externos, público en general, alumnos UAQ, docentes y administrativos. Los docentes y administrativos reciben una facultad y un número de empleado ficticio; no se insertan cuentas en las tablas de usuarios. El script toma las facultades y universidades de los catálogos de AppData cuando existen. Se ejecuta desde la raíz del repositorio con `python devtools/seed_fake_statistics.py`. Al repetirse, reemplaza únicamente sus propios registros, identificados por el prefijo `DEMO_STATS:`, y conserva los accesos y logs reales. El directorio `devtools` está excluido de PyInstaller y no forma parte del instalador de producción.

### `schema_migrations`

Registra migraciones de datos ya ejecutadas. Esto hace explícito y revisable el proceso de actualización de esquema.

## Cómo funciona el módulo

Todo el acceso SQL está centralizado en el archivo raíz `database.py`:

- `Database.initialize()`: crea tablas e índices y ejecuta la migración de JSON heredado.
- `Database.connection()`: abre una conexión por operación, activa claves foráneas y timeout de espera, confirma al terminar o revierte si hay una excepción, y siempre cierra la conexión.
- `list_...`: lee filas y las convierte en diccionarios para la interfaz.
- `add_...`: inserta datos mediante parámetros SQL (`?`), no concatenando texto de los formularios.
- `update_...` y `delete_...`: guardan o eliminan los registros seleccionados en las tablas de alumnos y usuarios.
- `record_access_log(...)`: añade un evento de acceso aceptado desde la API; `count_access_logs()` calcula los totales directamente en SQLite.
- `record_received_login(...)`: registra la auditoría de una solicitud de login o registro procesada por la API actual.
- `record_kiosk_heartbeat(...)` y `mark_stale_kiosks_offline(...)`: actualizan el estado de la PC y aplican el timeout de cuatro segundos.
- `update_kiosk_status_label(status_code, label)`: cambia la etiqueta visible de un estado existente sin cambiar su código.
- `find_registered_user(identifier)`: busca primero por email en ambas tablas de usuarios y después por expediente para alumnos internos; no busca por nombres.
- `count_received_logins()`: hace el conteo directamente en SQLite.

La interfaz usa módulos separados: `tabs/<pestaña>/build.py` construye widgets y emite señales; `tabs/<pestaña>/backend.py` conecta esas señales con la clase `Database`. Así se pueden probar las consultas sin iniciar la interfaz gráfica.

## Consultas de mantenimiento

La base de datos se puede estudiar con cualquier visor SQLite. Estas consultas muestran el tamaño de cada tabla:

```sql
SELECT 'internal_students' AS tabla, COUNT(*) AS total FROM internal_students
UNION ALL
SELECT 'external_users', COUNT(*) FROM external_users
UNION ALL
SELECT 'received_logins', COUNT(*) FROM received_logins
UNION ALL
SELECT 'kiosk_status_codes', COUNT(*) FROM kiosk_status_codes
UNION ALL
SELECT 'kiosk_heartbeats', COUNT(*) FROM kiosk_heartbeats;
```

Ver los últimos eventos recibidos:

```sql
SELECT received_at, kiosk_name, client_ip, identifier, user_type, action, result, message
FROM received_logins
ORDER BY id DESC
LIMIT 50;
```

La librería `sqlite3` forma parte de la biblioteca estándar de Python; no requiere instalar una dependencia adicional.
