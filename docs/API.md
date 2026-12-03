# API REST de DesktopKioskCenter

## Ejecución

El servidor REST se inicia junto con la aplicación. Por defecto escucha en `0.0.0.0:7085`; configura `DESKTOPKIOSKCENTER_API_HOST` o `DESKTOPKIOSKCENTER_API_PORT` para cambiarlo.

Los clientes envían un heartbeat cada segundo a `POST /api/v1/health`:

```http
POST /api/v1/health
Content-Type: application/json
X-Kiosk-Name: PC-Recepcion

{
  "action": "heartbeat",
  "data": {
    "status": 2,
    "time_string": "00:00:01"
  }
}
```

`data.status` es un entero del catálogo SQLite: `0 = Sin conexión`, `1 = Disponible`, `2 = En uso`, `3 = Inactividad`. El cliente solo puede reportar `1`, `2` o `3`; el servidor asigna el estado `0` cuando deja de recibir heartbeats durante 4 segundos.

La IP del cliente no se envía en el JSON. El servidor usa la IP remota de la conexión HTTP para actualizar el estado de ese equipo. Cada heartbeat actualiza el registro de `kiosk_heartbeats`, incluido el estado, `time_string` y la última hora de recepción. Un monitor en segundo plano marca los heartbeats vencidos como `Sin conexión`, sin esperar otra petición.

Todas las rutas POST reciben JSON. Las respuestas de las rutas funcionales contienen `unlocked` y `message`.

## Sincronización bidireccional de dos centros

El Centro puede operar de forma independiente o emparejado con otro DesktopKioskCenter. Una instalación que inicia el grupo recibe internamente el rol `primary`; la que acepta la invitación recibe `replica`. Estos nombres describen el orden del emparejamiento y **no otorgan una autoridad exclusiva de escritura**. Una vez emparejados, ambos centros son escritores activos: cada uno registra directamente en su propia SQLite y continúa aceptando operaciones aunque el otro no esté disponible. Los archivos SQLite nunca se comparten directamente por red.

Cada escritura local genera un evento en la outbox mediante triggers de SQLite. Los dos centros ejecutan el mismo intercambio autenticado: cada nodo solicita al otro sus eventos posteriores a su cursor y entrega los eventos locales que el par todavía no ha confirmado.

### Emparejamiento — `POST /api/v1/sync/pair`

El centro que inicia el grupo genera desde **Administración de centros** un PIN numérico de seis dígitos. El PIN vence en cinco minutos, bloquea temporalmente después de cinco intentos fallidos y solo se acepta una vez. La otra PC comprueba primero `GET /ping`, solicita el PIN y envía su `node_id` y la dirección LAN anunciada:

~~~json
{
  "node_id": "UUID-DEL-EQUIPO-NUEVO",
  "pairing_code": "123456",
  "peer_url": "http://192.168.1.11:7085"
}
~~~

La respuesta contiene `cluster_id`, `primary_node_id`, `shared_secret` y un campo interno `epoch` de compatibilidad. Ese campo no convierte a un centro en autoridad única y no se usa para bloquear escrituras de los nodos emparejados. El servicio que acepta el PIN asocia la identidad del otro centro y registra la dirección anunciada. El grupo admite un solo par, es decir, dos centros en total.

El PIN únicamente autoriza el alta inicial. La clave HMAC es aleatoria, independiente del PIN y se usa para autenticar el tráfico entre las identidades emparejadas.

### Diagnóstico de conectividad TCP 7085

El servicio REST escucha por defecto en `0.0.0.0:7085`. Antes de validar el PIN, la PC nueva debe poder abrir `http://IP-DEL-CENTRO:7085/ping` y recibir `{"status":"ok"}`. Revisa que ambos equipos estén en la misma LAN y que Windows Firewall permita conexiones TCP entrantes al puerto 7085.

En PowerShell **como administrador, en la PC que recibirá conexiones**, crea la regla de entrada:

~~~powershell
New-NetFirewallRule -DisplayName "DesktopKioskCenter TCP 7085" -Direction Inbound -Action Allow -Protocol TCP -LocalPort 7085 -RemoteAddress LocalSubnet -Profile Any
~~~

