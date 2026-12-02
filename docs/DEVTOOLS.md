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

## Olvidar la IP emparejada y sustituir el equipo

El botón **Olvidar IP y preparar PC2 nueva** simula la pérdida de la PC emparejada:

- Revoca la identidad y la clave compartida del vínculo anterior desde PC1.
- Conserva la SQLite, los registros locales y la outbox del centro que permanece.
- Archiva el perfil DevLab del equipo sustituido, sin borrarlo de inmediato.
- Crea una identidad limpia para la nueva PC2, inicia ambos procesos y genera un PIN nuevo.
- Al introducir el nuevo PIN, el equipo nuevo se vincula mediante el mismo flujo HTTP de producción.

El perfil archivado de la PC anterior permanece dentro de la carpeta Session-* hasta eliminar la sesión de laboratorio. En producción, **Olvidar centro emparejado** aparece cuando el otro centro no tiene contacto. Al confirmar, invalida la identidad y el secreto anteriores, conserva la base y los cambios pendientes del centro actual y genera un PIN nuevo. Los cambios que existan únicamente en el equipo perdido no pueden recuperarse desde el centro superviviente.

## Datos y aislamiento

Cada escenario se guarda en `%APPDATA%\DesktopKioskCenter\DevLab\Session-<fecha>-<id>\`, con un subdirectorio independiente para PC1 y PC2. El proceso hijo solo acepta rutas dentro de una carpeta Session-* de DevLab y no importa datos heredados desde el directorio de instalación.

**Eliminar escenario** detiene los procesos y elimina exclusivamente la sesión actual, incluidos los perfiles archivados. Los datos de producción y otras sesiones se conservan. **Generar datos de prueba (90 días)** crea eventos reales en la cola local para medir la sincronización.

## Alcance

El laboratorio ejercita procesos, Flask, HTTP, emparejamiento PIN, autenticación HMAC, SQLite, triggers, outbox/inbox y replicación bidireccional sobre dos interfaces IP locales. No valida Firewall de Windows, cableado, switches, pérdida física de red ni latencia entre dos computadoras reales. Antes de producción se requiere una prueba física en la LAN con ambas instalaciones y los kioscos.
