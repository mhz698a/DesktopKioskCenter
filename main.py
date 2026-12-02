import os
import sys
import ctypes
import platform
import sqlite3

from PyQt6.QtWidgets import QApplication
from PyQt6.QtGui import QIcon

from const import APP_DATA_DIR, DEVTOOLS_MODE, resource_path
from css.cQDialogs import cQMsgBox
from database import Database
from api_server import ApiServer
from wmain import MainWindow


if platform.system() == "Windows":
    lab_label = os.environ.get("DESKTOPKIOSKCENTER_LAB_LABEL", "")
    app_id = f"DesktopKioskCenterINF.DevTools.{lab_label}" if DEVTOOLS_MODE else "DesktopKioskCenterINF"
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)

ICON_PATH = resource_path("icon.png")


def main():
    app = QApplication(sys.argv)
    app.setOrganizationName("UAQ")
    app.setApplicationName("DesktopKioskCenter DevTools" if DEVTOOLS_MODE else "DesktopKioskCenter")
    app.setWindowIcon(QIcon(str(ICON_PATH)))

    api_server = None
    try:
        database = Database(legacy_dir=APP_DATA_DIR if DEVTOOLS_MODE else None)
        database.initialize()
        window = MainWindow(database=database)
        api_server = ApiServer(database)
        api_server.start()
    except (OSError, ValueError, sqlite3.Error) as exc:
        cQMsgBox.critical(
            None,
            "Error al iniciar DesktopKioskCenter",
            "No se pudo iniciar la base de datos o el servidor HTTP REST.\n\n"
            f"{exc}\n\n"
            "Verifique los permisos de AppData y que el puerto REST esté disponible. "
            "El puerto predeterminado es 7085; puede cambiarlo con "
            "DESKTOPKIOSKCENTER_API_PORT.",
        )
        if api_server is not None:
            api_server.stop()
        return 1

    window.show()
    try:
        return app.exec()
    finally:
        if api_server is not None:
            api_server.stop()


if __name__ == "__main__":
    raise SystemExit(main())
