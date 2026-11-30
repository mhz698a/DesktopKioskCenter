"""Interfaz independiente para ejecutar y observar dos DesktopKioskCenter reales."""
from __future__ import annotations

import sys
import traceback

from PyQt6.QtCore import QThread, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QApplication,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from devtools.lab_runtime import LabManager


class _Worker(QThread):
    completed = pyqtSignal(object, object)

    def __init__(self, callback):
        super().__init__()
        self.callback = callback

    def run(self):
        try:
            self.completed.emit(self.callback(), None)
        except Exception as exc:
            self.completed.emit(None, f"{exc}\n\n{traceback.format_exc()}")


class LabWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.manager = LabManager()
        self.worker = None
        self._busy = False
        self.setWindowTitle("DesktopKioskCenter DevTools")
        self.resize(1000, 690)

        central = QWidget(self)
        layout = QVBoxLayout(central)
        title = QLabel("Laboratorio de sincronización · dos centros independientes")
        title.setStyleSheet("font-size: 19px; font-weight: 600;")
        layout.addWidget(title)

        self.session_label = QLabel("Sesión: todavía no creada")
        self.session_label.setWordWrap(True)
        layout.addWidget(self.session_label)

        pairing_group = QGroupBox("Emparejamiento por IP · laboratorio aislado")
        pairing_form = QFormLayout(pairing_group)
        self.pc1_ip_input = QLineEdit("127.0.0.10")
        self.pc2_ip_input = QLineEdit("127.0.0.11")
        self.pairing_pin_input = QLineEdit()
        self.pairing_pin_input.setMaxLength(6)
        self.pairing_pin_input.setPlaceholderText("PIN de seis dígitos")
        self.pc1_ip_input.setToolTip("IP loopback local usada para simular PC1. Puerto fijo 7085.")
        self.pc2_ip_input.setToolTip("IP loopback local usada para simular PC2. Puerto fijo 7085.")
        pairing_form.addRow("IP de PC1:", self.pc1_ip_input)
        pairing_form.addRow("IP de PC2:", self.pc2_ip_input)
        pairing_form.addRow("PIN generado en PC1:", self.pairing_pin_input)
        pairing_controls = QHBoxLayout()
        self.check_ips_button = QPushButton("Comprobar IPs")
        self.pair_button = QPushButton("Emparejar PC2 con PC1")
        self.forget_pairing_button = QPushButton("Olvidar IP y preparar PC2 nueva")
        pairing_controls.addWidget(self.check_ips_button)
        pairing_controls.addWidget(self.pair_button)
        pairing_controls.addWidget(self.forget_pairing_button)
        pairing_form.addRow(pairing_controls)
        layout.addWidget(pairing_group)

        nodes = QGridLayout()
        self.node_labels = {}
        self.node_buttons = {}
        for index, column in ((1, 0), (2, 1)):
            card = QWidget()
            card_layout = QVBoxLayout(card)
            heading = QLabel(f"PC{index}")
            heading.setStyleSheet("font-weight: 600; font-size: 15px;")
            detail = QLabel("Sin iniciar")
            detail.setWordWrap(True)
            card_layout.addWidget(heading)
            card_layout.addWidget(detail)
            node_controls = QHBoxLayout()
            start_node_button = QPushButton("Iniciar")
            stop_node_button = QPushButton("Detener")
            restart_node_button = QPushButton("Reiniciar")
            start_node_button.setEnabled(False)
            stop_node_button.setEnabled(False)
            restart_node_button.setEnabled(False)
            node_controls.addWidget(start_node_button)
            node_controls.addWidget(stop_node_button)
            node_controls.addWidget(restart_node_button)
            card_layout.addLayout(node_controls)
            start_node_button.clicked.connect(
                lambda _checked=False, node=index: self._run_worker(
                    lambda: self.manager.start_node(node), f"PC{node} iniciado"
                )
            )
            stop_node_button.clicked.connect(
                lambda _checked=False, node=index: self._run_worker(
                    lambda: self.manager.stop_node(node), f"PC{node} detenido"
                )
            )
            restart_node_button.clicked.connect(
                lambda _checked=False, node=index: self._run_worker(
                    lambda: self.manager.restart_node(node), f"PC{node} reiniciado"
                )
            )
            nodes.addWidget(card, 0, column)
            self.node_labels[index] = detail
            self.node_buttons[index] = (
                start_node_button, stop_node_button, restart_node_button
            )
        layout.addLayout(nodes)

        self.overall_label = QLabel("Estado: sin escenario")
        self.overall_label.setWordWrap(True)
        layout.addWidget(self.overall_label)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["Tabla replicada", "PC1", "PC2", "Coinciden"])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        layout.addWidget(self.table, 1)

        controls = QGridLayout()
        self.start_button = QPushButton("Iniciar centros sin emparejar")
        self.stop_button = QPushButton("Detener ambos centros")
        self.cut_button = QPushButton("Simular corte de red")
        self.restore_button = QPushButton("Restablecer red")
        self.reset_button = QPushButton("Eliminar escenario")
        self.seed_button = QPushButton("Generar datos de prueba (90 días)")
        self.offline_registration_button = QPushButton(
            "Probar escritura bidireccional con el otro centro apagado"
        )
        controls.addWidget(self.start_button, 0, 0)
        controls.addWidget(self.stop_button, 0, 1)
        controls.addWidget(self.cut_button, 1, 0)
        controls.addWidget(self.restore_button, 1, 1)
        controls.addWidget(self.reset_button, 2, 0, 1, 2)
        controls.addWidget(self.seed_button, 3, 0, 1, 2)
        controls.addWidget(self.offline_registration_button, 4, 0, 1, 2)
        layout.addLayout(controls)

        self.start_button.clicked.connect(
            lambda: self._run_worker(
                lambda: self.manager.start_lab(
                    self.pc1_ip_input.text(),
                    self.pc2_ip_input.text(),
                ),
                "Centros iniciados sin emparejar",
            )
        )
        self.stop_button.clicked.connect(self._stop_nodes)
        self.cut_button.clicked.connect(lambda: self._set_network(False))
        self.restore_button.clicked.connect(lambda: self._set_network(True))
        self.reset_button.clicked.connect(self._reset_scenario)
        self.seed_button.clicked.connect(
            lambda: self._run_worker(
                self.manager.generate_demo_data,
                "Se generaron los datos de prueba y quedaron en la cola de sincronización",
            )
        )
        self.offline_registration_button.clicked.connect(
            lambda: self._run_worker(
                self.manager.verify_bidirectional_offline,
                "PC1 y PC2 registraron datos mientras el otro centro estaba apagado; ambos sincronizaron al reconectarse",
            )
        )
        self.check_ips_button.clicked.connect(
            lambda: self._run_worker(
                lambda: self.manager.check_center_ips(
                    self.pc1_ip_input.text(),
                    self.pc2_ip_input.text(),
                ),
                "Las dos IP respondieron al endpoint de DesktopKioskCenter",
            )
        )
        self.pair_button.clicked.connect(
            lambda: self._run_worker(
                lambda: self.manager.pair_centers(
                    self.pc1_ip_input.text(),
                    self.pc2_ip_input.text(),
                    self.pairing_pin_input.text(),
                ),
                "Emparejamiento de PC2 completado",
            )
        )
        self.forget_pairing_button.clicked.connect(
            lambda: self._run_worker(
                self.manager.forget_center_and_prepare_replacement,
                "PC2 anterior revocada; una PC nueva está preparada para emparejarse",
            )
        )

        self.setCentralWidget(central)
        self.refresh_timer = QTimer(self)
        self.refresh_timer.timeout.connect(self.refresh_view)
        self.refresh_timer.start(1500)
        self.refresh_view()

    def _set_busy(self, busy: bool):
        self._busy = bool(busy)
        for button in (
            self.start_button,
            self.stop_button,
            self.cut_button,
            self.restore_button,
            self.reset_button,
            self.seed_button,
            self.offline_registration_button,
            self.check_ips_button,
            self.pair_button,
            self.forget_pairing_button,
            *(button for controls in self.node_buttons.values() for button in controls),
        ):
            button.setEnabled(not busy)
        self.pc1_ip_input.setEnabled(not busy and self.manager.proxy is None)
        self.pc2_ip_input.setEnabled(not busy and self.manager.proxy is None)
        self.pairing_pin_input.setEnabled(not busy)

    def _run_worker(self, callback, success_message):
        if self.worker is not None and self.worker.isRunning():
            return
        self._set_busy(True)
        self.overall_label.setText("Estado: ejecutando operación…")
        worker = _Worker(callback)
        worker.completed.connect(
            lambda result, error: self._worker_finished(result, error, success_message)
        )
        self.worker = worker
        worker.start()

    def _worker_finished(self, result, error, success_message):
        self._set_busy(False)
        if error:
            QMessageBox.critical(self, "DevTools", error)
            self.overall_label.setText("Estado: la operación terminó con error")
        else:
            if isinstance(result, str) and self.manager.pairing_code:
                self.pairing_pin_input.setText(self.manager.pairing_code)
                success_message += (
                    f".\nIP de PC1: {self.manager.center_ips[1]}:7085 · "
                    f"PIN para emparejar PC2: {self.manager.pairing_code[:3]} "
                    f"{self.manager.pairing_code[3:]} · vence en cinco minutos"
                )
            elif isinstance(result, dict) and "generated" in result:
                success_message += (
                    f".\nRegistros nuevos: {result['generated']} · "
                    f"anteriores reemplazados: {result['removed_accesses']} accesos y "
                    f"{result['removed_logins']} logs"
                )
            elif isinstance(result, dict) and result.get("offline_bidirectional"):
                success_message += (
                    f".\nPruebas completadas: {len(result.get('checks', []))} · "
                    "PC1→PC2 y PC2→PC1 verificadas"
                )
            elif isinstance(result, dict) and result.get("paired"):
                self.pairing_pin_input.clear()
                success_message += (
                    f".\nPC1: {result['primary_ip']} · PC2: {result['joining_ip']} · "
                    "identidades verificadas en ambos perfiles"
                )
            elif isinstance(result, dict) and result.get("pairing_code"):
                self.pairing_pin_input.setText(result["pairing_code"])
                success_message += (
                    f".\nPIN nuevo: {result['pairing_code'][:3]} {result['pairing_code'][3:]} · "
                    "el equipo anterior quedó revocado"
                )
            elif isinstance(result, dict) and "generated" in result:
                success_message += (
                    f".\nRegistros nuevos: {result['generated']} · "
                    f"anteriores reemplazados: {result['removed_accesses']} accesos y "
                    f"{result['removed_logins']} logs"
                )
            QMessageBox.information(self, "DevTools", success_message)
        self.refresh_view()

    def _stop_nodes(self):
        self._run_worker(self.manager.stop_all, "Ambos centros están detenidos; los datos de la sesión se conservaron")

    def _set_network(self, enabled):
        try:
            self.manager.set_network_enabled(enabled)
            self.refresh_view()
        except Exception as exc:
            QMessageBox.warning(self, "DevTools", str(exc))

    def _reset_scenario(self):
        answer = QMessageBox.question(
            self,
            "Eliminar escenario",
            "Se detendrán los procesos y se eliminará únicamente la carpeta de esta sesión DevLab. "
            "Los datos de producción no se modifican. ¿Continuar?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self._run_worker(self.manager.reset_session, "La sesión aislada fue eliminada")

    def refresh_view(self):
        session = self.manager.session_dir
        self.session_label.setText(f"Sesión: {session}" if session else "Sesión: todavía no creada")

        statuses = {}
        for index in (1, 2):
            if index not in self.manager.profiles:
                self.node_labels[index].setText("Sin iniciar")
                continue
            try:
                state = self.manager.node_status(index)
                statuses[index] = state
                running = bool(state.get("running"))
                start_button, stop_button, restart_button = self.node_buttons[index]
                if not self._busy:
                    start_button.setEnabled(self.manager.proxy is not None and not running)
                    stop_button.setEnabled(self.manager.proxy is not None and running)
                    restart_button.setEnabled(self.manager.proxy is not None and running)
                api = state.get("api") or {}
                age = api.get("last_sync_age_seconds")
                age_text = f"{age:.1f} s" if isinstance(age, (int, float)) else "sin sincronización"
                role = (
                    "Centro activo · escritura local"
                    if state.get("role") in {"primary", "replica"}
                    else "Sin emparejar"
                )
                details = [
                    f"Proceso: {'Activo' if running else 'Detenido'}",
                    f"Estado: {role}",
                    f"Identidad: {state.get('node_id', '—')}",
                ]
                if api:
                    details.extend([
                        f"Conexión con el otro centro: {'activa' if api.get('peer_online') else 'sin contacto'}",
                        f"Última sincronización: {age_text}",
                        f"Secuencia recibida: {api.get('last_applied_sequence', 0)}",
                        f"Eventos pendientes: {api.get('outbox_events', 0)}",
                        f"Conflictos: {api.get('sync_conflicts', 0)}",
                    ])
                    if api.get("last_error"):
                        details.append(f"Incidencia: {api['last_error']}")
                elif state.get("error"):
                    details.append(f"Incidencia: {state['error']}")
                self.node_labels[index].setText("\n".join(details))
            except Exception as exc:
                self.node_labels[index].setText(f"Estado no disponible: {exc}")

        comparison = self.manager.table_comparison()
        self.table.setRowCount(len(comparison))
        equal_tables = 0
        for row, item in enumerate(comparison):
            equal = bool(item["equal"])
            equal_tables += int(equal)
            values = (
                item["table"],
                "—" if item["pc1"] is None else str(item["pc1"]),
                "—" if item["pc2"] is None else str(item["pc2"]),
                "Sí" if equal else "No",
            )
            for column, value in enumerate(values):
                self.table.setItem(row, column, QTableWidgetItem(value))

        pc1_api = (statuses.get(1) or {}).get("api") or {}
        pc2_api = (statuses.get(2) or {}).get("api") or {}
        pending_events = int(pc1_api.get("outbox_events", 0)) + int(pc2_api.get("outbox_events", 0))
        conflicts = int(pc1_api.get("sync_conflicts", 0)) + int(pc2_api.get("sync_conflicts", 0))
        content_matches = bool(comparison) and equal_tables == len(comparison)
        # Persisted pairing information must remain visible when one process
        # is stopped, so that the operator can replace an unavailable peer.
        paired = (
            statuses.get(1, {}).get("role") in {"primary", "replica"}
            and statuses.get(2, {}).get("role") in {"primary", "replica"}
            and bool(statuses.get(1, {}).get("paired"))
            and bool(statuses.get(2, {}).get("paired"))
        )
        cursors_match = (
            int(pc1_api.get("last_applied_sequence", -1))
                == int(pc2_api.get("latest_local_sequence", -2))
            and int(pc2_api.get("last_applied_sequence", -1))
                == int(pc1_api.get("latest_local_sequence", -2))
        )
        fully_synced = (
            self.manager.network_enabled
            and paired
            and content_matches
            and bool(pc1_api and pc2_api)
            and bool(pc1_api.get("peer_online"))
            and bool(pc2_api.get("peer_online"))
            and int(pc1_api.get("outbox_events", 0)) == 0
            and int(pc2_api.get("outbox_events", 0)) == 0
            and int(pc1_api.get("sync_conflicts", 0)) == 0
            and int(pc2_api.get("sync_conflicts", 0)) == 0
            and bool(pc1_api.get("bootstrap_complete"))
            and bool(pc2_api.get("bootstrap_complete"))
            and cursors_match
            and not pc1_api.get("last_error")
            and not pc2_api.get("last_error")
        )

        if self.manager.proxy is None:
            self.overall_label.setText("Estado: sin escenario activo")
        elif not paired:
            self.overall_label.setText(
                f"Estado: esperando emparejamiento PIN · "
                f"PC1 {self.manager.center_ips[1]}:7085 · "
                f"PC2 {self.manager.center_ips[2]}:7085"
            )
        elif not self.manager.network_enabled:
            self.overall_label.setText(
                f"Estado: enlace entre centros interrumpido · "
                f"{equal_tables}/{len(comparison)} tablas idénticas"
            )
        elif fully_synced:
            self.overall_label.setText(
                f"Estado: al día · {equal_tables}/{len(comparison)} tablas idénticas · "
                "0 eventos pendientes · 0 conflictos"
            )
        else:
            self.overall_label.setText(
                f"Estado: sincronización pendiente o divergencia · "
                f"{equal_tables}/{len(comparison)} tablas idénticas · "
                f"{pending_events} eventos pendientes · {conflicts} conflictos"
            )

        if self._busy:
            return

        scenario_started = self.manager.proxy is not None
        both_running = self.manager.is_running(1) and self.manager.is_running(2)
        self.check_ips_button.setEnabled(scenario_started)
        self.pair_button.setEnabled(scenario_started and both_running and not paired)
        self.forget_pairing_button.setEnabled(scenario_started and paired)
        self.pc1_ip_input.setEnabled(not scenario_started)
        self.pc2_ip_input.setEnabled(not scenario_started)
        self.pairing_pin_input.setEnabled(scenario_started and not paired)
        self.seed_button.setEnabled(
            self.manager.active_primary_index is not None
            and any(self.manager.is_running(index) for index in (1, 2))
        )
        self.offline_registration_button.setEnabled(
            scenario_started and self.manager.network_enabled and paired and both_running
        )
        self.cut_button.setEnabled(scenario_started and self.manager.network_enabled)
        self.restore_button.setEnabled(scenario_started and not self.manager.network_enabled)

    def closeEvent(self, event):
        self.refresh_timer.stop()
        if self.worker is not None and self.worker.isRunning():
            # Do not race a launch/recovery operation against process cleanup.
            self.worker.wait()
        self.manager.stop_all()
        event.accept()


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("DesktopKioskCenter DevTools")
    window = LabWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
