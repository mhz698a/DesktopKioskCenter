"""Tests for primary/replica SQLite event synchronization."""
import json
import tempfile
import time
import unittest
from pathlib import Path

from database import Database
from sync_engine import (
    BootstrapConflictError,
    SyncEngine,
    accept_pairing,
    configure_primary,
    forget_paired_center,
    load_sync_config,
    save_sync_config,
    rejoin_as_replica,
)


class SyncEngineTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.primary = Database(db_path=root / "primary.sqlite3", legacy_dir=root / "legacy")
        self.replica = Database(db_path=root / "replica.sqlite3", legacy_dir=root / "legacy")
        self.primary.initialize()
        self.replica.initialize()
        self.primary_sync = SyncEngine(self.primary)
        self.primary_sync.config.update({
            "role": "primary",
            "cluster_id": "sync-engine-test-cluster",
            "primary_node_id": "primary-node",
            "peer_node_id": "replica-node",
            "shared_secret": "sync-engine-test-shared-secret-long-enough",
        })
        self.replica_sync = SyncEngine(self.replica)
        self.replica_sync.config.update({
            "role": "replica",
            "cluster_id": "sync-engine-test-cluster",
            "primary_node_id": "primary-node",
            "shared_secret": "sync-engine-test-shared-secret-long-enough",
        })

    def tearDown(self):
        self.temp_dir.cleanup()

    @staticmethod
    def _events(database, after=0):
        with database.connection() as connection:
            rows = connection.execute(
                """SELECT sequence, event_id, source_node_id, entity, operation,
                          record_key, payload, logical_clock, created_at
                   FROM sync_outbox WHERE sequence > ? ORDER BY sequence""",
                (after,),
            ).fetchall()
        return [
            {
                "sequence": row["sequence"],
                "event_id": row["event_id"],
                "source_node_id": row["source_node_id"],
                "entity": row["entity"],
                "operation": row["operation"],
                "record_key": row["record_key"],
                "payload": json.loads(row["payload"]),
                "logical_clock": row["logical_clock"],
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def test_primary_pairing_code_is_six_digits_and_has_independent_secret(self):
        config_path = Path(self.temp_dir.name) / "primary-sync.json"
        pairing = configure_primary(config_path)
        config = load_sync_config(config_path)

        self.assertEqual(len(pairing["pairing_code"]), 6)
        self.assertTrue(pairing["pairing_code"].isdigit())
        self.assertGreaterEqual(len(config["shared_secret"]), 40)
        self.assertNotEqual(config["shared_secret"], pairing["pairing_code"])
        self.assertGreater(config["pairing_expires_at"], 0)

    def test_pairing_code_is_one_time_and_persists_the_peer(self):
        config_path = Path(self.temp_dir.name) / "primary-sync.json"
        pairing = configure_primary(config_path)
        config = load_sync_config(config_path)

        ok, message = accept_pairing(
            config,
            "replica-test-node",
            pairing["pairing_code"],
            "http://192.168.1.11:7085",
            config_path,
        )
        self.assertTrue(ok, message)

        saved = load_sync_config(config_path)
        self.assertEqual(saved["peer_node_id"], "replica-test-node")
        self.assertEqual(saved["peer_url"], "http://192.168.1.11:7085")
        self.assertEqual(saved["pairing_code"], "")
        self.assertFalse(accept_pairing(
            saved, "another-replica", pairing["pairing_code"], path=config_path
        )[0])

    def test_expired_pairing_code_is_invalidated(self):
        config_path = Path(self.temp_dir.name) / "primary-sync.json"
        pairing = configure_primary(config_path)
        config = load_sync_config(config_path)
        config["pairing_expires_at"] = time.time() - 1
        save_sync_config(config, config_path)

        ok, message = accept_pairing(
            config, "replica-test-node", pairing["pairing_code"], path=config_path
        )
        self.assertFalse(ok)
        self.assertIn("expiró", message.lower())
        self.assertEqual(load_sync_config(config_path)["pairing_code"], "")

    def test_pairing_code_locks_after_five_failed_attempts(self):
        config_path = Path(self.temp_dir.name) / "primary-sync.json"
        pairing = configure_primary(config_path)
        config = load_sync_config(config_path)

        wrong_code = "000000" if pairing["pairing_code"] != "000000" else "000001"
        for expected_attempt in range(1, 5):
            ok, message = accept_pairing(
                config, "replica-test-node", wrong_code, path=config_path
            )
            self.assertFalse(ok)
            self.assertIn(f"{expected_attempt} de 5", message)

        ok, message = accept_pairing(
            config, "replica-test-node", wrong_code, path=config_path
        )
        self.assertFalse(ok)
        self.assertIn("cinco intentos", message.lower())
        self.assertGreater(config["pairing_locked_until"], 0)

    def test_insert_update_and_delete_are_replicated_in_sequence(self):
        student_id = self.primary.add_internal_student({
            "nombres": "Ana",
            "apellidos": "Pérez",
            "email": "ana.sync@example.com",
            "facultad": "Facultad de Informática",
            "expediente": "SYNC-100",
        })
        first_batch = self._events(self.primary)
        self.assertEqual(len(first_batch), 1)
        self.assertEqual(first_batch[0]["entity"], "internal_students")
        self.assertEqual(first_batch[0]["operation"], "insert")
        self.assertEqual(
            first_batch[0]["payload"]["sync_uid"],
            "internal_students:ana.sync@example.com",
        )

        self.assertEqual(self.replica_sync.apply_events(first_batch), 1)
        self.assertEqual(
            self.replica.list_internal_students()[0]["email"],
            "ana.sync@example.com",
        )

        self.primary.update_internal_student(student_id, {
            "nombres": "Ana María",
            "apellidos": "Pérez",
            "email": "ana.maria.sync@example.com",
            "facultad": "Facultad de Derecho",
            "expediente": "SYNC-101",
        })
        second_batch = self._events(self.primary, after=1)
        self.assertEqual(len(second_batch), 1)
        self.assertEqual(second_batch[0]["operation"], "update")
        self.assertEqual(second_batch[0]["payload"]["nombres"], "Ana María")
        self.assertEqual(self.replica_sync.apply_events(second_batch), 1)
        self.assertEqual(
            self.replica.list_internal_students()[0]["expediente"],
            "SYNC-101",
        )

        self.primary.delete_internal_student(student_id)
        third_batch = self._events(self.primary, after=2)
        self.assertEqual(self.replica_sync.apply_events(third_batch), 1)
        self.assertEqual(self.replica.list_internal_students(), [])

    def test_reapplying_an_already_confirmed_event_does_not_duplicate_data(self):
        self.primary.add_internal_student({
            "nombres": "Luis",
            "apellidos": "López",
            "email": "luis.sync@example.com",
            "facultad": "Facultad de Artes",
            "expediente": "SYNC-200",
        })
        event = self._events(self.primary)[0]
        self.assertEqual(self.replica_sync.apply_events([event]), 1)
        self.assertEqual(self.replica_sync.apply_events([event]), 0)
        self.assertEqual(len(self.replica.list_internal_students()), 1)

    def test_kiosk_institutional_email_setting_is_replicated(self):
        self.primary.set_show_institutional_email(True)
        first_batch = self._events(self.primary)
        self.assertEqual(len(first_batch), 1)
        self.assertEqual(first_batch[0]["entity"], "kiosk_settings")
        self.assertEqual(first_batch[0]["operation"], "insert")

        self.assertEqual(self.replica_sync.apply_events(first_batch), 1)
        self.assertTrue(self.replica.get_show_institutional_email())

        self.primary.set_show_institutional_email(False)
        second_batch = self._events(self.primary, after=1)
        self.assertEqual(len(second_batch), 1)
        self.assertEqual(second_batch[0]["entity"], "kiosk_settings")
        self.assertEqual(self.replica_sync.apply_events(second_batch), 1)
        self.assertFalse(self.replica.get_show_institutional_email())

    def test_managed_kiosk_configuration_is_replicated(self):
        kiosk = {
            "id": "kiosk-stable-id",
            "name": "Kiosco 01",
            "host": "192.168.1.21",
            "port": 7085,
            "token": "shared-token",
        }
        self.primary.replace_managed_kiosks([kiosk])
        events = self._events(self.primary)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["entity"], "managed_kiosks")
        self.replica_sync.apply_events(events)
        replicated = self.replica.list_managed_kiosks()
        self.assertEqual(len(replicated), 1)
        self.assertEqual(replicated[0]["id"], "kiosk-stable-id")
        self.assertEqual(replicated[0]["host"], "192.168.1.21")

    def test_snapshot_bootstrap_copies_shared_records_and_sequence(self):
        self.primary.add_internal_student({
            "nombres": "Eva",
            "apellidos": "García",
            "email": "eva.sync@example.com",
            "facultad": "Facultad de Química",
            "expediente": "SYNC-300",
        })
        payload = self.primary_sync.build_pull_response(
            after_sequence=0,
            bootstrap=True,
            requesting_node="replica-node",
        )
        self.replica_sync.apply_snapshot(payload)
        self.assertEqual(len(self.replica.list_internal_students()), 1)
        with self.replica.connection() as connection:
            cursor = connection.execute(
                "SELECT value FROM sync_meta WHERE key='last_sequence'"
            ).fetchone()
        self.assertEqual(int(cursor["value"]), payload["sequence"])
        self.assertTrue(self.replica_sync._bootstrap_complete())

    def test_empty_primary_snapshot_is_not_repeated(self):
        payload = self.primary_sync.build_pull_response(
            after_sequence=0,
            bootstrap=True,
            requesting_node="replica-node",
        )
        self.assertEqual(payload["sequence"], 0)
        self.replica_sync.apply_snapshot(payload)
        self.assertTrue(self.replica_sync._bootstrap_complete())
        self.assertFalse(self.replica_sync.status()["role"] == "primary")

    def test_snapshot_merges_without_discarding_local_user_data(self):
        self.replica.add_internal_student({
            "nombres": "Local",
            "apellidos": "Registro",
            "email": "local.sync@example.com",
            "facultad": "Facultad de Filosofía",
            "expediente": "LOCAL-1",
        })
        self.primary.add_internal_student({
            "nombres": "Remoto",
            "apellidos": "Registro",
            "email": "remote.sync@example.com",
            "facultad": "Facultad de Derecho",
            "expediente": "REMOTE-1",
        })
        payload = self.primary_sync.build_pull_response(
            after_sequence=0,
            bootstrap=True,
            requesting_node="replica-node",
        )
        self.replica_sync.apply_snapshot(payload)
        self.assertEqual(
            {row["email"] for row in self.replica.list_internal_students()},
            {"local.sync@example.com", "remote.sync@example.com"},
        )

    def test_custom_catalog_is_preserved_during_initial_snapshot_merge(self):
        self.replica.add_faculty("Facultad local pendiente")
        payload = self.primary_sync.build_pull_response(
            after_sequence=0,
            bootstrap=True,
            requesting_node="replica-node",
        )
        self.replica_sync.apply_snapshot(payload)
        self.assertIn("Facultad local pendiente", self.replica.list_faculties())



    def test_former_primary_rejoins_from_higher_epoch_promoted_peer(self):
        import sys
        from unittest.mock import Mock, patch

        config_path = Path(self.temp_dir.name) / "former-primary-sync.json"
        old_config = load_sync_config(config_path)
        old_config.update({
            "node_id": "old-primary-node",
            "cluster_id": "shared-cluster",
            "role": "primary",
            "primary_node_id": "old-primary-node",
            "peer_node_id": "promoted-node",
            "peer_url": "http://192.168.1.12:7085",
            "shared_secret": "shared-secret-for-rejoin-test",
            "epoch": 1,
        })
        save_sync_config(old_config, config_path)

        self.replica.add_internal_student({
            "nombres": "Registro",
            "apellidos": "Antiguo",
            "email": "old.primary@example.com",
            "facultad": "Facultad de Artes",
            "expediente": "OLD-1",
        })
        self.primary.add_internal_student({
            "nombres": "Registro",
            "apellidos": "Vigente",
            "email": "current.primary@example.com",
            "facultad": "Facultad de Informática",
            "expediente": "NEW-1",
        })
        self.primary_sync.config.update({
            "node_id": "promoted-node",
            "role": "primary",
            "cluster_id": "shared-cluster",
            "peer_node_id": "old-primary-node",
        })
        snapshot = self.primary_sync.build_pull_response(
            after_sequence=0,
            bootstrap=True,
            requesting_node="old-primary-node",
        )
        remote_status = {
            "role": "primary",
            "cluster_id": "shared-cluster",
            "node_id": "promoted-node",
            "peer_node_id": "old-primary-node",
            "epoch": 2,
        }
        status_response = Mock(status_code=200)
        status_response.json.return_value = remote_status
        snapshot_response = Mock(status_code=200)
        snapshot_response.json.return_value = snapshot

        mock_requests = Mock()
        mock_requests.get.return_value = status_response
        mock_requests.post.return_value = snapshot_response
        with patch("sync_engine.check_primary_reachable", return_value="http://192.168.1.12:7085"), \
             patch.dict(sys.modules, {"requests": mock_requests}):
            result = rejoin_as_replica(
                self.replica,
                "http://192.168.1.12:7085",
                config_path,
            )

        restored_config = load_sync_config(config_path)
        self.assertEqual(restored_config["role"], "replica")
        self.assertEqual(restored_config["primary_node_id"], "promoted-node")
        self.assertEqual(restored_config["epoch"], 2)
        self.assertEqual(result["epoch"], 2)
        self.assertTrue(Path(result["backup_path"]).is_file())
        self.assertEqual(
            [row["email"] for row in self.replica.list_internal_students()],
            ["current.primary@example.com"],
        )

    def test_rejoin_rejects_peer_that_is_not_the_authoritative_primary(self):
        import sys
        from unittest.mock import Mock, patch

        config_path = Path(self.temp_dir.name) / "former-primary-invalid-peer.json"
        config = load_sync_config(config_path)
        config.update({
            "node_id": "old-primary-node",
            "cluster_id": "shared-cluster",
            "role": "primary",
            "peer_node_id": "promoted-node",
            "shared_secret": "shared-secret-for-rejoin-test",
            "epoch": 1,
        })
        save_sync_config(config, config_path)
        status_response = Mock(status_code=200)
        status_response.json.return_value = {
            "role": "replica",
            "cluster_id": "shared-cluster",
            "node_id": "promoted-node",
            "peer_node_id": "old-primary-node",
            "epoch": 2,
        }

        mock_requests = Mock()
        mock_requests.get.return_value = status_response
        with patch("sync_engine.check_primary_reachable", return_value="http://192.168.1.12:7085"), \
             patch.dict(sys.modules, {"requests": mock_requests}):
            with self.assertRaisesRegex(ValueError, "no tiene autoridad principal"):
                rejoin_as_replica(
                    self.replica,
                    "http://192.168.1.12:7085",
                    config_path,
                )
            mock_requests.post.assert_not_called()

    def test_replica_can_be_promoted_offline_after_confirmed_sync(self):
        config_path = Path(self.temp_dir.name) / "replica-sync.json"
        config = load_sync_config(config_path)
        config.update({
            "node_id": "replica-node",
            "cluster_id": "shared-cluster",
            "role": "replica",
            "primary_url": "http://192.168.1.10:7085",
            "primary_node_id": "primary-node",
            "shared_secret": "x" * 48,
            "epoch": 4,
        })
        save_sync_config(config, config_path)
        with self.replica.connection() as connection:
            connection.execute(
                "UPDATE sync_meta SET value='1' WHERE key='bootstrap_complete'"
            )
            connection.execute(
                "UPDATE sync_meta SET value='126' WHERE key='last_sequence'"
            )
            connection.execute(
                "UPDATE sync_meta SET value='970' WHERE key='last_sync_at'"
            )

        result = self.replica_sync.promote_replica_to_primary(
            config_path, now=1000.0
        )
        promoted = load_sync_config(config_path)
        self.assertEqual(promoted["role"], "primary")
        self.assertEqual(promoted["epoch"], 5)
        self.assertEqual(promoted["primary_node_id"], "replica-node")
        self.assertEqual(promoted["peer_node_id"], "primary-node")
        self.assertEqual(promoted["peer_url"], "http://192.168.1.10:7085")
        self.assertEqual(result["last_applied_sequence"], 126)

        self.replica.add_internal_student({
            "nombres": "Operación",
            "apellidos": "Temporal",
            "email": "operacion.temporal@example.com",
            "facultad": "Facultad de Informática",
            "expediente": "TEMP-126",
        })
        with self.replica.connection() as connection:
            event_count = connection.execute(
                "SELECT COUNT(*) FROM sync_outbox"
            ).fetchone()[0]
        self.assertEqual(event_count, 1)

    def test_replica_promotion_rejects_recent_primary_contact(self):
        config_path = Path(self.temp_dir.name) / "recent-replica-sync.json"
        config = load_sync_config(config_path)
        config.update({
            "node_id": "replica-node",
            "cluster_id": "shared-cluster",
            "role": "replica",
            "primary_url": "http://192.168.1.10:7085",
            "primary_node_id": "primary-node",
            "shared_secret": "x" * 48,
        })
        save_sync_config(config, config_path)
        with self.replica.connection() as connection:
            connection.execute(
                "UPDATE sync_meta SET value='1' WHERE key='bootstrap_complete'"
            )
            connection.execute(
                "UPDATE sync_meta SET value='999' WHERE key='last_sync_at'"
            )
        with self.assertRaisesRegex(ValueError, "todavía aparece conectado"):
            self.replica_sync.promote_replica_to_primary(
                config_path, now=1000.0
            )




    def test_primary_registration_is_queued_while_replica_is_offline_and_replicates_after_reconnect(self):
        import sys
        from unittest.mock import Mock, patch
        from urllib.parse import urlsplit

        from api_server import create_api_app

        primary_config_path = Path(self.temp_dir.name) / "offline-primary-sync.json"
        replica_config_path = Path(self.temp_dir.name) / "offline-replica-sync.json"
        secret = "offline-replication-secret-long-enough-for-hmac"
        primary_config = {
            "node_id": "offline-primary-node",
            "cluster_id": "offline-shared-cluster",
            "role": "primary",
            "primary_url": "",
            "primary_node_id": "offline-primary-node",
            "peer_node_id": "offline-replica-node",
            "peer_url": "http://replica-offline.test:7085",
            "shared_secret": secret,
            "epoch": 1,
        }
        replica_config = {
            "node_id": "offline-replica-node",
            "cluster_id": "offline-shared-cluster",
            "role": "replica",
            "primary_url": "http://primary-offline.test:7085",
            "primary_node_id": "offline-primary-node",
            "peer_node_id": "",
            "peer_url": "",
            "shared_secret": secret,
            "epoch": 1,
        }
        save_sync_config(primary_config, primary_config_path)
        save_sync_config(replica_config, replica_config_path)

        # The production Database wrapper is enabled on the primary, but a
        # primary must commit locally; it must not call the powered-off peer.
        self.primary._sync_forwarding_enabled = True
        primary_engine = SyncEngine(self.primary, config_path=primary_config_path)
        replica_engine = SyncEngine(self.replica, config_path=replica_config_path)
        with self.replica.connection() as connection:
            connection.execute(
                "UPDATE sync_meta SET value='1' WHERE key='bootstrap_complete'"
            )

        app = create_api_app(self.primary, sync_engine=primary_engine)
        client = app.test_client()
        email = "offline.replica.return@example.invalid"
        payload = {
            "action": "registro_alumno",
            "data": {
                "nombres": "Registro Sin Respaldo",
                "apellidos": "Prueba Pendiente",
                "email": email,
                "facultad": "Facultad de Informática",
                "expediente": "9081726354",
            },
        }

        # PC2 is deliberately absent here: the API must finish the registration
        # using only PC1's SQLite and durable outbox.
        with patch("sync_engine.SYNC_CONFIG_FILE", primary_config_path), \
             patch("api_server.load_sync_config", return_value=primary_config):
            registered = client.post("/api/v1/users/register/alumno", json=payload)

        self.assertEqual(registered.status_code, 201, registered.get_json())
        self.assertTrue(registered.get_json()["unlocked"])
        self.assertEqual(self.primary.list_internal_students()[0]["email"], email)

        pending_entities = {
            event["entity"] for event in self._events(self.primary)
        }
        self.assertTrue({
            "internal_students", "received_logins", "access_logs"
        }.issubset(pending_entities))

        class RequestsResponse:
            def __init__(self, response):
                self.status_code = response.status_code
                self._response = response

            def json(self):
                return self._response.get_json()

        def route_request(url, data=None, headers=None, timeout=None, **_kwargs):
            response = client.post(
                urlsplit(url).path,
                data=data,
                headers=headers,
            )
            return RequestsResponse(response)

        mock_requests = Mock()
        mock_requests.post.side_effect = route_request
        mock_requests.RequestException = Exception

        # PC2 is back. Its real pull_once consumes the events through the same
        # authenticated Flask endpoint and applies them to its own SQLite.
        with patch.dict(sys.modules, {"requests": mock_requests}), \
             patch("sync_engine.SYNC_CONFIG_FILE", primary_config_path), \
             patch("api_server.load_sync_config", return_value=primary_config):
            applied = replica_engine.pull_once()
            self.assertGreater(applied, 0)
            replica_engine.pull_once()  # Acknowledge the newly applied sequence.

        self.assertEqual(
            [row["email"] for row in self.replica.list_internal_students()],
            [email],
        )
        access_logs = self.replica.list_access_logs()
        self.assertEqual(len(access_logs), 1)
        self.assertEqual(access_logs[0]["expediente"], "9081726354")
        self.assertEqual(access_logs[0]["nombres"], "Registro Sin Respaldo")
        self.assertEqual(
            [row["identifier"] for row in self.replica.list_received_logins()],
            [email],
        )
        self.assertEqual(primary_engine.status()["outbox_events"], 0)

    def test_both_centres_accept_local_registrations_offline_and_reconcile_bidirectionally(self):
        from unittest.mock import patch

        from api_server import create_api_app
        from sync_engine import save_sync_config

        primary_config_path = Path(self.temp_dir.name) / "pc1-sync.json"
        replica_config_path = Path(self.temp_dir.name) / "pc2-sync.json"
        secret = "two-way-sync-integration-secret-long-enough"
        primary_config = {
            "node_id": "pc-a",
            "cluster_id": "two-way-cluster",
            "role": "primary",
            "primary_url": "",
            "primary_node_id": "pc-a",
            "peer_node_id": "pc-b",
            "peer_url": "http://pc-b.test:7085",
            "shared_secret": secret,
            "epoch": 1,
        }
        replica_config = {
            "node_id": "pc-b",
            "cluster_id": "two-way-cluster",
            "role": "replica",
            "primary_url": "http://pc-a.test:7085",
            "primary_node_id": "pc-a",
            "peer_node_id": "",
            "peer_url": "",
            "shared_secret": secret,
            "epoch": 1,
        }
        save_sync_config(primary_config, primary_config_path)
        save_sync_config(replica_config, replica_config_path)

        # Exercise the production write path: both roles commit to local SQLite.
        self.primary._sync_forwarding_enabled = True
        self.replica._sync_forwarding_enabled = True
        primary_sync = SyncEngine(self.primary, primary_config_path)
        replica_sync = SyncEngine(self.replica, replica_config_path)
        for database in (self.primary, self.replica):
            with database.connection() as connection:
                connection.execute("UPDATE sync_meta SET value='1' WHERE key='bootstrap_complete'")

        primary_client = create_api_app(self.primary, sync_engine=primary_sync).test_client()
        replica_client = create_api_app(self.replica, sync_engine=replica_sync).test_client()

        def register(client, config, email, expediente, names):
            payload = {
                "action": "registro_alumno",
                "data": {
                    "nombres": names,
                    "apellidos": "Registro Independiente",
                    "email": email,
                    "facultad": "Facultad de Informática",
                    "expediente": expediente,
                },
            }
            with patch("api_server.load_sync_config", return_value=config):
                return client.post("/api/v1/users/register/alumno", json=payload)

        # PC1 and PC2 each accept writes while the peer is offline.
        pc1_result = register(
            primary_client, primary_config, "pc1.local@example.com", "7100000001", "Registro Principal"
        )
        pc2_result = register(
            replica_client, replica_config, "pc2.local@example.com", "7100000002", "Registro Secundario"
        )
        self.assertEqual(pc1_result.status_code, 201, pc1_result.get_json())
        self.assertEqual(pc2_result.status_code, 201, pc2_result.get_json())
        self.assertEqual(len(self.primary.list_internal_students()), 1)
        self.assertEqual(len(self.replica.list_internal_students()), 1)

        # A concurrent registration with the same email converges to one row.
        same_pc1 = register(
            primary_client, primary_config, "shared.person@example.com", "7100000003", "Versión Uno"
        )
        same_pc2 = register(
            replica_client, replica_config, "shared.person@example.com", "7100000004", "Versión Dos"
        )
        self.assertEqual(same_pc1.status_code, 201, same_pc1.get_json())
        self.assertEqual(same_pc2.status_code, 201, same_pc2.get_json())

        pc1_stream = primary_sync.build_pull_response(
            after_sequence=0, bootstrap=False, requesting_node="pc-b"
        )
        pc2_stream = replica_sync.build_pull_response(
            after_sequence=0, bootstrap=False, requesting_node="pc-a"
        )
        primary_sync.apply_events(pc2_stream.get("events", []), pc2_stream.get("heartbeats", []))
        replica_sync.apply_events(pc1_stream.get("events", []), pc1_stream.get("heartbeats", []))

        primary_cursor = int(primary_sync.status()["last_applied_sequence"])
        replica_cursor = int(replica_sync.status()["last_applied_sequence"])
        primary_sync.build_pull_response(
            after_sequence=replica_cursor, bootstrap=False, requesting_node="pc-b"
        )
        replica_sync.build_pull_response(
            after_sequence=primary_cursor, bootstrap=False, requesting_node="pc-a"
        )

        def normalized(database):
            return sorted(
                (row["email"], row["nombres"], row["expediente"])
                for row in database.list_internal_students()
            )

        self.assertEqual(normalized(self.primary), normalized(self.replica))
        self.assertEqual(
            len([row for row in self.primary.list_internal_students()
                 if row["email"] == "shared.person@example.com"]),
            1,
        )
        self.assertEqual(primary_sync.status()["outbox_events"], 0)
        self.assertEqual(replica_sync.status()["outbox_events"], 0)



    def test_forgetting_paired_center_revokes_peer_and_preserves_local_data(self):
        config_path = Path(self.temp_dir.name) / "replacement-sync.json"
        local_node_id = "local-survivor-node"
        config = load_sync_config(config_path)
        config.update({
            "node_id": local_node_id,
            "role": "replica",
            "cluster_id": "replacement-cluster",
            "primary_node_id": "lost-center-node",
            "primary_url": "http://192.168.1.20:7085",
            "shared_secret": "old-shared-secret-that-must-be-revoked",
        })
        save_sync_config(config, config_path)

        self.replica.add_internal_student({
            "nombres": "Registro Conservado",
            "apellidos": "Centro Local",
            "email": "preserved@example.com",
            "facultad": "Facultad de Informática",
            "expediente": "KEEP-001",
        })
        with self.replica.connection() as connection:
            connection.execute("UPDATE sync_meta SET value='73' WHERE key='last_sequence'")
            connection.execute(
                "INSERT OR REPLACE INTO sync_peer_state(node_id,last_ack_sequence,last_seen_at) "
                "VALUES ('lost-center-node', 50, 123.0)"
            )
            outbox_before = connection.execute(
                "SELECT COUNT(*) FROM sync_outbox"
            ).fetchone()[0]

        result = forget_paired_center(self.replica, config_path)
        saved = load_sync_config(config_path)

        self.assertEqual(saved["role"], "primary")
        self.assertEqual(saved["node_id"], local_node_id)
        self.assertEqual(saved["primary_node_id"], local_node_id)
        self.assertEqual(saved["cluster_id"], "replacement-cluster")
        self.assertEqual(saved["peer_node_id"], "")
        self.assertEqual(saved["peer_url"], "")
        self.assertNotEqual(saved["shared_secret"], "old-shared-secret-that-must-be-revoked")
        self.assertEqual(saved["pairing_code"], result["pairing_code"])
        self.assertEqual(len(result["pairing_code"]), 6)
        self.assertEqual(result["forgotten_node_id"], "lost-center-node")
        self.assertEqual(
            [row["email"] for row in self.replica.list_internal_students()],
            ["preserved@example.com"],
        )

        with self.replica.connection() as connection:
            meta = {
                row["key"]: row["value"]
                for row in connection.execute(
                    "SELECT key,value FROM sync_meta WHERE key IN "
                    "('last_sequence','last_sync_at','last_error','bootstrap_complete')"
                )
            }
            peer_count = connection.execute(
                "SELECT COUNT(*) FROM sync_peer_state"
            ).fetchone()[0]
            outbox_after = connection.execute(
                "SELECT COUNT(*) FROM sync_outbox"
            ).fetchone()[0]

        self.assertEqual(meta["last_sequence"], "0")
        self.assertEqual(meta["last_sync_at"], "0")
        self.assertEqual(meta["last_error"], "")
        self.assertEqual(meta["bootstrap_complete"], "1")
        self.assertEqual(peer_count, 0)
        self.assertEqual(outbox_after, outbox_before)



if __name__ == "__main__":
    unittest.main()
