"""LAN replication primitives for the two DesktopKioskCenter nodes.

The primary node is the only write authority. A replica forwards mutations to it
and continuously pulls its committed event stream into its local SQLite database.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any


from const import APP_DATA_DIR, SYNC_CONFIG_FILE
from user_catalogs import EXTERNAL_USER_TYPE_DEFAULTS, FACULTY_DEFAULTS, UNIVERSITY_DEFAULTS

logger = logging.getLogger(__name__)

SYNC_UID_TABLES = (
    "internal_students", "internal_staff", "external_users", "faculties",
    "external_user_types", "universities", "received_logins", "access_logs",
)

# Logical keys are independent of each SQLite file's local integer row IDs.
# This prevents two centres inserting local id=1 and overwriting each other.
SYNC_TABLES = {
    "internal_students": ("sync_uid", ("sync_uid", "nombres", "apellidos", "facultad", "expediente", "email", "created_at")),
    "internal_staff": ("sync_uid", ("sync_uid", "nombres", "apellidos", "facultad", "numero_empleado", "email", "tipo_usuario", "created_at")),
    "external_users": ("sync_uid", ("sync_uid", "nombres", "apellidos", "email", "tipo_usuario", "universidad", "created_at")),
    "faculties": ("sync_uid", ("sync_uid", "name")),
    "external_user_types": ("sync_uid", ("sync_uid", "name", "requires_university")),
    "universities": ("sync_uid", ("sync_uid", "name")),
    "kiosk_settings": ("setting_key", ("setting_key", "setting_value")),
    "kiosk_status_codes": ("status_code", ("status_code", "label")),
    "managed_kiosks": ("id", ("id", "name", "host", "port", "token", "sort_order")),
    "received_logins": ("sync_uid", ("sync_uid", "received_at", "kiosk_name", "client_ip", "identifier", "user_type", "action", "result", "message", "request_id")),
    "access_logs": ("sync_uid", ("sync_uid", "accessed_at", "kiosk_name", "nombres", "apellidos", "expediente", "facultad", "universidad_externa", "tipo_usuario", "request_id")),
}


def _stable_sync_uid(entity: str, row: dict[str, Any]) -> str:
    """Returns a deterministic logical identity for records with natural keys."""
    value = row or {}
    if entity == "internal_students":
        identity = str(value.get("email") or value.get("expediente") or value.get("id") or "").strip().casefold()
    elif entity == "internal_staff":
        identity = str(value.get("email") or value.get("numero_empleado") or value.get("id") or "").strip().casefold()
    elif entity == "external_users":
        identity = str(value.get("email") or value.get("id") or "").strip().casefold()
    elif entity == "faculties":
        identity = str(value.get("name") or value.get("id") or "").strip().casefold()
    elif entity == "external_user_types":
        identity = str(value.get("name") or value.get("id") or "").strip().casefold()
    elif entity == "universities":
        identity = str(value.get("name") or value.get("id") or "").strip().casefold()
    elif entity in {"received_logins", "access_logs"}:
        request_id = str(value.get("request_id") or "").strip()
        identity = "request:" + request_id.casefold() if request_id else "legacy:" + str(value.get("id") or "")
    else:
        identity = str(value.get("id") or value.get("status_code") or "").strip()
    return f"{entity}:{identity}"




REMOTE_WRITE_METHODS = frozenset({
    "update_kiosk_status_label", "replace_managed_kiosks",
    "record_kiosk_heartbeat",
    "delete_kiosk_heartbeats",
    "add_faculty", "rename_faculty", "delete_faculty",
    "add_external_user_type", "update_external_user_type",
    "set_external_user_type_requires_university",
    "rename_external_user_type", "delete_external_user_type",
    "add_university", "rename_university", "delete_university",
    "set_show_institutional_email",
    "add_internal_student", "update_internal_student", "delete_internal_student",
    "add_internal_staff", "update_internal_staff", "delete_internal_staff",
    "add_external_user", "update_external_user", "delete_external_user",
    "record_access_log", "record_manual_user_session",
    "record_manual_student_unlock", "record_received_login",
})

class SyncUnavailableError(ConnectionError):
    """A replica cannot reach or authenticate with its primary node."""

class BootstrapConflictError(RuntimeError):
    """A fresh replica bootstrap would overwrite local user or audit data."""


def _default_config() -> dict[str, Any]:
    return {
        "version": 1,
        "node_id": str(uuid.uuid4()),
        "cluster_id": "",
        "role": "standalone",
        "primary_url": "",
        "primary_node_id": "",
        "peer_node_id": "",
        "peer_url": "",
        "shared_secret": "",
        "pairing_code": "",
        "epoch": 1,
        "poll_interval_seconds": 1.5,
    }


def load_sync_config(path: Path | str | None = None) -> dict[str, Any]:
    config_path = Path(path) if path is not None else SYNC_CONFIG_FILE
    config_path.parent.mkdir(parents=True, exist_ok=True)
    if not config_path.exists():
        config = _default_config()
        save_sync_config(config, config_path)
        return config
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("La configuración debe ser un objeto JSON.")
        config = {**_default_config(), **raw}
        if config.get("role") not in {"standalone", "primary", "replica"}:
            raise ValueError("El rol de sincronización no es válido.")
        if not config.get("node_id"):
            raise ValueError("Falta node_id en la configuración.")
        return config
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"No se pudo leer la configuración de sincronización: {exc}") from exc


def save_sync_config(config: dict[str, Any], path: Path | str | None = None) -> None:
    config_path = Path(path) if path is not None else SYNC_CONFIG_FILE
    config_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = config_path.with_suffix(config_path.suffix + ".tmp")
    temporary.write_text(json.dumps(config, indent=2, ensure_ascii=False), encoding="utf-8")
    try:
        temporary.chmod(0o600)
    except OSError:
        pass
    temporary.replace(config_path)


def configure_primary(path: Path | str | None = None) -> dict[str, Any]:
    """Activates this installation as primary and returns a one-time pairing code."""
    config = load_sync_config(path)
    if config.get("role") == "replica":
        raise ValueError("Una réplica no puede convertirse en principal sin promoción explícita.")
    pairing_code = f"{secrets.randbelow(1_000_000):06d}"
    cluster_id = config.get("cluster_id") or str(uuid.uuid4())
    expires_at = time.time() + 300
    # The pairing PIN is only a short-lived one-time gate. The HMAC key is
    # independent, random and high entropy; it is never derived from six digits.
    shared_secret = secrets.token_urlsafe(48)
    config.update({
        "cluster_id": cluster_id,
        "role": "primary",
        "primary_url": "",
        "primary_node_id": config["node_id"],
        "peer_node_id": "",
        "peer_url": "",
        "shared_secret": shared_secret,
        "pairing_code": pairing_code,
        "pairing_expires_at": expires_at,
        "pairing_attempts": 0,
        "pairing_locked_until": 0,
        "epoch": max(1, int(config.get("epoch", 1))),
    })
    save_sync_config(config, path)
    return {
        "node_id": config["node_id"],
        "cluster_id": cluster_id,
        "pairing_code": pairing_code,
        "expires_at": expires_at,
    }



def forget_paired_center(
    database=None,
    path: Path | str | None = None,
) -> dict[str, Any]:
    """Revokes the old peer and opens this existing centre for a replacement.

    Local SQLite data, outbox events, conflicts and record versions are retained.
    A new shared secret and one-time pairing PIN invalidate the previous peer.
    """
    config = load_sync_config(path)
    role = str(config.get("role") or "standalone")
    if role not in {"primary", "replica"}:
        raise ValueError("Este centro no tiene un emparejamiento que pueda olvidarse.")

    old_peer_id = (
        str(config.get("peer_node_id") or "")
        if role == "primary"
        else str(config.get("primary_node_id") or "")
    )
    old_peer_url = (
        str(config.get("peer_url") or "")
        if role == "primary"
        else str(config.get("primary_url") or "")
    )
    if not old_peer_id or not config.get("shared_secret"):
        raise ValueError("No existe un centro emparejado que pueda revocarse.")

    # Break the old trust relationship before creating the new pairing PIN.
    # Keep node_id and cluster_id so this centre retains its logical identity.
    config.update({
        "role": "standalone",
        "primary_url": "",
        "primary_node_id": "",
        "peer_node_id": "",
        "peer_url": "",
        "shared_secret": "",
        "pairing_code": "",
        "pairing_expires_at": 0,
        "pairing_attempts": 0,
        "pairing_locked_until": 0,
        "promotion": None,
    })
    save_sync_config(config, path)

    pairing = configure_primary(path)

    if database is not None:
        # last_sequence belongs to the previous peer's event stream. A new
        # partner starts its own sequence at zero. Keep local outbox and
        # version history so the replacement receives the centre's data.
        with database.connection() as connection:
            connection.execute(
                "UPDATE sync_meta SET value='0' WHERE key='last_sequence'"
            )
            connection.execute(
                "UPDATE sync_meta SET value='0' WHERE key='last_sync_at'"
            )
            connection.execute(
                "UPDATE sync_meta SET value='' WHERE key='last_error'"
            )
            connection.execute(
                "UPDATE sync_meta SET value='1' WHERE key='bootstrap_complete'"
            )
            connection.execute("DELETE FROM sync_peer_state")

    return {
        **pairing,
        "forgotten_node_id": old_peer_id,
        "forgotten_peer_url": old_peer_url,
    }


def accept_pairing(
    config: dict[str, Any],
    node_id: str,
    pairing_code: str,
    peer_url: str = "",
    path: Path | str | None = None,
) -> tuple[bool, str]:
    now = time.time()
    if config.get("role") != "primary" or not config.get("pairing_code"):
        return False, "El nodo principal no está abierto para emparejamiento."

    expires_at = float(config.get("pairing_expires_at") or 0)
    if not expires_at or now > expires_at:
        config["pairing_code"] = ""
        config["pairing_expires_at"] = 0
        save_sync_config(config, path)
        return False, "El código de emparejamiento expiró. Genera uno nuevo en el nodo principal."

    locked_until = float(config.get("pairing_locked_until") or 0)
    if now < locked_until:
        remaining = max(1, int(locked_until - now))
        return False, f"Demasiados intentos. Espera {remaining} segundos o genera un código nuevo."

    attempts = int(config.get("pairing_attempts") or 0)
    if attempts >= 5:
        # Five failed guesses lock this PIN for one minute.
        config["pairing_locked_until"] = now + 60
        config["pairing_attempts"] = 0
        save_sync_config(config, path)
        return False, "Se agotaron los cinco intentos. El código quedó bloqueado durante un minuto."

    normalized_code = str(pairing_code or "").strip()
    if not hmac.compare_digest(str(config.get("pairing_code")), normalized_code):
        attempts += 1
        config["pairing_attempts"] = attempts
        if attempts >= 5:
            config["pairing_locked_until"] = now + 60
            config["pairing_attempts"] = 0
            save_sync_config(config, path)
            return False, "Código incorrecto. Se agotaron los cinco intentos; genera un código nuevo o espera un minuto."
        save_sync_config(config, path)
        return False, f"Código incorrecto. Intento {attempts} de 5."

    existing_peer = str(config.get("peer_node_id") or "")
    if existing_peer and existing_peer != node_id:
        return False, "Este grupo ya tiene una réplica emparejada."
    advertised_url = str(peer_url or "").strip().rstrip("/")
    if advertised_url and not advertised_url.startswith(("http://", "https://")):
        return False, "La dirección anunciada por la réplica no es válida."
    config["peer_node_id"] = node_id
    config["peer_url"] = advertised_url
    config["pairing_code"] = ""
    config["pairing_expires_at"] = 0
    config["pairing_attempts"] = 0
    config["pairing_locked_until"] = 0
    save_sync_config(config, path)
    return True, ""

def check_primary_reachable(primary_url: str) -> str:
    """Checks the REST health endpoint and returns the normalized base URL."""
    import requests

    url = str(primary_url or "").strip().rstrip("/")
    if not url.startswith(("http://", "https://")):
        raise ValueError("La dirección del principal debe comenzar con http:// o https://.")
    try:
        health = requests.get(f"{url}/ping", timeout=(3, 3))
    except requests.exceptions.ConnectTimeout as exc:
        raise SyncUnavailableError(
            f"Tiempo de conexión agotado con {url}. Comprueba que DesktopKioskCenter principal "
            "esté abierto, que ambas computadoras estén en la misma red y que el Firewall de "
            "Windows permita conexiones TCP entrantes al puerto 7085."
        ) from exc
    except requests.exceptions.ConnectionError as exc:
        raise SyncUnavailableError(
            f"No se pudo abrir una conexión con {url}. Verifica la IP, el puerto 7085, "
            "que el servicio REST esté iniciado y la regla de entrada del Firewall de Windows."
        ) from exc
    except requests.RequestException as exc:
        raise SyncUnavailableError(f"No se pudo verificar el servicio del principal en {url}: {exc}") from exc
    if health.status_code != 200:
        raise SyncUnavailableError(
            f"{url}/ping respondió HTTP {health.status_code}, pero no confirmó el servicio de DesktopKioskCenter."
        )
    return url


def join_primary(
    primary_url: str,
    pairing_code: str,
    path: Path | str | None = None,
    advertised_url: str = "",
    preflight_checked: bool = False,
) -> dict[str, Any]:
    """Pairs a replica with a primary after an explicit TCP/API preflight."""
    import requests
    config = load_sync_config(path)
    if config.get("role") == "primary":
        raise ValueError("Un nodo principal no puede emparejarse como réplica.")
    url = str(primary_url or "").strip().rstrip("/")
    if not url.startswith(("http://", "https://")):
        raise ValueError("La dirección del principal debe comenzar con http:// o https://.")
    code = str(pairing_code or "").strip()
    if not code.isdigit() or len(code) != 6:
        raise ValueError("El código debe contener exactamente seis dígitos.")

    if not preflight_checked:
        url = check_primary_reachable(url)

    body = {
        "node_id": config["node_id"],
        "pairing_code": code,
        "peer_url": str(advertised_url or ""),
    }
    try:
        response = requests.post(f"{url}/api/v1/sync/pair", json=body, timeout=(3, 8))
    except requests.RequestException as exc:
        raise SyncUnavailableError(
            f"El servicio responde en {url}, pero falló la petición de emparejamiento: {exc}"
        ) from exc
    try:
        result = response.json()
    except ValueError as exc:
        raise SyncUnavailableError("El principal devolvió una respuesta inválida.") from exc
    if response.status_code != 200 or not result.get("ok"):
        raise ValueError(result.get("message") or f"El emparejamiento falló (HTTP {response.status_code}).")

    cluster_id = str(result["cluster_id"])
    shared_secret = str(result.get("shared_secret") or "")
    if len(shared_secret) < 40:
        raise SyncUnavailableError("El principal no entregó una clave de sincronización válida. Genera un código nuevo.")
    config.update({
        "cluster_id": cluster_id,
        "role": "replica",
        "primary_url": url,
        "primary_node_id": str(result["primary_node_id"]),
        "peer_node_id": "",
        "peer_url": "",
        "shared_secret": shared_secret,
        "pairing_code": "",
        "pairing_expires_at": 0,
        "epoch": int(result.get("epoch", 1)),
        "poll_interval_seconds": 1.5,
    })
    save_sync_config(config, path)
    return {
        "node_id": config["node_id"],
        "cluster_id": cluster_id,
        "primary_node_id": config["primary_node_id"],
    }

def _signed_headers(config: dict[str, Any], method: str, path: str, body: bytes) -> dict[str, str]:
    timestamp = str(int(time.time()))
    nonce = secrets.token_hex(16)
    digest = hashlib.sha256(body).hexdigest()
    canonical = f"{timestamp}\n{nonce}\n{method.upper()}\n{path}\n{digest}"
    signature = hmac.new(str(config["shared_secret"]).encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()
    return {
        "Content-Type": "application/json",
        "X-Sync-Node": str(config["node_id"]),
        "X-Sync-Timestamp": timestamp,
        "X-Sync-Nonce": nonce,
        "X-Sync-Signature": signature,
    }


def verify_sync_request(request, config: dict[str, Any], database) -> bool:
    """Authenticates the paired peer regardless of which centre is querying."""
    if config.get("role") not in {"primary", "replica"} or not config.get("shared_secret"):
        return False
    if config.get("role") == "primary":
        expected_peer_id = str(config.get("peer_node_id") or "")
    else:
        expected_peer_id = str(config.get("primary_node_id") or "")
    node_id = str(request.headers.get("X-Sync-Node") or "")
    if not expected_peer_id or node_id != expected_peer_id:
        return False
    timestamp = str(request.headers.get("X-Sync-Timestamp") or "")
    nonce = str(request.headers.get("X-Sync-Nonce") or "")
    supplied = str(request.headers.get("X-Sync-Signature") or "")
    try:
        when = int(timestamp)
    except ValueError:
        return False
    if abs(time.time() - when) > 90 or not nonce or len(nonce) > 128:
        return False
    body = request.get_data(cache=True)
    digest = hashlib.sha256(body).hexdigest()
    canonical = f"{timestamp}\n{nonce}\n{request.method.upper()}\n{request.path}\n{digest}"
    expected = hmac.new(str(config["shared_secret"]).encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, supplied):
        return False
    try:
        with database.connection() as connection:
            connection.execute("DELETE FROM sync_nonces WHERE created_at < ?", (time.time() - 86400,))
            connection.execute(
                "INSERT INTO sync_nonces (node_id, nonce, created_at) VALUES (?, ?, ?)",
                (node_id, nonce, time.time()),
            )
    except sqlite3.IntegrityError:
        return False
    return True


def install_sync_schema(database, config_path: Path | str | None = None) -> None:
    """Installs a bidirectional, local-first event journal with deterministic versions."""
    config = load_sync_config(config_path)
    node_id = str(config.get("node_id") or "local")
    uid_sql = {
        "internal_students": "CASE WHEN TRIM(COALESCE(NEW.email,''))<>'' THEN 'internal_students:'||lower(trim(NEW.email)) ELSE 'internal_students:'||lower(trim(NEW.expediente)) END",
        "internal_staff": "CASE WHEN TRIM(COALESCE(NEW.email,''))<>'' THEN 'internal_staff:'||lower(trim(NEW.email)) ELSE 'internal_staff:'||lower(trim(NEW.numero_empleado)) END",
        "external_users": "'external_users:'||lower(trim(NEW.email))",
        "faculties": "'faculties:'||lower(trim(NEW.name))",
        "external_user_types": "'external_user_types:'||lower(trim(NEW.name))",
        "universities": "'universities:'||lower(trim(NEW.name))",
        "received_logins": "CASE WHEN TRIM(COALESCE(NEW.request_id,''))<>'' THEN 'received_logins:request:'||lower(trim(NEW.request_id)) ELSE 'received_logins:'||(SELECT value FROM sync_meta WHERE key='node_id')||':'||lower(hex(randomblob(16))) END",
        "access_logs": "CASE WHEN TRIM(COALESCE(NEW.request_id,''))<>'' THEN 'access_logs:request:'||lower(trim(NEW.request_id)) ELSE 'access_logs:'||(SELECT value FROM sync_meta WHERE key='node_id')||':'||lower(hex(randomblob(16))) END",
    }
    with database.connection() as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS sync_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sync_outbox (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT NOT NULL UNIQUE,
                source_node_id TEXT NOT NULL,
                entity TEXT NOT NULL,
                operation TEXT NOT NULL CHECK(operation IN ('insert', 'update', 'delete')),
                record_key TEXT NOT NULL,
                payload TEXT NOT NULL,
                logical_clock INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            );
            CREATE INDEX IF NOT EXISTS idx_sync_outbox_created ON sync_outbox(created_at);
            CREATE TABLE IF NOT EXISTS sync_inbox (
                event_id TEXT PRIMARY KEY,
                source_sequence INTEGER NOT NULL,
                applied_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            );
            CREATE TABLE IF NOT EXISTS sync_nonces (
                node_id TEXT NOT NULL,
                nonce TEXT NOT NULL,
                created_at REAL NOT NULL,
                PRIMARY KEY(node_id, nonce)
            );
            CREATE TABLE IF NOT EXISTS sync_peer_state (
                node_id TEXT PRIMARY KEY,
                last_ack_sequence INTEGER NOT NULL DEFAULT 0,
                last_seen_at REAL NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS sync_conflicts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT NOT NULL,
                entity TEXT NOT NULL,
                record_key TEXT NOT NULL,
                reason TEXT NOT NULL,
                detected_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                resolved_at TEXT,
                payload TEXT NOT NULL DEFAULT '',
                source_node_id TEXT NOT NULL DEFAULT '',
                logical_clock INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS sync_record_versions (
                entity TEXT NOT NULL,
                record_key TEXT NOT NULL,
                logical_clock INTEGER NOT NULL DEFAULT 0,
                source_node_id TEXT NOT NULL DEFAULT '',
                event_id TEXT NOT NULL DEFAULT '',
                deleted INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(entity, record_key)
            );
            INSERT OR IGNORE INTO sync_meta(key, value) VALUES ('apply_remote', '0');
            INSERT OR IGNORE INTO sync_meta(key, value) VALUES ('last_sequence', '0');
            INSERT OR IGNORE INTO sync_meta(key, value) VALUES ('bootstrap_complete', '0');
            INSERT OR IGNORE INTO sync_meta(key, value) VALUES ('last_sync_at', '0');
            INSERT OR IGNORE INTO sync_meta(key, value) VALUES ('last_error', '');
            INSERT OR IGNORE INTO sync_meta(key, value) VALUES ('logical_clock', '0');
            """
        )
        outbox_columns = {row["name"] for row in connection.execute("PRAGMA table_info(sync_outbox)")}
        if "logical_clock" not in outbox_columns:
            connection.execute("ALTER TABLE sync_outbox ADD COLUMN logical_clock INTEGER NOT NULL DEFAULT 0")
        conflict_columns = {row["name"] for row in connection.execute("PRAGMA table_info(sync_conflicts)")}
        for column, declaration in (
            ("payload", "TEXT NOT NULL DEFAULT ''"),
            ("source_node_id", "TEXT NOT NULL DEFAULT ''"),
            ("logical_clock", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if column not in conflict_columns:
                connection.execute(f"ALTER TABLE sync_conflicts ADD COLUMN {column} {declaration}")

        for table in SYNC_UID_TABLES:
            columns = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}
            if "sync_uid" not in columns:
                connection.execute(f"ALTER TABLE {table} ADD COLUMN sync_uid TEXT NOT NULL DEFAULT ''")
            rows = connection.execute(f"SELECT * FROM {table}").fetchall()
            for row in rows:
                values = dict(row)
                if not str(values.get("sync_uid") or "").strip():
                    uid = _stable_sync_uid(table, values)
                    connection.execute(f"UPDATE {table} SET sync_uid=? WHERE id=?", (uid, values["id"]))
            connection.execute(
                f"CREATE UNIQUE INDEX IF NOT EXISTS idx_{table}_sync_uid ON {table}(sync_uid)"
            )

        # Convert queued events created by the older one-way protocol.
        for row in connection.execute(
            "SELECT sequence, entity, record_key, payload FROM sync_outbox ORDER BY sequence"
        ).fetchall():
            entity = str(row["entity"])
            try:
                payload = json.loads(row["payload"])
            except (TypeError, ValueError):
                continue
            if entity in SYNC_UID_TABLES:
                uid = str(payload.get("sync_uid") or _stable_sync_uid(entity, payload))
                payload["sync_uid"] = uid
                payload.pop("id", None)
                connection.execute(
                    "UPDATE sync_outbox SET record_key=?, payload=?, logical_clock=0 WHERE sequence=?",
                    (uid, json.dumps(payload, ensure_ascii=False), int(row["sequence"])),
                )
            else:
                connection.execute(
                    "UPDATE sync_outbox SET logical_clock=0 WHERE sequence=?",
                    (int(row["sequence"]),),
                )

        connection.execute("INSERT OR REPLACE INTO sync_meta(key, value) VALUES ('node_id', ?)", (node_id,))

        # Seed baseline versions. Subsequent local writes advance a Lamport clock;
        # the node id breaks ties for simultaneous writes and makes both replicas converge.
        for entity, (primary_key, columns) in SYNC_TABLES.items():
            for row in connection.execute(f"SELECT {', '.join(columns)} FROM {entity}").fetchall():
                record_key = str(row[primary_key])
                connection.execute(
                    """INSERT OR IGNORE INTO sync_record_versions
                       (entity, record_key, logical_clock, source_node_id, event_id, deleted)
                       VALUES (?, ?, 0, '', '', 0)""",
                    (entity, record_key),
                )

        for entity, (primary_key, columns) in SYNC_TABLES.items():
            connection.executescript(
                f"""
                DROP TRIGGER IF EXISTS trg_sync_{entity}_insert;
                DROP TRIGGER IF EXISTS trg_sync_{entity}_update;
                DROP TRIGGER IF EXISTS trg_sync_{entity}_delete;
                """
            )
            is_uid_table = entity in SYNC_UID_TABLES
            local_pk = "id" if is_uid_table else primary_key
            insert_uid = (
                f"UPDATE {entity} SET sync_uid={uid_sql[entity]} "
                f"WHERE id=NEW.id AND COALESCE(sync_uid,'')='';"
                if is_uid_table else ""
            )
            key_new = f"CAST(NEW.{primary_key} AS TEXT)"
            key_old = f"CAST(OLD.{primary_key} AS TEXT)"
            new_payload = ", ".join(f"'{column}', NEW.{column}" for column in columns)
            old_payload = ", ".join(f"'{column}', OLD.{column}" for column in columns)
            row_new_payload = ", ".join(f"'{column}', {column}" for column in columns)
            guard = "COALESCE((SELECT value FROM sync_meta WHERE key='apply_remote'), '0') <> '1'"
            row_key_select = f"CAST({primary_key} AS TEXT)"
            connection.executescript(
                f"""
                CREATE TRIGGER trg_sync_{entity}_insert
                AFTER INSERT ON {entity}
                WHEN {guard}
                BEGIN
                    {insert_uid}
                    UPDATE sync_meta SET value=CAST(value AS INTEGER)+1 WHERE key='logical_clock';
                    INSERT INTO sync_outbox(event_id, source_node_id, entity, operation, record_key, payload, logical_clock)
                    SELECT lower(hex(randomblob(16))),
                           COALESCE((SELECT value FROM sync_meta WHERE key='node_id'), 'local'),
                           '{entity}', 'insert', {row_key_select},
                           json_object({row_new_payload}),
                           CAST((SELECT value FROM sync_meta WHERE key='logical_clock') AS INTEGER)
                    FROM {entity} WHERE {local_pk}=NEW.{local_pk};
                    INSERT OR REPLACE INTO sync_record_versions
                    SELECT '{entity}', record_key, logical_clock, source_node_id, event_id, 0
                    FROM sync_outbox WHERE sequence=last_insert_rowid();
                END;

                CREATE TRIGGER trg_sync_{entity}_update
                AFTER UPDATE ON {entity}
                WHEN {guard} AND OLD.{primary_key} IS NEW.{primary_key}
                BEGIN
                    UPDATE sync_meta SET value=CAST(value AS INTEGER)+1 WHERE key='logical_clock';
                    INSERT INTO sync_outbox(event_id, source_node_id, entity, operation, record_key, payload, logical_clock)
                    VALUES(lower(hex(randomblob(16))),
                           COALESCE((SELECT value FROM sync_meta WHERE key='node_id'), 'local'),
                           '{entity}', 'update', {key_new},
                           json_object({new_payload}),
                           CAST((SELECT value FROM sync_meta WHERE key='logical_clock') AS INTEGER));
                    INSERT OR REPLACE INTO sync_record_versions
                    SELECT '{entity}', record_key, logical_clock, source_node_id, event_id, 0
                    FROM sync_outbox WHERE sequence=last_insert_rowid();
                END;

                CREATE TRIGGER trg_sync_{entity}_delete
                AFTER DELETE ON {entity}
                WHEN {guard}
                BEGIN
                    UPDATE sync_meta SET value=CAST(value AS INTEGER)+1 WHERE key='logical_clock';
                    INSERT INTO sync_outbox(event_id, source_node_id, entity, operation, record_key, payload, logical_clock)
                    VALUES(lower(hex(randomblob(16))),
                           COALESCE((SELECT value FROM sync_meta WHERE key='node_id'), 'local'),
                           '{entity}', 'delete', {key_old},
                           json_object({old_payload}),
                           CAST((SELECT value FROM sync_meta WHERE key='logical_clock') AS INTEGER));
                    INSERT OR REPLACE INTO sync_record_versions
                    SELECT '{entity}', record_key, logical_clock, source_node_id, event_id, 1
                    FROM sync_outbox WHERE sequence=last_insert_rowid();
                END;
                """
            )


class SyncEngine:
    def __init__(self, database, config_path: Path | str | None = None):
        self.database = database
        self.config_path = Path(config_path) if config_path is not None else None
        self.config = load_sync_config(self.config_path)
        install_sync_schema(database, self.config_path)

    def status(self) -> dict[str, Any]:
        config = dict(self.config) if self.config_path is None else load_sync_config(self.config_path)
        self.config.update(config)
        role = str(config.get("role", "standalone"))
        node_id = str(config.get("node_id", ""))
        peer_node_id = (
            str(config.get("peer_node_id") or "")
            if role == "primary"
            else str(config.get("primary_node_id") or "")
            if role == "replica"
            else ""
        )
        peer_url = (
            str(config.get("peer_url") or "")
            if role == "primary"
            else str(config.get("primary_url") or "")
            if role == "replica"
            else ""
        )
        now = time.time()
        with self.database.connection() as connection:
            latest_row = connection.execute("SELECT COALESCE(MAX(sequence), 0) AS value FROM sync_outbox").fetchone()
            conflict_count = connection.execute(
                "SELECT COUNT(*) FROM sync_conflicts WHERE resolved_at IS NULL"
            ).fetchone()[0]
            last_row = connection.execute("SELECT value FROM sync_meta WHERE key='last_sequence'").fetchone()
            sync_at_row = connection.execute("SELECT value FROM sync_meta WHERE key='last_sync_at'").fetchone()
            error_row = connection.execute("SELECT value FROM sync_meta WHERE key='last_error'").fetchone()
            peer_row = (
                connection.execute(
                    "SELECT last_ack_sequence, last_seen_at FROM sync_peer_state WHERE node_id=?",
                    (peer_node_id,),
                ).fetchone()
                if peer_node_id else None
            )
        latest_sequence = int(latest_row["value"])
        last_sequence = int(last_row["value"]) if last_row else 0
        last_sync_at = float(sync_at_row["value"]) if sync_at_row else 0.0
        acknowledged = int(peer_row["last_ack_sequence"]) if peer_row else 0
        peer_last_seen = float(peer_row["last_seen_at"]) if peer_row else 0.0
        paired = bool(config.get("cluster_id") and config.get("shared_secret") and peer_node_id and peer_url)
        pending = max(0, latest_sequence - acknowledged) if paired else latest_sequence
        peer_online = bool(paired and peer_last_seen and now - peer_last_seen <= 6.0)
        return {
            "node_id": node_id,
            "cluster_id": config.get("cluster_id", ""),
            "role": role,
            "primary_url": config.get("primary_url", ""),
            "peer_url": peer_url,
            "peer_node_id": peer_node_id,
            "latest_local_sequence": latest_sequence,
            "last_applied_sequence": last_sequence,
            "last_ack_sequence": acknowledged,
            "last_sync_at": last_sync_at,
            "peer_last_seen_at": peer_last_seen,
            "peer_online": peer_online,
            "last_error": str(error_row["value"]) if error_row else "",
            "outbox_events": pending,
            "sync_conflicts": int(conflict_count),
            "bootstrap_complete": self._bootstrap_complete(),
            "paired": paired,
            "epoch": int(config.get("epoch", 1)),
            "promotion": config.get("promotion"),
            "last_sync_age_seconds": max(0.0, now - last_sync_at) if last_sync_at else None,
        }


    def _bootstrap_complete(self) -> bool:
        with self.database.connection() as connection:
            row = connection.execute(
                "SELECT value FROM sync_meta WHERE key='bootstrap_complete'"
            ).fetchone()
            return bool(int(row["value"])) if row else False

    def promote_replica_to_primary(self, path: Path | str | None = None, now: float | None = None) -> dict[str, Any]:
        """Manually promotes a disconnected, fully bootstrapped replica.

        This is an operator-controlled failover, not automatic consensus. The
        previous primary must remain isolated until it is rejoined as a replica.
        """
        config = load_sync_config(path)
        if config.get("role") != "replica":
            raise ValueError("Solo una réplica puede promoverse a principal temporal.")
        if not config.get("cluster_id") or not config.get("shared_secret"):
            raise ValueError("La réplica no tiene un emparejamiento válido.")
        previous_primary_id = str(config.get("primary_node_id") or "")
        previous_primary_url = str(config.get("primary_url") or "").rstrip("/")
        if not previous_primary_id or not previous_primary_url:
            raise ValueError("Falta la identidad o dirección del principal anterior.")

        current_time = float(now if now is not None else time.time())
        with self.database.connection() as connection:
            meta = {
                row["key"]: row["value"]
                for row in connection.execute(
                    "SELECT key, value FROM sync_meta WHERE key IN ('bootstrap_complete', 'last_sequence', 'last_sync_at')"
                ).fetchall()
            }
            bootstrap_complete = bool(int(meta.get("bootstrap_complete", "0")))
            last_sequence = int(meta.get("last_sequence", "0"))
            last_sync_at = float(meta.get("last_sync_at", "0"))
            pending_local_events = int(connection.execute(
                "SELECT COUNT(*) FROM sync_outbox"
            ).fetchone()[0])
            unresolved_conflicts = int(connection.execute(
                "SELECT COUNT(*) FROM sync_conflicts"
            ).fetchone()[0])

        if not bootstrap_complete:
            raise ValueError("La réplica todavía no terminó su sincronización inicial.")
        if not last_sync_at:
            raise ValueError("La réplica nunca ha confirmado una sincronización. No puede promoverse.")
        if current_time - last_sync_at <= 6.0:
            raise ValueError("El principal todavía aparece conectado. Espera a que se pierda el contacto antes de promover.")
        if pending_local_events:
            raise ValueError(
                f"La réplica tiene {pending_local_events} eventos locales pendientes. "
                "No se promoverá para evitar descartar cambios."
            )
        if unresolved_conflicts:
            raise ValueError(
                f"La réplica tiene {unresolved_conflicts} conflictos de sincronización sin resolver. "
                "Corrige esos conflictos antes de promover."
            )

        promotion = {
            "type": "manual-failover",
            "from_node_id": previous_primary_id,
            "from_url": previous_primary_url,
            "promoted_at": current_time,
            "last_sync_at": last_sync_at,
            "last_applied_sequence": last_sequence,
        }
        new_config = dict(config)
        new_config.update({
            "role": "primary",
            "primary_node_id": str(config["node_id"]),
            "primary_url": "",
            "peer_node_id": previous_primary_id,
            "peer_url": previous_primary_url,
            "epoch": max(1, int(config.get("epoch", 1))) + 1,
            "promotion": promotion,
        })

        # A replica's last_sequence refers to the former primary's journal.
        # The promoted node starts a new journal at sequence zero.
        with self.database.connection() as connection:
            connection.execute("DELETE FROM sync_peer_state")
            connection.execute("DELETE FROM sync_inbox")
            connection.execute("UPDATE sync_meta SET value='0' WHERE key='last_sequence'")
            connection.execute("UPDATE sync_meta SET value='' WHERE key='last_error'")

        save_sync_config(new_config, path)
        self.config.update(new_config)
        return {
            "node_id": new_config["node_id"],
            "epoch": new_config["epoch"],
            "previous_primary_node_id": previous_primary_id,
            "previous_primary_url": previous_primary_url,
            "last_sync_at": last_sync_at,
            "last_applied_sequence": last_sequence,
        }

    def latest_sequence(self) -> int:
        with self.database.connection() as connection:
            row = connection.execute("SELECT COALESCE(MAX(sequence), 0) AS value FROM sync_outbox").fetchone()
            return int(row["value"])

    def build_pull_response(self, after_sequence: int, bootstrap: bool, requesting_node: str) -> dict[str, Any]:
        config = dict(self.config) if self.config_path is None else load_sync_config(self.config_path)
        self.config.update(config)
        role = str(config.get("role") or "")
        expected_peer = (
            str(config.get("peer_node_id") or "")
            if role == "primary"
            else str(config.get("primary_node_id") or "")
            if role == "replica"
            else ""
        )
        if role not in {"primary", "replica"} or not config.get("shared_secret"):
            raise ValueError("Este centro no está vinculado a otro centro.")
        if requesting_node != expected_peer or not expected_peer:
            raise PermissionError("El nodo solicitante no está emparejado.")
        latest = self.latest_sequence()
        with self.database.connection() as connection:
            connection.execute(
                """INSERT INTO sync_peer_state(node_id, last_ack_sequence, last_seen_at)
                   VALUES (?, ?, ?)
                   ON CONFLICT(node_id) DO UPDATE SET
                       last_ack_sequence = MAX(last_ack_sequence, excluded.last_ack_sequence),
                       last_seen_at = excluded.last_seen_at""",
                (requesting_node, max(0, min(int(after_sequence), latest)), time.time()),
            )
            heartbeats = [dict(row) for row in connection.execute(
                "SELECT client_ip, kiosk_name, status_code, time_string, last_seen_at, updated_at FROM kiosk_heartbeats"
            ).fetchall()]
            if bootstrap:
                snapshot = {}
                for table, (_pk, columns) in SYNC_TABLES.items():
                    snapshot[table] = [
                        dict(row) for row in connection.execute(
                            f"SELECT {', '.join(columns)} FROM {table}"
                        ).fetchall()
                    ]
                versions = [
                    dict(row) for row in connection.execute(
                        """SELECT entity, record_key, logical_clock, source_node_id, event_id, deleted
                           FROM sync_record_versions"""
                    ).fetchall()
                ]
                clock_row = connection.execute(
                    "SELECT value FROM sync_meta WHERE key='logical_clock'"
                ).fetchone()
                return {
                    "ok": True, "bootstrap": True, "sequence": latest,
                    "snapshot": snapshot, "record_versions": versions,
                    "logical_clock": int(clock_row["value"]) if clock_row else 0,
                    "heartbeats": heartbeats,
                }
            events = [
                {
                    "sequence": int(row["sequence"]),
                    "event_id": row["event_id"],
                    "source_node_id": row["source_node_id"],
                    "entity": row["entity"],
                    "operation": row["operation"],
                    "record_key": row["record_key"],
                    "payload": json.loads(row["payload"]),
                    "logical_clock": int(row["logical_clock"] or 0),
                    "created_at": row["created_at"],
                }
                for row in connection.execute(
                    """SELECT sequence, event_id, source_node_id, entity, operation,
                              record_key, payload, logical_clock, created_at
                       FROM sync_outbox WHERE sequence > ? ORDER BY sequence LIMIT 500""",
                    (max(0, int(after_sequence)),),
                ).fetchall()
            ]
            return {"ok": True, "bootstrap": False, "sequence": latest, "events": events, "heartbeats": heartbeats}


    def _local_data_exists(self) -> bool:
        """Detects local records and custom catalogs before a destructive bootstrap."""
        tables = ("internal_students", "internal_staff", "external_users", "received_logins", "access_logs")
        with self.database.connection() as connection:
            for table in tables:
                if connection.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                    return True
            local_faculties = {
                str(row["name"]) for row in connection.execute("SELECT name FROM faculties")
            }
            local_types = {
                (str(row["name"]), bool(row["requires_university"]))
                for row in connection.execute("SELECT name, requires_university FROM external_user_types")
            }
            local_universities = {
                str(row["name"]) for row in connection.execute("SELECT name FROM universities")
            }
        if local_faculties != set(FACULTY_DEFAULTS):
            return True
        if local_types != {(name, bool(required)) for name, required in EXTERNAL_USER_TYPE_DEFAULTS}:
            return True
        if local_universities != set(UNIVERSITY_DEFAULTS):
            return True
        return False

    def can_bootstrap(self) -> bool:
        return not self._local_data_exists()

    def apply_snapshot(
        self,
        payload: dict[str, Any],
        *,
        allow_replace: bool = False,
        clear_local_journal: bool = False,
    ) -> None:
        """Merges the peer's bootstrap snapshot without discarding local writes."""
        snapshot = payload.get("snapshot")
        if not isinstance(snapshot, dict):
            raise ValueError("El snapshot recibido está incompleto.")
        versions = payload.get("record_versions", [])
        versions_by_key = {
            (str(item.get("entity")), str(item.get("record_key"))): item
            for item in versions if isinstance(item, dict)
        } if isinstance(versions, list) else {}
        with self.database.connection() as connection:
            connection.execute("UPDATE sync_meta SET value='1' WHERE key='apply_remote'")
            try:
                if allow_replace:
                    connection.execute("DELETE FROM kiosk_heartbeats")
                    for table in SYNC_TABLES:
                        connection.execute(f"DELETE FROM {table}")
                    connection.execute("DELETE FROM sync_record_versions")
                for table, (primary_key, columns) in SYNC_TABLES.items():
                    rows = snapshot.get(table)
                    if not isinstance(rows, list):
                        raise ValueError(f"El snapshot no contiene {table}.")
                    for raw in rows:
                        if not isinstance(raw, dict):
                            continue
                        item = dict(raw)
                        if table in SYNC_UID_TABLES and not item.get("sync_uid"):
                            item["sync_uid"] = _stable_sync_uid(table, item)
                        raw_record_key = item.get(primary_key)
                        record_key = "" if raw_record_key is None else str(raw_record_key)
                        if record_key == "":
                            raise ValueError(f"El snapshot contiene una clave vacía en {table}.")
                        remote_version = versions_by_key.get((table, record_key), {})
                        remote_tuple = (
                            int(remote_version.get("logical_clock", 0)),
                            str(remote_version.get("source_node_id") or ""),
                            str(remote_version.get("event_id") or ""),
                        )
                        local_version = connection.execute(
                            """SELECT logical_clock, source_node_id, event_id, deleted
                               FROM sync_record_versions WHERE entity=? AND record_key=?""",
                            (table, record_key),
                        ).fetchone()
                        local_tuple = (
                            int(local_version["logical_clock"]),
                            str(local_version["source_node_id"] or ""),
                            str(local_version["event_id"] or ""),
                        ) if local_version else (0, "", "")
                        if local_version and remote_tuple <= local_tuple and not allow_replace:
                            continue
                        if local_version and bool(local_version["deleted"]) and remote_tuple <= local_tuple:
                            continue
                        try:
                            existing = connection.execute(
                                f"SELECT 1 FROM {table} WHERE {primary_key}=?",
                                (record_key,),
                            ).fetchone()
                            if existing:
                                updates = [column for column in columns if column != primary_key]
                                if updates:
                                    connection.execute(
                                        f"UPDATE {table} SET " +
                                        ", ".join(f"{column}=?" for column in updates) +
                                        f" WHERE {primary_key}=?",
                                        tuple(item.get(column) for column in updates) + (record_key,),
                                    )
                            else:
                                connection.execute(
                                    f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
                                    tuple(item.get(column) for column in columns),
                                )
                        except sqlite3.IntegrityError as exc:
                            event_id = str(remote_version.get("event_id") or f"snapshot:{table}:{record_key}")
                            connection.execute(
                                """INSERT INTO sync_conflicts
                                   (event_id, entity, record_key, reason, payload, source_node_id, logical_clock)
                                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                                (
                                    event_id, table, record_key, str(exc)[:1000],
                                    json.dumps(item, ensure_ascii=False),
                                    str(remote_version.get("source_node_id") or ""),
                                    int(remote_version.get("logical_clock", 0)),
                                ),
                            )
                        connection.execute(
                            """INSERT INTO sync_record_versions
                               (entity, record_key, logical_clock, source_node_id, event_id, deleted)
                               VALUES (?, ?, ?, ?, ?, 0)
                               ON CONFLICT(entity, record_key) DO UPDATE SET
                                   logical_clock=excluded.logical_clock,
                                   source_node_id=excluded.source_node_id,
                                   event_id=excluded.event_id,
                                   deleted=0""",
                            (table, record_key, remote_tuple[0], remote_tuple[1], remote_tuple[2]),
                        )
                if clear_local_journal:
                    connection.execute("DELETE FROM sync_outbox")
                    connection.execute("DELETE FROM sync_peer_state")
                    connection.execute("DELETE FROM sync_conflicts")
                    connection.execute("DELETE FROM sync_inbox")
                connection.execute(
                    "UPDATE sync_meta SET value=? WHERE key='last_sequence'",
                    (str(int(payload.get("sequence", 0))),),
                )
                remote_clock = int(payload.get("logical_clock", 0) or 0)
                connection.execute(
                    "UPDATE sync_meta SET value=CAST(MAX(CAST(value AS INTEGER), ?) AS TEXT) WHERE key='logical_clock'",
                    (remote_clock,),
                )
                connection.execute("UPDATE sync_meta SET value='1' WHERE key='bootstrap_complete'")
                connection.execute(
                    "UPDATE sync_meta SET value=? WHERE key='last_sync_at'",
                    (str(time.time()),),
                )
                self._replace_heartbeats(connection, payload.get("heartbeats", []))
            finally:
                connection.execute("UPDATE sync_meta SET value='0' WHERE key='apply_remote'")

    @staticmethod
    def _replace_heartbeats(connection, heartbeats) -> None:
        """Merges heartbeat observations without erasing the local centre's clients."""
        if not isinstance(heartbeats, list):
            return
        for row in heartbeats:
            if not isinstance(row, dict):
                continue
            connection.execute(
                """INSERT INTO kiosk_heartbeats
                   (client_ip, kiosk_name, status_code, time_string, last_seen_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(client_ip) DO UPDATE SET
                       kiosk_name=CASE WHEN excluded.last_seen_at >= kiosk_heartbeats.last_seen_at
                                       THEN excluded.kiosk_name ELSE kiosk_heartbeats.kiosk_name END,
                       status_code=CASE WHEN excluded.last_seen_at >= kiosk_heartbeats.last_seen_at
                                       THEN excluded.status_code ELSE kiosk_heartbeats.status_code END,
                       time_string=CASE WHEN excluded.last_seen_at >= kiosk_heartbeats.last_seen_at
                                       THEN excluded.time_string ELSE kiosk_heartbeats.time_string END,
                       last_seen_at=MAX(kiosk_heartbeats.last_seen_at, excluded.last_seen_at),
                       updated_at=CASE WHEN excluded.last_seen_at >= kiosk_heartbeats.last_seen_at
                                       THEN excluded.updated_at ELSE kiosk_heartbeats.updated_at END""",
                (
                    row.get("client_ip", ""), row.get("kiosk_name", ""),
                    row.get("status_code", 0), row.get("time_string", "00:00:00"),
                    row.get("last_seen_at", time.time()), row.get("updated_at", ""),
                ),
            )


    def apply_events(self, events: list[dict[str, Any]], heartbeats=None) -> int:
        """Applies a peer stream using Lamport versions and idempotent logical keys."""
        applied = 0
        failed_event = None
        try:
            with self.database.connection() as connection:
                current = connection.execute("SELECT value FROM sync_meta WHERE key='last_sequence'").fetchone()
                last_sequence = int(current["value"]) if current else 0
                connection.execute("UPDATE sync_meta SET value='1' WHERE key='apply_remote'")
                try:
                    for raw_event in events:
                        event = dict(raw_event)
                        failed_event = event
                        sequence = int(event["sequence"])
                        if sequence <= last_sequence:
                            continue
                        if sequence != last_sequence + 1:
                            raise ValueError(
                                f"Secuencia incompleta: se esperaba {last_sequence + 1} y llegó {sequence}."
                            )
                        event_id = str(event["event_id"])
                        entity = str(event["entity"])
                        operation = str(event["operation"])
                        if entity not in SYNC_TABLES or operation not in {"insert", "update", "delete"}:
                            raise ValueError("El evento contiene una entidad u operación no permitida.")
                        inserted = connection.execute(
                            "INSERT OR IGNORE INTO sync_inbox(event_id, source_sequence) VALUES (?, ?)",
                            (event_id, sequence),
                        ).rowcount
                        logical_clock = max(0, int(event.get("logical_clock", 0) or 0))
                        source_node_id = str(event.get("source_node_id") or "")
                        if inserted:
                            primary_key, columns = SYNC_TABLES[entity]
                            values = event.get("payload")
                            if not isinstance(values, dict):
                                raise ValueError(f"El payload de {entity} no es válido.")
                            values = dict(values)
                            if entity in SYNC_UID_TABLES and not values.get("sync_uid"):
                                values["sync_uid"] = _stable_sync_uid(entity, values)
                            record_key = str(event.get("record_key") or values.get(primary_key) or "")
                            if not record_key:
                                raise ValueError(f"El evento de {entity} no contiene una clave lógica.")
                            if primary_key == "sync_uid":
                                values["sync_uid"] = record_key
                            incoming_version = (logical_clock, source_node_id, event_id)
                            current_version = connection.execute(
                                """SELECT logical_clock, source_node_id, event_id, deleted
                                   FROM sync_record_versions WHERE entity=? AND record_key=?""",
                                (entity, record_key),
                            ).fetchone()
                            current_tuple = (
                                int(current_version["logical_clock"]),
                                str(current_version["source_node_id"] or ""),
                                str(current_version["event_id"] or ""),
                            ) if current_version else (0, "", "")
                            should_apply = incoming_version > current_tuple
                            if should_apply:
                                try:
                                    if operation == "delete":
                                        connection.execute(
                                            f"DELETE FROM {entity} WHERE {primary_key}=?",
                                            (record_key,),
                                        )
                                    else:
                                        missing = [column for column in columns if column not in values]
                                        if missing:
                                            raise ValueError(
                                                f"El payload de {entity} está incompleto: {', '.join(missing)}."
                                            )
                                        exists = connection.execute(
                                            f"SELECT 1 FROM {entity} WHERE {primary_key}=?",
                                            (record_key,),
                                        ).fetchone()
                                        if exists:
                                            updates = [column for column in columns if column != primary_key]
                                            if updates:
                                                connection.execute(
                                                    f"UPDATE {entity} SET " +
                                                    ", ".join(f"{column}=?" for column in updates) +
                                                    f" WHERE {primary_key}=?",
                                                    tuple(values[column] for column in updates) + (record_key,),
                                                )
                                        else:
                                            connection.execute(
                                                f"INSERT INTO {entity} ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
                                                tuple(values[column] for column in columns),
                                            )
                                    applied += 1
                                except sqlite3.IntegrityError as conflict:
                                    # Do not let one identity conflict block the rest of the journal.
                                    # Preserve the full incoming record for explicit reconciliation.
                                    connection.execute(
                                        """INSERT INTO sync_conflicts
                                           (event_id, entity, record_key, reason, payload, source_node_id, logical_clock)
                                           VALUES (?, ?, ?, ?, ?, ?, ?)""",
                                        (
                                            event_id, entity, record_key, str(conflict)[:1000],
                                            json.dumps(values, ensure_ascii=False),
                                            source_node_id, logical_clock,
                                        ),
                                    )
                                connection.execute(
                                    """INSERT INTO sync_record_versions
                                       (entity, record_key, logical_clock, source_node_id, event_id, deleted)
                                       VALUES (?, ?, ?, ?, ?, ?)
                                       ON CONFLICT(entity, record_key) DO UPDATE SET
                                           logical_clock=excluded.logical_clock,
                                           source_node_id=excluded.source_node_id,
                                           event_id=excluded.event_id,
                                           deleted=excluded.deleted""",
                                    (
                                        entity, record_key, logical_clock, source_node_id,
                                        event_id, 1 if operation == "delete" else 0,
                                    ),
                                )
                            clock_row = connection.execute(
                                "SELECT value FROM sync_meta WHERE key='logical_clock'"
                            ).fetchone()
                            local_clock = int(clock_row["value"]) if clock_row else 0
                            if logical_clock > local_clock:
                                connection.execute(
                                    "UPDATE sync_meta SET value=? WHERE key='logical_clock'",
                                    (str(logical_clock),),
                                )
                        last_sequence = sequence
                    connection.execute(
                        "UPDATE sync_meta SET value=? WHERE key='last_sequence'",
                        (str(last_sequence),),
                    )
                    connection.execute(
                        "UPDATE sync_meta SET value=? WHERE key='last_sync_at'",
                        (str(time.time()),),
                    )
                    self._replace_heartbeats(connection, heartbeats or [])
                finally:
                    connection.execute("UPDATE sync_meta SET value='0' WHERE key='apply_remote'")
        except Exception as exc:
            if failed_event is not None:
                try:
                    with self.database.connection() as connection:
                        connection.execute(
                            """INSERT INTO sync_conflicts
                               (event_id, entity, record_key, reason, payload, source_node_id, logical_clock)
                               VALUES (?, ?, ?, ?, ?, ?, ?)""",
                            (
                                str(failed_event.get("event_id", "unknown")),
                                str(failed_event.get("entity", "unknown")),
                                str(failed_event.get("record_key", "")),
                                str(exc)[:1000],
                                json.dumps(failed_event.get("payload", {}), ensure_ascii=False),
                                str(failed_event.get("source_node_id") or ""),
                                int(failed_event.get("logical_clock", 0) or 0),
                            ),
                        )
                except Exception:
                    logger.exception("No se pudo registrar el diagnóstico de sincronización.")
            raise
        return applied


    def pull_once(self) -> int:
        """Pulls the peer's journal; both paired centres run this loop."""
        import requests
        config = load_sync_config(self.config_path)
        role = str(config.get("role") or "")
        if role not in {"primary", "replica"} or not config.get("cluster_id") or not config.get("shared_secret"):
            return 0
        if role == "primary":
            peer_url = str(config.get("peer_url") or "").rstrip("/")
            peer_node_id = str(config.get("peer_node_id") or "")
        else:
            peer_url = str(config.get("primary_url") or "").rstrip("/")
            peer_node_id = str(config.get("primary_node_id") or "")
        if not peer_url or not peer_node_id:
            raise SyncUnavailableError("Este centro no tiene configurada la dirección del centro emparejado.")
        with self.database.connection() as connection:
            row = connection.execute("SELECT value FROM sync_meta WHERE key='last_sequence'").fetchone()
            last_sequence = int(row["value"]) if row else 0
            bootstrap_row = connection.execute(
                "SELECT value FROM sync_meta WHERE key='bootstrap_complete'"
            ).fetchone()
            bootstrap_complete = bool(int(bootstrap_row["value"])) if bootstrap_row else False
        bootstrap = role == "replica" and not bootstrap_complete
        body_obj = {
            "node_id": config["node_id"],
            "after_sequence": last_sequence,
            "bootstrap": bootstrap,
        }
        body = json.dumps(body_obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        sync_path = "/api/v1/sync/pull"
        headers = _signed_headers(config, "POST", sync_path, body)
        try:
            response = requests.post(
                peer_url + sync_path,
                data=body,
                headers=headers,
                timeout=(2, 8),
            )
        except requests.RequestException as exc:
            raise SyncUnavailableError(f"No se pudo sincronizar con el centro emparejado: {exc}") from exc
        try:
            payload = response.json()
        except ValueError as exc:
            raise SyncUnavailableError("El centro emparejado devolvió una respuesta de sincronización inválida.") from exc
        if response.status_code != 200 or not payload.get("ok"):
            raise SyncUnavailableError(payload.get("message") or f"Falló la sincronización (HTTP {response.status_code}).")
        if payload.get("bootstrap"):
            self.apply_snapshot(payload)
            return 1
        return self.apply_events(payload.get("events", []), payload.get("heartbeats", []))


def _backup_sqlite_database(database) -> Path:
    """Creates a consistent SQLite backup before destructive node reintegration."""
    database_path = Path(database.path)
    if not database_path.is_file():
        raise FileNotFoundError(f"No existe la base SQLite local: {database_path}")
    backup_path = database_path.with_name(
        f"{database_path.stem}.pre-rejoin-{int(time.time())}{database_path.suffix}"
    )
    with sqlite3.connect(str(database_path), timeout=10) as source:
        with sqlite3.connect(str(backup_path), timeout=10) as target:
            source.backup(target)
    return backup_path


def rejoin_as_replica(
    database,
    primary_url: str,
    path: Path | str | None = None,
) -> dict[str, Any]:
    """Safely replaces a former primary's database from the promoted authority.

    The caller must keep this old node isolated from kiosk traffic until this
    operation completes. The active primary must be the previously paired peer
    and must advertise a strictly newer authority epoch.
    """
    import requests

    config = load_sync_config(path)
    if config.get("role") != "primary":
        raise ValueError("Esta operación solo se utiliza en el antiguo nodo principal.")
    if not config.get("cluster_id") or not config.get("shared_secret"):
        raise ValueError("Esta instalación no pertenece a un grupo sincronizado.")
    expected_primary_id = str(config.get("peer_node_id") or "")
    if not expected_primary_id:
        raise ValueError("No se encuentra la identidad del centro emparejado.")

    url = check_primary_reachable(primary_url)
    try:
        status_response = requests.get(url + "/api/v1/sync/status", timeout=(3, 5))
        remote_status = status_response.json()
    except (requests.RequestException, ValueError) as exc:
        raise SyncUnavailableError(f"No se pudo verificar el nuevo principal: {exc}") from exc
    if status_response.status_code != 200:
        raise SyncUnavailableError(f"El estado del nuevo principal respondió HTTP {status_response.status_code}.")
    remote_role = str(remote_status.get("role") or "desconocido")
    remote_node_id = str(remote_status.get("node_id") or "")
    remote_peer_id = str(remote_status.get("peer_node_id") or "")
    remote_epoch = int(remote_status.get("epoch", 0))
    local_epoch = int(config.get("epoch", 1))
    if remote_role != "primary":
        raise ValueError(
            f"{url} no tiene autoridad principal: informa el rol «{remote_role}» "
            f"(nodo {remote_node_id or 'sin identidad'}, generación {remote_epoch}). "
            "Ejecuta la reintegración contra la PC que actualmente aparece como principal."
        )
    if str(remote_status.get("cluster_id") or "") != str(config.get("cluster_id") or ""):
        raise ValueError("El centro indicado pertenece a otro grupo de sincronización.")
    if remote_node_id != expected_primary_id:
        raise ValueError(
            "La dirección indicada no corresponde al centro emparejado. "
            f"Se esperaba el nodo {expected_primary_id} y respondió {remote_node_id or 'sin identidad'}."
        )
    if remote_peer_id != str(config.get("node_id") or ""):
        raise ValueError(
            "El principal vigente no reconoce a esta instalación como su réplica emparejada. "
            f"El principal informa peer_node_id={remote_peer_id or 'vacío'} y esta PC es {config.get('node_id')}."
        )
    if remote_epoch <= local_epoch:
        raise ValueError(
            f"El centro remoto tiene la generación {remote_epoch} y esta PC tiene la {local_epoch}. "
            "El destino aún no ha asumido una autoridad más reciente. "
            "Primero debe completarse la promoción del otro centro. No se modificó la base local."
        )

    body_obj = {
        "node_id": config["node_id"],
        "after_sequence": 0,
        "bootstrap": True,
    }
    body = json.dumps(body_obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    sync_path = "/api/v1/sync/pull"
    try:
        response = requests.post(
            url + sync_path,
            data=body,
            headers=_signed_headers(config, "POST", sync_path, body),
            timeout=(3, 20),
        )
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise SyncUnavailableError(f"No se pudo descargar la base del nuevo principal: {exc}") from exc
    if response.status_code != 200 or not payload.get("ok") or not payload.get("bootstrap"):
        raise SyncUnavailableError(
            payload.get("message") or f"El nuevo principal no entregó un snapshot válido (HTTP {response.status_code})."
        )

    backup_path = _backup_sqlite_database(database)
    engine = SyncEngine(database, config_path=path)
    try:
        engine.apply_snapshot(payload, allow_replace=True, clear_local_journal=True)
        new_config = dict(config)
        new_config.update({
            "role": "replica",
            "primary_url": url,
            "primary_node_id": expected_primary_id,
            "peer_node_id": "",
            "peer_url": "",
            "epoch": remote_epoch,
            "promotion": None,
        })
        save_sync_config(new_config, path)
    except Exception:
        # Restore the old database if applying the snapshot or persisting the
        # new role fails. The backup remains available for manual inspection.
        database_path = Path(database.path)
        with sqlite3.connect(str(backup_path), timeout=10) as source:
            with sqlite3.connect(str(database_path), timeout=10) as target:
                source.backup(target)
        raise

    engine.config.update(new_config)
    return {
        "node_id": new_config["node_id"],
        "primary_node_id": expected_primary_id,
        "epoch": remote_epoch,
        "backup_path": str(backup_path),
        "sequence": int(payload.get("sequence", 0)),
    }


def forward_database_write(database, method_name: str, args: tuple, kwargs: dict):
    import requests
    config = load_sync_config()
    if config.get("role") != "replica":
        raise RuntimeError("La operación remota solo es válida desde una réplica.")
    if method_name not in REMOTE_WRITE_METHODS:
        raise PermissionError("La operación solicitada no está permitida para replicación.")
    primary_url = str(config.get("primary_url") or "").rstrip("/")
    body_obj = {"node_id": config["node_id"], "method": method_name, "args": list(args), "kwargs": kwargs}
    body = json.dumps(body_obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    path = "/api/v1/sync/execute"
    try:
        response = requests.post(
            primary_url + path,
            data=body,
            headers=_signed_headers(config, "POST", path, body),
            timeout=(3, 12),
        )
    except requests.RequestException as exc:
        raise SyncUnavailableError(f"No se pudo guardar el cambio en el nodo principal: {exc}") from exc
    try:
        result = response.json()
    except ValueError as exc:
        raise SyncUnavailableError("El principal devolvió una respuesta inválida.") from exc
    if response.status_code == 409:
        raise sqlite3.IntegrityError(result.get("message", "Conflicto de integridad en el nodo principal."))
    if response.status_code == 400:
        raise ValueError(result.get("message", "El nodo principal rechazó los datos."))
    if response.status_code != 200 or not result.get("ok"):
        raise SyncUnavailableError(result.get("message") or f"No se guardó el cambio (HTTP {response.status_code}).")
    # Apply the just-committed event batch immediately when possible; the
    # periodic replicator remains responsible for recovery after transient errors.
    try:
        SyncEngine(database).pull_once()
    except Exception:
        logger.debug("El cambio se guardó en el principal; la réplica lo aplicará en el siguiente ciclo.", exc_info=True)
    return result.get("result")


class SyncReplicator:
    """Background pull loop used only by a replica installation."""
    def __init__(self, engine: SyncEngine, stop_event, interval: float | None = None):
        self.engine = engine
        self.stop_event = stop_event
        self.interval = max(0.5, float(interval or engine.config.get("poll_interval_seconds", 1.5)))
        self.last_error = ""

    def _store_last_error(self, message: str) -> None:
        try:
            with self.engine.database.connection() as connection:
                connection.execute(
                    "UPDATE sync_meta SET value=? WHERE key='last_error'",
                    (str(message or "")[:1000],),
                )
        except Exception:
            logger.exception("No se pudo guardar el diagnóstico de sincronización.")

    def run(self):
        while not self.stop_event.is_set():
            try:
                self.engine.pull_once()
                self.last_error = ""
                self._store_last_error("")
            except Exception as exc:
                self.last_error = str(exc)
                self._store_last_error(self.last_error)
                logger.warning("Sincronización con el principal pendiente: %s", exc)
            self.stop_event.wait(self.interval)
