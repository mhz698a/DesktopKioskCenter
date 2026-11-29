"""Configuration dialog for pairing the two DesktopKioskCenter installations."""
from __future__ import annotations

import ipaddress
from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

import time

from sync_engine import (
    SyncEngine,
    configure_primary,
    join_primary,
    load_sync_config,
)


class SyncSettingsDialog(QDialog):
    def __init__(self, database, parent=None):
        super().__init__(parent)
        self.database = database
        self.engine = SyncEngine(database)
        self.setWindowTitle("Sincronización entre centros")
        self.setMinimumWidth(560)

        layout = QVBoxLayout(self)
        intro = QLabel(
            "Configura esta instalación como nodo principal o conéctala como réplica. "
            "Solo el nodo principal acepta modificaciones; la réplica reenvía los cambios "
            "y mantiene una copia local actualizada."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self.role_label = QLabel()
        self.node_label = QLabel()
        self.cluster_label = QLabel()
        self.peer_label = QLabel()
        self.connection_label = QLabel()
        self.pending_label = QLabel()
        self.last_sync_label = QLabel()
        self.error_label = QLabel()
        self.error_label.setWordWrap(True)
        form = QFormLayout()
        form.addRow("Rol:", self.role_label)
        form.addRow("Identidad local:", self.node_label)
        form.addRow("Grupo:", self.cluster_label)
        form.addRow("Nodo remoto:", self.peer_label)
        form.addRow("Conexión:", self.connection_label)
        form.addRow("Eventos pendientes:", self.pending_label)
        form.addRow("Último contacto:", self.last_sync_label)
        form.addRow("Diagnóstico:", self.error_label)
        layout.addLayout(form)

        self.create_primary_button = QPushButton("Crear grupo principal")
        self.join_replica_button = QPushButton("Conectar como réplica")
        self.create_primary_button.clicked.connect(self.create_primary)
        self.join_replica_button.clicked.connect(self.join_replica)
        layout.addWidget(self.create_primary_button)
        layout.addWidget(self.join_replica_button)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.accept)
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons)
        self.refresh_status()
        self.status_timer = QTimer(self)
        self.status_timer.setInterval(1500)
        self.status_timer.timeout.connect(self.refresh_status)
        self.status_timer.start()

    def refresh_status(self):
        config = load_sync_config()
        self.engine.config.update(config)
        status = self.engine.status()
        role_names = {
            "standalone": "Independiente (sin sincronización)",
            "primary": "Principal — autoridad de escritura",
            "replica": "Réplica — reenvía escrituras al principal",
        }
        self.role_label.setText(role_names.get(config.get("role"), "Desconocido"))
        self.node_label.setText(str(config.get("node_id", "")))
        self.cluster_label.setText(str(config.get("cluster_id") or "Sin configurar"))
        peer = config.get("peer_node_id") or config.get("primary_node_id") or "Sin emparejar"
        self.peer_label.setText(str(peer))
        if config.get("role") == "standalone":
            connection = "Sin configurar"
        elif status.get("peer_online"):
            connection = "Conectado"
        elif (
            (config.get("role") == "primary" and status.get("peer_last_seen_at"))
            or status.get("bootstrap_complete")
        ):
            connection = "Desconectado"
        else:
            connection = "Esperando sincronización inicial"
        self.connection_label.setText(connection)
        self.pending_label.setText(str(status.get("outbox_events", 0)))
        self.error_label.setText(status.get("last_error") or "Sin incidencias")
        last_contact = status.get("peer_last_seen_at") or status.get("last_sync_at") or 0
        self.last_sync_label.setText(
            time.strftime("%d/%m/%Y %H:%M:%S", time.localtime(last_contact))
            if last_contact else "Sin contacto"
        )
        is_primary = config.get("role") == "primary"
        is_replica = config.get("role") == "replica"
        paired_primary = is_primary and bool(config.get("peer_node_id"))
        self.create_primary_button.setEnabled(not is_replica and not paired_primary)
        self.create_primary_button.setText(
            "Generar código de emparejamiento"
            if is_primary else "Crear grupo principal"
        )
        self.join_replica_button.setEnabled(not is_primary and not is_replica)
        self.join_replica_button.setText(
            "Conectar como réplica" if not is_replica else "Esta instalación ya es réplica"
        )

    def create_primary(self):
        local_ip = self._local_ip()
        try:
            ipaddress.IPv4Address(local_ip)
        except ipaddress.AddressValueError:
            QMessageBox.critical(
                self,
                "Dirección de red no disponible",
                "Esta computadora no tiene una dirección IPv4 LAN válida. "
                "Conéctala a la red local antes de crear el grupo principal.",
            )
            return

        config = load_sync_config()
        if config.get("role") == "replica":
            QMessageBox.warning(
                self,
                "No permitido",
                "Una réplica debe promoverse mediante el procedimiento de recuperación, "
                "no creando un grupo principal desde esta pantalla.",
            )
            return
        if config.get("role") == "primary" and config.get("peer_node_id"):
            QMessageBox.warning(
                self,
                "Grupo ya emparejado",
                "Este grupo ya tiene una réplica. No se puede reemplazar el emparejamiento "
                "desde esta pantalla.",
            )
            return
        if config.get("role") == "primary":
            answer = QMessageBox.question(
                self,
                "Regenerar emparejamiento",
                "Se invalidará el código de emparejamiento anterior. ¿Continuar?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        pairing = configure_primary()
        self.engine.config.update(load_sync_config())
        QMessageBox.information(
            self,
            "Grupo principal creado",
            "Esta computadora es ahora el nodo principal. En la segunda computadora "
            "selecciona «Conectar como réplica» e introduce estos datos:\n\n"
            f"Dirección del principal: http://{self._local_ip()}:7085\n"
            f"Código de emparejamiento:\n{pairing['pairing_code']}\n\n"
            "El código se acepta una sola vez. Mantén abierta esta aplicación durante "
            "el emparejamiento.",
        )
        self.refresh_status()

    def join_replica(self):
        if not self.engine.can_bootstrap():
            QMessageBox.warning(
                self,
                "La base local contiene datos",
                "Esta instalación ya contiene usuarios, historial o catálogos propios. "
                "No se sobrescribirán. Primero se debe consolidar su información con "
                "la base principal y después repetir el emparejamiento.",
            )
            return

        primary_url, ok = self._get_text(
            "Dirección del principal",
            "Introduce la dirección que muestra DesktopKioskCenter principal:",
            "http://192.168.1.10:7085",
        )
        if not ok or not primary_url.strip():
            return
        pairing_code, ok = self._get_text(
            "Código de emparejamiento",
            "Introduce el código de un solo uso generado en el principal:",
            "",
        )
        if not ok or not pairing_code.strip():
            return
        local_ip = self._local_ip()
        try:
            ipaddress.IPv4Address(local_ip)
        except ipaddress.AddressValueError:
            QMessageBox.critical(
                self,
                "Dirección de red no disponible",
                "Esta computadora no tiene una dirección IPv4 LAN válida. "
                "Conéctala a la red local antes de emparejarla.",
            )
            return

        try:
            result = join_primary(
                primary_url.strip(), pairing_code.strip(),
                advertised_url=f"http://{local_ip}:7085",
            )
        except Exception as exc:
            QMessageBox.critical(
                self,
                "No se pudo emparejar",
                str(exc),
            )
            return
        self.engine.config.update(load_sync_config())
        QMessageBox.information(
            self,
            "Réplica emparejada",
            "La conexión quedó configurada. La réplica comenzará a descargar el snapshot "
            "inicial y después recibirá los cambios confirmados automáticamente. "
            "Las modificaciones realizadas desde esta computadora se enviarán al principal.\n\n"
            f"Identidad de réplica: {result['node_id']}",
        )
        self.refresh_status()

    @staticmethod
    def _get_text(title, label, default):
        from PyQt6.QtWidgets import QInputDialog
        return QInputDialog.getText(None, title, label, text=default)

    def _local_ip(self):
        detect = getattr(self.parent(), "detect_server_ip", None)
        return detect() if callable(detect) else "IP_DE_ESTA_COMPUTADORA"
