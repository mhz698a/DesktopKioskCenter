# DesktopKioskCenter DevTools

DevTools inicia dos procesos independientes de DesktopKioskCenter en una sola computadora. Cada proceso tiene su propio perfil, SQLite, archivo de sincronización, logs e identidad de nodo.

## Requisitos y ejecución

Instala las dependencias con `python -m pip install -r requirements.txt`. Desde la raíz del repositorio ejecuta `run_devtools.bat` o `python -m devtools.lab_launcher`.

Se abrirá el panel DevTools y, al iniciar el escenario, dos ventanas identificadas como PC1 y PC2. Cada tarjeta permite iniciar, detener y reiniciar el proceso de ese centro. Los puertos se asignan dinámicamente y los servicios se enlazan exclusivamente a 127.0.0.1. El puerto de producción 7085 y el AppData normal no se modifican. El botón de sincronización de las ventanas PC1/PC2 queda deshabilitado: los roles y las direcciones se administran desde DevTools para evitar apuntar por accidente a un centro de producción.

## Datos y aislamiento

Cada escenario se guarda en `%APPDATA%\DesktopKioskCenter\DevLab\Session-<fecha>-<id>\`, con un subdirectorio independiente para PC1 y PC2. Cada perfil contiene su propio `desktopkioskcenter.sqlite3`, `sync_config.json` y `desktopkioskcenter.log`.

El proceso hijo solo acepta rutas dentro de una carpeta Session-* de DevLab. También evita importar datos JSON heredados desde el directorio de instalación. El botón Eliminar escenario detiene ambos procesos y elimina exclusivamente la sesión actual; los demás escenarios y los datos de producción se conservan.

## Pruebas

Usa las ventanas PC1 y PC2 como dos centros distintos. Puedes crear o editar alumnos, personal, usuarios externos, catálogos y equipos desde cualquiera de las interfaces. El panel compara el contenido completo de las tablas definidas en SYNC_TABLES y de la tabla de heartbeats, no solo sus cantidades. El botón **Probar registro con PC2 apagada y reconexión** detiene la réplica, registra un alumno por el endpoint real del principal, comprueba el outbox y vuelve a iniciar PC2; la acción solo se considera aprobada cuando el registro aparece en la base de PC2, las tablas coinciden y el principal confirma el ACK. El botón Generar datos de prueba (90 días) crea registros de acceso y peticiones de demostración en el principal activo; estos producen eventos reales en el outbox y permiten medir la replicación de un lote grande. Los registros llevan el prefijo DEMO_STATS y se reemplazan al volver a generar la muestra.

- Simular corte de red bloquea el tráfico HTTP entre la réplica y el principal a través de un proxy local.
- Restablecer red habilita de nuevo el enlace. La réplica debe recuperar los eventos pendientes.
- Promover réplica detiene el principal, espera el periodo de desconexión exigido por la lógica de failover y llama al método real de promoción. No continúa si las tablas replicables no coinciden.
- Reintegrar antiguo principal descarga un snapshot del nuevo principal, crea el respaldo SQLite previsto por la rutina de reintegración y vuelve a abrir el centro anterior como réplica.
- Detener ambos centros cierra los procesos sin borrar la sesión. Al iniciar de nuevo se reutilizan sus bases y configuraciones.

## Alcance

Esta prueba ejercita los procesos reales, Flask, HTTP, emparejamiento PIN, HMAC, SQLite, triggers, outbox/inbox, snapshots, promoción y reintegración. El proxy simula una interrupción lógica entre nodos; no prueba reglas físicas del Firewall de Windows, cableado, switches, fallas de hardware ni latencia de dos computadoras reales. Antes de producción sigue siendo necesaria una prueba entre centros y kioscos en la LAN.
