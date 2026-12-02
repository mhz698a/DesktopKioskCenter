# DesktopKioskCenter DevTools

DevTools ejecuta dos procesos independientes de DesktopKioskCenter en una sola computadora. Cada instancia tiene su propia identidad, SQLite, configuración, logs y dirección IP de loopback. El laboratorio utiliza el puerto fijo **7085**, igual que producción, pero sus direcciones están restringidas a `127.0.0.0/8`; no acepta IPs de la LAN ni puede apuntar a centros reales.

## Requisitos y ejecución

Instala las dependencias con `python -m pip install -r requirements.txt`. Desde la raíz del repositorio ejecuta `run_devtools.bat` o `python -m devtools.lab_launcher`.

Antes de iniciar el laboratorio, cierra la instalación normal de DesktopKioskCenter y cualquier otro DevTools que esté usando el puerto TCP 7085 en esta misma computadora. El servidor normal escucha en todas las interfaces y no puede compartir ese puerto con las dos instancias aisladas.

En el panel introduce las IP de PC1 y PC2. Los valores iniciales son `127.0.0.10` y `127.0.0.11`; puedes usar otras IP loopback distintas, excepto las direcciones internas reservadas para los servicios del laboratorio. DevTools valida que ambas sean IPv4 de loopback, diferentes entre sí y no reservadas.

## Prueba de emparejamiento por IP y PIN

1. Pulsa **Iniciar centros sin emparejar**. Los dos procesos se abren en el puerto 7085 detrás de proxies locales independientes. PC1 se prepara como centro inicial y genera un PIN de un solo uso.
2. Pulsa **Comprobar IPs**. DevTools consulta `/ping` en cada IP y distingue las direcciones que responden de las que no se detectan.
3. Escribe el PIN generado por PC1 y pulsa **Emparejar PC2 con PC1**. La operación utiliza el mismo preflight, endpoint HTTP, PIN de seis dígitos, identidad de nodo, secreto HMAC y configuración persistente que la aplicación real. DevTools comprueba que ambos centros guardaron la identidad de su par.
4. Los procesos quedan emparejados y sincronizan por los proxies de ambas IP. El dashboard muestra conexión, secuencias, pendientes, conflictos y comparación de las filas completas de las tablas replicadas.
5. **Simular corte de red** bloquea ambas direcciones del proxy; **Restablecer red** las vuelve a habilitar.

Para verificar la operación activo-activo, usa **Probar escritura bidireccional con el otro centro apagado**. La prueba detiene PC2 y registra desde PC1; después espera la sincronización y convergencia. A continuación detiene PC1 y registra desde PC2, y comprueba la recuperación en sentido inverso. No se aprueba si las tablas difieren, quedan eventos pendientes, existen conflictos o no se confirman ambos cursores.

## Simular clientes DesktopKiosk reales

La sección **Clientes simulados · DesktopKiosk real** permite ejecutar el ejecutable Windows de DesktopKiosk dentro del escenario de dos centros. No utiliza una imitación HTTP: inicia el proceso C++ real, su servidor HTTP local, WebView2 y la interfaz incluida en el ejecutable.

### Preparación

1. Ejecuta DevTools en Windows.
2. Inicia PC1 y PC2 y completa el emparejamiento con PIN. Ambos centros deben estar activos y vinculados.
3. Compila DesktopKiosk para la misma arquitectura del Windows de pruebas y selecciona su archivo `DesktopKiosk.exe` con **Examinar**.
4. Selecciona uno o dos clientes y pulsa **Iniciar clientes seleccionados**.

DevTools reserva estas direcciones loopback y el puerto TCP 7085:

| Proceso | IP local | Puerto |
|---|---:|---:|
| DesktopKiosk Cliente 1 | `127.0.0.12` | `7085` |
| DesktopKiosk Cliente 2 | `127.0.0.13` | `7085` |

Las direcciones de los centros continúan siendo `127.0.0.10` y `127.0.0.11`. Cada cliente recibe en su `settings.ini` la IP preferida del centro que inició el vínculo y la IP alternativa del otro centro. El laboratorio espera a que `/ping` confirme que WebView2 ya terminó de cargar; que el puerto esté abierto no basta para declarar el cliente listo.

