import ipaddress
from dataclasses import asdict

from PyQt6.QtCore import QObject, QTimer
from PyQt6.QtWidgets import (
    QDialog, QDialogButtonBox, QFormLayout, QLabel, QLineEdit, QMessageBox, QVBoxLayout,
)

from action_req import (
    ActionWorker, BulkPCControlWorker, BulkReceiveIPWorker,
    PCControlWorker, ReceiveIPWorker,
)
from tabs.equipment.bulk_dlg_add import KioskDialog
from const import DEFAULT_TOKEN, Kiosk
from database import Database
from tabs.equipment.bulk_dialog import BulkEquipmentDialog
from css.cQDialogs import cQDlg, cQMsgBox
from urllib.parse import urlparse
from sync_engine import load_sync_config

class EquipmentBackend(QObject):
    def __init__(self, view, threadpool, parent=None, database=None):
        super().__init__(parent)
        self.view = view
        self.threadpool = threadpool
        self.database = database or Database()
        self.database.initialize()
        self.kiosks = [Kiosk(**item) for item in self.database.list_managed_kiosks()]
        self.selected_index = None
        self._closing = False
        self._workers = set()

        token_changed = False
        for kiosk in self.kiosks:
            if kiosk.token != DEFAULT_TOKEN:
                kiosk.token = DEFAULT_TOKEN
                token_changed = True
        if token_changed:
            try:
                self._save_kiosks()
            except Exception:
                pass

        self.view.add_single_requested.connect(self.add_single)
        self.view.add_multiple_requested.connect(self.add_multiple)
        self.view.selection_changed.connect(self.select_equipment)
        self.view.lock_requested.connect(lambda: self.send_selected_action("lock"))
        self.view.unlock_requested.connect(lambda: self.send_selected_action("unlock"))
        self.view.close_requested.connect(self.close_selected_kiosk)
        self.view.shutdown_pc_requested.connect(
            lambda: self.send_selected_pc_control("shutdown-pc")
        )
        self.view.restart_pc_requested.connect(
            lambda: self.send_selected_pc_control("restart-pc")
        )
        self.view.shutdown_all_requested.connect(
            lambda: self.send_bulk_pc_control("shutdown-pc")
        )
        self.view.restart_all_requested.connect(
            lambda: self.send_bulk_pc_control("restart-pc")
        )
        self.view.send_ip_all_requested.connect(self.send_server_ip_to_all)
        self.view.delete_all_requested.connect(self.delete_all)
        self.view.admin_credentials_requested.connect(self.show_admin_credentials)
        self.view.delete_requested.connect(self.delete_selected)
        self.view.send_ip_requested.connect(self.send_server_ip_to_selected)
        self.view.save_requested.connect(self.save_selected)
        self.view.revert_requested.connect(self.revert_selected)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll_status)
        self.timer.start(1000)

        self.refresh_table()
        self.poll_status()

    def _save_kiosks(self):
        """Persists and replicates the complete managed-kiosk configuration."""
        return self.database.replace_managed_kiosks(
            [asdict(kiosk) for kiosk in self.kiosks]
        )

    @staticmethod
    def _state_label(state):
        return {
            "locked": "Disponible",
            "unlocked": "En uso",
            "offline": "Sin conexión",
            "error": "Error",
        }.get(state, state)

    @staticmethod
    def _auth_headers():
        return {
            "Authorization": f"Bearer {DEFAULT_TOKEN}",
            "Content-Type": "application/json",
        }

    @staticmethod
    def _base_url(kiosk):
        return f"http://{kiosk.host}:{kiosk.port}"

    def refresh_table(self, selected_index=None):
        self.selected_index = selected_index
        self.view.set_equipment_rows(self.kiosks, selected_index)
        self.select_equipment(
            selected_index
            if selected_index is not None and 0 <= selected_index < len(self.kiosks)
            else -1
        )

    def select_equipment(self, index):
        if self._closing:
            return
        if not 0 <= index < len(self.kiosks):
            self.selected_index = None
            self.view.set_editor_enabled(False)
            self.view.clear_editor()
            return

        self.selected_index = index
        self.view.set_editor_enabled(True)
        self.view.set_editor_values(self.kiosks[index])

    def revert_selected(self):
        index = self.selected_index
        if index is None or not 0 <= index < len(self.kiosks):
            return
        self.view.set_editor_values(self.kiosks[index])

    def add_single(self):
        if self._closing:
            return

        dialog = None

        def persist(kiosk):
            self.kiosks.append(kiosk)
            try:
                self._save_kiosks()
            except Exception as exc:
                self.kiosks.pop()
                cQMsgBox.critical(
                    dialog, "Error al guardar",
                    f"No se pudo guardar el equipo.\n\n{exc}",
                )
                return False
            return True

        dialog = KioskDialog(self.view, on_submit=persist)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self.refresh_table(selected_index=len(self.kiosks) - 1)

    @staticmethod
    def _ip_prefix(ip_base):
        value = ip_base.strip()
        if value.endswith("_"):
            value = value[:-1]
        if not value.endswith("."):
            raise ValueError(
                "La IP Base debe terminar en punto o guion bajo, por ejemplo 192.168.100._."
            )

        octets = value[:-1].split(".")
        if len(octets) != 3:
            raise ValueError(
                "La IP Base debe contener los primeros tres octetos, por ejemplo 192.168.100._."
            )
        for octet in octets:
            if not octet.isdigit() or not 0 <= int(octet) <= 255:
                raise ValueError("La IP Base contiene un octeto inválido.")
        return value

    def add_multiple(self):
        if self._closing:
            return

        dialog = None

        def persist(values):
            start = values["start"]
            end = values["end"]
            name_base = values["name_base"]
            try:
                ip_prefix = self._ip_prefix(values["ip_base"])
                new_kiosks = [
                    Kiosk(
                        name=f"{name_base}{number}",
                        host=str(ipaddress.IPv4Address(f"{ip_prefix}{number}")),
                        port=7085,
                        token=DEFAULT_TOKEN,
                    )
                    for number in range(start, end + 1)
                ]
            except ValueError as exc:
                cQMsgBox.warning(dialog, "IP Base inválida", str(exc))
                return False

            existing_names = {kiosk.name.strip().casefold() for kiosk in self.kiosks}
            existing_hosts = {kiosk.host.strip() for kiosk in self.kiosks}
            new_names = [kiosk.name.casefold() for kiosk in new_kiosks]
            new_hosts = [kiosk.host for kiosk in new_kiosks]

            if len(set(new_names)) != len(new_names):
                cQMsgBox.warning(
                    dialog, "Rango duplicado", "El rango genera nombres repetidos."
                )
                return False
            if len(set(new_hosts)) != len(new_hosts):
                cQMsgBox.warning(
                    dialog, "Rango duplicado", "El rango genera direcciones IP repetidas."
                )
                return False
            if any(name in existing_names for name in new_names):
                cQMsgBox.warning(
                    dialog, "Equipo duplicado",
                    "Uno o más nombres ya existen. No se agregó ningún equipo.",
                )
                return False
            if any(host in existing_hosts for host in new_hosts):
                cQMsgBox.warning(
                    dialog, "IP duplicada",
                    "Una o más direcciones IP ya existen. No se agregó ningún equipo.",
                )
                return False

            old_length = len(self.kiosks)
            self.kiosks.extend(new_kiosks)
            try:
                self._save_kiosks()
            except Exception as exc:
                del self.kiosks[old_length:]
                cQMsgBox.critical(
                    dialog, "Error al guardar",
                    f"No se pudieron guardar los equipos.\n\n{exc}",
                )
                return False
            return True

        dialog = BulkEquipmentDialog(self.view, on_submit=persist)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self.refresh_table(selected_index=len(self.kiosks) - 1)

    def save_selected(self):
        index = self.selected_index
        if index is None or not 0 <= index < len(self.kiosks):
            return

        name, host = self.view.get_editor_values()
        if not name:
            cQMsgBox.warning(self.view, "Validación", "El nombre es obligatorio.")
            self.view.name_input.setFocus()
            return
        if not host:
            cQMsgBox.warning(self.view, "Validación", "La IP o host es obligatorio.")
            self.view.host_input.setFocus()
            return

        original = self.kiosks[index]
        updated = Kiosk(
            name=name,
            host=host,
            port=original.port,
            token=DEFAULT_TOKEN,
            state=original.state,
            locked_seconds=original.locked_seconds,
        )
        updated.id = original.id
        self.kiosks[index] = updated
        try:
            self._save_kiosks()
        except Exception as exc:
            self.kiosks[index] = original
            cQMsgBox.critical(
                self.view,
                "Error al guardar",
                f"No se pudieron guardar los cambios.\n\n{exc}",
            )
            return
        self.refresh_table(selected_index=index)

    def delete_selected(self):
        index = self.selected_index
        if index is None or not 0 <= index < len(self.kiosks):
            return
        kiosk = self.kiosks[index]
        answer = cQMsgBox.question(
            self.view,
            "Eliminar equipo",
            f"¿Eliminar «{kiosk.name}» de la lista?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        removed = self.kiosks.pop(index)
        try:
            self._save_kiosks()
        except Exception as exc:
            self.kiosks.insert(index, removed)
            cQMsgBox.critical(
                self.view,
                "Error al guardar",
                f"No se pudo eliminar el equipo.\n\n{exc}",
            )
            return
        next_index = min(index, len(self.kiosks) - 1) if self.kiosks else None
        self.refresh_table(selected_index=next_index)

    def delete_all(self):
        """Retira todos los equipos configurados y limpia sus heartbeats asociados."""
        if self._closing:
            return
        if not self.kiosks:
            cQMsgBox.information(
                self.view, "Sin equipos", "No hay PCs registradas para eliminar."
            )
            return

        previous_kiosks = list(self.kiosks)
        answer = cQMsgBox.question(
            self.view,
            "Borrar todas las PCs",
            f"Se eliminarán las {len(previous_kiosks)} PCs de la configuración "
            "y sus estados de heartbeat. Esta acción no se puede deshacer. ¿Deseas continuar?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        self.kiosks = []
        try:
            self._save_kiosks()
            self.database.delete_kiosk_heartbeats(
                [kiosk.host for kiosk in previous_kiosks]
            )
        except Exception as exc:
            self.kiosks = previous_kiosks
            try:
                self._save_kiosks()
            except Exception:
                pass
            cQMsgBox.critical(
                self.view,
                "No se pudieron borrar todas las PCs",
                f"No se completó la operación. Se intentó restaurar la configuración original.\n\n{exc}",
            )
            self.refresh_table()
            return

        self.refresh_table()
        cQMsgBox.information(
            self.view, "PCs eliminadas",
            f"Se eliminaron {len(previous_kiosks)} PCs y sus estados de heartbeat.",
        )

    def _get_center_addresses(self):
        """Devuelve la IP local como preferida y la del centro vinculado como alternativa."""
        main_window = self.parent()
        detect_server_ip = getattr(main_window, "detect_server_ip", None)
        if not callable(detect_server_ip):
            raise ValueError("No se pudo determinar la IP de esta computadora.")

        local_ip = detect_server_ip()
        if not local_ip or local_ip == "No disponible":
            raise ValueError("No se pudo determinar la IP de esta computadora.")

        config = load_sync_config()
        role = config.get("role", "standalone")
        if role == "replica":
            alternate_ip = urlparse(str(config.get("primary_url") or "")).hostname or ""
        elif role == "primary":
            alternate_ip = urlparse(str(config.get("peer_url") or "")).hostname or ""
        else:
            alternate_ip = ""

        if alternate_ip == local_ip:
            alternate_ip = ""
        # Retain the historical epoch field in the payload for older kiosks;
        # current paired DesktopKiosk clients do not use it as write authority.
        legacy_epoch = max(1, int(config.get("epoch", 1)))
        return local_ip, alternate_ip, legacy_epoch

    def send_server_ip_to_all(self):
        """Distribuye ambas direcciones del centro a todos los kioscos."""
        if self._closing:
            return
        if not self.kiosks:
            cQMsgBox.information(
                self.view, "Sin equipos", "No hay PCs registradas para enviarles las direcciones."
            )
            return

        try:
            primary_ip, secondary_ip, cluster_epoch = self._get_center_addresses()
        except ValueError as exc:
            cQMsgBox.critical(self.view, "Error al obtener las direcciones", str(exc))
            return

        alternate_label = secondary_ip or "sin configurar"
        answer = cQMsgBox.question(
            self.view,
            "Enviar direcciones de los centros a todas las PCs",
            f"Se distribuirán estas direcciones a los {len(self.kiosks)} kioscos:\n\n"
            f"Preferida: {primary_ip}\nAlternativa: {alternate_label}\n\n"
            "Cada equipo guardará ambas direcciones para intentar primero este centro "
            "y recurrir al centro vinculado si no puede establecer conexión. Esta acción no cambia las "
            "direcciones de red de los kioscos. ¿Deseas continuar?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        worker = BulkReceiveIPWorker(
            list(self.kiosks),
            self._auth_headers(),
            primary_ip,
            secondary_ip,
            max_workers=8,
            cluster_epoch=cluster_epoch,
        )
        self._workers.add(worker)
        worker.signals.success.connect(self.on_receive_ip_success)
        worker.signals.error.connect(self.on_action_error)
        worker.signals.finished.connect(
            lambda *_args, current=worker: self._forget_worker(current)
        )
        self.threadpool.start(worker)

    def send_selected_action(self, action):
        index = self.selected_index
        if self._closing or index is None or not 0 <= index < len(self.kiosks):
            return
        kiosk = self.kiosks[index]
        worker = ActionWorker(
            kiosk, action, self._base_url(kiosk), self._auth_headers()
        )
        self._workers.add(worker)
        worker.signals.error.connect(self.on_action_error)
        worker.signals.finished.connect(
            lambda *_args, current=worker: self._forget_worker(current)
        )
        self.threadpool.start(worker)

    def show_admin_credentials(self):
        """Muestra las credenciales locales del menú de administración del kiosco."""
        if self._closing:
            return

        dialog = cQDlg(self.view)
        dialog.setWindowTitle("Credencial del administrador")
        dialog.setMinimumWidth(420)

        admin_command = QLineEdit("%admin7085%", dialog)
        admin_command.setReadOnly(True)
        admin_command.setToolTip("Selecciona el comando para copiarlo.")
        end_command = QLineEdit("%end7085%", dialog)
        end_command.setReadOnly(True)
        end_command.setToolTip("Selecciona el comando para copiarlo.")
        information = QLabel(
            "Introduce cualquiera de estos comandos directamente en el campo de "
            "identificador al elegir Alumnos UAQ o Docentes/Administrativos UAQ. "
            "No requieren contraseña. El primero abre el menú del administrador; "
            "el segundo cierra el kiosco.",
            dialog,
        )
        information.setWordWrap(True)

        form = QFormLayout()
        form.addRow("Abrir menú:", admin_command)
        form.addRow("Cerrar kiosco:", end_command)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, dialog)
        buttons.rejected.connect(dialog.accept)

        layout = QVBoxLayout(dialog)
        layout.addWidget(information)
        layout.addLayout(form)
        layout.addWidget(buttons)
        dialog.exec()

    def close_selected_kiosk(self):
        """Pide confirmación explícita antes de terminar el proceso del kiosco."""
        index = self.selected_index
        if self._closing or index is None or not 0 <= index < len(self.kiosks):
            return

        kiosk = self.kiosks[index]
        answer = cQMsgBox.question(
            self.view,
            "Cerrar Kiosko",
            "Esta accion cerrara el kiosko activo y no podras comunicarte con el ¿Deseas continuar?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        worker = ActionWorker(
            kiosk, "close", self._base_url(kiosk), self._auth_headers()
        )
        self._workers.add(worker)
        worker.signals.success.connect(self.on_action_success)
        worker.signals.error.connect(self.on_action_error)
        worker.signals.finished.connect(
            lambda *_args, current=worker: self._forget_worker(current)
        )
        self.threadpool.start(worker)

    def send_selected_pc_control(self, action):
        index = self.selected_index
        if self._closing or index is None or not 0 <= index < len(self.kiosks):
            return
        if action not in ("shutdown-pc", "restart-pc"):
            return

        kiosk = self.kiosks[index]
        verb = "apagar" if action == "shutdown-pc" else "reiniciar"
        answer = cQMsgBox.question(
            self.view,
            "Confirmar " + verb,
            f"¿Deseas {verb} Windows en «{kiosk.name}»? "
            "Se cerrarán las aplicaciones del equipo y podrías perder cambios sin guardar.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        worker = PCControlWorker(
            kiosk, action, self._base_url(kiosk), self._auth_headers()
        )
        self._workers.add(worker)
        worker.signals.success.connect(self.on_action_success)
        worker.signals.error.connect(self.on_action_error)
        worker.signals.finished.connect(
            lambda *_args, current=worker: self._forget_worker(current)
        )
        self.threadpool.start(worker)

    def send_bulk_pc_control(self, action):
        if self._closing or action not in ("shutdown-pc", "restart-pc"):
            return
        if not self.kiosks:
            cQMsgBox.information(
                self.view, "Sin equipos", "No hay equipos configurados para esta operación."
            )
            return

        verb = "apagar" if action == "shutdown-pc" else "reiniciar"
        answer = cQMsgBox.question(
            self.view,
            f"{verb.capitalize()} todos los equipos",
            f"Se enviará una solicitud para {verb} Windows a los "
            f"{len(self.kiosks)} equipos configurados. "
            "Los equipos que no respondan se reportarán como fallidos. ¿Deseas continuar?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        worker = BulkPCControlWorker(
            list(self.kiosks), action, self._auth_headers(), max_workers=8
        )
        self._workers.add(worker)
        worker.signals.success.connect(self.on_action_success)
        worker.signals.error.connect(self.on_action_error)
        worker.signals.finished.connect(
            lambda *_args, current=worker: self._forget_worker(current)
        )
        self.threadpool.start(worker)

    def send_server_ip_to_selected(self):
        index = self.selected_index
        if self._closing or index is None or not 0 <= index < len(self.kiosks):
            return

        try:
            primary_ip, secondary_ip, cluster_epoch = self._get_center_addresses()
        except ValueError as exc:
            cQMsgBox.critical(
                self.view, "Error al obtener las direcciones", str(exc)
            )
            return

        kiosk = self.kiosks[index]
        worker = ReceiveIPWorker(
            kiosk,
            self._base_url(kiosk),
            self._auth_headers(),
            primary_ip,
            secondary_ip,
            cluster_epoch=cluster_epoch,
        )
        self._workers.add(worker)
        worker.signals.success.connect(self.on_receive_ip_success)
        worker.signals.error.connect(self.on_action_error)
        worker.signals.finished.connect(
            lambda *_args, current=worker: self._forget_worker(current)
        )
        self.threadpool.start(worker)

    def on_receive_ip_success(self, title, message):
        if not self._closing:
            cQMsgBox.information(self.view, title, message)

    def on_action_success(self, title, message):
        if not self._closing:
            cQMsgBox.information(self.view, title, message)

    def on_action_error(self, title, message):
        if not self._closing:
            cQMsgBox.critical(self.view, title, message)

    @staticmethod
    def _parse_time_string(value):
        try:
            hours, minutes, seconds = str(value).split(":")
            hours, minutes, seconds = int(hours), int(minutes), int(seconds)
            if hours < 0 or not 0 <= minutes < 60 or not 0 <= seconds < 60:
                return None
            return hours * 3600 + minutes * 60 + seconds
        except (TypeError, ValueError):
            return None

    def refresh_managed_kiosks(self):
        """Actualiza la lista local cuando otro centro la modifica mediante replicación."""
        if self._closing:
            return

        try:
            stored = self.database.list_managed_kiosks()
        except Exception:
            import logging
            logging.getLogger(__name__).exception(
                "No se pudo actualizar la lista de equipos desde SQLite."
            )
            return

        def signature(items):
            return tuple(
                (
                    str(item.get("id") or ""),
                    str(item.get("name") or ""),
                    str(item.get("host") or ""),
                    int(item.get("port", 7085)),
                    str(item.get("token") or ""),
                )
                for item in items
            )

        if signature(stored) == signature([asdict(kiosk) for kiosk in self.kiosks]):
            return

        previous_by_id = {str(kiosk.id): kiosk for kiosk in self.kiosks}
        selected_id = (
            str(self.kiosks[self.selected_index].id)
            if self.selected_index is not None
            and 0 <= self.selected_index < len(self.kiosks)
            else None
        )
        previous_selected = previous_by_id.get(selected_id) if selected_id else None
        try:
            editor_name, editor_host = self.view.get_editor_values()
            editor_is_clean = bool(
                previous_selected
                and editor_name == previous_selected.name
                and editor_host == previous_selected.host
            )
        except Exception:
            editor_is_clean = False

        refreshed = []
        for item in stored:
            kiosk = Kiosk(**item)
            previous = previous_by_id.get(str(kiosk.id))
            if previous is not None:
                kiosk.state = previous.state
                kiosk.locked_seconds = previous.locked_seconds
            refreshed.append(kiosk)

        self.kiosks = refreshed
        selected_index = next(
            (
                index for index, kiosk in enumerate(self.kiosks)
                if selected_id and str(kiosk.id) == selected_id
            ),
            None,
        )
        self.selected_index = selected_index
        self.view.set_equipment_rows(self.kiosks, selected_index)

        if selected_id and selected_index is None:
            self.view.set_editor_enabled(False)
            self.view.clear_editor()
        elif selected_index is not None and editor_is_clean:
            self.view.set_editor_values(self.kiosks[selected_index])

    def poll_status(self):
        """Actualiza la lista replicada y lee estados persistidos por heartbeat."""
        if self._closing:
            return

        self.refresh_managed_kiosks()

        try:
            heartbeat_by_ip = {
                item["client_ip"]: item
                for item in self.database.list_kiosk_heartbeats()
            }
            state_labels = {
                item["status_code"]: item["label"]
                for item in self.database.list_kiosk_status_codes()
            }
        except Exception:
            import logging
            logging.getLogger(__name__).exception(
                "No se pudieron leer los estados de heartbeat desde SQLite."
            )
            return

        offline_label = state_labels.get(0, "Sin conexión")
        for index, kiosk in enumerate(self.kiosks):
            heartbeat = heartbeat_by_ip.get(kiosk.host)
            if heartbeat is None:
                kiosk.state = offline_label
                kiosk.locked_seconds = None
            else:
                kiosk.state = heartbeat["status_label"]
                kiosk.locked_seconds = (
                    None
                    if heartbeat["status_code"] == 0
                    else self._parse_time_string(heartbeat.get("time_string"))
                )
            self.view.update_equipment_status(index, kiosk)

    def _forget_worker(self, worker):
        self._workers.discard(worker)

    def stop(self):
        self._closing = True
        self.timer.stop()

    def release_workers(self):
        self._workers.clear()
