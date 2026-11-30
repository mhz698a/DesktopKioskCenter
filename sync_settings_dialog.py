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
    check_primary_reachable,
    join_primary,
    load_sync_config,
    rejoin_as_replica,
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
            "Configura esta instalación como nodo principal o réplica. La réplica mantiene "
            "una copia local y reenvía los cambios al principal. También puedes promoverla "
            "manualmente durante una caída y reintegrar después el centro recuperado."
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
        self.recovery_hint_label = QLabel()
        self.recovery_hint_label.setWordWrap(True)
        form = QFormLayout()
        form.addRow("Rol:", self.role_label)
        form.addRow("Identidad local:", self.node_label)
        form.addRow("Grupo:", self.cluster_label)
        form.addRow("Nodo remoto:", self.peer_label)
        form.addRow("Conexión:", self.connection_label)
        form.addRow("Eventos pendientes:", self.pending_label)
        form.addRow("Último contacto:", self.last_sync_label)
        form.addRow("Diagnóstico:", self.error_label)
        form.addRow("Procedimiento de recuperación:", self.recovery_hint_label)
        layout.addLayout(form)

        self.create_primary_button = QPushButton("Crear grupo principal")
        self.join_replica_button = QPushButton("Conectar como réplica")
        self.promote_replica_button = QPushButton("Promover esta réplica a principal")
        self.rejoin_primary_button = QPushButton("Reintegrar ESTE centro como réplica")
        self.promote_replica_button.setToolTip(
            "Solo se habilita cuando el principal actual lleva más de seis segundos desconectado."
        )
        self.rejoin_primary_button.setToolTip(
            "Se ejecuta en el centro antiguo que debe convertirse en réplica. "
            "El otro centro debe ser el principal vigente y tener una generación mayor."
        )
        self.create_primary_button.clicked.connect(self.create_primary)
        self.join_replica_button.clicked.connect(self.join_replica)
        self.promote_replica_button.clicked.connect(self.promote_replica)
        self.rejoin_primary_button.clicked.connect(self.rejoin_primary)
        layout.addWidget(self.create_primary_button)
        layout.addWidget(self.join_replica_button)
        layout.addWidget(self.promote_replica_button)
        layout.addWidget(self.rejoin_primary_button)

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
            "primary": (
                "Principal — autoridad asumida por promoción manual"
                if config.get("promotion")
                else "Principal — autoridad de escritura"
            ),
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
        diagnostic = status.get("last_error") or "Sin incidencias"
        sync_conflicts = int(status.get("sync_conflicts", 0))
        if sync_conflicts:
            diagnostic = (
                f"{diagnostic}\n{sync_conflicts} conflicto(s) de sincronización sin resolver."
            )
        self.error_label.setText(diagnostic)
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
        last_sync_at = float(status.get("last_sync_at") or 0)
        self.promote_replica_button.setEnabled(
            is_replica
            and bool(status.get("bootstrap_complete"))
            and bool(last_sync_at)
            and not status.get("peer_online")
            and int(status.get("outbox_events", 0)) == 0
            and int(status.get("sync_conflicts", 0)) == 0
        )
        self.rejoin_primary_button.setEnabled(
            is_primary
            and bool(config.get("peer_node_id"))
            and bool(config.get("shared_secret"))
        )

        if is_replica:
            if not status.get("bootstrap_complete"):
                recovery_hint = (
                    "Esta réplica no terminó la sincronización inicial. No la promociones."
                )
            elif not last_sync_at:
                recovery_hint = (
                    "No existe una sincronización confirmada. No se puede asumir autoridad."
                )
            elif status.get("peer_online"):
                recovery_hint = (
                    "El principal actual sigue conectado. Para devolver la autoridad a esta PC, "
                    "apaga o aísla físicamente el principal actual. Cuando lleve más de seis "
                    "segundos desconectado, se habilitará «Promover esta réplica a principal»."
                )
            elif int(status.get("outbox_events", 0)):
                recovery_hint = (
                    "Hay cambios locales pendientes. No se permite promover hasta resolverlos."
                )
            elif int(status.get("sync_conflicts", 0)):
                recovery_hint = (
                    "Hay conflictos de sincronización sin resolver. Deben corregirse antes de promover."
                )
            else:
                recovery_hint = (
                    "La réplica cumple los requisitos para asumir la autoridad. "
                    "Comprueba la última sincronización y promuévela manualmente."
                )
        elif is_primary and config.get("promotion"):
            recovery_hint = (
                "Esta PC es el principal que asumió la autoridad. Para volver a la PC original: "
                "1) en la PC original ejecuta «Reintegrar ESTE centro como réplica» apuntando a esta PC; "
                "2) espera a que termine su sincronización; 3) apaga o aísla esta PC; "
                "4) promueve la réplica en la PC original; 5) vuelve a esta PC y reintegrala como réplica."
            )
        elif is_primary and config.get("peer_node_id"):
            recovery_hint = (
                "Este principal está emparejado. Si fue reemplazado por el otro centro, "
                "ejecuta «Reintegrar ESTE centro como réplica» aquí. La otra PC debe estar "
                "activa como principal y anunciar una generación mayor."
            )
        elif is_primary:
            recovery_hint = (
                "Este principal no muestra un centro emparejado. No crees otro grupo ni borres "
                "la configuración; revisa el respaldo de sync_config.json."
            )
        else:
            recovery_hint = (
                "Esta instalación es independiente y no tiene un procedimiento de retorno "
                "configurado para el grupo anterior."
            )
        self.recovery_hint_label.setText(recovery_hint)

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
            f"Dirección del principal: http://{local_ip}:7085\n"
            f"Código de seis dígitos: {pairing['pairing_code'][:3]} {pairing['pairing_code'][3:]}\n\n"
            "El código vence en cinco minutos, admite hasta cinco intentos y solo se utiliza "
            "una vez. Introduce la dirección y el código en el segundo centro.",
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
            "Introduce la dirección LAN que muestra el nodo principal:",
            "http://192.168.1.10:7085",
        )
        if not ok or not primary_url.strip():
            return

        local_ip = self._local_ip()
        try:
            ipaddress.IPv4Address(local_ip)
        except ipaddress.AddressValueError:
            QMessageBox.critical(
                self,
                "Dirección de red no disponible",
                "Esta computadora no tiene una dirección IPv4 LAN válida. "
                "Conéctala a la misma red local antes de emparejarla.",
            )
            return

        try:
            normalized_url = check_primary_reachable(primary_url.strip())
        except Exception as exc:
            QMessageBox.critical(
                self,
                "El principal no es accesible",
                f"No se pudo conectar con el servicio REST del principal.\n\n{exc}\n\n"
                "El código de emparejamiento todavía no se ha solicitado ni validado. "
                "Comprueba que el programa esté abierto en la otra computadora y que "
                "el puerto TCP 7085 esté permitido en el Firewall de Windows.\n\n"
                "En el equipo principal, abre PowerShell como administrador y ejecuta:\n"
                "New-NetFirewallRule -DisplayName \"DesktopKioskCenter TCP 7085\" "
                "-Direction Inbound -Action Allow -Protocol TCP -LocalPort 7085 -RemoteAddress LocalSubnet -Profile Any",
            )
            return

        pairing_code, ok = self._get_text(
            "Código de emparejamiento",
            "Introduce los seis dígitos que aparecen en el nodo principal:",
            "",
        )
        if not ok:
            return
        pairing_code = pairing_code.strip()
        if not pairing_code.isdigit() or len(pairing_code) != 6:
            QMessageBox.warning(
                self,
                "Código inválido",
                "El código debe contener exactamente seis dígitos.",
            )
            return

        try:
            result = join_primary(
                normalized_url,
                pairing_code,
                advertised_url=f"http://{local_ip}:7085",
                preflight_checked=True,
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


    def promote_replica(self):
        status = self.engine.status()
        last_sync_at = float(status.get("last_sync_at") or 0)
        last_sync_text = (
            time.strftime("%d/%m/%Y %H:%M:%S", time.localtime(last_sync_at))
            if last_sync_at else "desconocido"
        )
        age_seconds = max(0, int(time.time() - last_sync_at)) if last_sync_at else 0
        answer = QMessageBox.warning(
            self,
            "Promover réplica a principal temporal",
            "La réplica asumirá la autoridad de escritura aunque el centro principal "
            "anterior no esté disponible. Los cambios posteriores se guardarán en esta PC.\n\n"
            f"Última sincronización confirmada: {last_sync_text} "
            f"(hace {age_seconds} segundos).\n"
            f"Última secuencia aplicada: {status.get('last_applied_sequence', 0)}.\n\n"
            "Puede faltar información registrada después de esa sincronización. "
            "No es posible recuperarla desde un principal apagado.\n\n"
            "CRÍTICO: mantén el centro principal anterior apagado o físicamente aislado "
            "de la LAN hasta reintegrarlo como réplica. No lo conectes a los kioscos "
            "mientras conserve su antigua autoridad.\n\n"
            "¿Confirmas la promoción manual?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            result = self.engine.promote_replica_to_primary()
        except Exception as exc:
            QMessageBox.critical(self, "No se pudo promover", str(exc))
            self.refresh_status()
            return
        QMessageBox.information(
            self,
            "Promoción completada",
            "Esta computadora es ahora el principal temporal y acepta registros y "
            "modificaciones localmente.\n\n"
            f"Generación de autoridad: {result['epoch']}.\n"
            f"Último contacto con el principal anterior: {last_sync_text}.\n\n"
            "En Equipos, utiliza «Enviar IP a todas las PCs» para distribuir esta "
            "computadora como principal. La IP anterior se conservará como secundaria; "
            "el cliente rechazará respuestas de una generación anterior.",
        )
        self.refresh_status()

    def rejoin_primary(self):
        answer = QMessageBox.warning(
            self,
            "Reintegrar el centro anterior",
            "Antes de continuar, confirma que esta computadora antigua permanece "
            "aislada de la red de kioscos. Solo debe comunicarse con el principal "
            "temporal durante la reintegración. Su base local será reemplazada por "
            "una copia del principal temporal; primero se creará un respaldo SQLite.\n\n"
            "¿El equipo está aislado y deseas continuar?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        config = load_sync_config()
        saved_peer_url = str(config.get("peer_url") or "").strip()
        default_peer_url = saved_peer_url or "http://192.168.1.11:7085"
        primary_url, ok = self._get_text(
            "Principal vigente",
            "Introduce la dirección del centro que actualmente tiene la autoridad. "
            "Se propone la IP del centro emparejado; confirma que corresponde al otro equipo:",
            default_peer_url,
        )
        if not ok or not primary_url.strip():
            return
        try:
            result = rejoin_as_replica(self.database, primary_url.strip())
        except Exception as exc:
            QMessageBox.critical(self, "No se pudo reintegrar", str(exc))
            self.refresh_status()
            return
        QMessageBox.information(
            self,
            "Centro reintegrado",
            "Esta computadora quedó configurada como réplica del principal temporal. "
            "Su base local se sustituyó por el snapshot vigente y el respaldo anterior "
            "se conservó en:\n\n"
            f"{result['backup_path']}\n\n"
            f"Generación de autoridad: {result['epoch']}.",
        )
        self.refresh_status()

    @staticmethod
    def _get_text(title, label, default):
        from PyQt6.QtWidgets import QInputDialog
        return QInputDialog.getText(None, title, label, text=default)

    def _local_ip(self):
        detect = getattr(self.parent(), "detect_server_ip", None)
        return detect() if callable(detect) else "IP_DE_ESTA_COMPUTADORA"
