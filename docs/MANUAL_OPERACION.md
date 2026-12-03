# Manual de operación — DesktopKioskCenter

## 1. Propósito

DesktopKioskCenter es la aplicación de administración de los kioscos DesktopKiosk. Desde ella se registran los equipos, se administran los usuarios y catálogos, se consultan las peticiones y accesos, y se supervisa la sincronización con un segundo centro.

## 2. Inicio y requisitos de operación

1. Abre DesktopKioskCenter en cada computadora que funcionará como centro.
2. Conecta ambos centros y los kioscos a la red local correspondiente.
3. Comprueba la etiqueta **IP del servidor** que aparece en la parte superior de la ventana. Esa es la dirección IPv4 que los kioscos deben poder alcanzar.
4. La comunicación entre los centros y los kioscos utiliza el puerto TCP **7085**. La instalación de Windows prepara la regla de firewall; no cambies el puerto en los kioscos.

Los datos de cada instalación se guardan localmente en `%APPDATA%\DesktopKioskCenter`. Cada centro tiene su propia base SQLite. No coloques la base de datos en una carpeta compartida ni copies la base o `sync_config.json` de un centro al otro.

## 3. Vincular dos centros

El modo de operación es **activo-activo**: después de vincularse, ambos centros pueden registrar y modificar información en su propia base local aunque el otro centro esté desconectado. Los cambios se intercambian automáticamente cuando vuelve la conexión. No es necesario promover un centro ni cambiarlo manualmente entre principal y réplica.

### Preparar el primer centro

1. En la computadora que ya contiene la información inicial, abre la pestaña **Equipos**.
2. Pulsa **Sincronización**.
3. En **Administración de centros**, pulsa **Configurar este centro**.
4. Selecciona **Este equipo iniciará el emparejamiento**.
5. La ventana mostrará la dirección IP de este centro y un PIN de seis dígitos.

Comparte la IP y el PIN únicamente con el operador de la segunda computadora. El PIN es de un solo uso y vence en **cinco minutos**.

### Vincular el segundo centro

1. Abre DesktopKioskCenter en la segunda computadora.
2. Entra en **Equipos > Sincronización** y pulsa **Configurar este centro**.
3. Selecciona **Vincular este equipo con un centro existente**.
4. Escribe la dirección IPv4 del primer centro, sin anteponer `http://` ni agregar el puerto.
5. Escribe el PIN de seis dígitos que muestra el primer centro.
6. Espera el mensaje de confirmación y la sincronización inicial.

La instalación que se va a vincular debe estar preparada para recibir la copia inicial y no contener usuarios, historial o catálogos operativos propios que impidan el bootstrap. Si la aplicación indica que ya contiene datos y rechaza la vinculación, detente: no borres archivos ni bases manualmente para forzarla.

### Comprobar el estado

En **Administración de centros** se muestran el estado local, el centro emparejado, la conexión, la sincronización, el último contacto y las incidencias.

| Estado mostrado | Significado |
| --- | --- |
| **Conectado** | El centro emparejado responde. |
| **Sin contacto** | No se puede contactar al otro centro en este momento. |
| **Sincronización inicial en curso** | La primera integración de información todavía no termina. |
| **Al día** | La conexión está disponible y no hay cambios pendientes. |
| **N cambios pendientes** | Los cambios ya están guardados localmente y esperan confirmación/intercambio con el otro centro. |
| **N conflictos por revisar** | Se detectaron cambios incompatibles con restricciones de identidad. Los registros no se descartan automáticamente. |

El estado se actualiza automáticamente. Si aparecen conflictos o una incidencia persistente, conserva el mensaje mostrado y solicita revisión técnica; no elimines registros ni archivos de sincronización.

## 4. Qué hacer si un centro queda desconectado

- Continúa trabajando en el centro que permanece disponible. Puede registrar alumnos, personal, usuarios externos, catálogos y equipos en su propia SQLite.
- Los cambios quedan guardados localmente y se muestran como pendientes cuando corresponde.
- Cuando el otro centro vuelva a estar disponible, DesktopKioskCenter intercambiará los cambios automáticamente.
- No apagues el centro superviviente para intentar que el otro se convierta en principal. No hay un cambio manual de autoridad en el flujo normal.
- No olvides el centro emparejado por una interrupción temporal de red. Primero comprueba la LAN, la IP y el firewall.

### Sustituir un centro perdido

Usa **Olvidar centro emparejado** solamente cuando el equipo anterior se haya perdido o retirado definitivamente y no vaya a volver a operar. El botón aparece cuando la aplicación detecta que el centro emparejado no responde.

