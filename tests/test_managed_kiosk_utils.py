"""Pruebas del adaptador del catálogo de equipos compartido por los paneles."""

import tempfile
import unittest
from pathlib import Path

from database import Database
from utils import load_managed_kiosks


class ManagedKioskLoadingTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = Database(
            db_path=Path(self.temp_dir.name) / "desktopkioskcenter.sqlite3",
            legacy_dir=Path(self.temp_dir.name) / "legacy",
        )
        self.database.initialize()

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_user_editor_loader_returns_all_managed_equipment_in_display_order(self):
        expected = [
            {"id": "pc-01", "name": "PC Recepción", "host": "192.168.1.21", "port": 7085, "token": "token-1"},
            {"id": "pc-02", "name": "PC Biblioteca", "host": "192.168.1.22", "port": 7085, "token": "token-2"},
            {"id": "pc-03", "name": "PC Laboratorio", "host": "192.168.1.23", "port": 7085, "token": "token-3"},
            {"id": "pc-04", "name": "PC Auditorio", "host": "192.168.1.24", "port": 7085, "token": "token-4"},
        ]
        self.database.replace_managed_kiosks(expected)

        loaded = load_managed_kiosks(self.database)

        self.assertEqual(
            [(kiosk.id, kiosk.name, kiosk.host, kiosk.port) for kiosk in loaded],
            [(item["id"], item["name"], item["host"], item["port"]) for item in expected],
        )
        self.assertEqual(
            [kiosk.host for kiosk in loaded],
            [item["host"] for item in self.database.list_managed_kiosks()],
        )


if __name__ == "__main__":
    unittest.main()
