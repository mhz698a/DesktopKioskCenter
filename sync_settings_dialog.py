"""Panel sencillo para configurar y recuperar los dos centros DesktopKioskCenter."""
from __future__ import annotations

import ipaddress
import time
from urllib.parse import urlsplit

from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QInputDialog,
)

from sync_engine import (
    SyncEngine,
    configure_primary,
    check_primary_reachable,
    join_primary,
    load_sync_config,
    rejoin_as_replica,
    save_sync_config,
)


CENTER_PORT = 7085


def _fixed_center_url(value: str) -> str:
    """Normaliza una IP de centro y aplica siempre el puerto de servicio fijo."""
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("Escribe la dirección IP del otro centro.")

    if "://" not in raw:
        raw = f"http://{raw}"

    parsed = urlsplit(raw)
    host = parsed.hostname
    if not host:
        raise ValueError("La dirección IP no es válida.")

    try:
        normalized_ip = str(ipaddress.IPv4Address(host))
    except ipaddress.AddressValueError as exc:
        raise ValueError("Introduce una dirección IPv4, por ejemplo 192.168.1.10.") from exc

    return f"http://{normalized_ip}:{CENTER_PORT}"


class SyncSettingsDialog(QDialog):
    """Muestra el estado de ambos centros y una sola acción contextual."""

    def __init__(self, database, parent=None):
        super().__init__(parent)
        self.database = database
        self.engine = SyncEngine(database)
        self.setWindowTitle("Administración de centros")
        self.setMinimumWidth(540)

        self._action_mode = None
        self._action_config_key = None

        layout = QVBoxLayout(self)
        intro = QLabel(
            "Consulta el estado del centro principal y del centro de respaldo. "
            "Las acciones de recuperación aparecerán únicamente cuando sean necesarias."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self.local_role_label = QLabel()
        self.peer_label = QLabel()
        self.connection_label = QLabel()
        self.sync_label = QLabel()
        self.last_sync_label = QLabel()
        self.diagnostic_label = QLabel()
        self.diagnostic_label.setWordWrap(True)
        self.hint_label = QLabel()
        self.hint_label.setWordWrap(True)

        form = QFormLayout()
        form.addRow("Este equipo:", self.local_role_label)
        form.addRow("Centro emparejado:", self.peer_label)
        form.addRow("Conexión:", self.connection_label)
        form.addRow("Sincronización:", self.sync_label)
        form.addRow("Última sincronización:", self.last_sync_label)
        form.addRow("Incidencias:", self.diagnostic_label)
        layout.addLayout(form)
        layout.addWidget(self.hint_label)

        self.action_button = QPushButton()
        self.action_button.clicked.connect(self.run_context_action)
        layout.addWidget(self.action_button)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.accept)
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons)

        self.refresh_status()
        self.status_timer = QTimer(self)
        self.status_timer.setInterval(1500)
        self.status_timer.timeout.connect(self.refresh_status)
        self.status_timer.start()

    @staticmethod
    def _config_key(config):
        return (
            config.get("role"),
            int(config.get("epoch", 1)),
            config.get("peer_node_id"),
            config.get("peer_url"),
            config.get("primary_url"),
        )

    def refresh_status(self):
        config = load_sync_config()
        self.engine.config.update(config)
        status = self.engine.status()

        config_key = self._config_key(config)
        if config_key != self._action_config_key:
            self._action_config_key = config_key
            self._action_mode = None

        role = config.get("role", "standalone")
        is_primary = role == "primary"
        is_replica = role == "replica"
        paired = bool(config.get("cluster_id") and config.get("shared_secret"))
        has_peer = bool(config.get("peer_node_id")) if is_primary else bool(config.get("primary_node_id"))

        if role == "standalone":
            local_role = "Sin configurar"
            peer_text = "No vinculado"
            connection = "No configurada"
            sync_state = "No configurada"
            hint = (
                "Esta computadora todavía no pertenece a un grupo. "
                "Configúrala como centro principal o vincúlala a un principal existente."
            )
            self._set_action("Configurar este centro", "setup", True)

        elif is_primary:
            local_role = (
                "Centro principal activo"
                if config.get("promotion")
                else "Centro principal"
            )
            peer_text = self._peer_description(config)
            pending_events = int(status.get("outbox_events", 0))
            if not paired or not has_peer:
                connection = "Esperando vinculación"
                sync_state = "Sin respaldo vinculado"
            else:
                connection = "Conectado" if status.get("peer_online") else "Sin contacto reciente"
                if not status.get("peer_online"):
                    sync_state = "Sin sincronización reciente"
                elif pending_events:
                    sync_state = f"{pending_events} cambio(s) pendiente(s) de recibir"
                else:
                    sync_state = "Al día"

            if not paired or not has_peer:
                hint = (
                    "Este centro todavía no tiene un centro de respaldo vinculado. "
                    "Genera un código para completar la vinculación en la otra computadora."
                )
                self._set_action("Vincular centro de respaldo", "create_primary", True)
            elif self._action_mode == "rejoin":
                hint = (
                    "El otro centro tiene una autoridad más reciente y se verificó que "
                    "pertenece a este mismo grupo. Sincroniza este equipo desde ese centro. "
                    "La base local se respaldará antes de sustituirse."
                )
                self._set_action("Sincronizar con el centro activo", "rejoin", True)
            elif status.get("peer_online"):
                hint = (
                    "El centro de respaldo está conectado y recibe los cambios automáticamente. "
                    "No se requiere ninguna acción."
                )
                self._set_action("", None, False)
            else:
                hint = (
                    "El centro de respaldo no está respondiendo. Comprueba si el otro equipo "
                    "está disponible y si tiene una autoridad más reciente."
                )
                self._set_action("Comprobar centro emparejado", "check_peer", True)

        elif is_replica:
            local_role = "Centro de respaldo"
            peer_text = self._peer_description(config)
            connection = "Conectado" if status.get("peer_online") else "Sin contacto reciente"
            last_sync_at = float(status.get("last_sync_at") or 0)
            bootstrap_complete = bool(status.get("bootstrap_complete"))
            pending = int(status.get("outbox_events", 0))
            conflicts = int(status.get("sync_conflicts", 0))
            age_seconds = max(0, time.time() - last_sync_at) if last_sync_at else None

            if not bootstrap_complete:
                sync_state = "Sincronización inicial incompleta"
                hint = (
                    "El centro de respaldo todavía no terminó de recibir la información inicial. "
                    "No puede asumir la operación."
                )
                self._set_action("Asumir operación como centro principal", "promote", False)
            elif status.get("peer_online"):
                sync_state = "Al día"
                hint = (
                    "El centro principal respondió y la última descarga terminó correctamente. "
                    "Este equipo permanece como respaldo y recibe los cambios automáticamente."
                )
                self._set_action("", None, False)
            elif not last_sync_at:
                sync_state = "No hay una sincronización confirmada"
                hint = (
                    "No existe una sincronización completa que permita recuperar la operación "
                    "con seguridad."
                )
                self._set_action("Asumir operación como centro principal", "promote", False)
            elif pending:
                sync_state = "Hay cambios pendientes"
                hint = (
                    "No se puede asumir la operación mientras existan cambios pendientes "
                    "en este equipo."
                )
                self._set_action("Asumir operación como centro principal", "promote", False)
            elif conflicts:
                sync_state = "Hay incidencias de sincronización"
                hint = (
                    "Hay incidencias sin resolver. Deben revisarse antes de asumir la operación."
                )
                self._set_action("Asumir operación como centro principal", "promote", False)
            elif age_seconds is not None and age_seconds <= 6:
                sync_state = "Esperando confirmar la desconexión"
                hint = (
                    "El centro principal acaba de perder contacto. La recuperación se habilitará "
                    "cuando la desconexión quede confirmada."
                )
                self._set_action("Asumir operación como centro principal", "promote", False)
            else:
                sync_state = "Última copia disponible"
                hint = (
                    "El centro principal no está disponible. Este equipo puede asumir la operación. "
                    "Los registros posteriores a la última sincronización podrían no estar incluidos."
                )
                self._set_action("Asumir operación como centro principal", "promote", True)

        else:
            local_role = "Estado desconocido"
            peer_text = "No disponible"
            connection = "No disponible"
            sync_state = "Revisar configuración"
            hint = "No se reconoce el estado de sincronización de esta instalación."
            self._set_action("", None, False)

        self.local_role_label.setText(local_role)
        self.peer_label.setText(peer_text)
        self.connection_label.setText(connection)
        self.sync_label.setText(sync_state)

        last_contact = (
            status.get("peer_last_seen_at")
            if is_primary
            else status.get("last_sync_at")
        ) or 0
        self.last_sync_label.setText(
            time.strftime("%d/%m/%Y %H:%M:%S", time.localtime(last_contact))
            if last_contact
            else "Sin registro"
        )

        diagnostic = str(status.get("last_error") or "").strip()
        conflict_count = int(status.get("sync_conflicts", 0))
        if conflict_count and not diagnostic:
            diagnostic = f"{conflict_count} incidencia(s) pendiente(s) de revisión."
        self.diagnostic_label.setText(diagnostic or "Sin incidencias")
        self.hint_label.setText(hint)

    def _set_action(self, label, mode, enabled):
        self._action_mode = mode
        self.action_button.setText(label)
        self.action_button.setVisible(bool(label))
        self.action_button.setEnabled(bool(enabled))

    @staticmethod
    def _peer_description(config):
        peer_id = config.get("peer_node_id") or config.get("primary_node_id")
        if not peer_id:
            return "Sin vincular"
        peer_url = str(
            config.get("peer_url")
            or config.get("primary_url")
            or ""
        ).strip()
        if not peer_url:
            return "Centro vinculado"
        try:
            host = urlsplit(peer_url if "://" in peer_url else f"http://{peer_url}").hostname
        except ValueError:
            host = None
        return f"Centro vinculado ({host})" if host else "Centro vinculado"

    def run_context_action(self):
        mode = self._action_mode
        if mode == "setup":
            self.setup_center()
        elif mode == "create_primary":
            self.create_primary()
        elif mode == "promote":
            self.promote_replica()
        elif mode == "check_peer":
            self.check_peer_authority()
        elif mode == "rejoin":
            self.rejoin_primary()

    def setup_center(self):
        choices = [
            "Este equipo será el centro principal",
            "Vincular este equipo a un centro principal existente",
        ]
        choice, accepted = QInputDialog.getItem(
            self,
            "Configurar centro",
            "Selecciona la función inicial de esta computadora:",
            choices,
            0,
            False,
        )
        if not accepted:
            return
        if choice == choices[0]:
            self.create_primary()
        else:
            self.join_replica()

    def create_primary(self):
        local_ip = self._local_ip()
        try:
            ipaddress.IPv4Address(local_ip)
        except ipaddress.AddressValueError:
            QMessageBox.critical(
                self,
                "Dirección de red no disponible",
                "Esta computadora no tiene una dirección IPv4 LAN válida. "
                "Conéctala a la red local antes de configurarla.",
            )
            return

        config = load_sync_config()
        if config.get("role") == "replica":
            QMessageBox.warning(
                self,
                "Acción no disponible",
                "Un centro de respaldo solo puede asumir la operación mediante el procedimiento "
                "de recuperación.",
            )
            return
        if config.get("role") == "primary" and config.get("peer_node_id"):
            QMessageBox.warning(
                self,
                "Centro ya vinculado",
                "Este grupo ya tiene un centro de respaldo. No es necesario generar otro código.",
            )
            return
        if (
            config.get("role") == "primary"
            and config.get("pairing_code")
            and float(config.get("pairing_expires_at") or 0) > time.time()
        ):
            answer = QMessageBox.question(
                self,
                "Generar otro código",
                "Ya existe un código vigente. Al continuar se invalidará y se generará uno nuevo.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return

        try:
            pairing = configure_primary()
        except Exception as exc:
            QMessageBox.critical(self, "No se pudo configurar el centro", str(exc))
            return

        QMessageBox.information(
            self,
            "Centro principal configurado",
            "Esta computadora es el centro principal. En la otra computadora selecciona "
            "la opción para vincularla a un centro principal existente e introduce:\n\n"
            f"Dirección IP: {local_ip}\n"
            f"Código de vinculación: {pairing['pairing_code'][:3]} {pairing['pairing_code'][3:]}\n\n"
            "El código vence en cinco minutos y solo puede utilizarse una vez.",
        )
        self.refresh_status()

    def join_replica(self):
        if not self.engine.can_bootstrap():
            QMessageBox.warning(
                self,
                "No se puede vincular este equipo",
                "Esta instalación ya contiene usuarios, historial o catálogos propios. "
                "No se sobrescribirán con una vinculación inicial.",
            )
            return

        primary_ip, ok = self._get_text(
            "Vincular centro de respaldo",
            "Introduce únicamente la dirección IP del centro principal:",
            "192.168.1.10",
        )
        if not ok or not primary_ip.strip():
            return

        try:
            primary_url = _fixed_center_url(primary_ip)
        except ValueError as exc:
            QMessageBox.warning(self, "Dirección IP no válida", str(exc))
            return

        local_ip = self._local_ip()
        try:
            ipaddress.IPv4Address(local_ip)
        except ipaddress.AddressValueError:
            QMessageBox.critical(
                self,
                "Dirección de red no disponible",
                "Esta computadora no tiene una dirección IPv4 LAN válida. "
                "Conéctala a la misma red antes de vincularla.",
            )
            return

        try:
            normalized_url = check_primary_reachable(primary_url)
        except Exception as exc:
            QMessageBox.critical(
                self,
                "El centro principal no está disponible",
                f"No se pudo contactar con {primary_ip} en el puerto fijo {CENTER_PORT}.\n\n"
                f"{exc}\n\nComprueba que DesktopKioskCenter esté abierto y que "
                "el Firewall de Windows permita el servicio en la red local.",
            )
            return

        pairing_code, ok = self._get_text(
            "Código de vinculación",
            "Introduce el código de seis dígitos que aparece en el centro principal:",
            "",
        )
        if not ok:
            return
        pairing_code = pairing_code.strip()
        if not pairing_code.isdigit() or len(pairing_code) != 6:
            QMessageBox.warning(
                self,
                "Código no válido",
                "El código debe contener exactamente seis dígitos.",
            )
            return

        try:
            result = join_primary(
                normalized_url,
                pairing_code,
                advertised_url=f"http://{local_ip}:{CENTER_PORT}",
                preflight_checked=True,
            )
        except Exception as exc:
            QMessageBox.critical(self, "No se pudo vincular el centro", str(exc))
            return

        QMessageBox.information(
            self,
            "Centro de respaldo vinculado",
            "La vinculación quedó configurada. Este equipo descargará la copia inicial "
            "y después recibirá los cambios automáticamente.",
        )
        self.refresh_status()

    def check_peer_authority(self):
        config = load_sync_config()
        expected_peer_id = str(config.get("peer_node_id") or "")
        local_node_id = str(config.get("node_id") or "")
        if not expected_peer_id or not config.get("shared_secret"):
            QMessageBox.warning(
                self,
                "Centro no vinculado",
                "No existe un centro emparejado que se pueda comprobar.",
            )
            self.refresh_status()
            return

        peer_url = str(config.get("peer_url") or "").strip()
        if not peer_url:
            peer_ip, ok = self._get_text(
                "Centro emparejado",
                "Introduce únicamente la dirección IP guardada para el otro centro:",
                "",
            )
            if not ok or not peer_ip.strip():
                return
            try:
                peer_url = _fixed_center_url(peer_ip)
            except ValueError as exc:
                QMessageBox.warning(self, "Dirección IP no válida", str(exc))
                return
            config["peer_url"] = peer_url
            save_sync_config(config)
            self._action_config_key = self._config_key(config)

        try:
            peer_url = _fixed_center_url(peer_url)
            import requests

            response = requests.get(
                peer_url + "/api/v1/sync/status",
                timeout=(2, 3),
            )
            response.raise_for_status()
            remote_status = response.json()
            if not isinstance(remote_status, dict):
                raise ValueError("El otro centro devolvió una respuesta de estado no válida.")
        except Exception as exc:
            QMessageBox.warning(
                self,
                "No se pudo comprobar el otro centro",
                f"No se pudo consultar el centro emparejado en el puerto {CENTER_PORT}.\n\n{exc}",
            )
            self.refresh_status()
            return

        remote_role = str(remote_status.get("role") or "")
        remote_node_id = str(remote_status.get("node_id") or "")
        remote_peer_id = str(remote_status.get("peer_node_id") or "")
        remote_cluster_id = str(remote_status.get("cluster_id") or "")
        try:
            remote_epoch = int(remote_status.get("epoch", 0))
            local_epoch = int(config.get("epoch", 1))
        except (TypeError, ValueError):
            QMessageBox.warning(
                self,
                "Estado del otro centro no válido",
                "No se pudo verificar la autoridad del otro centro. No se modificó esta instalación.",
            )
            return

        if (
            remote_role == "primary"
            and remote_cluster_id == str(config.get("cluster_id") or "")
            and remote_node_id == expected_peer_id
            and remote_peer_id == local_node_id
            and remote_epoch > local_epoch
        ):
            self._action_mode = "rejoin"
            self.action_button.setText("Sincronizar con el centro activo")
            self.action_button.setEnabled(True)
            self.action_button.setVisible(True)
            self.hint_label.setText(
                "El otro centro tiene una autoridad más reciente. La identidad del equipo "
                "y el grupo coinciden; ya se puede descargar la copia vigente."
            )
            QMessageBox.information(
                self,
                "Centro activo localizado",
                "El otro equipo tiene la autoridad más reciente. "
                "La siguiente acción sincronizará este equipo desde allí.",
            )
        else:
            self._action_mode = "check_peer"
            self.refresh_status()
            if remote_cluster_id != str(config.get("cluster_id") or ""):
                message = (
                    "El otro equipo no pertenece al mismo grupo de centros. "
                    "No se modificó esta instalación."
                )
            elif remote_node_id != expected_peer_id or remote_peer_id != local_node_id:
                message = (
                    "La identidad del otro equipo no coincide con la vinculación guardada. "
                    "No se modificó esta instalación."
                )
            elif remote_role != "primary":
                message = "El otro centro todavía no está operando como centro principal."
            elif remote_epoch <= local_epoch:
                message = (
                    "Este equipo conserva la autoridad más reciente. "
                    "No es necesario sincronizarlo desde el otro centro."
                )
            else:
                message = "No se pudo confirmar una autoridad más reciente. No se modificó esta instalación."
            QMessageBox.information(self, "Estado del centro emparejado", message)

    def promote_replica(self):
        status = self.engine.status()
        last_sync_at = float(status.get("last_sync_at") or 0)
        last_sync_text = (
            time.strftime("%d/%m/%Y %H:%M:%S", time.localtime(last_sync_at))
            if last_sync_at
            else "desconocida"
        )
        age_seconds = max(0, int(time.time() - last_sync_at)) if last_sync_at else 0

        answer = QMessageBox.warning(
            self,
            "Asumir la operación",
            "Este equipo pasará a ser el centro principal y recibirá los registros nuevos.\n\n"
            f"Última sincronización confirmada: {last_sync_text} "
            f"(hace {age_seconds} segundos).\n\n"
            "Puede faltar información registrada después de esa sincronización. "
            "El centro anterior debe permanecer sin atender a los kioscos hasta que se sincronice "
            "con este equipo.\n\n¿Continuar?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        try:
            result = self.engine.promote_replica_to_primary()
        except Exception as exc:
            QMessageBox.critical(self, "No se pudo asumir la operación", str(exc))
            self.refresh_status()
            return

        QMessageBox.information(
            self,
            "Centro principal activo",
            "Este equipo asumió la operación como centro principal.\n\n"
            f"Generación de autoridad: {result['epoch']}.\n\n"
            "En Equipos, ejecuta «Enviar IP a todas las PCs» para que los kioscos utilicen "
            "este centro como principal y conserven el otro como secundario. No cambies "
            "manualmente las direcciones de los kioscos.\n\n"
            "No permitas que el centro anterior atienda registros. Cuando vuelva a estar "
            "disponible, compruébalo desde su panel y sincronízalo con el centro activo.",
        )
        self.refresh_status()

    def rejoin_primary(self):
        config = load_sync_config()
        peer_url = str(config.get("peer_url") or "").strip()
        if not peer_url:
            peer_ip, ok = self._get_text(
                "Centro principal activo",
                "Introduce únicamente la dirección IP del centro activo:",
                "",
            )
            if not ok or not peer_ip.strip():
                return
            try:
                peer_url = _fixed_center_url(peer_ip)
            except ValueError as exc:
                QMessageBox.warning(self, "Dirección IP no válida", str(exc))
                return
            config["peer_url"] = peer_url
            save_sync_config(config)

        try:
            peer_url = _fixed_center_url(peer_url)
        except ValueError as exc:
            QMessageBox.critical(self, "Dirección del centro no válida", str(exc))
            return

        answer = QMessageBox.warning(
            self,
            "Sincronizar con el centro activo",
            "La información local de este equipo será sustituida por la copia vigente "
            "del centro activo. Antes se creará un respaldo automático de la base local.\n\n"
            "Confirma que este equipo ya no atiende kioscos ni recibe registros. Debe "
            "permanecer fuera de la operación hasta terminar la sincronización.\n\n¿Continuar?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        try:
            result = rejoin_as_replica(self.database, peer_url)
        except Exception as exc:
            QMessageBox.critical(
                self,
                "No se pudo sincronizar este centro",
                str(exc),
            )
            self.refresh_status()
            return

        QMessageBox.information(
            self,
            "Centro sincronizado",
            "Este equipo quedó configurado como centro de respaldo. "
            "Su base local se actualizó desde el centro activo y el respaldo anterior "
            "se conservó en:\n\n"
            f"{result['backup_path']}",
        )
        self._action_mode = None
        self.refresh_status()

    @staticmethod
    def _get_text(title, label, default):
        return QInputDialog.getText(None, title, label, text=default)

    def _local_ip(self):
        detect = getattr(self.parent(), "detect_server_ip", None)
        return detect() if callable(detect) else "IP_DE_ESTA_COMPUTADORA"