1. En el centro que permanece, abre **Equipos > Sincronización**.
2. Confirma que el centro anterior realmente está fuera de servicio.
3. Pulsa **Olvidar centro emparejado** y lee la advertencia antes de confirmar.
4. El centro superviviente conserva su base SQLite, registros locales y cambios pendientes; además, revoca la identidad anterior y genera un PIN nuevo.
5. En la computadora sustituta, instala y abre DesktopKioskCenter y realiza el procedimiento **Vincular este equipo con un centro existente** con la IP y el PIN nuevos.

El centro anterior queda revocado y ya no sincronizará con el superviviente. Los datos que existan únicamente en el equipo perdido no pueden recuperarse desde el centro que permanece. El PIN nuevo también vence en cinco minutos y solo puede utilizarse una vez.

## 5. Administrar los kioscos

Abre la pestaña **Equipos**.

### Agregar un equipo

- Pulsa **Agregar Equipo** para registrar una PC individual. Introduce un nombre identificable y la IP de red de esa PC.
- Pulsa **Agregar varios equipos** para crear un rango. Indica los números inicial y final, un nombre base y una IP base.

Ejemplo para una red cuyos kioscos ocupan las direcciones `192.168.100.1` a `192.168.100.15`: usa el nombre base `PC #`, la IP base `192.168.100._` y el rango de 1 a 15. La aplicación generará `PC #1`, `PC #2`, etc. y completará el último octeto de la IP. Evita nombres e IP que ya estén registrados.

El puerto del kiosco es **7085** y se muestra como solo lectura. La dirección que se captura aquí es la IP del kiosco, no la dirección IP del centro.

### Consultar y controlar un equipo

Selecciona una fila para ver y editar el nombre o la IP. Usa **Guardar cambios** para conservar la edición o **Revertir cambios** para recuperar los valores anteriores.

| Estado | Significado |
| --- | --- |
| **Disponible** | El kiosco está bloqueado y disponible para un nuevo acceso. |
| **En uso** | El kiosco está desbloqueado. |
| **Sin conexión** | No se ha recibido un heartbeat reciente. |
| **Error** | El equipo comunicó un estado de error. |

Con un equipo seleccionado puedes utilizar **Bloquear**, **Desbloquear**, **Cerrar Kiosko**, **Apagar PC** o **Reiniciar PC**. Las acciones de cierre, apagado y reinicio requieren confirmación. Apagar o reiniciar Windows puede cerrar aplicaciones y provocar la pérdida de trabajo no guardado.

### Distribuir las direcciones de los dos centros

Después de vincular los centros, y cada vez que agregues kioscos o cambie la IP de un centro, distribuye las direcciones:

- Para una sola PC, selecciónala y pulsa **Enviar direcciones de los centros a esta PC**.
- Para todas las PCs, pulsa **Enviar direcciones de los centros a todas las PCs**.

DesktopKioskCenter enviará la IP de este centro como **preferida** y la del centro emparejado como **alternativa**. Esto configura a qué centro intenta conectarse el kiosco; **no cambia la IP de red del kiosco ni concede autoridad de escritura a un centro**. La prioridad es de conexión, no de autoridad.

**Borrar todas las PCs** elimina la lista de kioscos administrados y sus estados de heartbeat. No uses esta acción como solución de problemas de conexión.

## 6. Administrar usuarios

Las pestañas de alumnos, personal y externos muestran una tabla y un editor lateral. Para modificar un registro, selecciónalo en la tabla. Usa **Guardar Cambios** para guardar, **Revertir Cambios** para descartar la edición y **Eliminar Usuario** para borrar el registro después de confirmar.

### Alumnos internos

En **Alumnos Internos Registrados**, pulsa **Agregar Alumno** y completa nombres, apellidos, correo, facultad y expediente. El correo es obligatorio, pero puede ser institucional o personal; no se exige que tenga dominio UAQ. Debe tener un formato válido y no puede pertenecer a otro registro. El expediente debe contener solo números y ser único.

### Docentes y administrativos

En **Docentes y administrativos registrados**, pulsa **Agregar personal**. Completa nombres, apellidos, correo, tipo de personal (**Docente** o **Administrativo**), facultad y número de empleado. El correo es obligatorio, pero puede ser institucional o personal; no se exige que tenga dominio UAQ. Debe tener un formato válido y ser único. El número de empleado admite únicamente dígitos y debe ser único.

### Usuarios externos