### Ventanas y control

Cada cliente aparece en una ventana redimensionable identificada como **DesktopKiosk - DevTools Cliente N**. Se pueden abrir ambas ventanas simultáneamente. Desde el panel se puede consultar el estado del proceso, la carga de WebView2 y el último heartbeat recibido por PC1 y PC2.

Los controles permiten detener todos los clientes, detener uno o reiniciar una instancia individual. Un reinicio conserva su perfil y su `settings.ini`; no crea una identidad nueva.

### Aislamiento de datos

Los perfiles de clientes viven dentro de la misma sesión aislada de los centros:

`%APPDATA%\DesktopKioskCenter\DevLab\Session-<id>\Clients\Client-1\`

`%APPDATA%\DesktopKioskCenter\DevLab\Session-<id>\Clients\Client-2\`

Dentro de cada carpeta se separan `AppData\Roaming`, `AppData\Local` y `Temp`. Por ello, `settings.ini`, el token local de API y el perfil de WebView2 no se mezclan entre instancias ni con el perfil de usuario de producción. La identidad simulada y sus heartbeats se registran con las IP `.12` y `.13` únicamente en las bases SQLite de la sesión DevLab.

El Centro acepta el encabezado `X-DevTools-Client-IP` solo cuando su proceso fue iniciado con `DESKTOPKIOSKCENTER_DEVTOOLS=1`, y únicamente si contiene una IPv4 de loopback. En ejecución normal se ignora ese encabezado y se usa la IP TCP real. DesktopKiosk también verifica que el perfil, la instancia y la IP correspondan a una carpeta `Session-*` del laboratorio antes de activar su modo visual.

### Protecciones del modo de pruebas

- La ventana del kiosco es redimensionable y no bloquea los atajos de teclado.
- Cada proceso utiliza un mutex independiente y una carpeta WebView2 temporal diferente.
- Las solicitudes de apagado o reinicio de Windows se rechazan en el servidor HTTP de DevTools con HTTP 403.
- El modo no permite configurar IP de clientes fuera de las direcciones loopback reservadas.
- El cliente sigue usando las mismas rutas REST de producción para login, catálogos y heartbeats.

**Eliminar escenario** detiene también los clientes y borra exclusivamente la carpeta `Session-*` actual. No elimina ni modifica el ejecutable seleccionado ni la instalación normal de DesktopKiosk.

### Alcance de la simulación

Este laboratorio valida la ejecución real del cliente, sus ventanas, el servidor local, la carga de WebView2, el direccionamiento preferido/alternativo y los heartbeats que recibe cada centro. También permite revisar los registros y la sincronización de datos de prueba en las dos bases SQLite aisladas.

No reproduce el Firewall de Windows, switches, cableado ni latencia de una LAN física. La prueba final de conectividad entre computadoras reales sigue siendo necesaria antes de desplegar producción.

## Datos y aislamiento

Cada escenario se guarda en `%APPDATA%\DesktopKioskCenter\DevLab\Session-<fecha>-<id>\`, con un subdirectorio independiente para PC1 y PC2. El proceso hijo solo acepta rutas dentro de una carpeta Session-* de DevLab y no importa datos heredados desde el directorio de instalación.

**Eliminar escenario** detiene los procesos y elimina exclusivamente la sesión actual, incluidos los perfiles archivados. Los datos de producción y otras sesiones se conservan. **Generar datos de prueba (90 días)** crea eventos reales en la cola local para medir la sincronización.

## Alcance

El laboratorio ejercita procesos, Flask, HTTP, emparejamiento PIN, autenticación HMAC, SQLite, triggers, outbox/inbox y replicación bidireccional sobre dos interfaces IP locales. No valida Firewall de Windows, cableado, switches, pérdida física de red ni latencia entre dos computadoras reales. Antes de producción se requiere una prueba física en la LAN con ambas instalaciones y los kioscos.
