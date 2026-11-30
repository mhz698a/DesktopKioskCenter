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

SYNC_TABLES = {
    "internal_students": ("id", ("id", "nombres", "apellidos", "facultad", "expediente", "email", "created_at")),
    "internal_staff": ("id", ("id", "nombres", "apellidos", "facultad", "numero_empleado", "email", "tipo_usuario", "created_at")),
    "external_users": ("id", ("id", "nombres", "apellidos", "email", "tipo_usuario", "universidad", "created_at")),
    "faculties": ("id", ("id", "name")),
    "external_user_types": ("id", ("id", "name", "requires_university")),
    "universities": ("id", ("id", "name")),
    "kiosk_status_codes": ("status_code", ("status_code", "label")),
    "managed_kiosks": ("id", ("id", "name", "host", "port", "token", "sort_order")),
    "received_logins": ("id", ("id", "received_at", "kiosk_name", "client_ip", "identifier", "user_type", "action", "result", "message", "request_id")),
    "access_logs": ("id", ("id", "accessed_at", "kiosk_name", "nombres", "apellidos", "expediente", "facultad", "universidad_externa", "tipo_usuario", "request_id")),
}

REMOTE_WRITE_METHODS = frozenset({
    "update_kiosk_status_label", "replace_managed_kiosks",
    "record_kiosk_heartbeat",
    "delete_kiosk_heartbeats",
    "add_faculty", "rename_faculty", "delete_faculty",
    "add_external_user_type", "update_external_user_type",
    "set_external_user_type_requires_university",
    "rename_external_user_type", "delete_external_user_type",
    "add_university", "rename_university", "delete_university",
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
    """Authenticates a peer request and rejects stale or replayed nonces."""
    if config.get("role") != "primary" or not config.get("shared_secret"):
        return False
    node_id = str(request.headers.get("X-Sync-Node") or "")
    if not node_id or node_id != str(config.get("peer_node_id") or ""):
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
            connection.execute(
                "DELETE FROM sync_nonces WHERE created_at < ?",
                (time.time() - 86400,),
            )
            connection.execute(
                "INSERT INTO sync_nonces (node_id, nonce, created_at) VALUES (?, ?, ?)",
                (node_id, nonce, time.time()),
            )
    except sqlite3.IntegrityError:
        return False
    return True


def install_sync_schema(database, config_path: Path | str | None = None) -> None:
    """Creates the durable event journal and row triggers after legacy migrations."""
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
                resolved_at TEXT
            );
            INSERT OR IGNORE INTO sync_meta(key, value) VALUES ('apply_remote', '0');
            INSERT OR IGNORE INTO sync_meta(key, value) VALUES ('last_sequence', '0');
            INSERT OR IGNORE INTO sync_meta(key, value) VALUES ('bootstrap_complete', '0');
            INSERT OR IGNORE INTO sync_meta(key, value) VALUES ('last_sync_at', '0');
            INSERT OR IGNORE INTO sync_meta(key, value) VALUES ('last_error', '');
            """
        )
        for table, (primary_key, columns) in SYNC_TABLES.items():
            table_literal = table.replace("'", "''")
            key_new = f"CAST(NEW.{primary_key} AS TEXT)"
            key_old = f"CAST(OLD.{primary_key} AS TEXT)"
            payload_new = ", ".join(f"'{column}', NEW.{column}" for column in columns)
            payload_old = ", ".join(f"'{column}', OLD.{column}" for column in columns)
            guard = "COALESCE((SELECT value FROM sync_meta WHERE key='apply_remote'), '0') <> '1'"
            connection.executescript(f"""
                CREATE TRIGGER IF NOT EXISTS trg_sync_{table}_insert
                AFTER INSERT ON {table}
                WHEN {guard}
                BEGIN
                    INSERT INTO sync_outbox(event_id, source_node_id, entity, operation, record_key, payload)
                    VALUES(lower(hex(randomblob(16))),
                        COALESCE((SELECT value FROM sync_meta WHERE key='node_id'), 'local'),
                        '{table_literal}', 'insert', {key_new}, json_object({payload_new}));
                END;

                CREATE TRIGGER IF NOT EXISTS trg_sync_{table}_update
                AFTER UPDATE ON {table}
                WHEN {guard}
                BEGIN
                    INSERT INTO sync_outbox(event_id, source_node_id, entity, operation, record_key, payload)
                    VALUES(lower(hex(randomblob(16))),
                        COALESCE((SELECT value FROM sync_meta WHERE key='node_id'), 'local'),
                        '{table_literal}', 'update', {key_new}, json_object({payload_new}));
                END;

                CREATE TRIGGER IF NOT EXISTS trg_sync_{table}_delete
                AFTER DELETE ON {table}
                WHEN {guard}
                BEGIN
                    INSERT INTO sync_outbox(event_id, source_node_id, entity, operation, record_key, payload)
                    VALUES(lower(hex(randomblob(16))),
                        COALESCE((SELECT value FROM sync_meta WHERE key='node_id'), 'local'),
                        '{table_literal}', 'delete', {key_old}, json_object({payload_old}));
                END;
            """)
        connection.execute(
            "INSERT OR REPLACE INTO sync_meta(key, value) VALUES ('node_id', ?)",
            (str(load_sync_config(config_path).get("node_id", "local")),),
        )


class SyncEngine:
    def __init__(self, database, config_path: Path | str | None = None):
        self.database = database
        self.config_path = Path(config_path) if config_path is not None else None
        self.config = load_sync_config(self.config_path)
        install_sync_schema(database, self.config_path)

    def status(self) -> dict[str, Any]:
        config = load_sync_config(self.config_path)
        self.config.update(config)
        role = str(config.get("role", "standalone"))
        node_id = str(config.get("node_id", ""))
        peer_node_id = str(config.get("peer_node_id") or config.get("primary_node_id") or "")
        now = time.time()

        with self.database.connection() as connection:
            latest_row = connection.execute(
                "SELECT COALESCE(MAX(sequence), 0) AS value FROM sync_outbox"
            ).fetchone()
            local_outbox_count = connection.execute(
                "SELECT COUNT(*) FROM sync_outbox"
            ).fetchone()[0]
            sync_conflict_count = connection.execute(
                "SELECT COUNT(*) FROM sync_conflicts"
            ).fetchone()[0]
            last_row = connection.execute(
                "SELECT value FROM sync_meta WHERE key='last_sequence'"
            ).fetchone()
            sync_at_row = connection.execute(
                "SELECT value FROM sync_meta WHERE key='last_sync_at'"
            ).fetchone()
            error_row = connection.execute(
                "SELECT value FROM sync_meta WHERE key='last_error'"
            ).fetchone()
            peer_row = None
            if role == "primary" and peer_node_id:
                peer_row = connection.execute(
                    "SELECT last_ack_sequence, last_seen_at FROM sync_peer_state WHERE node_id=?",
                    (peer_node_id,),
                ).fetchone()

        latest_sequence = int(latest_row["value"])
        last_sequence = int(last_row["value"]) if last_row else 0
        last_sync_at = float(sync_at_row["value"]) if sync_at_row else 0.0

        if role == "primary":
            acknowledged = int(peer_row["last_ack_sequence"]) if peer_row else 0
            peer_last_seen = float(peer_row["last_seen_at"]) if peer_row else 0.0
            pending = max(0, latest_sequence - acknowledged) if peer_node_id else latest_sequence
            peer_online = bool(peer_node_id and now - peer_last_seen <= 6.0)
        elif role == "replica":
            acknowledged = last_sequence
            pending = int(local_outbox_count)
            peer_online = bool(last_sync_at and now - last_sync_at <= 6.0)
        else:
            acknowledged = 0
            pending = int(local_outbox_count)
            peer_online = False

        return {
            "node_id": node_id,
            "cluster_id": config.get("cluster_id", ""),
            "role": role,
            "primary_url": config.get("primary_url", ""),
            "peer_node_id": peer_node_id,
            "latest_local_sequence": latest_sequence,
            "last_applied_sequence": last_sequence,
            "last_ack_sequence": acknowledged,
            "last_sync_at": last_sync_at,
            "peer_last_seen_at": peer_last_seen if role == "primary" else last_sync_at,
            "peer_online": peer_online,
            "last_error": str(error_row["value"]) if error_row else "",
            "outbox_events": pending,
            "sync_conflicts": int(sync_conflict_count),
            "bootstrap_complete": self._bootstrap_complete(),
            "paired": bool(config.get("cluster_id") and config.get("shared_secret")),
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
        if self.config.get("role") != "primary":
            raise ValueError("Este nodo no tiene autoridad principal.")
        if requesting_node != str(self.config.get("peer_node_id") or ""):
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
                return {"ok": True, "bootstrap": True, "sequence": latest, "snapshot": snapshot, "heartbeats": heartbeats}
            events = [
                {
                    "sequence": int(row["sequence"]),
                    "event_id": row["event_id"],
                    "source_node_id": row["source_node_id"],
                    "entity": row["entity"],
                    "operation": row["operation"],
                    "record_key": row["record_key"],
                    "payload": json.loads(row["payload"]),
                    "created_at": row["created_at"],
                }
                for row in connection.execute(
                    """SELECT sequence, event_id, source_node_id, entity, operation,
                              record_key, payload, created_at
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
        snapshot = payload.get("snapshot")
        if not isinstance(snapshot, dict):
            raise ValueError("El snapshot recibido está incompleto.")
        if self._local_data_exists() and not allow_replace:
            raise BootstrapConflictError(
                "Esta base ya contiene usuarios o historial. Se requiere consolidar esos datos antes del emparejamiento."
            )
        with self.database.connection() as connection:
            connection.execute("UPDATE sync_meta SET value='1' WHERE key='apply_remote'")
            try:
                # Heartbeats reference kiosk_status_codes, so clear them before
                # replacing the replicated status catalog.
                connection.execute("DELETE FROM kiosk_heartbeats")
                for table, (primary_key, columns) in SYNC_TABLES.items():
                    rows = snapshot.get(table)
                    if not isinstance(rows, list):
                        raise ValueError(f"El snapshot no contiene {table}.")
                    connection.execute(f"DELETE FROM {table}")
                    if rows:
                        placeholders = ", ".join("?" for _ in columns)
                        names = ", ".join(columns)
                        connection.executemany(
                            f"INSERT INTO {table} ({names}) VALUES ({placeholders})",
                            [tuple(row.get(column) for column in columns) for row in rows],
                        )
                connection.execute("DELETE FROM sync_inbox")
                if clear_local_journal:
                    connection.execute("DELETE FROM sync_outbox")
                    connection.execute("DELETE FROM sync_peer_state")
                    connection.execute("DELETE FROM sync_conflicts")
                connection.execute(
                    "UPDATE sync_meta SET value=? WHERE key='last_sequence'",
                    (str(int(payload.get("sequence", 0))),),
                )
                connection.execute(
                    "UPDATE sync_meta SET value='1' WHERE key='bootstrap_complete'"
                )
                connection.execute(
                    "UPDATE sync_meta SET value=? WHERE key='last_sync_at'",
                    (str(time.time()),),
                )
                self._replace_heartbeats(connection, payload.get("heartbeats", []))
            finally:
                connection.execute("UPDATE sync_meta SET value='0' WHERE key='apply_remote'")

    @staticmethod
    def _replace_heartbeats(connection, heartbeats) -> None:
        if not isinstance(heartbeats, list):
            return
        connection.execute("DELETE FROM kiosk_heartbeats")
        for row in heartbeats:
            connection.execute(
                """INSERT INTO kiosk_heartbeats
                   (client_ip, kiosk_name, status_code, time_string, last_seen_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    row.get("client_ip", ""), row.get("kiosk_name", ""),
                    row.get("status_code", 0), row.get("time_string", "00:00:00"),
                    row.get("last_seen_at", time.time()),
                    row.get("updated_at", ""),
                ),
            )

    def apply_events(self, events: list[dict[str, Any]], heartbeats=None) -> int:
        applied = 0
        failed_event = None
        try:
            with self.database.connection() as connection:
                current = connection.execute(
                    "SELECT value FROM sync_meta WHERE key='last_sequence'"
                ).fetchone()
                last_sequence = int(current["value"]) if current else 0
                connection.execute("UPDATE sync_meta SET value='1' WHERE key='apply_remote'")
                try:
                    for event in events:
                        failed_event = event
                        sequence = int(event["sequence"])
                        event_id = str(event["event_id"])
                        entity = str(event["entity"])
                        operation = str(event["operation"])
                        if entity not in SYNC_TABLES or operation not in {"insert", "update", "delete"}:
                            raise ValueError("El evento contiene una entidad u operación no permitida.")
                        if sequence <= last_sequence:
                            continue
                        if sequence != last_sequence + 1:
                            raise ValueError(
                                f"Secuencia incompleta: se esperaba {last_sequence + 1} y llegó {sequence}."
                            )
                        inserted = connection.execute(
                            "INSERT OR IGNORE INTO sync_inbox(event_id, source_sequence) VALUES (?, ?)",
                            (event_id, sequence),
                        ).rowcount
                        if inserted:
                            primary_key, columns = SYNC_TABLES[entity]
                            record_key = str(event["record_key"])
                            if operation == "delete":
                                connection.execute(
                                    f"DELETE FROM {entity} WHERE {primary_key} = ?",
                                    (record_key,),
                                )
                            else:
                                values = event.get("payload")
                                if not isinstance(values, dict) or any(column not in values for column in columns):
                                    raise ValueError(f"El payload de {entity} está incompleto.")
                                names = ", ".join(columns)
                                placeholders = ", ".join("?" for _ in columns)
                                updates = ", ".join(
                                    f"{column}=excluded.{column}" for column in columns if column != primary_key
                                )
                                connection.execute(
                                    f"""INSERT INTO {entity} ({names}) VALUES ({placeholders})
                                        ON CONFLICT({primary_key}) DO UPDATE SET {updates}""",
                                    tuple(values[column] for column in columns),
                                )
                            applied += 1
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
            # Record the failure after the failed event transaction rolls back.
            # Otherwise the conflict row would be rolled back with the batch.
            if failed_event is not None:
                try:
                    with self.database.connection() as connection:
                        connection.execute(
                            """INSERT INTO sync_conflicts(event_id, entity, record_key, reason)
                               VALUES (?, ?, ?, ?)""",
                            (
                                str(failed_event.get("event_id", "unknown")),
                                str(failed_event.get("entity", "unknown")),
                                str(failed_event.get("record_key", "")),
                                str(exc)[:1000],
                            ),
                        )
                except Exception:
                    logger.exception("No se pudo registrar el conflicto de sincronización.")
            raise
        return applied

    def pull_once(self) -> int:
        import requests
        config = load_sync_config(self.config_path)
        if config.get("role") != "replica":
            return 0
        primary_url = str(config.get("primary_url") or "").rstrip("/")
        if not primary_url or not config.get("shared_secret"):
            raise SyncUnavailableError("La réplica no tiene configurado el nodo principal.")
        with self.database.connection() as connection:
            row = connection.execute("SELECT value FROM sync_meta WHERE key='last_sequence'").fetchone()
            last_sequence = int(row["value"]) if row else 0
            bootstrap_row = connection.execute(
                "SELECT value FROM sync_meta WHERE key='bootstrap_complete'"
            ).fetchone()
            bootstrap_complete = bool(int(bootstrap_row["value"])) if bootstrap_row else False
        body_obj = {
            "node_id": config["node_id"],
            "after_sequence": last_sequence,
            "bootstrap": not bootstrap_complete,
        }
        body = json.dumps(body_obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        path = "/api/v1/sync/pull"
        headers = _signed_headers(config, "POST", path, body)
        try:
            response = requests.post(
                primary_url + path,
                data=body,
                headers=headers,
                timeout=(2, 8),
            )
        except requests.RequestException as exc:
            raise SyncUnavailableError(f"No se pudo sincronizar con el principal: {exc}") from exc
        try:
            payload = response.json()
        except ValueError as exc:
            raise SyncUnavailableError("El principal devolvió una respuesta de sincronización inválida.") from exc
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
