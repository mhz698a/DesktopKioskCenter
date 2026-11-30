"""Gestión de dos instancias aisladas de DesktopKioskCenter para DevTools."""
from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from .lab_proxy import LabProxy


APP_NAME = "DesktopKioskCenter"
LAB_FOLDER = "DevLab"
PROFILE_NAMES = {1: "PC1", 2: "PC2"}


def _user_data_root() -> Path:
    if os.name == "nt":
        return Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
    return Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))


def get_lab_root() -> Path:
    return _user_data_root() / APP_NAME / LAB_FOLDER


def validate_lab_profile_path(
    profile_path: Path | str,
    root: Path | str | None = None,
) -> Path:
    """Resuelve un perfil y rechaza cualquier ruta fuera del directorio DevLab."""
    lab_root = Path(root) if root is not None else get_lab_root()
    lab_root = lab_root.expanduser().resolve()
    candidate = Path(profile_path).expanduser().resolve()
    try:
        relative = candidate.relative_to(lab_root)
    except ValueError as exc:
        raise ValueError("DevTools solo puede usar perfiles dentro de DesktopKioskCenter/DevLab.") from exc
    if not relative.parts or relative.parts[0] in {"", ".", ".."}:
        raise ValueError("La ruta no identifica una sesión aislada del laboratorio.")
    if relative.parts[0].casefold().startswith("session-") is False:
        raise ValueError("El perfil debe pertenecer a una carpeta Session-* de DevLab.")
    if candidate == (_user_data_root() / APP_NAME).resolve():
        raise ValueError("La carpeta de datos de producción está protegida.")
    return candidate


def find_free_port(excluded: set[int] | None = None) -> int:
    excluded = excluded or set()
    for _attempt in range(100):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            port = int(listener.getsockname()[1])
        if port not in excluded:
            return port
    raise RuntimeError("No se pudo reservar un puerto local exclusivo para DevTools.")


def http_json(url: str, timeout: float = 0.5) -> dict[str, Any]:
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("El endpoint devolvió una respuesta JSON inesperada.")
    return payload


