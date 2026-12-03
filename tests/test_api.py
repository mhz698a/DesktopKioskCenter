"""Pruebas del contrato REST sin abrir sockets TCP."""
import os
import tempfile
import threading
import sys
from types import SimpleNamespace
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from api_server import ApiServer, create_api_app
from database import Database
from sync_engine import SyncEngine, configure_primary, join_primary, load_sync_config


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.db = Database(db_path=root / "test.sqlite3", legacy_dir=root / "legacy")
        self.db.initialize()
        self.client = create_api_app(self.db).test_client()

    def tearDown(self):
        self.temp_dir.cleanup()


    def test_devtools_heartbeat_uses_the_simulated_loopback_ip(self):
        with patch.dict(os.environ, {"DESKTOPKIOSKCENTER_DEVTOOLS": "1"}):
            response = self.client.post(
                "/api/v1/health",
                headers={
                    "X-DevTools-Client-IP": "127.0.0.12",
                    "X-Kiosk-Name": "DevTools Cliente 1",
                },
                json={
                    "action": "heartbeat",
                    "data": {"status": 1, "time_string": "00:00:03"},
                },
            )
        self.assertEqual(response.status_code, 200)
        heartbeat = self.db.get_kiosk_heartbeat("127.0.0.12")
        self.assertIsNotNone(heartbeat)
        self.assertEqual(heartbeat["kiosk_name"], "DevTools Cliente 1")

    def test_production_heartbeat_ignores_the_simulated_ip_header(self):
        with patch.dict(os.environ, {"DESKTOPKIOSKCENTER_DEVTOOLS": "0"}):
            response = self.client.post(
                "/api/v1/health",
                headers={"X-DevTools-Client-IP": "127.0.0.12"},
                json={
                    "action": "heartbeat",
                    "data": {"status": 1, "time_string": "00:00:03"},
                },
            )
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(self.db.get_kiosk_heartbeat("127.0.0.1"))
        self.assertIsNone(self.db.get_kiosk_heartbeat("127.0.0.12"))


    def test_stale_center_epoch_is_rejected_before_handling_api_request(self):
        with patch("api_server.load_sync_config", return_value={"epoch": 2}):
            response = self.client.post(
                "/api/v1/health",
                headers={"X-Center-Epoch": "3"},
                json={
                    "action": "heartbeat",
                    "data": {"status": 2, "time_string": "00:00:01"},
                },
            )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["error"], "center_epoch_stale")
        self.assertIsNone(self.db.get_kiosk_heartbeat("127.0.0.1"))

    def test_paired_replica_accepts_newer_kiosk_epoch_as_local_writer(self):
        active_replica = {
            "node_id": "pc-b",
            "cluster_id": "shared-cluster",
            "role": "replica",
            "primary_node_id": "pc-a",
            "primary_url": "http://pc-a.test:7085",
            "shared_secret": "shared-secret-for-test",
            "epoch": 1,
        }
        with patch("api_server.load_sync_config", return_value=active_replica):
            response = self.client.post(
                "/api/v1/health",
                headers={"X-Center-Epoch": "7"},
                json={
                    "action": "heartbeat",
                    "data": {"status": 2, "time_string": "00:00:01"},
                },
            )
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(self.db.get_kiosk_heartbeat("127.0.0.1"))


    def test_pairing_api_handshake_accepts_pin_and_saves_both_node_identities(self):
        primary_config_path = Path(self.temp_dir.name) / "pc1-sync.json"
        replica_config_path = Path(self.temp_dir.name) / "pc2-sync.json"
        pairing = configure_primary(primary_config_path)
        primary_config = load_sync_config(primary_config_path)
        primary_id = primary_config["node_id"]

        engine = SyncEngine(self.db, primary_config_path)
        pair_client = create_api_app(self.db, sync_engine=engine).test_client()

        class FakeResponse:
            def __init__(self, response):
                self.status_code = response.status_code
                self._response = response

            def json(self):
                return self._response.get_json()

        def fake_post(url, json, timeout):
            self.assertEqual(url, "http://192.0.2.10:7085/api/v1/sync/pair")
            self.assertEqual(timeout, (3, 8))
            response = pair_client.post("/api/v1/sync/pair", json=json)
            return FakeResponse(response)

        requests_shim = SimpleNamespace(
            RequestException=Exception,
            post=fake_post,
        )
        with patch("sync_engine.SYNC_CONFIG_FILE", primary_config_path), \
             patch(
                 "api_server.load_sync_config",
                 side_effect=lambda: load_sync_config(primary_config_path),
             ), \
             patch.dict(sys.modules, {"requests": requests_shim}):
            joined = join_primary(
                "http://192.0.2.10:7085",
                pairing["pairing_code"],
                path=replica_config_path,
                advertised_url="http://192.0.2.11:7085",
                preflight_checked=True,
            )

        saved_primary = load_sync_config(primary_config_path)
        saved_replica = load_sync_config(replica_config_path)
        self.assertEqual(joined["primary_node_id"], primary_id)
        self.assertEqual(saved_primary["peer_node_id"], saved_replica["node_id"])
        self.assertEqual(saved_primary["peer_url"], "http://192.0.2.11:7085")
        self.assertEqual(saved_replica["primary_node_id"], primary_id)
        self.assertEqual(saved_replica["primary_url"], "http://192.0.2.10:7085")
        self.assertEqual(saved_replica["role"], "replica")
        self.assertEqual(saved_replica["shared_secret"], saved_primary["shared_secret"])
        self.assertEqual(saved_primary["pairing_code"], "")
        with self.db.connection() as connection:
            bootstrap = connection.execute(
                "SELECT value FROM sync_meta WHERE key='bootstrap_complete'"
            ).fetchone()
        self.assertEqual(str(bootstrap[0]), "1")

    def test_invalid_center_epoch_header_is_rejected(self):
        with patch("api_server.load_sync_config", return_value={"epoch": 2}):
            response = self.client.post(
                "/api/v1/health",
                headers={"X-Center-Epoch": "two"},
                json={
                    "action": "heartbeat",
                    "data": {"status": 2, "time_string": "00:00:01"},
                },
            )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"], "invalid_center_epoch")

    def test_student_registers_and_duplicate_returns_409(self):
        payload = {
            "action": "registro_alumno",
            "data": {
                "nombres": "Example Example",
                "apellidos": "Example Prueba",
                "email": "alumno@example.com",
                "facultad": "Facultad de Filosofía",
                "expediente": "123456",
            },
        }
        first = self.client.post("/api/v1/users/register/alumno", json=payload)
        self.assertEqual(first.status_code, 201)
        self.assertEqual(first.get_json(), {
            "unlocked": True, "message": "Registro de alumno completado con éxito."
        })

        # La solicitud debe persistir el usuario y ambos tipos de log en SQLite.
        self.assertEqual(self.db.list_internal_students()[0]["expediente"], "123456")
        received = self.db.list_received_logins()
        self.assertEqual(received[0]["action"], "registro_alumno")
        self.assertEqual(received[0]["result"], "registrado")
        access_logs = self.db.list_access_logs()
        self.assertEqual(access_logs[0]["expediente"], "123456")

        duplicate = self.client.post("/api/v1/users/register/alumno", json=payload)
        self.assertEqual(duplicate.status_code, 409)
        self.assertEqual(duplicate.get_json(), {
            "unlocked": False,
            "message": "El correo electrónico o expediente ya se encuentra registrado. Inicie sesión.",
        })

    def test_repeated_login_request_id_deduplicates_both_audit_tables(self):
        self.db.add_internal_student({
            "nombres": "Lucía",
            "apellidos": "Prueba",
            "email": "lucia.retry@example.com",
            "facultad": "Facultad de Artes",
            "expediente": "RETRY-100",
        })
        headers = {"X-Request-ID": "webview-request-123"}

        payload = {
            "action": "unlock_login",
            "data": {
                "usuario": "lucia.retry@example.com",
                "contrasena": "provided-by-kiosk",
            },
        }
        first = self.client.post(
            "/api/v1/auth-client-pc/login", json=payload, headers=headers
        )
        second = self.client.post(
            "/api/v1/auth-client-pc/login", json=payload, headers=headers
        )
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)

        with self.db.connection() as connection:
            received_count = connection.execute(
                "SELECT COUNT(*) FROM received_logins WHERE request_id=?",
                ("webview-request-123",),
            ).fetchone()[0]
            access_count = connection.execute(
                "SELECT COUNT(*) FROM access_logs WHERE request_id=?",
                ("webview-request-123",),
            ).fetchone()[0]
        self.assertEqual(received_count, 1)
        self.assertEqual(access_count, 1)

    def test_login_is_not_confirmed_when_access_audit_cannot_be_persisted(self):
        self.db.add_internal_student({
            "nombres": "Ana",
            "apellidos": "Ejemplo",
            "email": "ana.audit@example.com",
            "facultad": "Facultad de Artes",
            "expediente": "AUDIT-100",
        })

        def unavailable(**_kwargs):
            raise ConnectionError("primary unavailable")

        self.db.record_received_login = unavailable
        self.db.record_access_log = unavailable

        result = self.client.post("/api/v1/auth-client-pc/login", json={
            "action": "unlock_login",
            "data": {
                "usuario": "ana.audit@example.com",
                "contrasena": "provided-by-kiosk",
            },
        })
        self.assertEqual(result.status_code, 503)
        self.assertFalse(result.get_json()["unlocked"])
        self.assertIn("base principal", result.get_json()["message"])

    def test_student_registration_email_must_be_unique_across_user_types(self):
        self.db.add_external_user({
            "nombres": "Extern", "apellidos": "Ejemplo",
            "email": "ocupado@example.com", "tipo_usuario": "Público en general",
            "universidad": "",
        })
        response = self.client.post("/api/v1/users/register/alumno", json={
            "action": "registro_alumno",
            "data": {
                "nombres": "Alumno", "apellidos": "Nuevo",
                "email": "OCUPADO@example.com",
                "facultad": "Facultad de Informática", "expediente": "202020",
            },
        })
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.db.list_internal_students(), [])

    def test_student_registration_allows_blank_but_rejects_invalid_institutional_email(self):
        optional = self.client.post("/api/v1/users/register/alumno", json={
            "action": "registro_alumno",
            "data": {
                "nombres": "Alumno", "apellidos": "Nuevo",
                "facultad": "Facultad de Informática", "expediente": "303030",
            },
        })
        self.assertEqual(optional.status_code, 201)
        self.assertEqual(self.db.list_internal_students()[0]["email"], "")

        invalid = self.client.post("/api/v1/users/register/alumno", json={
            "action": "registro_alumno",
            "data": {
                "nombres": "Otro", "apellidos": "Alumno",
                "email": "no-es-email",
                "facultad": "Facultad de Informática", "expediente": "303031",
            },
        })
        self.assertEqual(invalid.status_code, 400)

    def test_staff_registration_accepts_blank_institutional_email(self):
        result = self.client.post("/api/v1/users/register/personal", json={
            "action": "registro_personal",
            "data": {
                "nombres": "Laura", "apellidos": "Docente",
                "tipo-personal": "Docente", "facultad-personal": "Facultad de Ingeniería",
                "numero-empleado": "303032",
            },
        })
        self.assertEqual(result.status_code, 201)
        self.assertEqual(self.db.list_internal_staff()[0]["email"], "")

    def test_kiosk_settings_default_to_hidden_and_can_be_enabled(self):
        default = self.client.get("/api/v1/kiosk-settings")
        self.assertEqual(default.status_code, 200)
        self.assertFalse(default.get_json()["show_institutional_email"])
        self.db.set_show_institutional_email(True)
        enabled = self.client.get("/api/v1/kiosk-settings")
        self.assertTrue(enabled.get_json()["show_institutional_email"])

    def test_passwordless_login_uses_each_selected_user_category(self):
        self.db.add_internal_student({
            "nombres": "Ana", "apellidos": "Ejemplo", "email": "",
            "facultad": "Facultad de Informática", "expediente": "100100",
        })
        self.db.add_internal_staff({
            "nombres": "Luis", "apellidos": "Ejemplo", "email": "",
            "tipo_usuario": "Docente", "facultad": "Facultad de Ingeniería",
            "numero_empleado": "200200",
        })
        self.db.add_external_user({
            "nombres": "Público", "apellidos": "General",
            "email": "publico.login@example.com",
            "tipo_usuario": "Público en general", "universidad": "",
        })
        student = self.client.post("/api/v1/auth-client-pc/login", json={
            "action": "unlock_login",
            "data": {"categoria": "alumnos_uaq", "identificador": "100100"},
        })
        staff = self.client.post("/api/v1/auth-client-pc/login", json={
            "action": "unlock_login",
            "data": {"categoria": "personal_uaq", "identificador": "200200"},
        })
        public = self.client.post("/api/v1/auth-client-pc/login", json={
            "action": "unlock_login",
            "data": {
                "categoria": "publico_general", "nombres": "Público",
                "apellidos": "General", "email": "publico.login@example.com",
            },
        })
        self.assertEqual(student.status_code, 200)
        self.assertEqual(staff.status_code, 200)
        self.assertEqual(public.status_code, 200)

    def test_uaq_login_requires_matching_institutional_email_when_setting_is_enabled(self):
        self.db.add_internal_student({
            "nombres": "Ana", "apellidos": "Correo",
            "email": "ana.correo@uaq.mx",
            "facultad": "Facultad de Informática", "expediente": "710001",
        })
        self.db.add_internal_staff({
            "nombres": "Luis", "apellidos": "Institucional",
            "email": "luis.institucional@uaq.mx",
            "tipo_usuario": "Docente",
            "facultad": "Facultad de Ingeniería",
            "numero_empleado": "720002",
        })
        self.db.set_show_institutional_email(True)

        student_without_email = self.client.post("/api/v1/auth-client-pc/login", json={
            "action": "unlock_login",
            "data": {"categoria": "alumnos_uaq", "identificador": "710001"},
        })
        self.assertEqual(student_without_email.status_code, 400)
        self.assertIn("Correo Institucional", student_without_email.get_json()["message"])

        staff_without_email = self.client.post("/api/v1/auth-client-pc/login", json={
            "action": "unlock_login",
            "data": {"categoria": "personal_uaq", "identificador": "720002"},
        })
        self.assertEqual(staff_without_email.status_code, 400)
        self.assertIn("Correo Institucional", staff_without_email.get_json()["message"])

        invalid_email = self.client.post("/api/v1/auth-client-pc/login", json={
            "action": "unlock_login",
            "data": {
                "categoria": "alumnos_uaq",
                "identificador": "710001",
                "email": "no-es-correo",
            },
        })
        self.assertEqual(invalid_email.status_code, 400)

        mismatched_email = self.client.post("/api/v1/auth-client-pc/login", json={
            "action": "unlock_login",
            "data": {
                "categoria": "alumnos_uaq",
                "identificador": "710001",
                "email": "otra.persona@uaq.mx",
            },
        })
        self.assertEqual(mismatched_email.status_code, 401)

        student = self.client.post("/api/v1/auth-client-pc/login", json={
            "action": "unlock_login",
            "data": {
                "categoria": "alumnos_uaq",
                "identificador": "710001",
                "email": "ANA.CORREO@UAQ.MX",
            },
        })
        staff = self.client.post("/api/v1/auth-client-pc/login", json={
            "action": "unlock_login",
            "data": {
                "categoria": "personal_uaq",
                "identificador": "720002",
                "email": "luis.institucional@uaq.mx",
            },
        })
        self.assertEqual(student.status_code, 200)
        self.assertTrue(student.get_json()["unlocked"])
        self.assertEqual(staff.status_code, 200)
        self.assertTrue(staff.get_json()["unlocked"])

    def test_login_unknown_returns_401_and_registered_returns_200(self):
        payload = {"action": "unlock_login", "data": {"usuario": "123456", "contrasena": ".123456"}}
        unknown = self.client.post("/api/v1/auth-client-pc/login", json=payload)
        self.assertEqual(unknown.status_code, 401)
        self.assertEqual(unknown.get_json(), {
            "unlocked": False,
            "message": "El correo electrónico, expediente o número de empleado no está registrado. Realice su registro primero en el mostrador."
        })
        self.db.add_internal_student({
            "nombres": "Example", "apellidos": "Prueba",
            "email": "alumno@example.com",
            "facultad": "Facultad de Filosofía", "expediente": "123456",
        })
        registered = self.client.post("/api/v1/auth-client-pc/login", json=payload)
        self.assertEqual(registered.status_code, 200)
        self.assertEqual(registered.get_json(), {
            "unlocked": True, "message": "Sesión iniciada correctamente."
        })

        email_login_internal = self.client.post("/api/v1/auth-client-pc/login", json={
            "action": "unlock_login",
            "data": {"usuario": "ALUMNO@example.com", "contrasena": ".ALUMNO@example.com"},
        })
        self.assertEqual(email_login_internal.status_code, 200)
        self.assertTrue(email_login_internal.get_json()["unlocked"])

        self.db.add_external_user({
            "nombres": "Extern", "apellidos": "Example",
            "email": "externo@example.com", "tipo_usuario": "Estudiante Externo",
            "universidad": "Universidad X",
        })
        email_login = self.client.post("/api/v1/auth-client-pc/login", json={
            "action": "unlock_login",
            "data": {"usuario": "EXTERNO@example.com", "contrasena": "cualquier-valor"},
        })
        self.assertEqual(email_login.status_code, 200)
        self.assertTrue(email_login.get_json()["unlocked"])

    def test_external_student_and_public_general_registration(self):
        external_student = self.client.post("/api/v1/users/register/externo", json={
            "action": "registro_externo",
            "data": {
                "nombres": "Ejemplo", "apellidos": "Prueba",
                "email": "estudiante@example.com",
                "tipo-usuario": "estudiante", "universidad-ext": "Universidad X",
            },
        })
        self.assertEqual(external_student.status_code, 201)
        saved = self.db.list_external_users()[0]
        self.assertEqual(saved["tipo_usuario"], "Estudiante Externo")
        self.assertEqual(saved["email"], "estudiante@example.com")
        duplicate_student = self.client.post("/api/v1/users/register/externo", json={
            "action": "registro_externo",
            "data": {
                "nombres": "Ejemplo", "apellidos": "Prueba",
                "email": "estudiante@example.com",
                "tipo-usuario": "estudiante", "universidad-ext": "Universidad X",
            },
        })
        self.assertEqual(duplicate_student.status_code, 409)
        self.assertFalse(duplicate_student.get_json()["unlocked"])

        public_general = self.client.post("/api/v1/users/register/externo", json={
            "action": "registro_externo",
            "data": {
                "nombres": "Publico", "apellidos": "General",
                "email": "publico@example.com", "tipo-usuario": "Público en general",
            },
        })
        self.assertEqual(public_general.status_code, 201)
        saved = self.db.list_external_users()[1]
        self.assertEqual(saved["tipo_usuario"], "Público en general")
        self.assertEqual(saved["email"], "publico@example.com")
        duplicate_public = self.client.post("/api/v1/users/register/externo", json={
            "action": "registro_externo",
            "data": {
                "nombres": "Publico", "apellidos": "General",
                "email": "publico@example.com", "tipo-usuario": "Público en general",
            },
        })
        self.assertEqual(duplicate_public.status_code, 409)
        self.assertFalse(duplicate_public.get_json()["unlocked"])

    def test_external_registration_requires_email_for_all_user_types(self):
        response = self.client.post("/api/v1/users/register/externo", json={
            "action": "registro_externo",
            "data": {
                "nombres": "Trabajador", "apellidos": "Ejemplo",
                "tipo-usuario": "Trabajador Interno",
            },
        })
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.get_json()["unlocked"])
        self.assertIn("email", response.get_json()["message"].lower())

        # Aunque el registro se rechace, la petición debe quedar auditada.
        rejected_log = self.db.list_received_logins()[0]
        self.assertEqual(rejected_log["action"], "registro_externo")
        self.assertEqual(rejected_log["result"], "validación fallida")

        worker = self.client.post("/api/v1/users/register/externo", json={
            "action": "registro_externo",
            "data": {
                "nombres": "Trabajador", "apellidos": "Ejemplo",
                "email": "trabajador@example.com",
                "tipo-usuario": "Trabajador Interno",
            },
        })
        self.assertEqual(worker.status_code, 201)
        self.assertEqual(self.db.list_external_users()[0]["email"], "trabajador@example.com")

    def test_post_health_records_heartbeat_by_remote_ip(self):
        response = self.client.post(
            "/api/v1/health",
            json={
                "action": "heartbeat",
                "data": {"status": 2, "time_string": "00:00:01"},
            },
            environ_base={"REMOTE_ADDR": "192.168.1.22"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["status"], "ok")

        heartbeat = self.db.get_kiosk_heartbeat("192.168.1.22")
        self.assertIsNotNone(heartbeat)
        self.assertEqual(heartbeat["status_code"], 2)
        self.assertEqual(heartbeat["status_label"], "En uso")
        self.assertEqual(heartbeat["time_string"], "00:00:01")

        # La IP se identifica por el socket de origen, no por un campo del JSON.
        self.assertIsNone(self.db.get_kiosk_heartbeat("10.0.0.50"))
        self.assertEqual(
            {item["status_code"]: item["label"] for item in self.db.list_kiosk_status_codes()},
            {0: "Sin conexión", 1: "Disponible", 2: "En uso", 3: "Inactividad"},
        )

    def test_get_health_is_removed_and_invalid_heartbeat_is_rejected(self):
        legacy_get = self.client.get("/api/v1/health")
        self.assertEqual(legacy_get.status_code, 405)

        invalid_status = self.client.post("/api/v1/health", json={
            "action": "heartbeat", "data": {"status": 0, "time_string": "00:00:01"},
        })
        self.assertEqual(invalid_status.status_code, 400)

        invalid_time = self.client.post("/api/v1/health", json={
            "action": "heartbeat", "data": {"status": 1, "time_string": "0:0:1"},
        })
        self.assertEqual(invalid_time.status_code, 400)

    def test_heartbeat_is_marked_offline_after_four_seconds(self):
        self.db.record_kiosk_heartbeat(
            client_ip="192.168.1.23",
            status_code=2,
            time_string="00:03:12",
            last_seen_at=100.0,
        )
        unchanged = self.db.mark_stale_kiosks_offline(timeout_seconds=4, now=103.99)
        self.assertEqual(unchanged, 0)
        changed = self.db.mark_stale_kiosks_offline(timeout_seconds=4, now=104.0)
        self.assertEqual(changed, 1)

        heartbeat = self.db.get_kiosk_heartbeat("192.168.1.23")
        self.assertEqual(heartbeat["status_code"], 0)
        self.assertEqual(heartbeat["status_label"], "Sin conexión")

    def test_server_monitor_marks_client_offline_without_another_request(self):
        client_ip = "192.168.1.24"
        self.db.record_kiosk_heartbeat(
            client_ip=client_ip,
            status_code=3,
            time_string="00:03:00",
            last_seen_at=time.time() - 4.5,
        )

        server = ApiServer(self.db, host="127.0.0.1", port=0)
        monitor = threading.Thread(target=server._monitor_stale_heartbeats)
        monitor.start()
        try:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                heartbeat = self.db.get_kiosk_heartbeat(client_ip)
                if heartbeat and heartbeat["status_code"] == 0:
                    break
                time.sleep(0.05)
        finally:
            server._heartbeat_monitor_stop.set()
            monitor.join(timeout=1.0)

        heartbeat = self.db.get_kiosk_heartbeat(client_ip)
        self.assertEqual(heartbeat["status_code"], 0)
        self.assertEqual(heartbeat["status_label"], "Sin conexión")

    def test_invalid_action_returns_400_json(self):
        response = self.client.post("/api/v1/users/register/alumno", json={
            "action": "wrong", "data": {},
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn("message", response.get_json())

    def test_external_catalog_api_and_custom_user_types(self):
        self.db.add_external_user_type("Invitado académico", True)
        self.db.add_university("Universidad de Prueba")

        catalog = self.client.get("/api/v1/catalog/external-users")
        self.assertEqual(catalog.status_code, 200)
        payload = catalog.get_json()
        self.assertIn(
            {"name": "Invitado académico", "requires_university": True},
            payload["user_types"],
        )
        self.assertIn("Universidad de Prueba", payload["universities"])

        missing_university = self.client.post(
            "/api/v1/users/register/externo",
            json={
                "action": "registro_externo",
                "data": {
                    "nombres": "Paula",
                    "apellidos": "Invitada",
                    "email": "paula.sin.universidad@example.com",
                    "tipo-usuario": "Invitado académico",
                },
            },
        )
        self.assertEqual(missing_university.status_code, 400)

        registered = self.client.post(
            "/api/v1/users/register/externo",
            json={
                "action": "registro_externo",
                "data": {
                    "nombres": "Paula",
                    "apellidos": "Invitada",
                    "email": "paula.invitada@example.com",
                    "tipo-usuario": "Invitado académico",
                    "universidad-ext": "Universidad de Prueba",
                },
            },
        )
        self.assertEqual(registered.status_code, 201)
        saved = self.db.list_external_users()[0]
        self.assertEqual(saved["tipo_usuario"], "Invitado académico")
        self.assertEqual(saved["universidad"], "Universidad de Prueba")

        unknown_type = self.client.post(
            "/api/v1/users/register/externo",
            json={
                "action": "registro_externo",
                "data": {
                    "nombres": "Otra",
                    "apellidos": "Invitada",
                    "email": "otra.invitada@example.com",
                    "tipo-usuario": "Tipo no configurado",
                },
            },
        )
        self.assertEqual(unknown_type.status_code, 400)

    def test_internal_staff_registers_and_logs_in_with_employee_number(self):
        payload = {
            "action": "registro_personal",
            "data": {
                "nombres": "Laura",
                "apellidos": "Gómez Pérez",
                "email": "laura.docente@example.com",
                "tipo-personal": "Docente",
                "facultad-personal": "Facultad de Ingeniería",
                "numero-empleado": "778899",
            },
        }
        registered = self.client.post(
            "/api/v1/users/register/personal",
            json=payload,
        )
        self.assertEqual(registered.status_code, 201)
        self.assertTrue(registered.get_json()["unlocked"])

        staff = self.db.list_internal_staff()[0]
        self.assertEqual(staff["tipo_usuario"], "Docente")
        self.assertEqual(staff["numero_empleado"], "778899")
        self.assertEqual(self.db.list_access_logs()[0]["expediente"], "778899")
        self.assertEqual(self.db.list_access_logs()[0]["tipo_usuario"], "Docente")

        login = self.client.post("/api/v1/auth-client-pc/login", json={
            "action": "unlock_login",
            "data": {
                "usuario": "778899",
                "contrasena": ".778899",
            },
        })
        self.assertEqual(login.status_code, 200)
        self.assertTrue(login.get_json()["unlocked"])
        self.assertEqual(self.db.list_access_logs()[0]["expediente"], "778899")
        self.assertEqual(self.db.list_access_logs()[0]["tipo_usuario"], "Docente")

        duplicate = self.client.post(
            "/api/v1/users/register/personal",
            json=payload,
        )
        self.assertEqual(duplicate.status_code, 409)
        self.assertFalse(duplicate.get_json()["unlocked"])

    def test_internal_staff_requires_valid_type_and_numeric_employee_number(self):
        base = {
            "nombres": "Ana",
            "apellidos": "Ejemplo",
            "email": "ana.staff@example.com",
            "tipo-personal": "Docente",
            "facultad-personal": "Facultad de Artes",
            "numero-empleado": "12A34",
        }
        invalid_number = self.client.post(
            "/api/v1/users/register/personal",
            json={"action": "registro_personal", "data": base},
        )
        self.assertEqual(invalid_number.status_code, 400)

        invalid_type = self.client.post(
            "/api/v1/users/register/personal",
            json={
                "action": "registro_personal",
                "data": {**base, "numero-empleado": "12345", "tipo-personal": "Alumno"},
            },
        )
        self.assertEqual(invalid_type.status_code, 400)
        self.assertEqual(self.db.list_internal_staff(), [])

    def test_faculty_catalog_endpoint_returns_database_options(self):
        response = self.client.get("/api/v1/catalog/faculties")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Facultad de Artes", response.get_json()["faculties"])
