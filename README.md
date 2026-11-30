# DesktopKioskCenter

Aplicación de escritorio PyQt6 para administrar clientes DesktopKiosk. La interfaz está organizada por pestañas; la persistencia de usuarios usa SQLite y la configuración de equipos usa JSON en AppData.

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

- `kiosks.json`: equipos, host/IP y puerto.
- `desktopkioskcenter.sqlite3`: alumnos internos, usuarios externos/público general y logs de peticiones/accesos.

La nueva versión importa, en su primer inicio, los registros heredados de `internal_students.json` y `external_users.json` si existen junto al programa. Los archivos antiguos no se eliminan automáticamente.

La estructura de tablas, la migración, las consultas de ejemplo y las instrucciones de mantenimiento están documentadas en [docs/DATABASE.md](docs/DATABASE.md). El acceso a SQLite se encuentra centralizado en `database.py`; los módulos `tabs/*/build.py` presentan widgets y los módulos `tabs/*/backend.py` conectan la interfaz con la base de datos.

## Pestañas

- **Equipos**: administra los kioscos y muestra su estado mediante heartbeats; la tabla se actualiza cada segundo.
- **Alumnos Internos Registrados**: guarda nombres, apellidos, correo electrónico, facultad y expediente. El correo debe ser único entre todos los usuarios.
- **Usuarios Externos Registrados**: guarda nombres, apellidos, email, tipo de usuario y, cuando corresponda, universidad.
- **Logs de peticiones**: consulta solicitudes REST recibidas y permite contar totales por tipo y resultado.
- **Logs de accesos**: consulta accesos permitidos y permite contar totales por tipo de usuario y equipo.

## API REST

- `POST /api/v1/auth-client-pc/login`
- `POST /api/v1/users/register/alumno`
- `POST /api/v1/users/register/externo`
- `POST /api/v1/health` (heartbeat de cada cliente, cada segundo)

El inicio de sesión se realiza por correo electrónico; para alumnos internos también se admite el expediente. Los nombres no se usan como identificador. El correo es obligatorio al registrar cualquier tipo de usuario y debe ser único en toda la base de datos.

La API se inicia junto con la interfaz, por defecto en el puerto TCP 7085. El puerto se puede cambiar con `DESKTOPKIOSKCENTER_API_PORT`. Los heartbeats se guardan en SQLite; después de cuatro segundos sin recibir uno, el equipo queda como `Sin conexión`. Consulta [docs/API.md](docs/API.md) para el contrato.

## Seguridad y alcance

El token común de los clientes sigue siendo `UAQinformatizacion7085`. Al tratarse de un valor compartido e incluido en los ejecutables, no debe considerarse un secreto fuerte; limita el acceso al puerto del cliente mediante el firewall y una red administrativa autorizada.

La API REST ya se ejecuta junto con la interfaz. El endpoint de inicio de sesión comprueba el registro, pero todavía no verifica contraseñas: el contrato de registro no incluye credenciales. Consulta [docs/API.md](docs/API.md) antes de habilitarla en una red compartida.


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

## DevTools de sincronización

La herramienta para ejecutar dos centros aislados en una PC está descrita en [docs/DEVTOOLS.md](docs/DEVTOOLS.md). Se inicia con `run_devtools.bat` o `python -m devtools.lab_launcher`.