En la otra PC comprueba la ruta:

~~~powershell
Test-NetConnection 192.168.1.10 -Port 7085
~~~

`TcpTestSucceeded` debe ser `True`. Sustituye la IP de ejemplo por la dirección real del centro que ya está configurado.

### Estado local — `GET /api/v1/sync/status`

Devuelve la identidad local, grupo, rol de emparejamiento, URL e identidad del par, estado de contacto, último contacto, último cursor aplicado, secuencia local más reciente, eventos pendientes, conflictos, estado del bootstrap y último error.

`peer_online` indica que el centro par ha contactado recientemente; no equivale por sí solo a que las colas estén vacías. Para considerar la sincronización al día, ambos lados deben haber confirmado sus eventos y no deben existir conflictos ni errores pendientes.

### Intercambio de eventos — `POST /api/v1/sync/pull`

Ambos centros usan este endpoint autenticado. Cada petición identifica el nodo solicitante, el cursor que ya aplicó y si requiere el bootstrap:

~~~json
{
  "node_id": "UUID-DEL-CENTRO-PAR",
  "after_sequence": 1524,
  "bootstrap": false
}
~~~

Cuando `bootstrap` es verdadero, el centro remoto entrega un snapshot y las versiones de registros existentes. En el intercambio habitual entrega un lote ordenado de eventos posteriores a `after_sequence`, además de los estados temporales de kioscos. El centro que envía registra el cursor confirmado del par; el receptor aplica eventos dentro de transacciones SQLite y actualiza su cursor.

Los eventos incluyen identificador único, entidad, operación, clave lógica, nodo de origen y reloj lógico. Las versiones se resuelven de forma determinista con el reloj lógico, el identificador de origen y el identificador del evento. Los eventos duplicados se reconocen por `event_id`.

### Compatibilidad — `POST /api/v1/sync/execute`

Este endpoint autenticado conserva la lista limitada de operaciones remotas del protocolo anterior. **No es el camino normal de escritura de los centros emparejados actuales**: las operaciones se confirman primero en la SQLite local y se replican mediante outbox/pull. No se debe usar para forzar una autoridad única ni como requisito para que una PC registre mientras el otro centro está desconectado.

### Configuración y administración de los centros

En una instalación nueva, **Administración de centros** permite configurar el primer centro del grupo o vincular el equipo a un centro existente. La PC nueva introduce la dirección IPv4 y el PIN de seis dígitos. El puerto del servicio es fijo (7085) y no se configura desde la interfaz.

Una vez emparejados, ambos nodos aceptan escrituras locales. El panel muestra el centro par, contacto, última sincronización, cambios pendientes y conflictos. Una pérdida de contacto no bloquea el registro local: los cambios quedan en la outbox hasta recuperar conectividad.

### Direcciones y conexión de los kioscos a ambos centros

Desde **Equipos > Enviar direcciones de los centros a todas las PCs** o desde el editor de un kiosco, el Centro distribuye su dirección LAN local como preferida y la del centro emparejado como alternativa. Esto se calcula desde la IP de la instalación actual y la URL del otro nodo; no depende de si el vínculo se inició como `primary` o `replica`.

El endpoint receptor está en DesktopKiosk, no en la API REST de este Centro:

`POST http://IP-DEL-KIOSCO:7085/api/kiosk/receive`

El cuerpo enviado por el Centro incluye:

~~~json
{
  "action": "receive",
  "data": {
    "primary_center_ip": "192.168.1.10",
    "secondary_center_ip": "192.168.1.11",
    "server_control_ip": "192.168.1.10",
    "cluster_epoch": 1
  }
}
~~~

En el contrato actual, `primary_center_ip` significa **IP preferida**, no autoridad. `server_control_ip` se mantiene como alias heredado para clientes anteriores. El cliente nuevo guarda `primary_center_ip` y `secondary_center_ip` en `%APPDATA%\\DesktopKiosk\\settings.ini` e ignora `cluster_epoch` para la autorización de escritura.

