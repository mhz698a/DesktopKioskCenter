import ipaddress
import socket
import platform
import os
from urllib.parse import urlparse

import pywinstyles
from PyQt6.QtCore import QDate, QTime, QTimer, QThreadPool, Qt
from PyQt6.QtWidgets import QHBoxLayout, QLabel, QMainWindow, QTabWidget, QVBoxLayout, QWidget

from css.apply_qss import apply_css_sheet
from database import Database
from tabs.equipment.backend import EquipmentBackend
from tabs.equipment.build import EquipmentTab
from tabs.external_users.backend import ExternalUsersBackend
from tabs.external_users.build import ExternalUsersTab
from tabs.internal_students.backend import InternalStudentsBackend
from tabs.internal_students.build import InternalStudentsTab
from tabs.internal_staff.backend import InternalStaffBackend
from tabs.internal_staff.build import InternalStaffTab
from faculty_catalog_dialog import FacultyCatalogDialog
from external_user_catalog_dialog import ExternalUserCatalogDialog
from sync_settings_dialog import SyncSettingsDialog
from kiosk_settings_dialog import KioskSettingsDialog
from sync_engine import load_sync_config
from tabs.received_logins.backend import ReceivedLoginsBackend
from tabs.received_logins.build import ReceivedLoginsTab
from tabs.access_logs.backend import AccessLogsBackend
from tabs.access_logs.build import AccessLogsTab
from tabs.statistics.backend import StatisticsBackend
from tabs.statistics.build import StatisticsTab


