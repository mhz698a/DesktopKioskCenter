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

## Sincronización de dos centros

El Centro puede ejecutarse como instalación independiente, nodo principal o réplica. El principal conserva la autoridad de escritura; la réplica mantiene una SQLite local y reenvía al principal las operaciones de modificación. Los archivos SQLite nunca se comparten directamente por red.

### Emparejamiento — `POST /api/v1/sync/pair`

El principal genera desde el diálogo **Sincronización** un PIN numérico de seis dígitos. Vence en cinco minutos, permite cinco intentos fallidos y solo se acepta una vez. La réplica primero comprueba `GET /ping` para validar que el servicio REST del principal sea alcanzable; solo entonces solicita el PIN y envía su `node_id` y su dirección LAN anunciada. El principal admite una única réplica emparejada.

El PIN solo autoriza el alta inicial. La clave HMAC no se deriva de esos seis dígitos: el principal genera una clave aleatoria independiente y la entrega a la réplica cuando acepta el emparejamiento.

### Diagnóstico de conectividad TCP 7085

El servidor REST escucha por defecto en `0.0.0.0:7085`, de modo que debe aceptar conexiones desde otras computadoras. Un timeout al abrir `http://IP-DEL-PRINCIPAL:7085/ping` ocurre antes de validar el PIN: revisa que el Centro principal esté abierto, que ambos equipos estén en la misma LAN y que el Firewall de Windows permita conexiones entrantes TCP en el puerto 7085.

En PowerShell **como administrador, en la computadora principal**, crea la regla de entrada:

~~~powershell
New-NetFirewallRule -DisplayName "DesktopKioskCenter TCP 7085" -Direction Inbound -Action Allow -Protocol TCP -LocalPort 7085 -RemoteAddress LocalSubnet -Profile Any
~~~

En la computadora réplica comprueba la ruta:

~~~powershell
Test-NetConnection 192.168.1.10 -Port 7085
~~~

`TcpTestSucceeded` debe ser `True`. También puedes abrir `http://192.168.1.10:7085/ping` en el navegador de la réplica; debe responder `{"status":"ok"}`. Sustituye la dirección de ejemplo por la IP real del principal.

~~~json
{
  "node_id": "UUID-DE-LA-REPLICA",
  "pairing_code": "123456",
  "peer_url": "http://192.168.1.11:7085"
}
~~~

La respuesta contiene `cluster_id`, `primary_node_id`, `shared_secret` y `epoch`. `shared_secret` es una clave aleatoria independiente, de alta entropía, que se guarda en AppData de ambos nodos y no vuelve a mostrarse en la interfaz.

### Estado local — `GET /api/v1/sync/status`

Devuelve el rol, identidad, secuencia local, secuencia aplicada, estado de bootstrap y si existe un emparejamiento. No expone el secreto de sincronización.

### Descargar cambios — `POST /api/v1/sync/pull`

Endpoint autenticado entre nodos. La réplica envía su cursor y solicita un snapshot inicial o los eventos posteriores:

~~~json
{
  "node_id": "UUID-DE-LA-REPLICA",
  "after_sequence": 1524,
  "bootstrap": false
}
~~~

El principal responde con un snapshot inicial o un lote ordenado de eventos y el estado temporal de los kioscos. La réplica aplica los eventos en orden dentro de una transacción SQLite y mantiene el cursor local.

### Ejecutar modificaciones en el principal — `POST /api/v1/sync/execute`

Endpoint autenticado y restringido a una lista permitida de métodos de escritura. La réplica lo utiliza para que la interfaz y la API local no escriban de manera independiente en su propia base.

Las peticiones de sincronización requieren encabezados HMAC con identidad del nodo, marca temporal, nonce y firma del cuerpo. Se rechazan nonces repetidos, peticiones fuera de la ventana temporal y nodos que no sean la réplica emparejada.

**Promoción manual durante una caída**

La réplica puede asumir la autoridad aunque la computadora principal esté apagada y no pueda arrancar. En **Sincronización** se habilita **Promover a principal temporal** únicamente después de que la sincronización inicial terminó, existe al menos una sincronización confirmada, el último contacto supera el umbral de desconexión y no hay eventos locales pendientes.

