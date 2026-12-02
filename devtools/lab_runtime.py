"""Gestión de dos instancias aisladas de DesktopKioskCenter para DevTools."""
from __future__ import annotations

import ipaddress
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
import time
import gc
from datetime import datetime
from pathlib import Path
from typing import Any

from .lab_proxy import LabProxy


APP_NAME = "DesktopKioskCenter"
LAB_FOLDER = "DevLab"
PROFILE_NAMES = {1: "PC1", 2: "PC2"}
LAB_CENTER_PORT = 7085
LAB_SERVICE_IPS = {1: "127.0.0.2", 2: "127.0.0.3"}
DEFAULT_CENTER_IPS = {1: "127.0.0.10", 2: "127.0.0.11"}
CLIENT_LOOPBACK_IPS = {1: "127.0.0.12", 2: "127.0.0.13"}
CLIENT_PROFILE_NAMES = {1: "Client-1", 2: "Client-2"}
CLIENT_API_TOKEN = "UAQinformatizacion7085"


def client_loopback_ip(index: int) -> str:
    """Return the fixed loopback address reserved for a simulated kiosk."""
    try:
        return CLIENT_LOOPBACK_IPS[int(index)]
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("El índice de cliente debe ser 1 o 2.") from exc


def validate_client_executable(value: str | Path) -> Path:
    """Resolve an existing Windows DesktopKiosk executable."""
    candidate = Path(value).expanduser().resolve()
    if candidate.suffix.lower() != ".exe" or not candidate.is_file():
        raise ValueError("Selecciona el ejecutable DesktopKiosk.exe.")
    return candidate


def validate_client_profile_path(
    session_dir: Path | str,
    index: int,
    root: Path | str | None = None,
) -> Path:
    """Build the exact per-client profile path inside the active DevLab session."""
    name = CLIENT_PROFILE_NAMES.get(int(index))
    if name is None:
        raise ValueError("El índice de cliente debe ser 1 o 2.")
    session = Path(session_dir).expanduser().resolve()
    lab_root = Path(root) if root is not None else get_lab_root()
    lab_root = lab_root.expanduser().resolve()
    try:
        relative = session.relative_to(lab_root)
    except ValueError as exc:
        raise ValueError("La sesión del cliente debe estar dentro de DesktopKioskCenter/DevLab.") from exc
    if len(relative.parts) != 1 or not relative.parts[0].casefold().startswith("session-"):
        raise ValueError("La carpeta del cliente debe pertenecer a una sesión Session-*.")
    return validate_lab_profile_path(session / "Clients" / name, lab_root)


def build_client_settings_ini(primary_ip: str, secondary_ip: str) -> str:
    """Create the exact isolated settings.ini consumed by DesktopKiosk."""
    primary = validate_lab_ip(primary_ip)
    secondary = validate_lab_ip(secondary_ip)
    if primary == secondary:
        raise ValueError("Las direcciones preferida y alternativa deben ser distintas.")
    return (
        "[network]\n"
        f"primary_center_ip={primary}\n"
        f"secondary_center_ip={secondary}\n"
        f"server_control_ip={primary}\n"
        "[security]\n"
        f"api_token={CLIENT_API_TOKEN}\n"
    )

