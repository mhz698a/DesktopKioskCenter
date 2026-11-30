"""Interfaz independiente para ejecutar y observar dos DesktopKioskCenter reales."""
from __future__ import annotations

import sys
import traceback

from PyQt6.QtCore import QThread, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QApplication,
    QGridLayout,
    QHBoxLayout,
    QLabel,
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
        self.start_button = QPushButton("Iniciar / reiniciar escenario")
        self.stop_button = QPushButton("Detener ambos centros")
        self.cut_button = QPushButton("Simular corte de red")
        self.restore_button = QPushButton("Restablecer red")
        self.promote_button = QPushButton("Promover réplica")
        self.rejoin_button = QPushButton("Reintegrar antiguo principal")
        self.reset_button = QPushButton("Eliminar escenario")
        self.seed_button = QPushButton("Generar datos de prueba (90 días)")
        self.offline_registration_button = QPushButton(
            "Probar registro con PC2 apagada y reconexión"
        )
        controls.addWidget(self.start_button, 0, 0)
        controls.addWidget(self.stop_button, 0, 1)
        controls.addWidget(self.cut_button, 1, 0)
        controls.addWidget(self.restore_button, 1, 1)
        controls.addWidget(self.promote_button, 2, 0)
        controls.addWidget(self.rejoin_button, 2, 1)
        controls.addWidget(self.reset_button, 3, 0, 1, 2)
        controls.addWidget(self.seed_button, 4, 0, 1, 2)
        controls.addWidget(self.offline_registration_button, 5, 0, 1, 2)
        layout.addLayout(controls)

        self.start_button.clicked.connect(lambda: self._run_worker(self.manager.start_lab, "Escenario iniciado"))
        self.stop_button.clicked.connect(self._stop_nodes)
        self.cut_button.clicked.connect(lambda: self._set_network(False))
        self.restore_button.clicked.connect(lambda: self._set_network(True))
        self.promote_button.clicked.connect(
            lambda: self._run_worker(self.manager.promote_replica, "La réplica asumió la autoridad")
        )
        self.rejoin_button.clicked.connect(
            lambda: self._run_worker(self.manager.rejoin_previous_primary, "El antiguo principal se reintegró como réplica")
        )
        self.reset_button.clicked.connect(self._reset_scenario)
        self.seed_button.clicked.connect(
            lambda: self._run_worker(
                self.manager.generate_demo_data,
                "Se generaron los datos de prueba y quedaron en la cola de sincronización",
            )
        )
        self.offline_registration_button.clicked.connect(
            lambda: self._run_worker(
                self.manager.verify_registration_with_replica_offline,
                "El registro se confirmó con PC2 apagada y PC2 lo recibió al reconectarse",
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
            self.promote_button,
            self.rejoin_button,
            self.reset_button,
            self.seed_button,
            self.offline_registration_button,
            *(button for controls in self.node_buttons.values() for button in controls),
        ):
            button.setEnabled(not busy)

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
            if isinstance(result, dict) and "generated" in result:
                success_message += (
                    f".\nRegistros nuevos: {result['generated']} · "
                    f"anteriores reemplazados: {result['removed_accesses']} accesos y "
                    f"{result['removed_logins']} logs"
                )
            elif isinstance(result, dict) and result.get("offline_registration"):
                success_message += (
                    f".\nCorreo: {result['email']} · Expediente: {result['expediente']} · "
                    "Verificación en PC2: correcta"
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
                isolated = index == self.manager.isolated_primary_index
                start_button, stop_button, restart_button = self.node_buttons[index]
                if not self._busy:
                    start_button.setEnabled(
                        self.manager.proxy is not None and not running and not isolated
                    )
                    stop_button.setEnabled(self.manager.proxy is not None and running)
                    restart_button.setEnabled(
                        self.manager.proxy is not None and running and not isolated
                    )
                api = state.get("api") or {}
                age = api.get("last_sync_age_seconds")
                age_text = f"{age:.1f} s" if isinstance(age, (int, float)) else "sin sincronización"
                details = [
                    f"Proceso: {'Activo' if state.get('running') else 'Detenido / aislado'}",
                    f"Rol: {state.get('role')} · generación {state.get('epoch')}",
                    f"Identidad: {state.get('node_id', '—')}",
                ]
                if api:
                    details.extend([
                        f"Conexión: {'activa' if api.get('peer_online') else 'sin contacto'}",
                        f"Última sincronización: {age_text}",
                        f"Secuencia aplicada: {api.get('last_applied_sequence', 0)}",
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

        primary_state = next(
            (state for state in statuses.values() if state.get("role") == "primary"),
            None,
        )
        replica_state = next(
            (state for state in statuses.values() if state.get("role") == "replica"),
            None,
        )
        primary_api = (primary_state or {}).get("api") or {}
        replica_api = (replica_state or {}).get("api") or {}
        pending_events = (
            int(primary_api.get("outbox_events", 0))
            + int(replica_api.get("outbox_events", 0))
        )
        conflicts = (
            int(primary_api.get("sync_conflicts", 0))
            + int(replica_api.get("sync_conflicts", 0))
        )
        content_matches = bool(comparison) and equal_tables == len(comparison)
        fully_synced = (
            self.manager.network_enabled
            and content_matches
            and bool(primary_api and replica_api)
            and bool(primary_api.get("peer_online"))
            and bool(replica_api.get("peer_online"))
            and int(primary_api.get("outbox_events", 0)) == 0
            and int(replica_api.get("outbox_events", 0)) == 0
            and int(primary_api.get("sync_conflicts", 0)) == 0
            and int(replica_api.get("sync_conflicts", 0)) == 0
            and bool(replica_api.get("bootstrap_complete"))
            and not primary_api.get("last_error")
            and not replica_api.get("last_error")
            and int(replica_api.get("last_applied_sequence", -1))
                == int(primary_api.get("latest_local_sequence", -2))
        )

        if self.manager.proxy is None:
            self.overall_label.setText("Estado: sin escenario activo")
        elif not self.manager.network_enabled:
            self.overall_label.setText(
                f"Estado: enlace entre nodos interrumpido · "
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

        self.seed_button.setEnabled(
            self.manager.active_primary_index is not None
            and self.manager.is_running(self.manager.active_primary_index)
        )
        self.offline_registration_button.setEnabled(
            self.manager.proxy is not None
            and self.manager.network_enabled
            and self.manager.active_primary_index is not None
            and self.manager.is_running(self.manager.active_primary_index)
            and any(state.get("role") == "replica" for state in statuses.values())
        )
        self.cut_button.setEnabled(self.manager.proxy is not None and self.manager.network_enabled)
        self.restore_button.setEnabled(self.manager.proxy is not None and not self.manager.network_enabled)
        # La caída puede simularse deteniendo el proceso principal o cortando
        # la red. En ambos casos la réplica debe poder iniciar la promoción.
        self.promote_button.setEnabled(
            self.manager.proxy is not None
            and self.manager.active_primary_index is not None
            and self.manager.isolated_primary_index is None
            and any(
                state.get("role") == "replica" and state.get("running")
                for state in statuses.values()
            )
            and any(
                state.get("role") == "primary"
                for state in statuses.values()
            )
        )
        self.rejoin_button.setEnabled(
            self.manager.proxy is not None
            and self.manager.active_primary_index is not None
            and self.manager.isolated_primary_index is not None
            and not self.manager.is_running(self.manager.isolated_primary_index)
        )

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