def http_post_json(
    url: str,
    payload: dict[str, Any],
    timeout: float = 8.0,
) -> tuple[int, dict[str, Any]]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        response = urllib.request.urlopen(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        response = exc
    with response:
        result = json.loads(response.read().decode("utf-8"))
        if not isinstance(result, dict):
            raise ValueError("El endpoint devolvió una respuesta JSON inesperada.")
        return int(response.status), result


def compare_profile_databases(
    first_database: Path | str,
    second_database: Path | str,
) -> list[dict[str, Any]]:
    """Compara filas completas de todas las tablas declaradas como replicables."""
    from sync_engine import SYNC_TABLES

    paths = (Path(first_database), Path(second_database))
    if not all(path.is_file() for path in paths):
        return [
            {"table": table, "pc1": None, "pc2": None, "equal": False}
            for table in SYNC_TABLES
        ]

    connections = [
        sqlite3.connect(str(path), timeout=0.75)
        for path in paths
    ]
    # Heartbeats are replicated in a dedicated payload rather than the event
    # journal, so verify them separately from SYNC_TABLES.
    comparison_tables = dict(SYNC_TABLES)
    comparison_tables["kiosk_heartbeats"] = (
        "client_ip",
        ("client_ip", "kiosk_name", "status_code", "time_string", "last_seen_at", "updated_at"),
    )
    try:
        results = []
        for table, (primary_key, columns) in comparison_tables.items():
            rows = []
            for connection in connections:
                query = (
                    f"SELECT {', '.join(columns)} FROM {table} "
                    f"ORDER BY {primary_key}"
                )
                try:
                    rows.append(connection.execute(query).fetchall())
                except sqlite3.Error:
                    rows.append(None)
            first, second = rows
            results.append({
                "table": table,
                "pc1": len(first) if first is not None else None,
                "pc2": len(second) if second is not None else None,
                "equal": first is not None and second is not None and first == second,
            })
        return results
    finally:
        for connection in connections:
            connection.close()


class LabManager:
    """Controla sesiones, procesos de centros, proxy y recuperación de autoridad."""

    def __init__(self):
        self.lab_root = get_lab_root()
        self.session_dir: Path | None = None
        self.profiles: dict[int, Path] = {}
        self.ports: dict[int, int] = {}
        self.processes: dict[int, subprocess.Popen | None] = {1: None, 2: None}
        self._log_handles: dict[int, Any] = {}
        self.proxy_port: int | None = None
        self.proxy: LabProxy | None = None
        self.active_primary_index: int | None = None
        self.isolated_primary_index: int | None = None

    def _create_session(self) -> None:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.session_dir = self.lab_root / f"Session-{stamp}-{uuid.uuid4().hex[:6]}"
        self.session_dir.mkdir(parents=True, exist_ok=False)
        self.profiles = {
            index: validate_lab_profile_path(
                self.session_dir / PROFILE_NAMES[index],
                self.lab_root,
            )
            for index in (1, 2)
        }
        for profile in self.profiles.values():
            profile.mkdir(parents=True, exist_ok=True)
        metadata = {
            "created_at": datetime.now().astimezone().isoformat(),
            "profiles": {str(index): str(path) for index, path in self.profiles.items()},
            "purpose": "Isolated two-node DesktopKioskCenter synchronization lab",
        }
        (self.session_dir / "session.json").write_text(
            json.dumps(metadata, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    def _ensure_session(self) -> None:
        if self.session_dir is None:
            self._create_session()
            return
        validate_lab_profile_path(self.session_dir / "PC1", self.lab_root)
        for path in self.profiles.values():
            path.mkdir(parents=True, exist_ok=True)

    def _config_path(self, index: int) -> Path:
        return self.profiles[index] / "sync_config.json"

    def _database_path(self, index: int) -> Path:
        return self.profiles[index] / "desktopkioskcenter.sqlite3"

    def _read_config(self, index: int) -> dict[str, Any]:
        from sync_engine import load_sync_config
        return load_sync_config(self._config_path(index))

    def _write_config(self, index: int, config: dict[str, Any]) -> None:
        from sync_engine import save_sync_config
        save_sync_config(config, self._config_path(index))

    def _python_executable(self) -> str:
        executable = Path(sys.executable)
        if os.name == "nt" and executable.name.lower() == "python.exe":
            windowless = executable.with_name("pythonw.exe")
            if windowless.is_file():
                return str(windowless)
        return str(executable)

    def _start_process(self, index: int) -> None:
        profile = validate_lab_profile_path(self.profiles[index], self.lab_root)
        port = self.ports[index]
        environment = os.environ.copy()
        environment.update({
            "DESKTOPKIOSKCENTER_DEVTOOLS": "1",
            "DESKTOPKIOSKCENTER_DEVTOOLS_DATA_DIR": str(profile),
            "DESKTOPKIOSKCENTER_LAB_LABEL": f"PC{index}",
            "DESKTOPKIOSKCENTER_API_HOST": "127.0.0.1",
            "DESKTOPKIOSKCENTER_API_PORT": str(port),
            "PYTHONUNBUFFERED": "1",
        })
        project_root = Path(__file__).resolve().parents[1]
        log_path = profile / "desktopkioskcenter.log"
        log_handle = log_path.open("a", encoding="utf-8")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            process = subprocess.Popen(
                [self._python_executable(), str(project_root / "main.py")],
                cwd=str(project_root),
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                creationflags=flags,
            )
        except Exception:
            log_handle.close()
            raise
        self.processes[index] = process
        self._log_handles[index] = log_handle

    def _stop_process(self, index: int) -> None:
        process = self.processes.get(index)
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
        self.processes[index] = None
        handle = self._log_handles.pop(index, None)
        if handle is not None:
            handle.close()

    def _wait_for_api(self, index: int, timeout: float = 18.0) -> None:
        deadline = time.monotonic() + timeout
        url = f"http://127.0.0.1:{self.ports[index]}/ping"
        while time.monotonic() < deadline:
            process = self.processes.get(index)
            if process is None or process.poll() is not None:
                log_path = self.profiles[index] / "desktopkioskcenter.log"
                detail = ""
                if log_path.is_file():
                    detail = log_path.read_text(encoding="utf-8", errors="replace")[-1800:]
                raise RuntimeError(
                    f"El proceso PC{index} terminó antes de iniciar el API.\n{detail}"
                )
            try:
                payload = http_json(url, timeout=0.35)
                if payload.get("status") == "ok":
                    return
            except (OSError, ValueError, urllib.error.URLError):
                time.sleep(0.2)
        raise TimeoutError(f"PC{index} no abrió el servicio HTTP en el tiempo esperado.")

    def _start_proxy(self) -> None:
        if self.active_primary_index is None:
            raise RuntimeError("No se ha determinado el centro principal del escenario.")
        active_port = self.ports[self.active_primary_index]
        self.proxy_port = find_free_port(set(self.ports.values()))
        self.proxy = LabProxy(self.proxy_port, "127.0.0.1", active_port)

    @property
    def proxy_url(self) -> str:
        if self.proxy_port is None:
            raise RuntimeError("El proxy del laboratorio no está iniciado.")
        return f"http://127.0.0.1:{self.proxy_port}"

    def start_lab(self) -> str:
        """Inicia dos procesos aislados y empareja la réplica mediante HTTP real."""
        self.stop_all()
        self._ensure_session()

        from sync_engine import configure_primary, join_primary

        config_paths = {index: self._config_path(index) for index in (1, 2)}
        configs = {index: self._read_config(index) for index in (1, 2)}
        primary_indices = [i for i, config in configs.items() if config.get("role") == "primary"]
        pairing_code = ""

        if not primary_indices:
            if any(config.get("role") == "replica" for config in configs.values()):
                raise RuntimeError("El escenario tiene una réplica pero no tiene un centro principal.")
            primary_index = 1
            replica_index = 2
            pairing = configure_primary(config_paths[primary_index])
            pairing_code = pairing["pairing_code"]
            configs[primary_index] = self._read_config(primary_index)
        elif len(primary_indices) == 1:
            primary_index = primary_indices[0]
            replica_index = 2 if primary_index == 1 else 1
            secondary = configs[replica_index]
            if secondary.get("role") == "standalone":
                pairing = configure_primary(config_paths[primary_index])
                pairing_code = pairing["pairing_code"]
                configs[primary_index] = self._read_config(primary_index)
            elif secondary.get("role") == "replica":
                primary = configs[primary_index]
                if secondary.get("cluster_id") != primary.get("cluster_id"):
                    raise RuntimeError("Los perfiles pertenecen a grupos diferentes; no se emparejarán automáticamente.")
                if secondary.get("primary_node_id") != primary.get("node_id"):
                    raise RuntimeError("La réplica no reconoce al principal guardado en este perfil.")
                if primary.get("peer_node_id") != secondary.get("node_id"):
                    raise RuntimeError("La identidad de la réplica no coincide con la registrada por el principal.")
            else:
                raise RuntimeError("La configuración de roles de ambos perfiles no es válida.")
        else:
            first, second = configs[1], configs[2]
            if first.get("cluster_id") != second.get("cluster_id"):
                raise RuntimeError("Hay dos principales de grupos distintos. Se detuvo el laboratorio por seguridad.")
            epochs = {1: int(first.get("epoch", 1)), 2: int(second.get("epoch", 1))}
            if epochs[1] == epochs[2]:
                raise RuntimeError(
                    "Ambos perfiles se declaran principales con la misma generación. "
                    "No se iniciará ninguno para evitar split-brain."
                )
            primary_index = max(epochs, key=epochs.get)
            replica_index = 2 if primary_index == 1 else 1
            if configs[primary_index].get("peer_node_id") != configs[replica_index].get("node_id"):
                raise RuntimeError("La autoridad de mayor generación no reconoce al otro perfil.")
            self.isolated_primary_index = replica_index

        self.active_primary_index = primary_index
        self.ports = {}
        for index in (1, 2):
            self.ports[index] = find_free_port(set(self.ports.values()))
        self._start_proxy()

        active_config = self._read_config(primary_index)
        secondary_config = self._read_config(replica_index)
        secondary_role = secondary_config.get("role")
        launch_indices = [primary_index]
        if secondary_role in {"replica", "standalone"}:
            launch_indices.append(replica_index)
        elif secondary_role == "primary":
            # The previous authority remains isolated until explicit reintegration.
            pass
        else:
            raise RuntimeError("El segundo perfil tiene un rol no reconocido.")

        if secondary_role == "replica":
            secondary_config["primary_url"] = self.proxy_url
            self._write_config(replica_index, secondary_config)

        try:
            for index in launch_indices:
                self._start_process(index)
            for index in launch_indices:
                self._wait_for_api(index)

            if pairing_code:
                join_primary(
                    self.proxy_url,
                    pairing_code,
                    path=config_paths[replica_index],
                    advertised_url=f"http://127.0.0.1:{self.ports[replica_index]}",
                )
            elif secondary_role == "standalone":
                raise RuntimeError("No se pudo preparar el código de emparejamiento.")

            self.isolated_primary_index = (
                replica_index if configs[replica_index].get("role") == "primary" else self.isolated_primary_index
            )
        except Exception:
            self.stop_all()
            raise

        return str(self.session_dir)

    def stop_all(self) -> None:
        for index in (1, 2):
            self._stop_process(index)
        if self.proxy is not None:
            self.proxy.stop()
            self.proxy = None
        self.proxy_port = None

    def set_network_enabled(self, enabled: bool) -> None:
        if self.proxy is None:
            raise RuntimeError("Primero inicia el escenario.")
        self.proxy.set_enabled(enabled)

    @property
    def network_enabled(self) -> bool:
        return bool(self.proxy and self.proxy.enabled)

    def is_running(self, index: int) -> bool:
        process = self.processes.get(index)
        return process is not None and process.poll() is None

    def stop_node(self, index: int) -> None:
        if index not in (1, 2) or index not in self.profiles:
            raise ValueError("Selecciona un nodo del escenario activo.")
        self._stop_process(index)

    def start_node(self, index: int) -> None:
        if index not in (1, 2) or index not in self.profiles or self.proxy is None:
            raise RuntimeError("Primero inicia el escenario completo.")
        if index == self.isolated_primary_index:
            raise RuntimeError(
                "El antiguo principal debe permanecer aislado hasta completar su reintegración."
            )
        if self.is_running(index):
            return
        role = self._read_config(index).get("role")
        if role == "primary" and index != self.active_primary_index:
            raise RuntimeError(
                "Este perfil conserva una autoridad anterior. Usa la acción de reintegración."
            )
        if role == "replica" and self.active_primary_index is None:
            raise RuntimeError("No hay un centro principal activo para iniciar la réplica.")
        self._start_process(index)
        self._wait_for_api(index)

    def restart_node(self, index: int) -> None:
        if index == self.isolated_primary_index:
            raise RuntimeError(
                "No se puede reiniciar el antiguo principal antes de reintegrarlo."
            )
        if not self.is_running(index):
            self.start_node(index)
            return
        self._stop_process(index)
        self.start_node(index)


    def node_status(self, index: int) -> dict[str, Any]:
        if index not in self.profiles:
            return {"role": "sin iniciar", "running": False}
        config = self._read_config(index)
        data = {
            "role": config.get("role", "standalone"),
            "node_id": config.get("node_id", ""),
            "epoch": int(config.get("epoch", 1)),
            "running": self.is_running(index),
            "paired": bool(config.get("cluster_id") and config.get("shared_secret")),
            "api": None,
            "error": "",
        }
        if data["running"]:
            try:
                data["api"] = http_json(
                    f"http://127.0.0.1:{self.ports[index]}/api/v1/sync/status",
                    timeout=0.35,
                )
            except (OSError, ValueError, urllib.error.URLError) as exc:
                data["error"] = str(exc)
        return data

    def table_comparison(self) -> list[dict[str, Any]]:
        if not self.profiles:
            return []
        return compare_profile_databases(
            self._database_path(1),
            self._database_path(2),
        )

    def generate_demo_data(self) -> dict[str, int]:
        """Genera un lote de logs en el principal activo para ejercitar replicación masiva."""
        index = self.active_primary_index
        if index is None or not self.is_running(index):
            raise RuntimeError("El centro principal debe estar activo para generar datos de prueba.")

        from database import Database
        from devtools.seed_fake_statistics import remove_previous_demo_data, seed_demo_data

        database = Database(
            db_path=self._database_path(index),
            legacy_dir=self.profiles[index],
            sync_config_path=self._config_path(index),
        )
        database.initialize()
        removed_accesses, removed_logins = remove_previous_demo_data(database)
        generated = seed_demo_data(database, days=90)
        return {
            "generated": int(generated),
            "removed_accesses": int(removed_accesses),
            "removed_logins": int(removed_logins),
        }

    def verify_registration_with_replica_offline(self) -> dict[str, Any]:
        """Registra un alumno en el principal con PC2 detenida y verifica su réplica al volver."""
        primary_index = self.active_primary_index
        if primary_index is None or self.proxy is None or not self.network_enabled:
            raise RuntimeError("Inicia el escenario y restablece la red antes de probar el registro.")
        replica_index = 2 if primary_index == 1 else 1
        replica_config = self._read_config(replica_index)
        if replica_config.get("role") != "replica":
            raise RuntimeError("El otro centro no está configurado como réplica del principal activo.")
        if not self.is_running(primary_index):
            raise RuntimeError("El centro principal debe estar ejecutándose.")

        token = uuid.uuid4().hex
        email = f"devtools.offline.{token}@example.invalid"
        expediente = str(1_000_000_000 + (uuid.uuid4().int % 8_999_999_999))
        payload = {
            "action": "registro_alumno",
            "data": {
                "nombres": "Prueba DevTools",
                "apellidos": "Respaldo Apagado",
                "email": email,
                "facultad": "Facultad de Informática",
                "expediente": expediente,
            },
        }

        # Detén la réplica antes del POST. La escritura debe confirmarse en el
        # principal y quedar en su outbox sin esperar ningún ACK del otro nodo.
        self._stop_process(replica_index)
        try:
            status, result = http_post_json(
                f"http://127.0.0.1:{self.ports[primary_index]}/api/v1/users/register/alumno",
                payload,
                timeout=10.0,
            )
            if status != 201 or result.get("unlocked") is not True:
                raise RuntimeError(
                    result.get("message")
                    or f"El principal rechazó el registro mientras la réplica estaba apagada (HTTP {status})."
                )

            with sqlite3.connect(str(self._database_path(primary_index)), timeout=3.0) as connection:
                saved = connection.execute(
                    "SELECT 1 FROM internal_students WHERE email=? AND expediente=?",
                    (email, expediente),
                ).fetchone()
                if not saved:
                    raise RuntimeError(
                        "El API confirmó el registro, pero el alumno no aparece en SQLite del principal."
                    )
                pending = connection.execute(
                    "SELECT COUNT(*) FROM sync_outbox"
                ).fetchone()[0]
            if int(pending) <= 0:
                raise RuntimeError(
                    "El alumno quedó en el principal, pero no existe ningún evento pendiente de replicación."
                )
        finally:
            # Reanuda PC2 incluso cuando el POST o la comprobación local fallan.
            if not self.is_running(replica_index):
                self.start_node(replica_index)

        deadline = time.monotonic() + 35.0
        while time.monotonic() < deadline:
            primary_state = self.node_status(primary_index)
            replica_state = self.node_status(replica_index)
            primary_api = primary_state.get("api") or {}
            replica_api = replica_state.get("api") or {}
            comparison = self.table_comparison()
            identical = bool(comparison) and all(item["equal"] for item in comparison)
            fully_acknowledged = (
                identical
                and bool(primary_api.get("peer_online"))
                and bool(replica_api.get("peer_online"))
                and bool(replica_api.get("bootstrap_complete"))
                and int(primary_api.get("outbox_events", 1)) == 0
                and int(replica_api.get("outbox_events", 1)) == 0
                and int(primary_api.get("sync_conflicts", 1)) == 0
                and int(replica_api.get("sync_conflicts", 1)) == 0
                and int(replica_api.get("last_applied_sequence", -1))
                    == int(primary_api.get("latest_local_sequence", -2))
                and not primary_api.get("last_error")
                and not replica_api.get("last_error")
            )
            if fully_acknowledged:
                with sqlite3.connect(str(self._database_path(replica_index)), timeout=3.0) as connection:
                    replicated = connection.execute(
                        "SELECT 1 FROM internal_students WHERE email=? AND expediente=?",
                        (email, expediente),
                    ).fetchone()
                if replicated:
                    return {
                        "offline_registration": True,
                        "email": email,
                        "expediente": expediente,
                        "replicated": True,
                    }
            time.sleep(0.5)

        raise TimeoutError(
            "PC2 volvió a conectarse, pero no confirmó la recepción del alumno y la igualdad de las tablas "
            "en 35 segundos. Consulta el estado y los logs de ambos perfiles."
        )

    def promote_replica(self) -> dict[str, Any]:
        """Aísla el principal, espera la ventana de desconexión y usa la promoción real."""
        if self.active_primary_index is None or self.proxy is None:
            raise RuntimeError("El escenario no está iniciado.")
        old_index = self.active_primary_index
        replica_index = 2 if old_index == 1 else 1
        replica_config = self._read_config(replica_index)
        if replica_config.get("role") != "replica" or not self.is_running(replica_index):
            raise RuntimeError("El centro de respaldo debe estar activo y configurado como réplica.")

        differences = [
            item["table"] for item in self.table_comparison()
            if not item["equal"]
        ]
        if differences:
            raise RuntimeError(
                "No se promoverá una réplica con datos divergentes. "
                "Tablas que todavía difieren: " + ", ".join(differences)
            )

        self.proxy.set_enabled(False)
        self._stop_process(old_index)
        # promote_replica_to_primary rejects promotion while the last pull is fresh.
        time.sleep(6.5)

        from database import Database
        from sync_engine import SyncEngine

        database = Database(
            db_path=self._database_path(replica_index),
            legacy_dir=self.profiles[replica_index],
            sync_config_path=self._config_path(replica_index),
        )
        database.initialize()
        engine = SyncEngine(database, config_path=self._config_path(replica_index))
        result = engine.promote_replica_to_primary(path=self._config_path(replica_index))

        self.active_primary_index = replica_index
        self.isolated_primary_index = old_index
        self.proxy.set_target("127.0.0.1", self.ports[replica_index])
        self.proxy.set_enabled(True)
        return result

    def rejoin_previous_primary(self) -> dict[str, Any]:
        """Descarga un snapshot del nuevo principal y reinicia el antiguo como réplica."""
        if self.active_primary_index is None or self.proxy is None:
            raise RuntimeError("El escenario no está iniciado.")
        old_index = 2 if self.active_primary_index == 1 else 1
        if self.is_running(old_index):
            raise RuntimeError("El antiguo principal debe permanecer detenido durante la reintegración.")
        old_config = self._read_config(old_index)
        if old_config.get("role") != "primary":
            raise RuntimeError("El perfil detenido no corresponde al antiguo principal.")

        from database import Database
        from sync_engine import load_sync_config, rejoin_as_replica, save_sync_config

        database = Database(
            db_path=self._database_path(old_index),
            legacy_dir=self.profiles[old_index],
            sync_config_path=self._config_path(old_index),
        )
        database.initialize()
        result = rejoin_as_replica(
            database,
            f"http://127.0.0.1:{self.ports[self.active_primary_index]}",
            path=self._config_path(old_index),
        )

        old_config = load_sync_config(self._config_path(old_index))
        old_config["primary_url"] = self.proxy_url
        save_sync_config(old_config, self._config_path(old_index))

        active_config = load_sync_config(self._config_path(self.active_primary_index))
        active_config["peer_url"] = f"http://127.0.0.1:{self.ports[old_index]}"
        save_sync_config(active_config, self._config_path(self.active_primary_index))

        self._start_process(old_index)
        self._wait_for_api(old_index)
        self.isolated_primary_index = None
        return result

    def reset_session(self) -> None:
        self.stop_all()
        if self.session_dir is None:
            return
        session = self.session_dir.resolve()
        validate_lab_profile_path(session / "PC1", self.lab_root)
        # Delete only this verified Session-* folder, never the production directory.
        if session.parent != self.lab_root.resolve() or not session.name.startswith("Session-"):
            raise ValueError("La ruta de sesión no supera la validación de seguridad.")
        shutil.rmtree(session)
        self.session_dir = None
        self.profiles = {}
        self.ports = {}
        self.active_primary_index = None
        self.isolated_primary_index = None