class MainWindow(QMainWindow):
    def __init__(self, database: Database | None = None):
        super().__init__()
        # DesktopKioskCenter
        lab_label = os.environ.get("DESKTOPKIOSKCENTER_LAB_LABEL", "").strip()
        base_title = "Centro de computo - Panel de control"
        display_title = f"{base_title} [DEVTOOLS · {lab_label}]" if lab_label else base_title
        self.setWindowTitle(display_title)
        self.resize(1100, 620)
        self._closing = False

        if platform.system() == "Windows":
            pywinstyles.apply_style(self, "dark")

        self.database = database or Database()
        # initialize() es idempotente; garantiza que las tablas existan si la ventana
        # se inicia directamente desde una prueba o desde otro punto de entrada.
        self.database.initialize()

        self.threadpool = QThreadPool(self)
        self.threadpool.setMaxThreadCount(8)

        root = QWidget(self)
        root.setObjectName("RootMain")
        root_layout = QVBoxLayout(root)
        root_layout.setContentsMargins(12, 10, 12, 12)
        root_layout.setSpacing(10)

        header = QWidget(root)
        header.setObjectName("applicationHeader")
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(16, 10, 16, 10)

        self.application_title = QLabel(display_title, header)
        self.application_title.setObjectName("applicationTitle")

        right_header = QVBoxLayout()
        right_header.setSpacing(2)
        self.clock_label = QLabel(header)
        self.clock_label.setObjectName("clockLabel")
        self.date_label = QLabel(header)
        self.date_label.setObjectName("dateLabel")
        self.server_ip_label = QLabel("IP del servidor: detectando…", header)
        self.server_ip_label.setObjectName("serverIpLabel")
        self.peer_ip_label = QLabel("Equipo Único", header)
        self.peer_ip_label.setObjectName("peerCenterLabel")

        for label in (
            self.clock_label,
            self.date_label,
            self.server_ip_label,
            self.peer_ip_label,
        ):
            label.setAlignment(Qt.AlignmentFlag.AlignRight)

        right_header.addWidget(self.clock_label)
        right_header.addWidget(self.date_label)
        right_header.addWidget(self.server_ip_label)
        right_header.addWidget(self.peer_ip_label)

        header_layout.addWidget(self.application_title, 1)
        header_layout.addLayout(right_header)

        self.tabs = QTabWidget(root)
        self.equipment_tab = EquipmentTab(self.tabs)
        self.equipment_tab.kiosk_settings_requested.connect(self.open_kiosk_settings)
        self.internal_students_tab = InternalStudentsTab(self.tabs)
        self.internal_staff_tab = InternalStaffTab(self.tabs)
        self.external_users_tab = ExternalUsersTab(self.tabs)
        self.received_logins_tab = ReceivedLoginsTab(self.tabs)
        self.access_logs_tab = AccessLogsTab(self.tabs)
        self.statistics_tab = StatisticsTab(self.tabs)

        self.tabs.setStyleSheet(apply_css_sheet("css/qtabwidget.css"))
        self.tabs.addTab(self.equipment_tab, "Equipos")
        self.tabs.addTab(
            self.internal_students_tab, "Alumnos Internos Registrados"
        )
        self.tabs.addTab(
            self.internal_staff_tab, "Docentes y administrativos registrados"
        )
        self.tabs.addTab(
            self.external_users_tab, "Usuarios Externos Registrados"
        )
        self.tabs.addTab(self.received_logins_tab, "Logs de peticiones")
        self.tabs.addTab(self.access_logs_tab, "Logs de accesos")
        self.tabs.addTab(self.statistics_tab, "Estadísticas")

        self.equipment_backend = EquipmentBackend(
            self.equipment_tab, self.threadpool, self, database=self.database
        )
        if lab_label:
            # El panel DevTools administra roles y puertos de sus perfiles. La
            # configuración normal usa el puerto 7085 y podría apuntar a producción.
            self.equipment_tab.sync_settings_action.setEnabled(False)
            self.equipment_tab.sync_settings_action.setToolTip(
                "La sincronización de este laboratorio se controla desde DesktopKioskCenter DevTools."
            )
        else:
            self.equipment_tab.sync_settings_requested.connect(self.open_sync_settings)
        self.internal_students_backend = InternalStudentsBackend(
            self.internal_students_tab, self.database, self,
            threadpool=self.threadpool,
        )
        self.internal_staff_backend = InternalStaffBackend(
            self.internal_staff_tab, self.database, self,
            threadpool=self.threadpool,
        )
        self.internal_students_tab.faculty_catalog_requested.connect(
            self.manage_faculties
        )
        self.internal_staff_tab.faculty_catalog_requested.connect(
            self.manage_faculties
        )
        self.external_users_backend = ExternalUsersBackend(
            self.external_users_tab, self.database, self,
            threadpool=self.threadpool,
        )
        self.external_users_tab.catalog_management_requested.connect(
            self.manage_external_user_catalogs
        )
        self.received_logins_backend = ReceivedLoginsBackend(
            self.received_logins_tab, self.database, self
        )
        self.access_logs_backend = AccessLogsBackend(
            self.access_logs_tab, self.database, self
        )
        self.statistics_backend = StatisticsBackend(
            self.statistics_tab, self.database, self
        )

        root_layout.addWidget(header)
        root_layout.addWidget(self.tabs, 1)
        self.setCentralWidget(root)
        self.setStyleSheet(apply_css_sheet("css/qmainwin.css"))

        self.clock_timer = QTimer(self)
        self.clock_timer.timeout.connect(self.update_header_clock)
        self.clock_timer.start(1000)

        self.server_ip_timer = QTimer(self)
        self.server_ip_timer.timeout.connect(self.update_server_ip)
        self.server_ip_timer.start(15000)

        self.update_header_clock()
        self.update_server_ip()

        self.tabs.currentChanged.connect(self.refresh_active_data_tab)
        self.data_refresh_timer = QTimer(self)
        self.data_refresh_timer.timeout.connect(self.refresh_active_data_tab)
        self.data_refresh_timer.start(2000)

    def refresh_active_data_tab(self, _index=None):
        """Actualiza la pestaña visible para reflejar peticiones REST recién recibidas."""
        if self._closing:
            return

        try:
            index = self.tabs.currentIndex()
            if index == 1:
                self.internal_students_backend.refresh(preserve_editor=True)
                self.internal_students_backend.refresh_equipment_choices()
            elif index == 2:
                self.internal_staff_backend.refresh(preserve_editor=True)
                self.internal_staff_backend.refresh_equipment_choices()
            elif index == 3:
                self.external_users_backend.refresh(preserve_editor=True)
                self.external_users_backend.refresh_equipment_choices()
            elif index == 4:
                self.received_logins_backend.refresh()
            elif index == 5:
                self.access_logs_backend.refresh()
        except Exception:
            # Un fallo transitorio de lectura no debe cerrar la interfaz; el siguiente
            # ciclo vuelve a consultar SQLite y actualizará la tabla si está disponible.
            import logging
            logging.getLogger(__name__).exception(
                "No se pudo actualizar la pestaña de datos desde SQLite."
            )

    def manage_faculties(self):
        """Abre el catálogo común y sincroniza los combos de alumnos y personal."""
        selected_student_id = self.internal_students_backend._selected_id
        selected_staff_id = self.internal_staff_backend._selected_id
        dialog = FacultyCatalogDialog(self.database, self)
        dialog.exec()
        # La edición se persiste inmediatamente. Recarga primero los combos y
        # luego el registro seleccionado para reflejar un posible renombrado.
        self.internal_students_backend.refresh_faculty_choices()
        self.internal_staff_backend.refresh_faculty_choices()
        self.internal_students_backend.refresh(selected_id=selected_student_id)
        self.internal_staff_backend.refresh(selected_id=selected_staff_id)

    def manage_external_user_catalogs(self):
        """Administra tipos externos y universidades compartidos con los kioscos."""
        selected_user_id = self.external_users_backend._selected_id
        dialog = ExternalUserCatalogDialog(self.database, self)
        dialog.exec()
        self.external_users_backend.refresh_catalog_choices()
        self.external_users_backend.refresh(selected_id=selected_user_id)

    def update_header_clock(self):
        self.clock_label.setText(QTime.currentTime().toString("HH:mm:ss"))
        self.date_label.setText(QDate.currentDate().toString("dd/MM/yyyy"))

    @staticmethod
    def detect_server_ip():
        """Detecta la IP local preferida para enrutar tráfico IPv4."""
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.connect(("192.0.2.1", 80))
                address = probe.getsockname()[0]
                if address and not ipaddress.ip_address(address).is_loopback:
                    return address
        except OSError:
            pass

        candidates = set()
        try:
            for result in socket.getaddrinfo(
                socket.gethostname(), None, socket.AF_INET, socket.SOCK_DGRAM
            ):
                address = result[4][0]
                parsed = ipaddress.ip_address(address)
                if not parsed.is_loopback and not parsed.is_link_local:
                    candidates.add(address)
        except OSError:
            pass

        if not candidates:
            return "No disponible"

        private_candidates = sorted(
            address for address in candidates
            if ipaddress.ip_address(address).is_private
        )
        return (private_candidates or sorted(candidates))[0]

    def open_sync_settings(self):
        dialog = SyncSettingsDialog(self.database, self)
        dialog.exec()
        self.update_server_ip()

    def open_kiosk_settings(self):
        dialog = KioskSettingsDialog(self.database, self)
        if dialog.exec():
            try:
                dialog.save()
            except Exception as exc:
                from css.cQDialogs import cQMsgBox
                cQMsgBox.critical(
                    self, "No se pudieron guardar las opciones",
                    f"El cambio no se guardó.\\n\\n{exc}",
                )

    def update_server_ip(self):
        self.server_ip_label.setText(
            f"IP del servidor: {self.detect_server_ip()}"
        )
        try:
            config = load_sync_config()
            role = config.get("role", "standalone")
            if role == "primary":
                peer_url = str(config.get("peer_url") or "")
            elif role == "replica":
                peer_url = str(config.get("primary_url") or "")
            else:
                peer_url = ""

            peer_ip = urlparse(peer_url).hostname if peer_url else ""
            self.peer_ip_label.setText(
                f"Equipo emparejado: {peer_ip}" if peer_ip else "Equipo Único"
            )
        except Exception:
            self.peer_ip_label.setText("Estado de emparejamiento no disponible")

    def closeEvent(self, event):
        self._closing = True
        self.clock_timer.stop()
        self.server_ip_timer.stop()
        self.data_refresh_timer.stop()
        self.equipment_backend.stop()
        self.internal_students_backend.stop()
        self.internal_staff_backend.stop()
        self.external_users_backend.stop()
        self.threadpool.clear()
        self.threadpool.waitForDone()
        self.equipment_backend.release_workers()
        self.internal_students_backend.release_workers()
        self.internal_staff_backend.release_workers()
        self.external_users_backend.release_workers()
        event.accept()