Antes de confirmar se muestra la hora de la última sincronización y la última secuencia aplicada. Los registros confirmados por el principal después de ese momento no están en la réplica y no pueden recuperarse si el disco del principal no está disponible. La promoción incrementa la generación de autoridad (`epoch`), convierte la réplica en principal y abre su base local a todas las escrituras: usuarios, catálogos, equipos, logs y estados de kioscos.

Después de promover, desde **Equipos > Enviar IP a todas las PCs** se distribuye el nuevo orden de centros. Cada kiosco guarda las IP principal/secundaria y `cluster_epoch` en `%APPDATA%\\DesktopKiosk\\settings.ini`. En cada llamada central envía `X-Center-Epoch`. Un centro que pertenece a una generación más antigua devuelve HTTP 409 con `error=center_epoch_stale`; DesktopKiosk solo ante esa respuesta específica intenta el siguiente centro. No repite una mutación ante un error HTTP normal.

**Reintegración del principal anterior**

La computadora anterior debe permanecer apagada o físicamente aislada de la red de kioscos hasta completar este procedimiento. En ella se abre **Sincronización > Reintegrar como réplica**, se indica la dirección del principal temporal y se confirma que está aislada. El programa verifica que el destino sea el nodo emparejado, pertenezca al mismo grupo y anuncie una generación superior. Antes de reemplazar datos crea un respaldo de SQLite `*.pre-rejoin-*.sqlite3`; después descarga y aplica un snapshot completo y configura la instalación anterior como réplica.

Al terminar, el antiguo principal vuelve a reenviar sus escrituras al principal temporal y recibe sus cambios. Se puede distribuir de nuevo la configuración de centros a los kioscos si cambió alguna dirección.

**Regresar la autoridad a la PC original (opcional)**

Si se desea que la PC 1 vuelva a ser principal, primero debe estar ya reintegrada como réplica y completamente sincronizada. Apaga o aísla la PC 2; después promueve manualmente la PC 1 desde su diálogo de sincronización. La PC 1 incrementará otra vez `epoch` y podrá distribuir su dirección como principal. Finalmente, en la PC 2 se ejecuta **Reintegrar como réplica** apuntando a la PC 1. La PC 2 verificará la nueva generación, guardará otro respaldo SQLite y descargará el snapshot actual. Así el sistema vuelve a la topología original sin hacer un cambio de autoridad mientras ambos centros están disponibles.

No se ejecuta failover ni retorno automático: con solo dos centros una pérdida de comunicación no permite distinguir con certeza entre un equipo apagado y una partición de red. La promoción manual exige mantener aislado el principal anterior hasta su reintegración para evitar dos autoridades de escritura simultáneas.

## Inicio de sesión — `POST /api/v1/auth-client-pc/login`

```json
{
  "action": "unlock_login",
  "data": {"usuario": "alumno@example.com", "contrasena": ".alumno@example.com"}
}
```

El campo `data.usuario` (o `data.identificador`) debe contener el correo electrónico del usuario; para alumnos internos también se permite el expediente como identificador alternativo. El servidor busca primero por email en todas las categorías de usuario, sin distinguir mayúsculas y minúsculas, y después por expediente. Los nombres no son identificadores de acceso. Si no existe, responde HTTP 401. Si existe, responde HTTP 200 con `unlocked: true`.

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

- Correo electrónico obligatorio, válido y único entre alumnos internos y usuarios externos; los duplicados devuelven HTTP 409.
- Expediente duplicado: HTTP 409, `unlocked: false`.
- Registro nuevo: HTTP 201, `unlocked: true` y `Registro de alumno completado con éxito.`.
- Nombres y apellidos admiten letras y espacios; expediente solo dígitos.

## Catálogos externos — `GET /api/v1/catalog/external-users`

El Centro publica las opciones administrables que utilizan los formularios de DesktopKiosk. La respuesta contiene `user_types` (cada tipo incluye `name` y `requires_university`) y `universities`. La opción **Administrar tipos y universidades**, dentro de Usuarios Externos Registrados, permite agregar, renombrar y eliminar ambos catálogos. Los cambios se guardan en la base SQLite de AppData; los kioscos consultan la API y reciben el catálogo vigente al abrir el formulario.

La bandera `requires_university` determina si el formulario debe pedir una universidad para ese tipo. No se permite eliminar tipos o universidades que todavía estén asociados a usuarios o al historial. Renombrar una opción actualiza los registros relacionados.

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
