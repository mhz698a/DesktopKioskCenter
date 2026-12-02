"""API REST de DesktopKioskCenter para registro y comprobación de usuarios."""
import ipaddress
import logging
import os
import re
import sqlite3
import threading

from flask import Flask, g, jsonify, request
from werkzeug.serving import make_server

from database import Database
from user_catalogs import INTERNAL_STAFF_TYPES
from sync_engine import (
    REMOTE_WRITE_METHODS,
    SyncEngine,
    SyncReplicator,
    accept_pairing,
    load_sync_config,
    verify_sync_request,
)

logger = logging.getLogger(__name__)

LOGIN_UNKNOWN_MESSAGE = "El correo electrónico, expediente o número de empleado no está registrado. Realice su registro primero en el mostrador."
DUPLICATE_MESSAGE = "El correo electrónico ya se encuentra registrado. Inicie sesión."
DUPLICATE_STUDENT_MESSAGE = "El correo electrónico o expediente ya se encuentra registrado. Inicie sesión."
STUDENT_REGISTERED_MESSAGE = "Registro de alumno completado con éxito."
EXTERNAL_REGISTERED_MESSAGE = "Registro de usuario completado con éxito."
EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
REQUEST_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")


def create_api_app(database: Database, sync_engine: SyncEngine | None = None) -> Flask:
    """Crea la app Flask para servirla o probarla sin abrir un puerto TCP."""
    app = Flask("DesktopKioskCenterAPI")
    sync_engine = sync_engine or SyncEngine(database)
    app.extensions["desktopkioskcenter_sync_engine"] = sync_engine
    sync_pair_lock = threading.Lock()

    def response(unlocked: bool, message: str, status: int):
        return jsonify({"unlocked": unlocked, "message": message}), status

    def parse_payload(expected_action: str):
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return None, response(False, "El cuerpo debe ser un objeto JSON válido.", 400)
        if body.get("action") != expected_action:
            return None, response(False, "La acción enviada no es válida.", 400)
        data = body.get("data")
        if not isinstance(data, dict):
            return None, response(False, "El campo «data» debe ser un objeto JSON.", 400)
        return data, None

    @app.before_request
    def enforce_center_authority_epoch():
        # The kiosk remembers the newest authority generation it has received.
        # Reject an older, restarted primary before any login, registration or
        # heartbeat can write to its divergent database.
        if not request.path.startswith("/api/v1/") or request.path.startswith("/api/v1/sync/"):
            return None
        supplied_epoch = request.headers.get("X-Center-Epoch")
        if supplied_epoch is None:
            return None  # Compatibility with older DesktopKiosk installations.
        if not re.fullmatch(r"\d{1,10}", supplied_epoch.strip()):
            return jsonify({"error": "invalid_center_epoch"}), 400
        config = load_sync_config()
        requested_epoch = int(supplied_epoch)
        # In a paired active-active group, either centre remains a valid writer.
        # The epoch is retained for client compatibility, but it is not a
        # single-writer lease and cannot reject a write during a partition.
        if (
            config.get("cluster_id")
            and config.get("shared_secret")
            and config.get("role") in {"primary", "replica"}
        ):
            return None
        current_epoch = max(1, int(config.get("epoch", 1)))
        if requested_epoch > current_epoch:
            return jsonify({
                "error": "center_epoch_stale",
                "message": "Este centro pertenece a una generación de autoridad anterior. Se intentará el otro centro configurado.",
                "current_epoch": current_epoch,
                "requested_epoch": requested_epoch,
            }), 409
        return None

    def request_client_ip() -> str:
        """Use a simulated source only inside an isolated DevTools center process."""
        source_ip = (request.remote_addr or "").strip()
        if os.environ.get("DESKTOPKIOSKCENTER_DEVTOOLS") == "1":
            simulated_ip = str(request.headers.get("X-DevTools-Client-IP") or "").strip()
            try:
                parsed = ipaddress.ip_address(simulated_ip)
                if parsed.version == 4 and str(parsed) in {"127.0.0.12", "127.0.0.13"}:
                    return str(parsed)
            except ValueError:
                pass
        return source_ip

    def kiosk_name():
        return (request.headers.get("X-Kiosk-Name") or "Cliente API").strip()[:200]

    def current_request_id():
        value = str(request.headers.get("X-Request-ID") or "").strip()
        return value if REQUEST_ID_RE.fullmatch(value) else ""

    def safe_request_log(identifier, user_type, action, result, message):
        # Marca el evento para que after_request no lo registre por duplicado.
        g.received_log_recorded = True
        # No guardar contrasena ni volcar el cuerpo de la petición a los logs.
        try:
            database.record_received_login(
                kiosk_name=kiosk_name(),
                client_ip=request_client_ip()[:64],
                identifier=str(identifier or "")[:255],
                user_type=str(user_type or "")[:100],
                action=str(action or "")[:100],
                result=str(result or "")[:100],
                message=str(message or "")[:500],
                request_id=current_request_id(),
            )
            return True
        except Exception:
            logger.exception("No se pudo guardar el log de una petición REST.")
            return False

    def safe_access_log(record, fallback_identifier=""):
        try:
            database.record_access_log(
                kiosk_name=kiosk_name(),
                nombres=str(record.get("nombres", "") or ""),
                apellidos=str(record.get("apellidos", "") or ""),
                expediente=str(record.get("expediente", "") or fallback_identifier or ""),
                facultad=str(record.get("facultad", "") or ""),
                universidad_externa=str(record.get("universidad", "") or ""),
                tipo_usuario=str(record.get("tipo_usuario", "") or ""),
                request_id=current_request_id(),
            )
            return True
        except Exception:
            logger.exception("No se pudo guardar el log de un acceso REST.")
            return False

    @app.get("/api/v1/catalog/faculties")
    def faculty_catalog():
        """Publica el catálogo compartido para los formularios de los kioscos."""
        return jsonify({"faculties": database.list_faculties()}), 200

    @app.get("/api/v1/kiosk-settings")
    def kiosk_settings():
        """Publica las opciones de interfaz que debe respetar cada kiosco."""
        return jsonify({
            "show_institutional_email": database.get_show_institutional_email(),
        }), 200

    @app.get("/api/v1/catalog/external-users")
    def external_user_catalog():
        """Publica tipos externos y universidades configurados en el Centro."""
        return jsonify({
            "user_types": database.list_external_user_types(),
            "universities": database.list_universities(),
        }), 200

    @app.post("/api/v1/auth-client-pc/login")
    def login():
        data, error = parse_payload("unlock_login")
        if error:
            return error

        category = str(data.get("categoria", data.get("tipo_usuario", "")) or "").strip()
        institutional_email_required = (
            category in {"alumnos_uaq", "personal_uaq"}
            and database.get_show_institutional_email()
        )
        institutional_email = str(data.get("email", "") or "").strip()
        if institutional_email_required and not EMAIL_RE.fullmatch(institutional_email):
            return response(
                False,
                "El Correo Institucional es obligatorio y debe ser válido mientras el campo esté habilitado.",
                400,
            )

        if category:
            identifier = str(
                data.get("identificador")
                or data.get("expediente")
                or data.get("numero_empleado")
                or ""
            ).strip()
            if category == "alumnos_uaq" and identifier:
                user = database.find_registered_user_for_kiosk(
                    category, identifier=identifier,
                    institutional_email=data.get("email", ""),
                )
            elif category == "personal_uaq" and identifier:
                user = database.find_registered_user_for_kiosk(
                    category, identifier=identifier,
                    institutional_email=data.get("email", ""),
                )
            elif category == "publico_general":
                identifier = str(data.get("email", "") or "").strip()
                user = database.find_registered_user_for_kiosk(
                    category, institutional_email=identifier,
                    nombres=data.get("nombres", ""),
                    apellidos=data.get("apellidos", ""),
                )
            else:
                return response(False, "Selecciona una categoría válida e introduce los datos requeridos.", 400)
        else:
            # Compatibilidad con clientes anteriores; la antigua contraseña local
            # no constituye una segunda verificación de identidad.
            identifier = str(data.get("identificador", data.get("usuario", data.get("email", ""))) or "").strip()
            if not identifier:
                return response(False, "El expediente, número de empleado o correo electrónico es obligatorio.", 400)
            user = database.find_registered_user(identifier)

        if institutional_email_required and user is not None:
            stored_email = str(user.get("email") or "").strip()
            if (
                not stored_email
                or institutional_email.casefold() != stored_email.casefold()
            ):
                user = None

        if user is None:
            safe_request_log(identifier, category, "unlock_login", "no registrado", LOGIN_UNKNOWN_MESSAGE)
            return response(False, LOGIN_UNKNOWN_MESSAGE, 401)

        request_logged = safe_request_log(
            identifier, user.get("tipo_usuario", ""), "unlock_login",
            "registrado", "Sesión iniciada correctamente."
        )
        access_logged = safe_access_log(user, fallback_identifier=identifier)
        if not request_logged or not access_logged:
            return response(
                False,
                "El Centro no pudo confirmar el registro del acceso en la base principal. "
                "No se inició la sesión; comprueba la conexión de sincronización.",
                503,
            )
        return response(True, "Sesión iniciada correctamente.", 200)

    @app.post("/api/v1/users/register/alumno")
    def register_student():
        data, error = parse_payload("registro_alumno")
        if error:
            return error
        names = str(data.get("nombres", "") or "").strip()
        surnames = str(data.get("apellidos", "") or "").strip()
        email = str(data.get("email", "") or "").strip()
        faculty = str(data.get("facultad", "") or "").strip()
        expediente = str(data.get("expediente", "") or "").strip()
        if (
            not names or not surnames or not faculty
            or not expediente.isdigit()
            or not all(c.isalpha() or c == " " for c in names)
            or not all(c.isalpha() or c == " " for c in surnames)
        ):
            return response(False, "Los datos del alumno son inválidos o están incompletos.", 400)
        if email and not EMAIL_RE.fullmatch(email):
            return response(False, "Ingresa una dirección de correo institucional válida.", 400)

        record = {
            "nombres": names,
            "apellidos": surnames,
            "email": email,
            "facultad": faculty,
            "expediente": expediente,
        }
        if email and database.email_exists(email):
            safe_request_log(email, "Alumno interno", "registro_alumno", "duplicado", DUPLICATE_STUDENT_MESSAGE)
            return response(False, DUPLICATE_STUDENT_MESSAGE, 409)
        try:
            database.add_internal_student(record)
        except sqlite3.IntegrityError:
            safe_request_log(email, "Alumno interno", "registro_alumno", "duplicado", DUPLICATE_STUDENT_MESSAGE)
            return response(False, DUPLICATE_STUDENT_MESSAGE, 409)
        except ConnectionError:
            logger.exception("No se pudo confirmar el registro de alumno en el nodo principal.")
            return response(
                False,
                "El nodo principal no está disponible; el registro no se confirmó.",
                503,
            )
        except sqlite3.Error:
            logger.exception("Falló el registro de un alumno.")
            return response(False, "No se pudo completar el registro por un error de almacenamiento.", 500)

        request_logged = safe_request_log(
            email, "Alumno interno", "registro_alumno", "registrado", STUDENT_REGISTERED_MESSAGE
        )
        access_logged = safe_access_log(
            {**record, "tipo_usuario": "Alumno interno"}, fallback_identifier=expediente
        )
        if not request_logged or not access_logged:
            return response(
                False,
                "El alumno se guardó, pero no se pudo confirmar su auditoría en la base principal. "
                "Comprueba la sincronización antes de repetir el registro.",
                503,
            )
        return response(True, STUDENT_REGISTERED_MESSAGE, 201)

    @app.post("/api/v1/users/register/personal")
    def register_internal_staff():
        """Registra docentes y administrativos usando número de empleado."""
        data, error = parse_payload("registro_personal")
        if error:
            return error

        names = str(data.get("nombres", "") or "").strip()
        surnames = str(data.get("apellidos", "") or "").strip()
        email = str(data.get("email", "") or "").strip()
        user_type = str(
            data.get("tipo-personal", data.get("tipo_personal", data.get("tipo_usuario", "")))
            or ""
        ).strip()
        faculty = str(
            data.get("facultad-personal", data.get("facultad", "")) or ""
        ).strip()
        employee_number = str(
            data.get("numero-empleado", data.get("numero_empleado", "")) or ""
        ).strip()

        if (
            not names or not surnames or not faculty
            or not all(c.isalpha() or c == " " for c in names)
            or not all(c.isalpha() or c == " " for c in surnames)
            or not employee_number.isdigit()
            or user_type not in INTERNAL_STAFF_TYPES
        ):
            return response(
                False,
                "Los nombres, apellidos, tipo de personal, facultad y número de empleado son obligatorios y válidos.",
                400,
            )
        if email and not EMAIL_RE.fullmatch(email):
            return response(False, "Ingresa una dirección de correo institucional válida.", 400)

        record = {
            "nombres": names,
            "apellidos": surnames,
            "email": email,
            "tipo_usuario": user_type,
            "facultad": faculty,
            "numero_empleado": employee_number,
        }
        try:
            database.add_internal_staff(record)
        except sqlite3.IntegrityError:
            message = (
                "El correo electrónico o número de empleado ya está registrado. "
                "Inicie sesión si ya cuenta con un registro."
            )
            safe_request_log(
                employee_number, user_type, "registro_personal", "duplicado", message
            )
            return response(False, message, 409)
        except ConnectionError:
            logger.exception("No se pudo confirmar el registro de personal en el nodo principal.")
            return response(
                False,
                "El nodo principal no está disponible; el registro no se confirmó.",
                503,
            )
        except (sqlite3.Error, ValueError):
            logger.exception("Falló el registro de un docente o administrativo.")
            return response(
                False,
                "No se pudo completar el registro de personal por un error de almacenamiento.",
                500,
            )

        message = f"Registro de {user_type.lower()} completado con éxito."
        request_logged = safe_request_log(
            employee_number, user_type, "registro_personal", "registrado", message
        )
        access_logged = safe_access_log(
            {**record, "expediente": employee_number},
            fallback_identifier=employee_number,
        )
        if not request_logged or not access_logged:
            return response(
                False,
                "El registro de personal se guardó, pero no se pudo confirmar su auditoría "
                "en la base principal. Comprueba la sincronización antes de repetirlo.",
                503,
            )
        return response(True, message, 201)

    @app.post("/api/v1/users/register/externo")
    def register_external():
        data, error = parse_payload("registro_externo")
        if error:
            return error

        names = str(data.get("nombres", "") or "").strip()
        surnames = str(data.get("apellidos", "") or "").strip()
        email = str(data.get("email", "") or "").strip()
        raw_type = str(data.get("tipo-usuario", data.get("tipo_usuario", "")) or "").strip()
        university = str(data.get("universidad-ext", data.get("universidad", "")) or "").strip()

        if (
            not names or not surnames
            or not all(c.isalpha() or c == " " for c in names)
            or not all(c.isalpha() or c == " " for c in surnames)
        ):
            return response(False, "Los nombres y apellidos son obligatorios y solo admiten letras y espacios.", 400)
        if not email:
            return response(False, "El campo «email» es obligatorio para todos los usuarios externos.", 400)
        if not EMAIL_RE.fullmatch(email):
            return response(False, "Ingresa una dirección de email válida.", 400)

        # Se conservan alias antiguos por compatibilidad; los nuevos tipos llegan
        # desde el catálogo y se identifican por su nombre completo.
        legacy_aliases = {
            "estudiante": "Estudiante Externo",
            "estudiante externo": "Estudiante Externo",
            "estudiante_externo": "Estudiante Externo",
            "público en general": "Público en general",
            "publico en general": "Público en general",
            "publico_general": "Público en general",
            "publico": "Público en general",
            "general": "Público en general",
            "trabajador interno": "Trabajador Interno",
            "trabajador_interno": "Trabajador Interno",
            "trabajador": "Trabajador Interno",
        }
        canonical_candidate = legacy_aliases.get(raw_type.casefold(), raw_type)
        available_types = {
            str(item["name"]).casefold(): item
            for item in database.list_external_user_types()
        }
        type_info = available_types.get(canonical_candidate.casefold())
        if type_info is None:
            return response(False, "El tipo de usuario seleccionado ya no existe en el catálogo del Centro.", 400)

        user_type = str(type_info["name"])
        requires_university = bool(type_info["requires_university"])
        if requires_university and not university:
            return response(False, "El tipo de usuario seleccionado requiere una universidad.", 400)

        record = {
            "nombres": names, "apellidos": surnames, "email": email,
            "tipo_usuario": user_type,
            "universidad": university if requires_university else "",
        }
        if database.external_user_exists(record):
            safe_request_log(email or names, user_type, "registro_externo", "duplicado", DUPLICATE_MESSAGE)
            return response(False, DUPLICATE_MESSAGE, 409)
        try:
            database.add_external_user(record)
        except sqlite3.IntegrityError:
            safe_request_log(email or names, user_type, "registro_externo", "duplicado", DUPLICATE_MESSAGE)
            return response(False, DUPLICATE_MESSAGE, 409)
        except ValueError as exc:
            safe_request_log(email or names, user_type, "registro_externo", "validación fallida", str(exc))
            return response(False, str(exc), 400)
        except ConnectionError:
            logger.exception("No se pudo confirmar el registro externo en el nodo principal.")
            return response(
                False,
                "El nodo principal no está disponible; el registro no se confirmó.",
                503,
            )
        except sqlite3.Error:
            logger.exception("Falló el registro de un usuario externo.")
            return response(False, "No se pudo completar el registro por un error de almacenamiento.", 500)

        request_logged = safe_request_log(
            email or names, user_type, "registro_externo", "registrado", EXTERNAL_REGISTERED_MESSAGE
        )
        access_logged = safe_access_log(record)
        if not request_logged or not access_logged:
            return response(
                False,
                "El usuario se guardó, pero no se pudo confirmar su auditoría en la base principal. "
                "Comprueba la sincronización antes de repetir el registro.",
                503,
            )
        return response(True, EXTERNAL_REGISTERED_MESSAGE, 201)

    @app.post("/api/v1/sync/pair")
    def sync_pair():
        """Empareja una única réplica usando un código de un solo uso."""
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"ok": False, "message": "El cuerpo debe ser JSON."}), 400
        sync_engine.config.update(load_sync_config())
        node_id = str(payload.get("node_id") or "").strip()
        pairing_code = str(payload.get("pairing_code") or "")
        if not node_id or len(node_id) > 100 or not pairing_code:
            return jsonify({"ok": False, "message": "Faltan los datos de emparejamiento."}), 400
        peer_url = str(payload.get("peer_url") or "").strip()
        if not re.fullmatch(r"\d{6}", pairing_code):
            return jsonify({
                "ok": False,
                "message": "El código de emparejamiento debe contener seis dígitos.",
            }), 400
        with sync_pair_lock:
            ok, message = accept_pairing(
                sync_engine.config, node_id, pairing_code, peer_url
            )
            if not ok:
                return jsonify({"ok": False, "message": message}), 403
            with database.connection() as connection:
                connection.execute(
                    "UPDATE sync_meta SET value='1' WHERE key='bootstrap_complete'"
                )
            result = {
                "ok": True,
                "cluster_id": sync_engine.config["cluster_id"],
                "primary_node_id": sync_engine.config["node_id"],
                "shared_secret": sync_engine.config["shared_secret"],
                "epoch": int(sync_engine.config.get("epoch", 1)),
            }
        return jsonify(result), 200

    @app.get("/api/v1/sync/status")
    def sync_status():
        """Devuelve estado local, sin exponer credenciales ni secretos."""
        sync_engine.config.update(load_sync_config())
        return jsonify(sync_engine.status()), 200

    def authorize_sync_request():
        sync_engine.config.update(load_sync_config())
        if not verify_sync_request(request, sync_engine.config, database):
            return jsonify({"ok": False, "message": "Solicitud de sincronización no autorizada."}), 403
        return None

    @app.post("/api/v1/sync/pull")
    def sync_pull():
        error = authorize_sync_request()
        if error is not None:
            return error
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"ok": False, "message": "El cuerpo debe ser JSON."}), 400
        try:
            after_sequence = int(payload.get("after_sequence", 0))
            if after_sequence < 0:
                raise ValueError
        except (TypeError, ValueError):
            return jsonify({"ok": False, "message": "after_sequence no es válido."}), 400
        try:
            result = sync_engine.build_pull_response(
                after_sequence=after_sequence,
                bootstrap=bool(payload.get("bootstrap")),
                requesting_node=str(payload.get("node_id") or ""),
            )
        except PermissionError as exc:
            return jsonify({"ok": False, "message": str(exc)}), 403
        except (ValueError, sqlite3.Error) as exc:
            logger.exception("No se pudo preparar el lote de sincronización.")
            return jsonify({"ok": False, "message": str(exc)}), 500
        return jsonify(result), 200

    @app.post("/api/v1/sync/execute")
    def sync_execute():
        """Ejecuta una mutación autorizada en la base principal."""
        error = authorize_sync_request()
        if error is not None:
            return error
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"ok": False, "message": "El cuerpo debe ser JSON."}), 400
        method_name = str(payload.get("method") or "")
        args = payload.get("args", [])
        kwargs = payload.get("kwargs", {})
        if method_name not in REMOTE_WRITE_METHODS:
            return jsonify({"ok": False, "message": "La operación no está permitida."}), 403
        if not isinstance(args, list) or not isinstance(kwargs, dict):
            return jsonify({"ok": False, "message": "Los argumentos de la operación no son válidos."}), 400
        try:
            result = getattr(database, method_name)(*args, **kwargs)
            return jsonify({"ok": True, "result": result, "sequence": sync_engine.latest_sequence()}), 200
        except sqlite3.IntegrityError as exc:
            return jsonify({"ok": False, "message": str(exc)}), 409
        except (ValueError, TypeError) as exc:
            return jsonify({"ok": False, "message": str(exc)}), 400
        except Exception:
            logger.exception("Falló una operación remota (%s).", method_name)
            return jsonify({"ok": False, "message": "El nodo principal no pudo completar la operación."}), 500

    @app.get("/ping")
    def ping():
        return jsonify({"status": "ok"}), 200

    @app.post("/api/v1/health")
    def health():
        """Recibe el heartbeat del cliente y registra su IP de origen."""
        data, error = parse_payload("heartbeat")
        if error:
            return error

        status_code = data.get("status")
        if isinstance(status_code, bool) or not isinstance(status_code, int):
            return jsonify({"status": "error", "message": "data.status debe ser un entero."}), 400
        if status_code not in (1, 2, 3):
            return jsonify({
                "status": "error",
                "message": "El cliente solo puede reportar los estados 1, 2 o 3.",
            }), 400

        time_string = data.get("time_string")
        if not isinstance(time_string, str) or not re.fullmatch(r"\d{2,}:[0-5]\d:[0-5]\d", time_string):
            return jsonify({
                "status": "error",
                "message": "data.time_string debe tener formato HH:MM:SS.",
            }), 400

        source_ip = request_client_ip()
        if not source_ip:
            return jsonify({"status": "error", "message": "No se pudo determinar la IP de origen."}), 400

        try:
            parsed_ip = ipaddress.ip_address(source_ip)
            if getattr(parsed_ip, "ipv4_mapped", None) is not None:
                source_ip = str(parsed_ip.ipv4_mapped)
            else:
                source_ip = str(parsed_ip)
            database.record_kiosk_heartbeat(
                client_ip=source_ip,
                status_code=status_code,
                time_string=time_string,
                kiosk_name=kiosk_name(),
            )
        except ValueError as exc:
            return jsonify({"status": "error", "message": str(exc)}), 400
        except sqlite3.Error:
            logger.exception("No se pudo guardar el heartbeat del kiosco.")
            return jsonify({"status": "error", "message": "No se pudo guardar el estado del kiosco."}), 500

        return jsonify({"status": "ok", "message": "Heartbeat recibido."}), 200

    @app.after_request
    def log_unrecorded_api_request(response):
        """Registra también peticiones funcionales rechazadas por validación."""
        route_actions = {
            "/api/v1/auth-client-pc/login": "unlock_login",
            "/api/v1/users/register/alumno": "registro_alumno",
            "/api/v1/users/register/personal": "registro_personal",
            "/api/v1/users/register/externo": "registro_externo",
        }
        if request.method != "POST" or request.path not in route_actions:
            return response
        if getattr(g, "received_log_recorded", False):
            return response

        payload = request.get_json(silent=True)
        payload = payload if isinstance(payload, dict) else {}
        data = payload.get("data")
        data = data if isinstance(data, dict) else {}

        identifier = (
            data.get("usuario")
            or data.get("expediente")
            or data.get("numero-empleado")
            or data.get("numero_empleado")
            or data.get("email")
            or data.get("nombres")
            or ""
        )
        user_type = (
            data.get("tipo-personal")
            or data.get("tipo_personal")
            or data.get("tipo-usuario")
            or data.get("tipo_usuario")
            or ""
        )
        action = payload.get("action") or route_actions[request.path]
        status = response.status_code
        if 200 <= status < 300:
            result = "permitido" if request.path == "/api/v1/auth-client-pc/login" else "registrado"
        elif status == 400:
            result = "validación fallida"
        elif status == 401:
            result = "rechazado"
        elif status == 409:
            result = "duplicado"
        elif status >= 500:
            result = "error interno"
        else:
            result = f"HTTP {status}"

        body = response.get_json(silent=True)
        message = body.get("message", "") if isinstance(body, dict) else ""
        safe_request_log(identifier, user_type, action, result, message or f"HTTP {status}")
        return response

    return app