En **Usuarios Externos Registrados**, pulsa **Agregar Usuario**. Completa nombres, apellidos, email y tipo de usuario. Selecciona universidad cuando el tipo elegido la requiera. El email debe ser único.

### Asignar un kiosco a una persona

En los editores de alumnos y de personal, selecciona un registro existente, elige un kiosco en **Equipo a entregar** y pulsa **Desbloquear para este usuario**. La opción solo se habilita cuando existe un registro válido y hay un equipo disponible en la lista. Esta acción no está disponible en el editor de usuarios externos.

### Opciones de los kioscos

En **Equipos > Opciones del kiosco** puedes activar o desactivar **Mostrar Correo Institucional en las categorías UAQ**. La opción está desactivada de forma predeterminada y se replica al centro emparejado. El correo siempre es obligatorio al registrar alumnos y personal en DesktopKioskCenter, pero puede ser institucional o personal: no se exige un dominio UAQ. La casilla controla únicamente si el correo guardado se utiliza como dato de acceso en los kioscos:

- **Desactivada:** el campo no se muestra en el inicio de sesión de **Alumnos UAQ** ni de **Docentes/Administrativos UAQ**. Para iniciar sesión basta el expediente o número de empleado.
- **Activada:** el campo se muestra y debe completarse. El correo proporcionado debe coincidir con la dirección institucional o personal guardada en el registro del Centro.

Por tanto, el operador puede elegir si los usuarios deben introducir el correo al iniciar sesión, pero no puede omitirlo al dar de alta sus registros en el Centro. **Público General** utiliza nombres, apellidos y correo electrónico personal, que es obligatorio.

El inicio de sesión no solicita contraseña. Alumnos UAQ utilizan expediente; Docentes/Administrativos UAQ utilizan número de empleado; Público General utiliza nombres, apellidos y correo electrónico personal.

En **Credencial del administrador** se muestran los comandos locales: `%admin7085%` abre el menú de administración y `%end7085%` cierra el kiosco. Se escriben en el campo de identificador al elegir cualquiera de las dos categorías UAQ; no requieren contraseña.

## 7. Administrar catálogos

- **Administrar facultades** está disponible desde las pestañas de alumnos y de docentes/administrativos. El catálogo se comparte entre ambos formularios y se distribuye a los kioscos.
- **Administrar tipos y universidades** está disponible en usuarios externos. Define los tipos de usuario y si cada tipo requiere seleccionar una universidad.

Los cambios en los catálogos se guardan en el centro y se reflejan en los formularios de registro del kiosco cuando este consulta el catálogo. No es necesario reinstalar DesktopKiosk para actualizar las listas.

## 8. Consultar peticiones, accesos y estadísticas

### Logs de peticiones

Esta pestaña registra las solicitudes recibidas desde los kioscos. Permite revisar fecha y hora, equipo, IP cliente, identificador, tipo de usuario, acción, resultado y mensaje. **Contar Totales** permite resumir las solicitudes por tipo y resultado. Es la primera vista que debe revisarse cuando un usuario informa que su registro o acceso no quedó confirmado.

### Logs de accesos

Esta pestaña muestra los accesos registrados con fecha y hora, equipo, nombre, apellido, expediente o número de empleado, facultad, universidad externa y tipo de usuario. **Contar totales** permite obtener los conteos disponibles.

### Estadísticas

Selecciona el agrupamiento **Por día**, **Por semana** o **Por mes**, define las fechas **Desde** y **Hasta** y pulsa **Generar reporte**. La tabla presenta el periodo, procedencia, universidad/facultad y cantidad de accesos. Después de generar resultados, puedes utilizar **Exportar PDF**. La opción **Exportar CSV** aparece deshabilitada en esta versión.

## 9. Buenas prácticas

- Mantén ambos centros y los kioscos en la red local prevista y verifica que el puerto TCP 7085 no esté bloqueado.
- Después de dar de alta o cambiar la IP de kioscos, distribuye nuevamente las direcciones de los centros.
- Revisa **Administración de centros** si hay pendientes, conflictos o incidencias.
- No copies manualmente bases SQLite ni archivos `sync_config.json` entre los dos centros.
- No elimines un centro emparejado mientras solo exista una falla temporal de red.
- Antes de ejecutar acciones masivas, revisa el número de equipos y confirma que corresponde al grupo esperado.

## 10. Documentación técnica

Este documento está dirigido a operadores. Para detalles técnicos consulta:

- [API y sincronización](API.md).
- [Estructura de la base de datos](DATABASE.md).
- [Alcance y limitaciones de DevTools](DEVTOOLS.md).