Para login y registro, el kiosco no vuelve a enviar un POST completo al Centro alternativo si perdió la respuesta después de transmitirlo: el primer Centro podría haber guardado el registro. El kiosco indica que el resultado no se confirmó y debe revisarse antes de reintentar manualmente. Los GET de catálogos y los heartbeats sí pueden continuar en el alternativo al ser operaciones repetibles. La guía completa de comportamiento está en el README y en la referencia REST de DesktopKiosk.

### Olvidar el centro emparejado y sustituir la PC

Cuando el otro centro no responde, aparece **Olvidar centro emparejado**. Al confirmar:

- Se revoca la identidad anterior y se reemplaza el secreto HMAC compartido.
- Se conserva la identidad y el grupo del centro que permanece, junto con su SQLite, datos locales, outbox, historial de versiones y conflictos.
- Se descarta el vínculo anterior y se genera un PIN de seis dígitos nuevo.
- La PC sustituta se vincula con la dirección del centro superviviente y el PIN nuevo.

La PC anterior deja de estar autorizada porque conserva el secreto antiguo y su identidad ya no coincide con el par registrado. Los eventos que existan únicamente en el equipo perdido no pueden recuperarse desde el centro superviviente.

No hay promoción de roles ni traspaso de autoridad entre centros: ambos son escritores activos y continúan registrando localmente durante una desconexión. DesktopKiosk sí puede cambiar automáticamente a la IP alternativa cuando la dirección preferida no responde de forma segura; esto es una reconexión del cliente, no una promoción ni una transferencia de autoridad. Después de un reemplazo, la nueva PC recibe el snapshot y los cambios disponibles en el centro superviviente.

## Inicio de sesión — `POST /api/v1/auth-client-pc/login`

```json
{
  "action": "unlock_login",
  "data": {"usuario": "alumno@example.com", "contrasena": ".alumno@example.com"}
}
```

El campo `data.usuario` (o `data.identificador`) puede contener el correo electrónico, el expediente de un alumno interno o el número de empleado de un docente/administrativo. El servidor busca primero por email en todas las categorías de usuario, sin distinguir mayúsculas y minúsculas, y después por expediente o número de empleado. Los nombres no son identificadores de acceso. Si no existe, responde HTTP 401. Si existe, responde HTTP 200 con `unlocked: true`.

**Limitación importante:** los payloads de registro de esta especificación no contienen contraseña y SQLite no almacena credenciales. Actualmente la ruta comprueba que el usuario esté registrado y exige que el campo `contrasena` esté presente, pero no verifica que su valor sea correcto. Para utilizar el endpoint como autenticación segura, se necesita definir cómo registrar/verificar credenciales y almacenar hashes de contraseña. La contraseña nunca se incluye en logs.

## Registro de alumno — `POST /api/v1/users/register/alumno`

```json
{
  "action": "registro_alumno",
  "data": {
    "nombres": "Example Example",
    "apellidos": "Example Prueba",
    "email": "alumno@example.com",
    "facultad": "Facultad de Filosofía",
    "expediente": "123456"
  }
}
```

- Correo electrónico obligatorio, válido y único entre alumnos internos y usuarios externos; puede ser institucional o personal y no se valida un dominio UAQ. Los duplicados devuelven HTTP 409.
- Expediente duplicado: HTTP 409, `unlocked: false`.
- Registro nuevo: HTTP 201, `unlocked: true` y `Registro de alumno completado con éxito.`.
- Nombres y apellidos admiten letras y espacios; expediente solo dígitos.

## Catálogo de facultades — `GET /api/v1/catalog/faculties`

Devuelve el catálogo compartido de facultades para los formularios de alumnos, docentes y administrativos:

~~~json
{
  "faculties": [
    "Facultad de Ingeniería",
    "Facultad de Filosofía"
  ]
}
~~~

El cliente consulta este endpoint para cargar las opciones vigentes; no requiere reinstalar DesktopKiosk cuando se actualiza el catálogo del Centro.

## Catálogos externos — `GET /api/v1/catalog/external-users`

