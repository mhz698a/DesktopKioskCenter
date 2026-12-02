"""Tests for DevTools isolation and database comparison safety."""
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from devtools.lab_runtime import (
    compare_profile_databases,
    get_lab_root,
    client_loopback_ip,
    build_client_settings_ini,
    validate_client_executable,
    validate_client_profile_path,
    validate_lab_ip,
    validate_lab_profile_path,
    LabManager,
    LAB_SERVICE_IPS,
)
from database import Database
from sync_engine import load_sync_config, save_sync_config


class DevToolsPathTests(unittest.TestCase):
    def test_accepts_only_session_profiles_under_devlab(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "DesktopKioskCenter" / "DevLab"
            profile = root / "Session-test" / "PC1"
            self.assertEqual(
                validate_lab_profile_path(profile, root),
                profile.resolve(),
            )

    def test_rejects_production_data_directory(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "DesktopKioskCenter" / "DevLab"
            production = Path(temp_dir) / "DesktopKioskCenter"
            with self.assertRaises(ValueError):
                validate_lab_profile_path(production, root)

    def test_rejects_paths_outside_devlab(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "DesktopKioskCenter" / "DevLab"
            outside = Path(temp_dir) / "Documents" / "PC1"
            with self.assertRaises(ValueError):
                validate_lab_profile_path(outside, root)

    def test_lab_root_uses_current_user_data_location(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.dict(os.environ, {"APPDATA": temp_dir, "XDG_DATA_HOME": temp_dir}):
                self.assertEqual(
                    get_lab_root(),
                    Path(temp_dir) / "DesktopKioskCenter" / "DevLab",
                )

    def test_const_accepts_an_explicit_isolated_profile(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            profile = Path(temp_dir) / "DesktopKioskCenter" / "DevLab" / "Session-test" / "PC1"
            environment = os.environ.copy()
            environment.update({
                "APPDATA": temp_dir,
                "XDG_DATA_HOME": temp_dir,
                "DESKTOPKIOSKCENTER_DEVTOOLS": "1",
                "DESKTOPKIOSKCENTER_DEVTOOLS_DATA_DIR": str(profile),
            })
            result = subprocess.run(
                [sys.executable, "-c", "from const import APP_DATA_DIR; print(APP_DATA_DIR)"],
                cwd=Path(__file__).resolve().parents[1],
                env=environment,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(Path(result.stdout.strip()), profile)

    def test_const_rejects_a_profile_outside_devlab(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            environment = os.environ.copy()
            environment.update({
                "APPDATA": temp_dir,
                "XDG_DATA_HOME": temp_dir,
                "DESKTOPKIOSKCENTER_DEVTOOLS": "1",
                "DESKTOPKIOSKCENTER_DEVTOOLS_DATA_DIR": str(Path(temp_dir) / "Outside" / "PC1"),
            })
            result = subprocess.run(
                [sys.executable, "-c", "from const import APP_DATA_DIR"],
                cwd=Path(__file__).resolve().parents[1],
                env=environment,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("fuera de DesktopKioskCenter/DevLab", result.stderr)


    def test_database_initialization_uses_the_profile_sync_identity(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            profile = Path(temp_dir) / "DesktopKioskCenter" / "DevLab" / "Session-test" / "PC1"
            profile.mkdir(parents=True)
            config_path = profile / "sync_config.json"
            config = load_sync_config(config_path)
            config["node_id"] = "isolated-lab-node"
            save_sync_config(config, config_path)

            database = Database(
                db_path=profile / "desktopkioskcenter.sqlite3",
                legacy_dir=profile,
                sync_config_path=config_path,
            )
            database.initialize()
            with database.connection() as connection:
                row = connection.execute(
                    "SELECT value FROM sync_meta WHERE key='node_id'"
                ).fetchone()
            self.assertEqual(row["value"], "isolated-lab-node")


class DevToolsPairingIPTests(unittest.TestCase):
    def test_lab_ip_accepts_loopback_and_rejects_lan_and_reserved_service_ips(self):
        self.assertEqual(validate_lab_ip("127.0.0.10"), "127.0.0.10")
        with self.assertRaises(ValueError):
            validate_lab_ip("192.168.1.20")
        with self.assertRaises(ValueError):
            validate_lab_ip(LAB_SERVICE_IPS[1])

    def test_lab_manager_rejects_duplicate_or_non_loopback_center_ips(self):
        manager = LabManager()
        with self.assertRaises(ValueError):
            manager.set_center_ips("127.0.0.10", "127.0.0.10")
        with self.assertRaises(ValueError):
            manager.set_center_ips("192.168.1.20", "127.0.0.11")
        manager.set_center_ips("127.0.0.20", "127.0.0.21")
        self.assertEqual(manager.center_url(1), "http://127.0.0.20:7085")
        self.assertEqual(manager.center_url(2), "http://127.0.0.21:7085")

    def test_ip_check_uses_user_entered_center_urls_and_reports_unreachable_node(self):
        manager = LabManager()
        manager.set_center_ips("127.0.0.20", "127.0.0.21")
        with patch(
            "devtools.lab_runtime.http_json",
            side_effect=[{"status": "ok"}, OSError("connection refused")],
        ) as http:
            with self.assertRaisesRegex(RuntimeError, "PC2"):
                manager.check_center_ips("127.0.0.20", "127.0.0.21")
        self.assertEqual(
            [call.args[0] for call in http.call_args_list],
            [
                "http://127.0.0.20:7085/ping",
                "http://127.0.0.21:7085/ping",
            ],
        )



class DevToolsPairingFlowTests(unittest.TestCase):
    def test_pair_centers_uses_entered_ips_and_persists_mutual_peer_identity(self):
        from sync_engine import load_sync_config, save_sync_config

        class RunningProcess:
            @staticmethod
            def poll():
                return None

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            pc1 = root / "PC1"
            pc2 = root / "PC2"
            pc1.mkdir()
            pc2.mkdir()
            pc1_config_path = pc1 / "sync_config.json"
            pc2_config_path = pc2 / "sync_config.json"
            pc1_config = load_sync_config(pc1_config_path)
            pc1_config.update({
                "node_id": "devtools-pc1",
                "role": "primary",
                "cluster_id": "devtools-pair-cluster",
                "primary_node_id": "devtools-pc1",
                "peer_node_id": "",
                "peer_url": "",
                "pairing_code": "123456",
                "shared_secret": "primary-shared-secret-for-testing",
            })
            pc2_config = load_sync_config(pc2_config_path)
            pc2_config.update({"node_id": "devtools-pc2", "role": "standalone"})
            save_sync_config(pc1_config, pc1_config_path)
            save_sync_config(pc2_config, pc2_config_path)

            manager = LabManager()
            manager.profiles = {1: pc1, 2: pc2}
            manager.set_center_ips("127.0.0.20", "127.0.0.21")
            manager.proxies = {1: object(), 2: object()}
            manager.processes = {1: RunningProcess(), 2: RunningProcess()}

            def fake_join(url, pin, path=None, advertised_url="", preflight_checked=False):
                self.assertEqual(url, "http://127.0.0.20:7085")
                self.assertEqual(pin, "123456")
                self.assertEqual(advertised_url, "http://127.0.0.21:7085")
                primary = load_sync_config(pc1_config_path)
                replica = load_sync_config(pc2_config_path)
                primary["peer_node_id"] = "devtools-pc2"
                primary["peer_url"] = advertised_url
                replica.update({
                    "role": "replica",
                    "cluster_id": primary["cluster_id"],
                    "primary_node_id": primary["node_id"],
                    "primary_url": url,
                    "shared_secret": primary["shared_secret"],
                })
                save_sync_config(primary, pc1_config_path)
                save_sync_config(replica, pc2_config_path)
                return {
                    "cluster_id": primary["cluster_id"],
                    "primary_node_id": primary["node_id"],
                }

            with patch("sync_engine.check_primary_reachable", return_value="http://127.0.0.20:7085") as check, \
                 patch("sync_engine.join_primary", side_effect=fake_join) as join:
                result = manager.pair_centers("127.0.0.20", "127.0.0.21", "123456")

            check.assert_called_once_with("http://127.0.0.20:7085")
            join.assert_called_once()
            self.assertTrue(result["paired"])
            self.assertEqual(load_sync_config(pc1_config_path)["peer_node_id"], "devtools-pc2")
            self.assertEqual(load_sync_config(pc2_config_path)["primary_node_id"], "devtools-pc1")



class DevToolsRealClientTests(unittest.TestCase):
    def test_client_addresses_are_fixed_distinct_loopback_addresses(self):
        self.assertEqual(client_loopback_ip(1), "127.0.0.12")
        self.assertEqual(client_loopback_ip(2), "127.0.0.13")
        with self.assertRaises(ValueError):
            client_loopback_ip(3)

    def test_client_profile_is_inside_the_active_session(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "DesktopKioskCenter" / "DevLab"
            session = root / "Session-integration"
            expected = session / "Clients" / "Client-1"
            self.assertEqual(
                validate_client_profile_path(session, 1, root),
                expected.resolve(),
            )
            with self.assertRaises(ValueError):
                validate_client_profile_path(Path(temp_dir) / "Outside", 1, root)

    def test_client_settings_ini_contains_both_centers_and_token(self):
        import configparser
        from io import StringIO

        source = build_client_settings_ini("127.0.0.10", "127.0.0.11")
        parser = configparser.ConfigParser()
        parser.read_file(StringIO(source))
        self.assertEqual(parser.get("network", "primary_center_ip"), "127.0.0.10")
        self.assertEqual(parser.get("network", "secondary_center_ip"), "127.0.0.11")
        self.assertEqual(parser.get("network", "server_control_ip"), "127.0.0.10")
        self.assertEqual(parser.get("security", "api_token"), "UAQinformatizacion7085")
        with self.assertRaises(ValueError):
            build_client_settings_ini("127.0.0.10", "127.0.0.10")
        with self.assertRaises(ValueError):
            build_client_settings_ini("192.168.1.10", "127.0.0.11")

    def test_client_executable_must_be_an_existing_exe_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            executable = Path(temp_dir) / "DesktopKiosk.exe"
            executable.write_bytes(b"test")
            self.assertEqual(validate_client_executable(executable), executable.resolve())
            invalid = Path(temp_dir) / "DesktopKiosk.txt"
            invalid.write_text("not an executable", encoding="utf-8")
            with self.assertRaises(ValueError):
                validate_client_executable(invalid)

    def test_manager_exposes_empty_client_status_before_a_session(self):
        manager = LabManager()
        status = manager.client_status(1)
        self.assertEqual(status["ip"], "127.0.0.12")
        self.assertFalse(status["running"])
        self.assertFalse(status["webview_ready"])
        self.assertEqual(status["centers"], {"PC1": None, "PC2": None})




class DevToolsDatabaseComparisonTests(unittest.TestCase):
    def test_compares_complete_replicated_rows(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            paths = [Path(temp_dir) / "pc1.sqlite", Path(temp_dir) / "pc2.sqlite"]
            for path in paths:
                with sqlite3.connect(path) as connection:
                    connection.execute(
                        """CREATE TABLE faculties (
                               id INTEGER PRIMARY KEY,
                               name TEXT NOT NULL,
                               sync_uid TEXT NOT NULL DEFAULT ''
                           )"""
                    )
                    connection.execute(
                        "INSERT INTO faculties(id, name, sync_uid) VALUES (1, 'Ingeniería', 'faculties:ingeniería')"
                    )
                    connection.execute(
                        """CREATE TABLE kiosk_heartbeats (
                            client_ip TEXT PRIMARY KEY,
                            kiosk_name TEXT NOT NULL,
                            status_code INTEGER NOT NULL,
                            time_string TEXT NOT NULL,
                            last_seen_at REAL NOT NULL,
                            updated_at TEXT NOT NULL
                        )"""
                    )
                    connection.execute(
                        "INSERT INTO kiosk_heartbeats VALUES ('127.0.0.1', 'PC Demo', 1, '00:00:10', 10.0, 'hoy')"
                    )
            result = compare_profile_databases(*paths)
            faculty = next(item for item in result if item["table"] == "faculties")
            self.assertEqual(faculty["pc1"], 1)
            self.assertEqual(faculty["pc2"], 1)
            self.assertTrue(faculty["equal"])
            heartbeats = next(item for item in result if item["table"] == "kiosk_heartbeats")
            self.assertTrue(heartbeats["equal"])

    def test_detects_different_records_even_when_counts_match(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            paths = [Path(temp_dir) / "pc1.sqlite", Path(temp_dir) / "pc2.sqlite"]
            for path, name in zip(paths, ("Ingeniería", "Informática")):
                with sqlite3.connect(path) as connection:
                    connection.execute(
                        "CREATE TABLE faculties (id INTEGER PRIMARY KEY, name TEXT NOT NULL)"
                    )
                    connection.execute("INSERT INTO faculties(id, name) VALUES (1, ?)", (name,))
                    connection.execute(
                        """CREATE TABLE kiosk_heartbeats (
                            client_ip TEXT PRIMARY KEY,
                            kiosk_name TEXT NOT NULL,
                            status_code INTEGER NOT NULL,
                            time_string TEXT NOT NULL,
                            last_seen_at REAL NOT NULL,
                            updated_at TEXT NOT NULL
                        )"""
                    )
                    connection.execute(
                        "INSERT INTO kiosk_heartbeats VALUES ('127.0.0.1', 'PC Demo', 1, '00:00:10', ?, 'hoy')",
                        (10.0 if name == "Ingeniería" else 20.0,),
                    )
            result = compare_profile_databases(*paths)
            faculty = next(item for item in result if item["table"] == "faculties")
            self.assertEqual(faculty["pc1"], faculty["pc2"])
            self.assertFalse(faculty["equal"])
            heartbeats = next(item for item in result if item["table"] == "kiosk_heartbeats")
            self.assertFalse(heartbeats["equal"])


if __name__ == "__main__":
    unittest.main()