class ApiServer:
    """Servidor WSGI en segundo plano administrado por main.py."""

    def __init__(self, database: Database, host=None, port=None):
        self.host = host or os.environ.get("DESKTOPKIOSKCENTER_API_HOST", "0.0.0.0")
        self.port = int(port if port is not None else os.environ.get("DESKTOPKIOSKCENTER_API_PORT", "7085"))
        self.database = database
        self.sync_engine = SyncEngine(database)
        self.app = create_api_app(database, sync_engine=self.sync_engine)
        self._server = None
        self._thread = None
        self._heartbeat_monitor_stop = threading.Event()
        self._heartbeat_monitor_thread = None
        self._sync_replicator_thread = None

    def _monitor_stale_heartbeats(self):
        """Marca como offline a los clientes tras cuatro segundos sin heartbeat."""
        while not self._heartbeat_monitor_stop.wait(0.25):
            try:
                self.database.mark_stale_kiosks_offline(timeout_seconds=4.0)
            except Exception:
                logger.exception("No se pudo actualizar el estado de kioscos inactivos.")

    def start(self):
        if self._server is not None:
            return
        self._server = make_server(self.host, self.port, self.app, threaded=True)
        self._heartbeat_monitor_stop.clear()
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="DesktopKioskCenter-REST",
            daemon=True,
        )
        self._thread.start()
        self._heartbeat_monitor_thread = threading.Thread(
            target=self._monitor_stale_heartbeats,
            name="DesktopKioskCenter-HeartbeatMonitor",
            daemon=True,
        )
        self._heartbeat_monitor_thread.start()
        # The loop stays resident so a node configured from the UI can start
        # replicating without requiring an application restart.
        replicator = SyncReplicator(self.sync_engine, self._heartbeat_monitor_stop)
        self._sync_replicator_thread = threading.Thread(
            target=replicator.run,
            name="DesktopKioskCenter-SyncReplicator",
            daemon=True,
        )
        self._sync_replicator_thread.start()

    def stop(self):
        self._heartbeat_monitor_stop.set()
        if self._heartbeat_monitor_thread is not None:
            self._heartbeat_monitor_thread.join(timeout=2)
        self._heartbeat_monitor_thread = None
        if self._sync_replicator_thread is not None:
            self._sync_replicator_thread.join(timeout=3)
        self._sync_replicator_thread = None
        if self._server is None:
            return
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=3)
        self._server = None
        self._thread = None