El Centro publica las opciones administrables que utilizan los formularios de DesktopKiosk. La respuesta contiene `user_types` (cada tipo incluye `name` y `requires_university`) y `universities`. La opción **Administrar tipos y universidades**, dentro de Usuarios Externos Registrados, permite agregar, renombrar y eliminar ambos catálogos. Los cambios se guardan en la base SQLite de AppData; los kioscos consultan la API y reciben el catálogo vigente al abrir el formulario.

La bandera `requires_university` determina si el formulario debe pedir una universidad para ese tipo. No se permite eliminar tipos o universidades que todavía estén asociados a usuarios o al historial. Renombrar una opción actualiza los registros relacionados.

## Registro de personal — `POST /api/v1/users/register/personal`

Registra docentes y administrativos con un número de empleado institucional:

~~~json
{
  "action": "registro_personal",
  "data": {
    "nombres": "Ejemplo",
    "apellidos": "Prueba",
    "email": "docente@example.com",
    "tipo-personal": "Docente",
    "facultad-personal": "Facultad de Ingeniería",
    "numero-empleado": "123456"
  }
}
~~~

Los campos de nombre, apellidos, correo, tipo de personal, facultad y número de empleado son obligatorios. Para docentes y administrativos, el correo puede ser institucional o personal; no se valida un dominio UAQ. El número de empleado solo admite dígitos y es único; también se comprueba que no coincida con el expediente de un alumno. El correo debe tener formato válido y ser único entre todas las categorías de usuario. Los tipos aceptados son **Docente** y **Administrativo**. Los duplicados responden HTTP 409; un registro válido responde HTTP 201.

## Registro externo — `POST /api/v1/users/register/externo`

Estudiante externo:

```json
{
  "action": "registro_externo",
  "data": {
    "nombres": "Ejemplo Example",
    "apellidos": "Prueba Testing",
    "email": "estudiante@example.com",
    "tipo-usuario": "estudiante",
    "universidad-ext": "Universidad Tecnológica de Querétaro (UTEQ)"
  }
}
```

Público en general:

```json
{
  "action": "registro_externo",
  "data": {
    "nombres": "Ejemplo",
    "apellidos": "Prueba",
    "email": "emailtest@example.com",
    "tipo-usuario": "Público en general"
  }
}
```

El campo `tipo-usuario` debe coincidir con un tipo configurado en el catálogo central. Se conservan los alias anteriores para estudiante, trabajador interno y público en general; los tipos agregados desde DesktopKioskCenter se envían con su nombre completo. **Email es obligatorio para todos los tipos de usuario externos**, debe tener formato válido y no puede estar registrado previamente en otra categoría. La universidad se exige únicamente cuando el tipo seleccionado tiene `requires_university: true`; los tipos que no la requieren guardan ese campo vacío.

- Registro duplicado: HTTP 409, `unlocked: false` y el mensaje indicado.
- Registro nuevo: HTTP 201, `unlocked: true` y `Registro de usuario completado con éxito.`.

## Logs

Las peticiones recibidas se guardan en `received_logins`, sin registrar contraseñas. Los accesos y registros permitidos se guardan en `access_logs`. La cabecera opcional `X-Kiosk-Name` identifica el kiosco en los logs; de lo contrario se usa `Cliente API`.

Las solicitudes con acción incorrecta o campos inválidos reciben HTTP 400. El servicio escucha en todas las interfaces por defecto; restringe el puerto con el firewall de Windows a las redes de clientes autorizados.


## Control de energía de equipos cliente

DesktopKioskCenter envía las operaciones de apagado o reinicio directamente a cada DesktopKiosk configurado, no a este servidor REST central. Cada equipo recibe un `POST /api/kiosk/pc-control` con el token Bearer del kiosco y uno de estos cuerpos:

~~~json
{ "action": "shutdown-pc" }
~~~

~~~json
{ "action": "restart-pc" }
~~~

Los botones de apagado/reinicio individual o masivo muestran una confirmación antes de enviar la solicitud. El endpoint responde por equipo; los resultados masivos muestran un resumen con las solicitudes aceptadas y las que fallaron. Los comandos solo se completan si la cuenta de Windows que ejecuta DesktopKiosk posee el privilegio de apagado/reinicio requerido.
