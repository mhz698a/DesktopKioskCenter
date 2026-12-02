"""Opciones distribuidas a la interfaz de los kioscos."""
from PyQt6.QtWidgets import QCheckBox, QDialogButtonBox, QLabel, QVBoxLayout

from css.cQDialogs import cQDlg


class KioskSettingsDialog(cQDlg):
    def __init__(self, database, parent=None):
        super().__init__(parent)
        self.database = database
        self.setWindowTitle("Opciones del kiosco")
        self.setMinimumWidth(460)

        description = QLabel(
            "Configura qué datos se muestran en los formularios de DesktopKiosk. "
            "El cambio se guarda en este Centro y se replica al centro emparejado."
        )
        description.setWordWrap(True)

        self.show_institutional_email = QCheckBox(
            "Mostrar Correo Institucional en las categorías UAQ"
        )
        self.show_institutional_email.setChecked(
            self.database.get_show_institutional_email()
        )

        note = QLabel(
            "Cuando está desactivado (opción predeterminada), el correo institucional "
            "no se solicita en los kioscos. Alumnos y personal UAQ pueden registrarse "
            "e iniciar sesión con expediente o número de empleado."
        )
        note.setWordWrap(True)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save
            | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(description)
        layout.addWidget(self.show_institutional_email)
        layout.addWidget(note)
        layout.addWidget(buttons)

    def save(self):
        self.database.set_show_institutional_email(
            self.show_institutional_email.isChecked()
        )