def validate_lab_ip(value: str) -> str:
    """Accepts only distinct loopback addresses reserved for the isolated lab."""
    try:
        address = ipaddress.IPv4Address(str(value or "").strip())
    except ipaddress.AddressValueError as exc:
        raise ValueError("Introduce una dirección IPv4 válida para el laboratorio.") from exc
    normalized = str(address)
    if not address.is_loopback:
        raise ValueError(
            "DevTools solo acepta direcciones de loopback 127.0.0.0/8. "
            "No se permite apuntar a centros reales de la red."
        )
    if normalized in set(LAB_SERVICE_IPS.values()):
        raise ValueError("Esa IP está reservada para el servicio interno del laboratorio.")
    return normalized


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
        self.ports: dict[int, int] = {1: LAB_CENTER_PORT, 2: LAB_CENTER_PORT}
        self.center_ips: dict[int, str] = dict(DEFAULT_CENTER_IPS)
        self.processes: dict[int, subprocess.Popen | None] = {1: None, 2: None}
        self._log_handles: dict[int, Any] = {}
        self.proxies: dict[int, LabProxy] = {}
        self.proxy: LabProxy | None = None
        self.proxy_port: int | None = LAB_CENTER_PORT
        self.active_primary_index: int | None = None
        self.pairing_code = ""
        self.client_profiles: dict[int, Path] = {}
        self.client_processes: dict[int, subprocess.Popen | None] = {1: None, 2: None}
        self._client_log_handles: dict[int, Any] = {}
        self.client_executable: Path | None = None
        self.client_count = 0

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
            "client_profiles": {
                str(index): str(validate_client_profile_path(self.session_dir, index, self.lab_root))
                for index in (1, 2)
            },
            "purpose": "Isolated two-node DesktopKioskCenter and DesktopKiosk integration lab",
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
            "DESKTOPKIOSKCENTER_API_HOST": LAB_SERVICE_IPS[index],
            "DESKTOPKIOSKCENTER_API_PORT": str(LAB_CENTER_PORT),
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

    def _client_profile_path(self, index: int) -> Path:
        if self.session_dir is None:
            raise RuntimeError("Primero inicia el escenario de los centros.")
        return validate_client_profile_path(self.session_dir, index, self.lab_root)

    def _client_environment(self, index: int) -> dict[str, str]:
        if os.name != "nt":
            raise RuntimeError("La ejecución del cliente DesktopKiosk requiere Windows.")
        if self.active_primary_index not in (1, 2):
            raise RuntimeError("No se pudo determinar el centro preferido del escenario.")

        profile = self._client_profile_path(index)
        roaming = profile / "AppData" / "Roaming"
        local = profile / "AppData" / "Local"
        temporary = profile / "Temp"
        for directory in (roaming, local, temporary):
            directory.mkdir(parents=True, exist_ok=True)

        other_index = 2 if self.active_primary_index == 1 else 1
        preferred_ip = self.center_ips[self.active_primary_index]
        alternate_ip = self.center_ips[other_index]
        settings_file = roaming / "DesktopKiosk" / "settings.ini"
        settings_file.parent.mkdir(parents=True, exist_ok=True)
        settings_file.write_text(
            build_client_settings_ini(preferred_ip, alternate_ip),
            encoding="utf-8",
        )

        client_ip = client_loopback_ip(index)
        environment = os.environ.copy()
        environment.update({
            "APPDATA": str(roaming),
            "LOCALAPPDATA": str(local),
            "TEMP": str(temporary),
            "TMP": str(temporary),
            "DESKTOPKIOSK_DEVTOOLS_MODE": "1",
            "DESKTOPKIOSK_DEVTOOLS_HOST_APPDATA": str(_user_data_root()),
            "DESKTOPKIOSK_DEVTOOLS_PROFILE": str(profile),
            "DESKTOPKIOSK_DEVTOOLS_INSTANCE_ID": CLIENT_PROFILE_NAMES[index],
            "DESKTOPKIOSK_DEVTOOLS_CLIENT_IP": client_ip,
            "DESKTOPKIOSK_DEVTOOLS_CLIENT_NAME": f"DevTools Cliente {index}",
            "DESKTOPKIOSK_HTTP_BIND": client_ip,
        })
        return environment

    def _ensure_client_equipment_records(self, count: int) -> None:
        """Register simulated kiosks only in the isolated active-center database."""
        if self.active_primary_index not in (1, 2):
            raise RuntimeError("No hay un centro activo seleccionado.")
        database_path = self._database_path(self.active_primary_index)
        if not database_path.is_file():
            raise RuntimeError("No se encontró la base SQLite aislada del Centro.")

        with sqlite3.connect(str(database_path), timeout=5.0) as connection:
            columns = {
                row[1] for row in connection.execute("PRAGMA table_info(managed_kiosks)")
            }
            required = {"id", "name", "host", "port", "token", "sort_order"}
            if not required.issubset(columns):
                raise RuntimeError("La tabla de equipos del laboratorio no tiene el esquema esperado.")

            next_order = int(
                connection.execute("SELECT COALESCE(MAX(sort_order), -1) + 1 FROM managed_kiosks").fetchone()[0]
            )
            for index in range(1, count + 1):
                host = client_loopback_ip(index)
                name = f"DevTools Cliente {index}"
                existing = connection.execute(
                    "SELECT id, name FROM managed_kiosks WHERE host = ?",
                    (host,),
                ).fetchone()
                if existing:
                    if existing[1] != name:
                        raise RuntimeError(
                            f"La IP reservada {host} ya pertenece a otro equipo del escenario."
                        )
                    continue
                stable_id = str(uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f"{self.session_dir.name}:desktopkiosk-client:{index}",
                ))
                connection.execute(
                    """INSERT INTO managed_kiosks
                       (id, name, host, port, token, sort_order)
                       VALUES (?, ?, ?, 7085, ?, ?)""",
                    (stable_id, name, host, CLIENT_API_TOKEN, next_order),
                )
                next_order += 1

    def _start_client_process(self, index: int) -> None:
        if self.client_executable is None:
            raise RuntimeError("Selecciona primero DesktopKiosk.exe.")
        # Reclaim a log handle from a process that exited outside DevTools.
        self._stop_client_process(index)
        profile = self._client_profile_path(index)
        environment = self._client_environment(index)
        log_path = profile / "desktopkiosk.log"
        log_handle = log_path.open("a", encoding="utf-8")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            process = subprocess.Popen(
                [str(self.client_executable)],
                cwd=str(self.client_executable.parent),
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                creationflags=flags,
            )
        except Exception:
            log_handle.close()
            raise
        self.client_profiles[index] = profile
        self.client_processes[index] = process
        self._client_log_handles[index] = log_handle

    def _wait_for_client(self, index: int, timeout: float = 35.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        ip = client_loopback_ip(index)
        url = f"http://{ip}:7085/ping"
        while time.monotonic() < deadline:
            process = self.client_processes.get(index)
            if process is None or process.poll() is not None:
                profile = self.client_profiles.get(index)
                log_path = profile / "desktopkiosk.log" if profile else None
                detail = ""
                if log_path and log_path.is_file():
                    detail = log_path.read_text(encoding="utf-8", errors="replace")[-2000:]
                raise RuntimeError(
                    f"DesktopKiosk Cliente {index} terminó antes de cargar WebView2.\\n{detail}"
                )
            try:
                payload = http_json(url, timeout=0.35)
                if payload.get("status") == "ok" and payload.get("webview_ready") is True:
                    return payload
            except (OSError, ValueError, urllib.error.URLError):
                pass
            time.sleep(0.2)
        raise TimeoutError(
            f"DesktopKiosk Cliente {index} no terminó de cargar la interfaz WebView2 en 35 segundos."
        )

    def start_clients(self, executable: str | Path, count: int = 2) -> dict[str, Any]:
        """Launch one or two real DesktopKiosk processes with isolated Windows/WebView2 profiles."""
        if self.session_dir is None or self.proxy is None:
            raise RuntimeError("Primero inicia y empareja el escenario de dos centros.")
        if any(self.is_client_running(index) for index in (1, 2)):
            raise RuntimeError("Detén los clientes actuales antes de iniciar otro escenario.")
        try:
            selected_count = int(count)
        except (TypeError, ValueError) as exc:
            raise ValueError("Selecciona uno o dos clientes.") from exc
        if selected_count not in (1, 2):
            raise ValueError("Selecciona uno o dos clientes.")
        paired_states = [self.node_status(index) for index in (1, 2)]
        if not all(state.get("paired") for state in paired_states):
            raise RuntimeError("Empareja primero PC1 y PC2 para probar el cliente contra ambos centros.")
        self.client_executable = validate_client_executable(executable)
        self.client_count = selected_count
        self._ensure_session()
        self._ensure_client_equipment_records(selected_count)

        started: list[int] = []
        try:
            for index in range(1, selected_count + 1):
                self._start_client_process(index)
                started.append(index)
            ready = {
                str(index): self._wait_for_client(index)
                for index in started
            }
        except Exception:
            for index in started:
                self._stop_client_process(index)
            raise
        return {
            "started": started,
            "client_ips": {str(index): client_loopback_ip(index) for index in started},
            "ready": ready,
            "profile_root": str(self.session_dir / "Clients"),
        }

    def is_client_running(self, index: int) -> bool:
        process = self.client_processes.get(index)
        return process is not None and process.poll() is None

    def _stop_client_process(self, index: int) -> None:
        process = self.client_processes.get(index)
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
        self.client_processes[index] = None
        handle = self._client_log_handles.pop(index, None)
        if handle is not None:
            handle.close()

    def stop_client(self, index: int) -> None:
        if index not in (1, 2):
            raise ValueError("El índice de cliente debe ser 1 o 2.")
        self._stop_client_process(index)

    def stop_clients(self) -> None:
        for index in (1, 2):
            self._stop_client_process(index)

    def restart_client(self, index: int) -> dict[str, Any]:
        if index not in (1, 2) or index > self.client_count:
            raise ValueError("El cliente no forma parte del escenario actual.")
        if self.client_executable is None:
            raise RuntimeError("No hay un ejecutable DesktopKiosk seleccionado.")
        self._stop_client_process(index)
        self._start_client_process(index)
        ready = self._wait_for_client(index)
        return {"client": index, "ready": ready, "ip": client_loopback_ip(index)}

    def client_status(self, index: int) -> dict[str, Any]:
        if index not in (1, 2):
            raise ValueError("El índice de cliente debe ser 1 o 2.")
        process = self.client_processes.get(index)
        running = process is not None and process.poll() is None
        status: dict[str, Any] = {
            "client": index,
            "name": f"DevTools Cliente {index}",
            "ip": client_loopback_ip(index),
            "running": running,
            "webview_ready": False,
            "centers": {},
        }
        if running:
            try:
                payload = http_json(f"http://{status['ip']}:7085/ping", timeout=0.25)
                status["webview_ready"] = bool(payload.get("webview_ready"))
            except (OSError, ValueError, urllib.error.URLError) as exc:
                status["error"] = str(exc)

        for center_index in (1, 2):
            if center_index not in self.profiles:
                status["centers"][f"PC{center_index}"] = None
                continue
            database_path = self._database_path(center_index)
            heartbeat = None
            if database_path.is_file():
                try:
                    with sqlite3.connect(str(database_path), timeout=0.35) as connection:
                        connection.row_factory = sqlite3.Row
                        row = connection.execute(
                            """SELECT h.client_ip, h.kiosk_name, h.status_code,
                                      s.label AS status_label, h.time_string,
                                      h.last_seen_at, h.updated_at
                               FROM kiosk_heartbeats h
                               LEFT JOIN kiosk_status_codes s ON s.status_code = h.status_code
                               WHERE h.client_ip = ?""",
                            (status["ip"],),
                        ).fetchone()
                        heartbeat = dict(row) if row else None
                except sqlite3.Error:
                    heartbeat = None
            status["centers"][f"PC{center_index}"] = heartbeat
        return status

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
        url = f"http://{LAB_SERVICE_IPS[index]}:{LAB_CENTER_PORT}/ping"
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

    def set_center_ips(self, pc1_ip: str, pc2_ip: str) -> None:
        if any(self.is_running(index) for index in (1, 2)):
            raise RuntimeError("Detén los centros antes de cambiar las IP del escenario.")
        first = validate_lab_ip(pc1_ip)
        second = validate_lab_ip(pc2_ip)
        if first == second:
            raise ValueError("PC1 y PC2 deben tener direcciones IP distintas.")
        self.center_ips = {1: first, 2: second}

    def center_url(self, index: int) -> str:
        if index not in (1, 2):
            raise ValueError("Índice de centro no válido.")
        return f"http://{self.center_ips[index]}:{LAB_CENTER_PORT}"

    def _start_proxies(self) -> None:
        for index in (1, 2):
            proxy = LabProxy(
                LAB_CENTER_PORT,
                LAB_SERVICE_IPS[index],
                LAB_CENTER_PORT,
                bind_host=self.center_ips[index],
            )
            self.proxies[index] = proxy
        self.proxy = self.proxies.get(self.active_primary_index or 1)
        self.proxy_port = LAB_CENTER_PORT

    @property
    def proxy_url(self) -> str:
        if not self.proxies:
            raise RuntimeError("Los proxies del laboratorio no están iniciados.")
        return self.center_url(self.active_primary_index or 1)

    def check_center_ips(self, pc1_ip: str | None = None, pc2_ip: str | None = None) -> dict[str, Any]:
        """Checks both user-entered lab IPs through their own isolated HTTP proxies."""
        first = validate_lab_ip(pc1_ip or self.center_ips[1])
        second = validate_lab_ip(pc2_ip or self.center_ips[2])
        if first == second:
            raise ValueError("PC1 y PC2 deben tener direcciones IP distintas.")
        results = {}
        for index, address in ((1, first), (2, second)):
            try:
                payload = http_json(f"http://{address}:{LAB_CENTER_PORT}/ping", timeout=1.5)
                if payload.get("status") != "ok":
                    raise RuntimeError("El endpoint no confirmó DesktopKioskCenter.")
                results[f"pc{index}"] = {"ip": address, "reachable": True}
            except Exception as exc:
                results[f"pc{index}"] = {"ip": address, "reachable": False, "error": str(exc)}
        if not all(item["reachable"] for item in results.values()):
            failed = ", ".join(
                f"{key.upper()} ({value['ip']})" for key, value in results.items()
                if not value["reachable"]
            )
            raise RuntimeError(f"No se detectaron los centros indicados: {failed}. Revisa IP y estado del proceso.")
        return results

    def pair_centers(
        self,
        pc1_ip: str,
        pc2_ip: str,
        pairing_code: str,
    ) -> dict[str, Any]:
        """Pairs the isolated PC2 profile to PC1 through the production PIN/API flow."""
        if not self.proxies or not all(self.is_running(index) for index in (1, 2)):
            raise RuntimeError("Inicia ambos centros antes de probar el emparejamiento.")
        first = validate_lab_ip(pc1_ip)
        second = validate_lab_ip(pc2_ip)
        if first != self.center_ips[1] or second != self.center_ips[2]:
            raise ValueError("Las IP introducidas no corresponden a las IP con las que se inició el laboratorio.")
        if first == second:
            raise ValueError("PC1 y PC2 deben tener direcciones IP distintas.")

        primary_index = self.active_primary_index or 1
        joining_index = 2 if primary_index == 1 else 1
        primary_ip = self.center_ips[primary_index]
        joining_ip = self.center_ips[joining_index]
        primary_config = self._read_config(primary_index)
        joining_config = self._read_config(joining_index)
        if primary_config.get("role") != "primary":
            raise RuntimeError("El centro que entrega el PIN no está configurado como centro inicial.")
        if primary_config.get("peer_node_id"):
            raise RuntimeError("Este centro ya tiene un equipo emparejado. Olvídalo antes de sustituirlo.")
        if joining_config.get("role") != "standalone":
            raise RuntimeError("El equipo nuevo no está limpio para emparejarse. Usa «Preparar PC nueva».")

        from sync_engine import check_primary_reachable, join_primary

        primary_url = check_primary_reachable(f"http://{primary_ip}:{LAB_CENTER_PORT}")
        result = join_primary(
            primary_url,
            pairing_code,
            path=self._config_path(joining_index),
            advertised_url=f"http://{joining_ip}:{LAB_CENTER_PORT}",
            preflight_checked=True,
        )
        saved_primary = self._read_config(primary_index)
        saved_joining = self._read_config(joining_index)
        if saved_primary.get("peer_node_id") != saved_joining.get("node_id"):
            raise RuntimeError("El servidor aceptó el PIN, pero no confirmó la identidad de PC2.")
        if saved_joining.get("primary_node_id") != saved_primary.get("node_id"):
            raise RuntimeError("PC2 no guardó la identidad de PC1 después del emparejamiento.")
        self.pairing_code = ""
        return {
            "paired": True,
            "primary_ip": primary_ip,
            "joining_ip": joining_ip,
            "primary_node_id": saved_primary["node_id"],
            "joining_node_id": saved_joining["node_id"],
            "cluster_id": result["cluster_id"],
        }

    def _archive_and_recreate_profile(self, index: int) -> None:
        old_profile = validate_lab_profile_path(self.profiles[index], self.lab_root)
        if self.is_running(index):
            self._stop_process(index)
        archived = old_profile.with_name(
            f"{old_profile.name}-retirado-{uuid.uuid4().hex[:6]}"
        )
        old_profile.rename(archived)
        new_profile = validate_lab_profile_path(old_profile, self.lab_root)
        new_profile.mkdir(parents=True, exist_ok=True)
        self.profiles[index] = new_profile
        if self.session_dir is not None:
            metadata_path = self.session_dir / "session.json"
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            metadata["profiles"] = {
                str(key): str(value) for key, value in self.profiles.items()
            }
            metadata_path.write_text(
                json.dumps(metadata, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )

    def forget_center_and_prepare_replacement(self) -> dict[str, Any]:
        """Revokes PC2, keeps PC1 data and creates a fresh isolated PC2 profile."""
        if not self.proxies or self.active_primary_index is None:
            raise RuntimeError("Inicia el laboratorio antes de olvidar un centro.")
        primary_index = self.active_primary_index
        replacement_index = 2 if primary_index == 1 else 1
        primary_config = self._read_config(primary_index)
        if not primary_config.get("peer_node_id"):
            raise RuntimeError("No hay un centro emparejado que se pueda olvidar.")
        old_node_id = self._read_config(replacement_index).get("node_id", "")

        self._stop_process(1)
        self._stop_process(2)
        from database import Database
        from sync_engine import forget_paired_center

        database = Database(
            db_path=self._database_path(primary_index),
            legacy_dir=self.profiles[primary_index],
            sync_config_path=self._config_path(primary_index),
        )
        pairing = forget_paired_center(
            database,
            path=self._config_path(primary_index),
        )
        self._archive_and_recreate_profile(replacement_index)

        for index in (1, 2):
            self._start_process(index)
        for index in (1, 2):
            self._wait_for_api(index)
        self.pairing_code = pairing["pairing_code"]
        return {
            "forgotten_node_id": old_node_id,
            "pairing_code": self.pairing_code,
            "replacement_node_id": self._read_config(replacement_index)["node_id"],
            "replacement_ready": True,
        }

    def start_lab(self, pc1_ip: str = "127.0.0.10", pc2_ip: str = "127.0.0.11") -> str:
        """Starts two isolated centres without pairing; pairing is an explicit DevTools action."""
        self.stop_all()
        self.set_center_ips(pc1_ip, pc2_ip)
        self._ensure_session()

        from sync_engine import configure_primary

        config_paths = {index: self._config_path(index) for index in (1, 2)}
        configs = {index: self._read_config(index) for index in (1, 2)}
        primary_indices = [
            index for index, config in configs.items()
            if config.get("role") == "primary"
        ]
        if len(primary_indices) > 1:
            raise RuntimeError("El laboratorio contiene dos centros iniciales. No se iniciará para evitar una configuración ambigua.")

        if not primary_indices:
            if any(config.get("role") == "replica" for config in configs.values()):
                raise RuntimeError("Existe un centro emparejado, pero no se encuentra el centro que entrega el PIN.")
            primary_index = 1
            pairing = configure_primary(config_paths[primary_index])
            self.pairing_code = pairing["pairing_code"]
        else:
            primary_index = primary_indices[0]

        joining_index = 2 if primary_index == 1 else 1
        primary_config = self._read_config(primary_index)
        joining_config = self._read_config(joining_index)
        if joining_config.get("role") == "standalone":
            if primary_config.get("peer_node_id"):
                raise RuntimeError("El centro inicial conserva otra identidad emparejada. Usa «Olvidar centro y preparar PC nueva».")
            pairing_code = str(primary_config.get("pairing_code") or "")
            expires_at = float(primary_config.get("pairing_expires_at") or 0)
            if not pairing_code or expires_at <= time.time():
                pairing = configure_primary(config_paths[primary_index])
                self.pairing_code = pairing["pairing_code"]
            else:
                self.pairing_code = pairing_code
        elif joining_config.get("role") == "replica":
            if joining_config.get("cluster_id") != primary_config.get("cluster_id"):
                raise RuntimeError("Los perfiles pertenecen a grupos diferentes; no se iniciarán juntos.")
            if joining_config.get("primary_node_id") != primary_config.get("node_id"):
                raise RuntimeError("El centro emparejado no reconoce la identidad del centro inicial.")
            if primary_config.get("peer_node_id") != joining_config.get("node_id"):
                raise RuntimeError("La identidad del equipo emparejado no coincide en ambos perfiles.")
            self.pairing_code = ""
        else:
            raise RuntimeError("La configuración del segundo centro no permite emparejarlo.")

        self.active_primary_index = primary_index
        self.ports = {1: LAB_CENTER_PORT, 2: LAB_CENTER_PORT}
        self._start_proxies()

        # Each simulated centre has its own loopback IP and the production port.
        # The front proxies are the only addresses stored as peer URLs, so a
        # network cut can be applied in both directions.
        if primary_config.get("peer_node_id"):
            primary_config["peer_url"] = self.center_url(joining_index)
            self._write_config(primary_index, primary_config)
            joining_config["primary_url"] = self.center_url(primary_index)
            self._write_config(joining_index, joining_config)

        try:
            for index in (1, 2):
                self._start_process(index)
            for index in (1, 2):
                self._wait_for_api(index)
        except Exception:
            self.stop_all()
            raise

        return str(self.session_dir)

    def stop_all(self) -> None:
        self.stop_clients()
        for index in (1, 2):
            self._stop_process(index)
        for proxy in list(self.proxies.values()):
            proxy.stop()
        self.proxies.clear()
        self.proxy = None
        self.proxy_port = None

    def set_network_enabled(self, enabled: bool) -> None:
        if not self.proxies:
            raise RuntimeError("Primero inicia el escenario.")
        for proxy in self.proxies.values():
            proxy.set_enabled(enabled)

    @property
    def network_enabled(self) -> bool:
        return bool(self.proxies) and all(proxy.enabled for proxy in self.proxies.values())

    def is_running(self, index: int) -> bool:
        process = self.processes.get(index)
        return process is not None and process.poll() is None

    def stop_node(self, index: int) -> None:
        if index not in (1, 2) or index not in self.profiles:
            raise ValueError("Selecciona un nodo del escenario activo.")
        self._stop_process(index)

    def start_node(self, index: int) -> None:
        if index not in (1, 2) or index not in self.profiles or not self.proxies:
            raise RuntimeError("Primero inicia el escenario completo.")
        if self.is_running(index):
            return
        self._start_process(index)
        self._wait_for_api(index)

    def restart_node(self, index: int) -> None:
        if index not in (1, 2) or index not in self.profiles:
            raise ValueError("Selecciona un nodo del escenario activo.")
        if not self.proxies:
            raise RuntimeError("Primero inicia el escenario completo.")
        self._stop_process(index)
        self._start_process(index)
        self._wait_for_api(index)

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
                    f"http://{LAB_SERVICE_IPS[index]}:{LAB_CENTER_PORT}/api/v1/sync/status",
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

    def verify_bidirectional_offline(self) -> dict[str, Any]:
        """Writes once at each centre while the other process is stopped, then verifies convergence."""
        if not self.proxies or not self.network_enabled:
            raise RuntimeError("Inicia el escenario y restablece el enlace antes de la prueba.")
        configs = {index: self._read_config(index) for index in (1, 2)}
        if not all(config.get("role") in {"primary", "replica"} for config in configs.values()):
            raise RuntimeError("Empareja PC1 y PC2 antes de probar la escritura sin conexión.")

        verified = []
        for source_index in (1, 2):
            peer_index = 2 if source_index == 1 else 1
            if not self.is_running(source_index):
                self.start_node(source_index)
            if not self.is_running(peer_index):
                self.start_node(peer_index)

            token = uuid.uuid4().hex
            email = f"devtools.offline.pc{source_index}.{token}@example.invalid"
            expediente = str(1_000_000_000 + (uuid.uuid4().int % 8_999_999_999))
            payload = {
                "action": "registro_alumno",
                "data": {
                    "nombres": f"Prueba DevTools PC{source_index}",
                    "apellidos": "Centro Sin Conexion",
                    "email": email,
                    "facultad": "Facultad de Informática",
                    "expediente": expediente,
                },
            }

            self._stop_process(peer_index)
            try:
                status, result = http_post_json(
                    f"http://{LAB_SERVICE_IPS[source_index]}:{LAB_CENTER_PORT}/api/v1/users/register/alumno",
                    payload,
                    timeout=10.0,
                )
                if status != 201 or result.get("unlocked") is not True:
                    raise RuntimeError(
                        result.get("message")
                        or f"PC{source_index} no confirmó el registro mientras PC{peer_index} estaba apagada (HTTP {status})."
                    )
                with sqlite3.connect(str(self._database_path(source_index)), timeout=3.0) as connection:
                    saved = connection.execute(
                        "SELECT 1 FROM internal_students WHERE email=? AND expediente=?",
                        (email, expediente),
                    ).fetchone()
                    pending = connection.execute("SELECT COUNT(*) FROM sync_outbox").fetchone()[0]
                if not saved or int(pending) <= 0:
                    raise RuntimeError(
                        f"El registro de PC{source_index} no quedó confirmado localmente con un evento pendiente."
                    )
            finally:
                if not self.is_running(peer_index):
                    self.start_node(peer_index)

            deadline = time.monotonic() + 45.0
            replicated = False
            while time.monotonic() < deadline:
                first_api = (self.node_status(1).get("api") or {})
                second_api = (self.node_status(2).get("api") or {})
                comparison = self.table_comparison()
                identical = bool(comparison) and all(item["equal"] for item in comparison)
                cursors_match = (
                    int(first_api.get("last_applied_sequence", -1))
                        == int(second_api.get("latest_local_sequence", -2))
                    and int(second_api.get("last_applied_sequence", -1))
                        == int(first_api.get("latest_local_sequence", -2))
                )
                replicated = (
                    identical
                    and bool(first_api.get("peer_online"))
                    and bool(second_api.get("peer_online"))
                    and bool(first_api.get("bootstrap_complete"))
                    and bool(second_api.get("bootstrap_complete"))
                    and int(first_api.get("outbox_events", 1)) == 0
                    and int(second_api.get("outbox_events", 1)) == 0
                    and int(first_api.get("sync_conflicts", 1)) == 0
                    and int(second_api.get("sync_conflicts", 1)) == 0
                    and cursors_match
                    and not first_api.get("last_error")
                    and not second_api.get("last_error")
                )
                if replicated:
                    with sqlite3.connect(str(self._database_path(peer_index)), timeout=3.0) as connection:
                        received = connection.execute(
                            "SELECT 1 FROM internal_students WHERE email=? AND expediente=?",
                            (email, expediente),
                        ).fetchone()
                    if received:
                        break
                time.sleep(0.5)

            if not replicated:
                raise TimeoutError(
                    f"PC{peer_index} volvió, pero no confirmó el registro local de PC{source_index} "
                    "y la convergencia bidireccional dentro de 45 segundos."
                )
            verified.append({
                "source": source_index,
                "offline_peer": peer_index,
                "email": email,
                "expediente": expediente,
                "replicated": True,
            })

        return {"offline_bidirectional": True, "checks": verified}
    
    def _remove_dir_with_retry(self, path: Path, retries: int = 20, delay: float = 0.5) -> None:
        gc.collect()  # Fuerza el cierre de conexiones SQLite huérfanas en Python
        for attempt in range(retries):
            try:
                shutil.rmtree(path)
                return
            except PermissionError:
                if attempt == retries - 1:
                    raise
                time.sleep(delay)

    def reset_session(self) -> None:
        self.stop_all()
        if self.session_dir is None:
            return
        session = self.session_dir.resolve()
        validate_lab_profile_path(session / "PC1", self.lab_root)
        if session.parent != self.lab_root.resolve() or not session.name.startswith("Session-"):
            raise ValueError("La ruta de sesión no supera la validación de seguridad.")
        self._remove_dir_with_retry(session)
        self.session_dir = None
        self.profiles = {}
        self.ports = {1: LAB_CENTER_PORT, 2: LAB_CENTER_PORT}
        self.active_primary_index = None
        self.pairing_code = ""
        self.client_profiles = {}
        self.client_processes = {1: None, 2: None}
        self.client_executable = None
        self.client_count = 0
