# DesktopKioskCenter

Aplicación de escritorio PyQt6 para administrar clientes DesktopKiosk. La interfaz está organizada por pestañas y utiliza SQLite como fuente persistente para usuarios, catálogos, kioscos administrados, heartbeats y registros. Puede emparejarse con un segundo DesktopKioskCenter en modo activo-activo.

## Ejecución

Instala las dependencias del proyecto:

```bash
python -m venv .venv
```

Windows:

```powershell
.venv\Scripts\activate
pip install -r requirements.txt
python main.py
```

## Compilación para Windows (onedir)

Desde la raíz del repositorio, en PowerShell:

```powershell
python -m pip install -r requirements.txt
python -m pip install pyinstaller pillow
python -m PyInstaller --noconfirm --clean main.spec
```

El paquete queda en `dist\DesktopKioskCenter\`. Copia la carpeta completa a `C:\Program Files\DesktopKioskCenter`; no copies únicamente el `.exe`, porque las bibliotecas y los recursos de ejecución se distribuyen en `_internal`. `main.spec` incrusta el icono en el ejecutable y también incluye `icon.png` para el icono de la ventana.

La configuración y la base de datos se guardan en `%APPDATA%\DesktopKioskCenter`, por lo que la aplicación no necesita escribir dentro de `Program Files`.

## Datos persistentes

En Windows, la configuración y la base de datos viven en:

```text
%APPDATA%\DesktopKioskCenter\
```

- `desktopkioskcenter.sqlite3`: alumnos, personal, usuarios externos, catálogos, configuración de kioscos (`managed_kiosks`), heartbeats y logs.
- `sync_config.json`: identidad del centro, grupo, rol inicial de emparejamiento, dirección e identidad del par y parámetros de sincronización.
- `kiosks.json`: archivo heredado que puede importarse como respaldo; ya no es la fuente activa de la lista de equipos.

La nueva versión importa, en su primer inicio, los registros heredados de `internal_students.json` y `external_users.json` si existen junto al programa. Los archivos antiguos no se eliminan automáticamente.

La estructura de tablas, la migración, las consultas de ejemplo y las instrucciones de mantenimiento están documentadas en [docs/DATABASE.md](docs/DATABASE.md). El acceso a SQLite se encuentra centralizado en `database.py`; los módulos `tabs/*/build.py` presentan widgets y los módulos `tabs/*/backend.py` conectan la interfaz con la base de datos.

## Pestañas

- **Equipos**: administra los kioscos y muestra su estado mediante heartbeats; la tabla se actualiza cada segundo.
- **Alumnos Internos Registrados**: guarda nombres, apellidos, correo institucional o personal, facultad y expediente. El correo y el expediente deben ser únicos.
- **Docentes y administrativos registrados**: guarda tipo de personal, nombres, apellidos, correo institucional o personal, facultad y número de empleado.
- **Usuarios Externos Registrados**: guarda nombres, apellidos, email, tipo de usuario y, cuando corresponda, universidad.
- **Logs de peticiones**: consulta solicitudes REST recibidas y permite contar totales por tipo y resultado.
- **Logs de accesos**: consulta accesos permitidos y permite contar totales por tipo de usuario y equipo.
- **Estadísticas**: genera reportes por rango de fechas y agrupamiento diario, semanal o mensual.

El procedimiento de operación de estas pestañas, el alta de equipos y la recuperación ante desconexiones está descrito en el [Manual de operación](docs/MANUAL_OPERACION.md).

## Dos centros en modo activo-activo

DesktopKioskCenter puede trabajar solo o emparejado con otro centro. El emparejamiento inicial se realiza desde **Administración de centros** con la IP del equipo existente y un PIN de seis dígitos de un solo uso, con vencimiento. El secreto HMAC que protege la sincronización se genera de forma independiente al PIN.

Una vez emparejados:

- Cada centro conserva su propia base SQLite y acepta registros localmente aunque el otro esté apagado o desconectado.
- Cada escritura local se agrega al diario de eventos y se intercambia en ambos sentidos al recuperar conexión.
- Los eventos repetidos se reconocen por su identificador; las versiones lógicas permiten reconciliar modificaciones concurrentes.
- Los conflictos de unicidad se conservan para revisión. El emparejamiento inicial combina el snapshot recibido con los datos existentes; no borra la SQLite local.
- Los términos internos `primary` y `replica` solo describen quién inició el vínculo; ambos centros pueden escribir.

Si el Centro emparejado deja de estar disponible, **Olvidar centro emparejado** revoca la identidad anterior y genera un PIN nuevo. Se conserva la SQLite y la outbox del equipo que permanece. La PC sustituta se vincula con la IP del centro superviviente y el nuevo PIN. Los cambios que solo existían en el equipo perdido no se pueden recuperar desde el superviviente.

Para revisar conectividad, pendientes y conflictos consulta [docs/API.md](docs/API.md) y [docs/DATABASE.md](docs/DATABASE.md). DevTools permite simular dos procesos de loopback en una sola PC, pero no sustituye la prueba física en la LAN descrita en [docs/DEVTOOLS.md](docs/DEVTOOLS.md).

## Direcciones que reciben los kioscos

Desde **Equipos > Enviar direcciones de los centros a todas las PCs**, cada Centro distribuye su propia IP como **preferida** y la IP del centro emparejado como **alternativa**. Esta prioridad es de conexión del kiosco, no de autoridad de escritura. El cliente actualizado no realiza promociones y conserva `server_control_ip` como clave heredada para versiones anteriores.

## API REST

- `POST /api/v1/auth-client-pc/login`
- `POST /api/v1/users/register/alumno`
- `POST /api/v1/users/register/personal` (docentes y administrativos)
- `POST /api/v1/users/register/externo`
- `GET /api/v1/catalog/faculties`
- `GET /api/v1/catalog/external-users`
- `POST /api/v1/health` (heartbeat de cada cliente, cada segundo)
- `POST /api/v1/sync/pair`, `POST /api/v1/sync/pull` y `GET /api/v1/sync/status` (sincronización entre los dos centros)

El inicio de sesión identifica al usuario mediante correo electrónico, expediente de alumno o número de empleado de personal. Para alumnos y personal UAQ, el correo de registro puede ser institucional o personal; no se exige un dominio UAQ. El kiosco comprueba el formato de contraseña establecido para la instalación antes de enviar la solicitud; la API central comprueba que el identificador corresponda a un registro. Los nombres no se usan como identificador y el correo es obligatorio y único para todos los tipos de usuario.

La API se inicia junto con la interfaz, por defecto en el puerto TCP 7085. El puerto se puede cambiar con `DESKTOPKIOSKCENTER_API_PORT`. Los heartbeats se guardan en SQLite; después de cuatro segundos sin recibir uno, el equipo queda como `Sin conexión`. Consulta [docs/API.md](docs/API.md) para el contrato.

## Seguridad y alcance

El token común de los clientes sigue siendo `UAQinformatizacion7085`. Al tratarse de un valor compartido e incluido en los ejecutables, no debe considerarse un secreto fuerte; limita el acceso al puerto del cliente mediante el firewall y una red administrativa autorizada.

Los centros registran y validan identificadores de usuarios; no administran contraseñas personales independientes. La regla de contraseña que presenta el kiosco es el punto seguido del identificador. Consulta [docs/API.md](docs/API.md) antes de habilitar el servicio en una red compartida.

## Manuales y documentación

- [Manual de operación](docs/MANUAL_OPERACION.md) para el personal que administra los centros y kioscos.
- [API y sincronización](docs/API.md).
- [Estructura de la base de datos](docs/DATABASE.md).
- [DevTools de sincronización](docs/DEVTOOLS.md).

## Crear el instalador desde GitHub Actions

El flujo **Python checks** compila la aplicación para Windows con PyInstaller,
genera el instalador con Inno Setup y publica el archivo
`DesktopKioskCenter-Installer` como artefacto descargable.

- Al abrir una pull request, el flujo se ejecuta automáticamente. En la ejecución
  de GitHub Actions descarga el artefacto `DesktopKioskCenter-Installer`.
- Después de integrar los cambios, también se puede iniciar manualmente desde
  **Actions → Python checks → Run workflow**, seleccionando la rama que se desea
  compilar.
- GitHub entrega el artefacto como ZIP. Dentro está
  `Installer_DesktopKioskCenter.exe`, que es el instalador de Windows.

El artefacto de Actions se conserva durante 14 días. La instalación requiere
permisos de administrador porque configura el certificado y la regla de firewall.


## Manual de usuario

Consulta el [Manual de usuario de DesktopKioskCenter](docs/Manual_de_usuario_DesktopKioskCenter.md) para los procedimientos de operación y administración del centro.


El [laboratorio DevTools](docs/DEVTOOLS.md) también puede iniciar uno o dos procesos DesktopKiosk reales con perfiles AppData/WebView2 aislados para probar su integración con los dos centros.
