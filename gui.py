"""
Main window, dialogs and tray icon.
"""

import ctypes
import os
import sys
import threading
import time

import mss
from PyQt6.QtCore import QLibraryInfo, QRectF, Qt, QTimer, QTranslator, QUrl, pyqtSignal
from PyQt6.QtGui import (
    QActionGroup,
    QBrush,
    QColor,
    QDesktopServices,
    QIcon,
    QPainter,
    QPalette,
    QPen,
)
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QSlider,
    QStyle,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

import capture
import discovery
import instance
import letterbox
from color import (
    COLOR_WEIGHTINGS,
    DARK_BOOST_MAX,
    MAX_BRIGHTNESS_MIN,
    MIN_BRIGHTNESS_MAX,
    MODE_MUSIC,
    MODE_SOFT,
    MODE_VIDEO,
    MODE_XMAS,
    MODES,
    SMOOTHING_LEVELS,
)
from engine import AmbilightController
from music import (
    EFFECT_KEYS,
    EFFECTS,
    PALETTE_KEYS,
    PALETTES,
)
from settings import (
    APP_VERSION,
    DEVICE_TYPES,
    ON_STOP_CHOICES,
    ON_STOP_OFF,
    ON_STOP_RESTORE,
    RESPONSE_BALANCED,
    RESPONSE_FAST,
    RESPONSE_SMOOTH,
    RESPONSES,
    STRIP_SEGMENTS,
    SUPPORT_URL,
    ZONE_DEVICE_TYPES,
    credentials_exist,
    get_credentials,
    load_capture,
    load_config,
    load_letterbox,
    load_show_stats,
    log,
    save_capture,
    save_config,
    save_letterbox,
    save_mode,
    save_show_stats,
    save_smoothing,
    save_tuning_key,
    setup_logging,
    write_env_file,
)
from xmas import SCENE_KEYS, SCENES
from zones import ZoneMappingDialog

# -----------------------------
# Credentials Dialog
# -----------------------------

class CredentialsDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Cuenta Tapo")
        self.setMinimumWidth(360)

        email, password = get_credentials()

        layout = QVBoxLayout()
        form = QFormLayout()

        self.email_edit = QLineEdit()
        self.email_edit.setPlaceholderText("tu-correo-de-tapo@ejemplo.com")
        self.email_edit.setText(email)

        self.password_edit = QLineEdit()
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.password_edit.setPlaceholderText("Contraseña de Tapo")
        if password:
            self.password_edit.setText(password)

        form.addRow("Correo de Tapo:", self.email_edit)
        form.addRow("Contraseña:", self.password_edit)

        layout.addLayout(form)

        buttons = QHBoxLayout()
        save_btn = QPushButton("Guardar")
        cancel_btn = QPushButton("Cancelar")

        save_btn.clicked.connect(self.save_credentials)
        cancel_btn.clicked.connect(self.reject)

        buttons.addWidget(save_btn)
        buttons.addWidget(cancel_btn)

        layout.addLayout(buttons)
        self.setLayout(layout)

    def save_credentials(self):
        email = self.email_edit.text().strip()
        password = self.password_edit.text().strip()

        if not email or not password:
            QMessageBox.warning(self, "Faltan datos", "Completá el correo y la contraseña.")
            return

        write_env_file(email, password)
        QMessageBox.information(self, "Guardado", "La cuenta Tapo quedó guardada en esta PC (archivo .env).")
        self.accept()


def ensure_credentials(parent=None):
    """
    Ensure TAPO_USERNAME and TAPO_PASSWORD exist.
    If missing, open the credentials dialog.
    Returns True if credentials available, False otherwise.
    """
    if credentials_exist():
        return True

    dlg = CredentialsDialog(parent)
    result = dlg.exec()
    return result == QDialog.DialogCode.Accepted and credentials_exist()


# -----------------------------
# Black bars (letterbox / pillarbox)
# -----------------------------

# (label, mode) shown in the main-window combo and the tray "Black bars" submenu
LETTERBOX_OPTIONS = [
    ("No recortar", letterbox.MODE_OFF),
    ("1.85:1", letterbox.preset_mode("1.85:1")),
    ("2.00:1", letterbox.preset_mode("2.00:1")),
    ("2.35:1", letterbox.preset_mode("2.35:1")),
    ("2.39:1 / 2.40:1", letterbox.preset_mode("2.39:1")),
    ("4:3 (barras a los lados)", letterbox.preset_mode("4:3")),
    ("A medida…", letterbox.MODE_CUSTOM),
    ("Automático", letterbox.MODE_AUTO),
]
LETTERBOX_MODES = [mode for _, mode in LETTERBOX_OPTIONS]

CAPTURE_OPTIONS = [
    ("Automática (DXGI y, si no, GDI)", capture.CAPTURE_AUTO),
    ("DXGI (GPU)", capture.CAPTURE_DXGI),
    ("GDI (compatible)", capture.CAPTURE_GDI),
]
CAPTURE_MODES = [mode for _, mode in CAPTURE_OPTIONS]

SMOOTHING_OPTIONS = [("Nada", "off"), ("Bajo", "low"), ("Medio", "medium"), ("Alto", "high")]
SMOOTHING_MODES = [mode for _, mode in SMOOTHING_OPTIONS]
assert set(SMOOTHING_MODES) == set(SMOOTHING_LEVELS)

MODE_OPTIONS = [
    ("Películas y videos musicales", MODE_VIDEO),
    ("Imágenes suaves", MODE_SOFT),
    ("Música: ecualizador gráfico", MODE_MUSIC),
    ("Navidad", MODE_XMAS),
]
MODE_KEYS = [mode for _, mode in MODE_OPTIONS]
assert set(MODE_KEYS) == set(MODES)

RESPONSE_OPTIONS = [("Rápida", RESPONSE_FAST), ("Equilibrada", RESPONSE_BALANCED), ("Suave", RESPONSE_SMOOTH)]
RESPONSE_KEYS = [key for _, key in RESPONSE_OPTIONS]
assert set(RESPONSE_KEYS) == set(RESPONSES)

COLOR_OPTIONS = [("Natural", "natural"), ("Vivos", "vivid")]
COLOR_KEYS = [key for _, key in COLOR_OPTIONS]
assert set(COLOR_KEYS) == set(COLOR_WEIGHTINGS)

ON_STOP_OPTIONS = [("Apagar las luces", ON_STOP_OFF), ("Dejarlas como estaban", ON_STOP_RESTORE)]
ON_STOP_KEYS = [key for _, key in ON_STOP_OPTIONS]
assert set(ON_STOP_KEYS) == set(ON_STOP_CHOICES)


SIDE_LABELS = {"top": "Arriba", "bottom": "Abajo", "left": "Izquierda", "right": "Derecha"}


class LetterboxDialog(QDialog):
    """Custom black-bar crop: four percentages of the captured screen."""

    def __init__(self, fracs=(0.0, 0.0, 0.0, 0.0), parent=None):
        super().__init__(parent)
        self.setWindowTitle("Barras negras a medida")
        self.setMinimumWidth(300)

        layout = QVBoxLayout()
        hint = QLabel("Tamaño de cada barra negra, en % de la pantalla. Los bordes se toman dentro del área que queda.")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        form = QFormLayout()
        self._spins = {}
        for side, frac in zip(letterbox.SIDES, fracs):
            spin = QDoubleSpinBox()
            spin.setRange(0.0, letterbox.MAX_BAR_FRAC * 100)
            spin.setSingleStep(0.5)
            spin.setDecimals(1)
            spin.setSuffix(" %")
            spin.setValue(round(frac * 100, 1))
            self._spins[side] = spin
            form.addRow(f"{SIDE_LABELS[side]}:", spin)
        layout.addLayout(form)

        buttons = QHBoxLayout()
        ok_btn = QPushButton("Aceptar")
        ok_btn.clicked.connect(self._on_ok)
        cancel_btn = QPushButton("Cancelar")
        cancel_btn.clicked.connect(self.reject)
        buttons.addWidget(ok_btn)
        buttons.addWidget(cancel_btn)
        layout.addLayout(buttons)
        self.setLayout(layout)

    def _on_ok(self):
        v = {s: spin.value() for s, spin in self._spins.items()}
        max_pair = (1 - letterbox.MIN_ACTIVE_FRAC) * 100
        if v["top"] + v["bottom"] > max_pair or v["left"] + v["right"] > max_pair:
            QMessageBox.warning(
                self, "Barras negras",
                f"Arriba + Abajo e Izquierda + Derecha pueden sumar como mucho {max_pair:.0f} % "
                f"(tiene que quedar al menos el {letterbox.MIN_ACTIVE_FRAC * 100:.0f} % de la pantalla).",
            )
            return
        self.accept()

    def get_config(self):
        cfg = {"mode": letterbox.MODE_CUSTOM}
        cfg.update({s: spin.value() / 100.0 for s, spin in self._spins.items()})
        return letterbox.normalize_config(cfg)


# -----------------------------
# Device Row Widget
# -----------------------------

class DeviceRow(QWidget):
    _search_done = pyqtSignal(list)  # discovery thread -> GUI thread

    def __init__(self, ip="", model="Generic", mappings=None, edge="all", parent=None, mac=""):
        super().__init__(parent)

        self._mappings = mappings or []
        self._edge = edge
        self.mac = discovery.normalize_mac(mac)
        self._search_done.connect(self._show_found)

        ip = str(ip)
        layout = QHBoxLayout()
        layout.setContentsMargins(0, 0, 0, 0)

        self.ip_box = QLineEdit()
        self.ip_box.setPlaceholderText("IP de la luz")
        self.ip_box.setText(ip)
        self.ip_box.textEdited.connect(self._ip_typed)
        self._update_ip_tooltip()

        self.find_btn = QPushButton("Buscar")
        self.find_btn.setToolTip("Buscar luces Tapo en la red y elegir una "
                                 "(después se la sigue por su dirección MAC aunque le cambie la IP)")
        self.find_btn.clicked.connect(self._search)

        self.type_box = QComboBox()
        self.type_box.addItems(DEVICE_TYPES)
        if model in DEVICE_TYPES:
            self.type_box.setCurrentText(model)
        else:
            self.type_box.setCurrentText("Generic")

        self.map_btn = QPushButton("Mapear zonas")
        self.map_btn.setToolTip("Elegir qué parte de la pantalla sigue cada tramo de la tira")
        self.map_btn.clicked.connect(self._open_mapping_dialog)

        self.edge_box = QComboBox()
        self.edge_box.addItems(["Toda", "Abajo", "Arriba", "Izquierda", "Derecha"])
        edge_idx = {"all": 0, "bottom": 1, "top": 2, "left": 3, "right": 4}.get(edge, 0)
        self.edge_box.setCurrentIndex(edge_idx)
        self.edge_box.setToolTip("Borde de la pantalla del que esta lámpara toma el color")

        self.delete_btn = QPushButton("✕")
        self.delete_btn.setStyleSheet("padding: 8px 0;")
        self.delete_btn.setToolTip("Quitar esta luz de la lista")
        self.delete_btn.setFixedWidth(32)

        layout.addWidget(self.ip_box)
        layout.addWidget(self.find_btn)
        layout.addWidget(self.type_box)
        layout.addWidget(self.map_btn)
        layout.addWidget(self.edge_box)
        layout.addWidget(self.delete_btn)
        self.setLayout(layout)

        self.type_box.currentTextChanged.connect(self._update_controls)
        self._update_controls()

    def _update_ip_tooltip(self):
        self.ip_box.setToolTip(f"MAC {self.mac}: si el router le cambia la IP, se actualiza sola"
                               if self.mac else "IP de la luz (con Buscar la encontrás)")

    def _ip_typed(self, _text):
        # A hand-typed IP may be another device: forget the MAC until the next search
        if self.mac:
            self.mac = ""
            self._update_ip_tooltip()

    def set_found_address(self, ip):
        self.ip_box.setText(ip)

    def _search(self):
        self.find_btn.setEnabled(False)
        self.find_btn.setText("Buscando…")

        def worker():
            try:
                found = discovery.discover_sync()
            except Exception as e:
                log.warning("Find: %s", e)
                found = []
            self._search_done.emit(found)

        threading.Thread(target=worker, daemon=True).start()

    def _show_found(self, found):
        self.find_btn.setEnabled(True)
        self.find_btn.setText("Buscar")
        if not found:
            QMessageBox.information(self, "Buscar", "Ninguna luz Tapo respondió en esta red.\n\n"
                                    "Revisá que estén encendidas y en la misma red Wi-Fi que esta PC.")
            return
        menu = QMenu(self)
        for dev in found:
            typ = dev.matches_type(DEVICE_TYPES)
            action = menu.addAction(dev.label() + ("" if typ else "  (no compatible)"))
            action.setEnabled(typ is not None)
            action.triggered.connect(lambda _, d=dev, t=typ: self._pick(d, t))
        menu.exec(self.find_btn.mapToGlobal(self.find_btn.rect().bottomLeft()))

    def _pick(self, dev, typ):
        self.ip_box.setText(dev.ip)
        if self.mac != dev.mac:
            self.mac = dev.mac
        self._update_ip_tooltip()
        if typ and typ != self.type_box.currentText():
            self.type_box.setCurrentText(typ)

    def _update_controls(self):
        is_strip = self.type_box.currentText() in ZONE_DEVICE_TYPES
        self.map_btn.setVisible(is_strip)
        self.edge_box.setVisible(not is_strip)
        if is_strip:
            self._edge = "all"
        else:
            self._mappings = []

    def _open_mapping_dialog(self):
        ip = self.ip_box.text().strip()
        device_type = self.type_box.currentText()
        total = STRIP_SEGMENTS.get(device_type, 50)
        win = self.window()
        fracs = win.current_letterbox_fracs if hasattr(win, "current_letterbox_fracs") else None
        dlg = ZoneMappingDialog(ip, device_type, self._mappings, total, self, letterbox_fracs=fracs)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._mappings = dlg.get_mappings()

    def get_data(self):
        data = {
            "ip": self.ip_box.text().strip(),
            "type": self.type_box.currentText(),
        }
        if self._mappings:
            data["mappings"] = self._mappings
        edge = ["all", "bottom", "top", "left", "right"][self.edge_box.currentIndex()]
        data["edge"] = edge
        if self.mac:
            data["mac"] = self.mac
        return data


# -----------------------------
# Main GUI Window
# -----------------------------

RUNNING_STATUS = "Estado: sincronizando"


class MainWindow(QWidget):
    letterbox_changed = pyqtSignal()  # black-bar config changed (keeps tray menu in sync)

    def __init__(self, controller: AmbilightController, app_icon: QIcon | None):
        super().__init__()
        self.controller = controller
        self.app_icon = app_icon
        self._monitor_sizes = []
        self._running = False
        self.letterbox_cfg = load_letterbox()
        self.controller.set_letterbox(self.letterbox_cfg)

        self.setObjectName("RootPanel")
        self.setWindowTitle("TapsyncSHP")
        self.setMinimumSize(520, 480)

        if self.app_icon is not None:
            self.setWindowIcon(self.app_icon)

        self.apply_glass()
        # Apply optional Windows blur after the window is created
        QTimer.singleShot(0, self.enable_blur)

        # Layout directly on the window (no inner card widgets)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)

        title = QLabel("TapsyncSHP")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title.setStyleSheet("font-size: 20px; font-weight: bold;")
        layout.addWidget(title)

        subtitle = QLabel(
            "Tus lámparas y tiras Tapo como luz ambiental\n"
            "que sigue la pantalla en tiempo real."
        )
        subtitle.setAlignment(Qt.AlignmentFlag.AlignCenter)
        subtitle.setStyleSheet("opacity: 0.85;")
        layout.addWidget(subtitle)

        # Monitor selector
        monitor_row = QHBoxLayout()
        monitor_label = QLabel("Pantalla:")
        monitor_label.setStyleSheet("font-weight: bold;")
        self.monitor_box = QComboBox()
        self._populate_monitors()
        monitor_row.addWidget(monitor_label)
        monitor_row.addWidget(self.monitor_box, 1)

        bars_label = QLabel("Barras negras:")
        bars_label.setStyleSheet("font-weight: bold;")
        self.letterbox_box = QComboBox()
        self.letterbox_box.addItems([label for label, _ in LETTERBOX_OPTIONS])
        self.letterbox_box.setToolTip(
            "Deja afuera las barras negras de las películas, para que las luces sigan los bordes de la imagen"
        )
        self._sync_letterbox_combo()
        self.letterbox_box.activated.connect(self._on_letterbox_activated)
        monitor_row.addWidget(bars_label)
        monitor_row.addWidget(self.letterbox_box)
        layout.addLayout(monitor_row)

        # Image mode selector
        mode_row = QHBoxLayout()
        mode_label = QLabel("Modo:")
        mode_label.setStyleSheet("font-weight: bold;")
        self.mode_box = QComboBox()
        self.mode_box.addItems([label for label, _ in MODE_OPTIONS])
        self.mode_box.setToolTip(
            "Películas y videos musicales: los cortes y los movimientos se siguen al instante.\n"
            "Música: la tira sigue el sonido que se está reproduciendo en la PC (no usa el micrófono).\n"
            "Navidad: luces de árbol y escenas navideñas (elegí la escena en «Efecto»).\n"
            "Imágenes suaves: todo cambia despacio, los colores se mezclan y se difuminan."
        )
        self.mode_box.setCurrentIndex(MODE_KEYS.index(self.controller.mode))
        self.mode_box.activated.connect(self._on_mode_activated)
        mode_row.addWidget(mode_label)
        mode_row.addWidget(self.mode_box, 1)
        layout.addLayout(mode_row)

        # Music mode: effect + palette
        music_row = QHBoxLayout()
        effect_label = QLabel("Efecto:")
        effect_label.setStyleSheet("font-weight: bold;")
        self.effect_box = QComboBox()
        self._music_tooltip = (
            "Ecualizador: una barra por frecuencia, graves en el centro y agudos en las puntas.\n"
            "Vúmetro: el volumen crece desde el centro y el pico cae con gravedad.\n"
            "Energía: graves, medios y agudos se abren desde el centro con sus colores.\n"
            "Ondas: el color de la música viaja desde el centro hacia las puntas.\n"
            "Ondas de golpe: cada bombo o aplauso fuerte lanza una onda del centro a las puntas.\n"
            "Pulso: toda la tira destella en cada golpe y cambia de color.\n"
            "Pantalla al ritmo: los colores de la pantalla, latiendo con la música."
        )
        self._xmas_tooltip = (
            "Árbol clásico: bombillas grandes de colores, cada una con su brillo cálido.\n"
            "Luces de hada: blanco cálido que titila al azar, como una guirnalda de hadas.\n"
            "Destellos rojo y blanco sobre un fondo verde acebo.\n"
            "Bastón de caramelo: franjas rojas y blancas que se deslizan.\n"
            "Guirnalda: rojo, blanco y verde que avanzan en cadena.\n"
            "Nieve: noche azul con copos que brillan y se derriten.\n"
            "Chimenea: brasas naranjas que crepitan.\n"
            "Show navideño: todas las escenas, una tras otra."
        )
        self._effect_list_mode = None
        self._fill_effect_box()
        self.effect_box.activated.connect(self._on_effect_activated)
        palette_label = QLabel("Paleta:")
        palette_label.setStyleSheet("font-weight: bold;")
        self.palette_box = QComboBox()
        self.palette_box.addItems([label for label, _ in PALETTES])
        self.palette_box.setToolTip("Colores del efecto. «Colores de la pantalla» toma los de la imagen.")
        self.palette_box.setCurrentIndex(PALETTE_KEYS.index(self.controller.music_palette))
        self.palette_box.activated.connect(self._on_palette_activated)
        music_row.addWidget(effect_label)
        music_row.addWidget(self.effect_box, 1)
        music_row.addWidget(palette_label)
        music_row.addWidget(self.palette_box)
        layout.addLayout(music_row)

        # Capture backend selector
        capture_row = QHBoxLayout()
        capture_label = QLabel("Captura:")
        capture_label.setStyleSheet("font-weight: bold;")
        self.capture_box = QComboBox()
        for label, _ in CAPTURE_OPTIONS:
            self.capture_box.addItem(label)
        tooltip = (
            "Automática: usa DXGI y, si no está disponible, GDI.\n"
            "DXGI (GPU): más rápida, usa poco procesador y también captura juegos a pantalla completa.\n"
            "GDI: modo compatible (más lento; los juegos a pantalla completa pueden verse negros)."
        )
        if not capture.dxgi_installed():
            # bettercam/dxcam missing: only GDI capture is possible
            self.capture_box.model().item(CAPTURE_MODES.index(capture.CAPTURE_DXGI)).setEnabled(False)
            tooltip += "\n\nDXGI está desactivada: falta instalar el paquete bettercam."
        self.capture_box.setToolTip(tooltip)
        self._capture_mode = load_capture()
        self.capture_box.setCurrentIndex(CAPTURE_MODES.index(self._capture_mode))
        self.controller.set_capture(self._capture_mode)
        self.capture_box.activated.connect(self._on_capture_activated)
        capture_row.addWidget(capture_label)
        capture_row.addWidget(self.capture_box, 1)

        smoothing_label = QLabel("Suavizado:")
        smoothing_label.setStyleSheet("font-weight: bold;")
        self.smoothing_box = QComboBox()
        self.smoothing_box.addItems([label for label, _ in SMOOTHING_OPTIONS])
        self.smoothing_box.setToolTip(
            "Filtra las variaciones chicas de color (parpadeo) sin demorar los cambios grandes, como los cortes.\n"
            "Nada: envía exactamente lo que se detecta. Alto: el filtro más fuerte."
        )
        self.smoothing_box.setCurrentIndex(SMOOTHING_MODES.index(self.controller.smoothing))
        self.smoothing_box.activated.connect(self._on_smoothing_activated)
        capture_row.addWidget(smoothing_label)
        capture_row.addWidget(self.smoothing_box)
        layout.addLayout(capture_row)

        # Send policy + color weighting + flash hold (screen colors)
        color_row = QHBoxLayout()
        response_label = QLabel("Respuesta:")
        response_label.setStyleSheet("font-weight: bold;")
        self.response_box = QComboBox()
        self.response_box.addItems([label for label, _ in RESPONSE_OPTIONS])
        self.response_box.setToolTip(
            "La tira acepta un cambio por vez (~0,4 s cada uno): si está ocupada, un corte de\n"
            "escena espera a que termine el cambio anterior.\n"
            "Rápida: los cortes, saltos y destellos salen al instante; los cambios lentos solo\n"
            "cuando suman 10 de brillo, 18° de tono o 15 de saturación (o cada 4 s). La tira\n"
            "queda libre casi siempre: el menor retraso en los cortes; los fundidos van a pasos.\n"
            "Equilibrada: igual, pero los cambios lentos salen al sumar 6 de brillo, 10° o 10\n"
            "de saturación (o cada 2 s).\n"
            "Suave: manda cada pasito de los fundidos, como hasta la 5.6 (la tira siempre\n"
            "ocupada: los cortes esperan más).\n"
            "No cambia el «Suavizado» ni las estelas. Modos «Películas» e «Imágenes suaves»."
        )
        self.response_box.setCurrentIndex(RESPONSE_KEYS.index(self.controller.response))
        self.response_box.activated.connect(self._on_response_activated)
        color_row.addWidget(response_label)
        color_row.addWidget(self.response_box)
        color_label = QLabel("Colores:")
        color_label.setStyleSheet("font-weight: bold;")
        self.color_box = QComboBox()
        self.color_box.addItems([label for label, _ in COLOR_OPTIONS])
        self.color_box.setToolTip(
            "Natural: el color promedio de cada zona, como siempre.\n"
            "Vivos: los objetos de colores vivos pesan más que el fondo gris u oscuro,\n"
            "así un objeto chico de color se ve en la tira en vez de perderse."
        )
        self.color_box.setCurrentIndex(COLOR_KEYS.index(self.controller.color_weighting))
        self.color_box.activated.connect(self._on_color_activated)
        color_row.addWidget(color_label)
        color_row.addWidget(self.color_box, 1)
        self.hold_checkbox = QCheckBox("Retener destellos")
        self.hold_checkbox.setStyleSheet("color: #111827;")
        self.hold_checkbox.setToolTip(
            "La tira acepta ~3 cambios por segundo: un destello más corto que eso puede pasar\n"
            "entre dos envíos y no verse. Con esta opción se envía igual, una vez.\n"
            "(Modo «Películas y videos musicales».)"
        )
        self.hold_checkbox.setChecked(self.controller.hold_flashes)
        self.hold_checkbox.toggled.connect(self._on_hold_toggled)
        color_row.addWidget(self.hold_checkbox)
        layout.addLayout(color_row)
        self._sync_smoothing_enabled()

        # Brightness for dark videos (screen modes): minimum brightness + dark-scene lift
        light_row = QGridLayout()
        light_row.setHorizontalSpacing(8)
        self.min_slider, self.min_value = self._brightness_slider(
            "Brillo mínimo:", MIN_BRIGHTNESS_MAX, self.controller.min_brightness, light_row, 0,
            "Brillo más bajo de una zona encendida. 0 = como siempre.\n"
            "Subilo si en videos oscuros la tira queda muy apagada; el negro total sigue apagado.")
        self.boost_slider, self.boost_value = self._brightness_slider(
            "Realce de oscuros:", DARK_BOOST_MAX, self.controller.dark_boost, light_row, 1,
            "Aclara las partes oscuras de la imagen sin cambiar las brillantes. 0 = como siempre.")
        self.max_slider, self.max_value = self._brightness_slider(
            "Brillo máximo:", 100, self.controller.max_brightness, light_row, 2,
            "Tope de brillo de las luces, por ejemplo para la noche. 100 = sin tope.\n"
            "Baja todo en proporción, en todos los modos. Si queda por debajo del brillo mínimo, manda este.",
            minimum=MAX_BRIGHTNESS_MIN)
        light_row.setColumnStretch(1, 1)
        layout.addLayout(light_row)

        # What Stop does with the lights + white LEDs of the bulbs
        lights_row = QHBoxLayout()
        on_stop_label = QLabel("Al detener:")
        on_stop_label.setStyleSheet("font-weight: bold;")
        self.on_stop_box = QComboBox()
        self.on_stop_box.addItems([label for label, _ in ON_STOP_OPTIONS])
        self.on_stop_box.setToolTip(
            "Qué hacer con las luces al detener o salir.\n"
            "Dejarlas como estaban: vuelven al color, blanco, brillo o efecto que tenían antes de\n"
            "iniciar (o apagadas, si lo estaban). Un efecto propio creado en la app Tapo puede volver\n"
            "solo como su color principal."
        )
        self.on_stop_box.setCurrentIndex(ON_STOP_KEYS.index(self.controller.on_stop))
        self.on_stop_box.activated.connect(self._on_on_stop_activated)
        lights_row.addWidget(on_stop_label)
        lights_row.addWidget(self.on_stop_box, 1)
        self.whites_checkbox = QCheckBox("Blancos naturales")
        self.whites_checkbox.setStyleSheet("color: #111827;")
        self.whites_checkbox.setToolTip(
            "Lámparas L530, L535 y L630: los tonos casi grises se muestran con sus LED blancos\n"
            "(temperatura de color) en vez de mezclar rojo, verde y azul. No afecta a las tiras.\n"
            "(Modos «Películas» e «Imágenes suaves».)"
        )
        self.whites_checkbox.setChecked(self.controller.natural_whites)
        self.whites_checkbox.toggled.connect(self._on_whites_toggled)
        lights_row.addWidget(self.whites_checkbox)
        layout.addLayout(lights_row)
        self._save_light_timer = QTimer(self)
        self._save_light_timer.setSingleShot(True)
        self._save_light_timer.timeout.connect(self._save_brightness_controls)
        self._update_brightness_labels()
        self._capture_desc = ""  # backend reported by the running capture thread

        self.rows = QVBoxLayout()
        layout.addLayout(self.rows)

        config, monitor_index = load_config()
        if monitor_index < self.monitor_box.count():
            self.monitor_box.setCurrentIndex(monitor_index)
        if config:
            for d in config:
                self.add_row(d.get("ip", ""), d.get("type", "Generic"), d.get("mappings"), d.get("edge", "all"),
                             mac=d.get("mac", ""))
        else:
            self.add_row()

        buttons = QHBoxLayout()
        add_btn = QPushButton("Agregar luz")
        add_btn.clicked.connect(lambda: self.add_row())  # clicked() sends a bool: not an IP

        creds_btn = QPushButton("Cuenta Tapo")
        creds_btn.clicked.connect(self.open_credentials)

        start_btn = QPushButton("Guardar e iniciar")
        start_btn.clicked.connect(self.save_and_start)

        self.stop_btn = QPushButton("Detener")
        self.stop_btn.setEnabled(False)     # only while running
        self.stop_btn.clicked.connect(lambda: self.controller.stop())

        quit_btn = QPushButton("Salir")
        quit_btn.clicked.connect(self.quit_app)

        support_btn = QPushButton("Apoyar \u2665")
        support_btn.setToolTip("TapsyncSHP es gratis. Si te sirve, podés apoyarla acá.")
        support_btn.clicked.connect(open_support_page)

        buttons.addWidget(add_btn)
        buttons.addWidget(creds_btn)
        buttons.addWidget(start_btn)
        buttons.addWidget(self.stop_btn)
        buttons.addWidget(support_btn)
        buttons.addWidget(quit_btn)

        layout.addLayout(buttons)

        # Status row
        status_row = QHBoxLayout()
        self.status_label = QLabel("Estado: lista")
        self.status_label.setStyleSheet("opacity: 0.9;")
        status_row.addWidget(self.status_label)
        status_row.addStretch()
        self.letterbox_label = QLabel("")
        self.letterbox_label.setStyleSheet("opacity: 0.9;")
        status_row.addWidget(self.letterbox_label)
        layout.addLayout(status_row)
        self.health_label = QLabel("")
        self.health_label.setToolTip("Señal Wi-Fi que recibe cada luz y si avisa que se está sobrecalentando.\n"
                                     "Con señal débil los cambios tardan más: acercá la luz al router.")
        self.health_label.setVisible(False)
        layout.addWidget(self.health_label)
        self._update_letterbox_label()
        self.monitor_box.currentIndexChanged.connect(self._update_letterbox_label)

        # Loop timing stats (optional)
        show_stats = load_show_stats()
        self.controller.print_stats = show_stats
        self.stats_label = QLabel("")
        self.stats_label.setStyleSheet(
            "color: #374151; font-family: Consolas, 'Courier New', monospace; font-size: 10px;"
        )
        self.stats_label.setWordWrap(True)
        self.stats_label.setVisible(show_stats)
        layout.addWidget(self.stats_label)

        self.stats_checkbox = QCheckBox("Mostrar estadísticas")
        self.stats_checkbox.setStyleSheet("color: #111827;")
        self.stats_checkbox.setChecked(show_stats)
        self.stats_checkbox.toggled.connect(self.on_show_stats_toggled)
        layout.addWidget(self.stats_checkbox)

        # Small footer for open source vibe
        footer = QLabel(f"TapsyncSHP {APP_VERSION} • Gratis y de código abierto")
        footer.setAlignment(Qt.AlignmentFlag.AlignRight)
        footer.setStyleSheet("opacity: 0.6; font-size: 10px;")
        layout.addWidget(footer)

        # Connect controller signals
        self.controller.status_message.connect(self.on_status_message)
        self.controller.device_moved.connect(self.on_device_moved)
        self.controller.started.connect(self.on_started)
        self.controller.stopped.connect(self.on_stopped)
        self.controller.stats_message.connect(self.on_stats_message)
        self.controller.crop_message.connect(self.on_crop_message)
        self.controller.capture_message.connect(self.on_capture_message)
        self.controller.health_message.connect(self.on_health_message)

    def apply_glass(self):
        # Transparent OS window, single glass card as the main widget
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        palette = self.palette()
        palette.setColor(QPalette.ColorRole.Window, QColor(0, 0, 0, 0))
        self.setPalette(palette)
        self.setAutoFillBackground(False)

        # Only style the root panel, not every QWidget
        self.setStyleSheet("""
            QLabel, QCheckBox {
                background-color: transparent;
                color: #111827;
            }
            QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {
                background-color: rgb(255, 255, 255);
                border: 1px solid rgba(55, 65, 110, 120);
                padding: 6px;
                border-radius: 8px;
                color: #111827;
            }
            QComboBox QAbstractItemView {
                background-color: white;
                color: #111827;
                selection-background-color: #2563eb;
                selection-color: white;
            }
            QComboBox:disabled {
                color: rgba(17, 24, 39, 100);
                background-color: rgba(229, 231, 240, 200);
            }
            QPushButton {
                background-color: #2563eb;
                padding: 8px 14px;
                border-radius: 8px;
                color: white;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #1d4ed8;
            }
            QPushButton:disabled {
                background-color: rgba(55, 65, 110, 70);
            }
            QSlider::groove:horizontal {
                height: 6px;
                border-radius: 3px;
                background: rgba(55, 65, 110, 70);
            }
            QSlider::sub-page:horizontal {
                border-radius: 3px;
                background: #2563eb;
            }
            QSlider::handle:horizontal {
                width: 16px;
                margin: -6px 0;
                border-radius: 8px;
                background: white;
                border: 2px solid #2563eb;
            }
            QSlider::sub-page:horizontal:disabled {
                background: rgba(55, 65, 110, 90);
            }
            QSlider::handle:horizontal:disabled {
                border: 2px solid rgba(55, 65, 110, 110);
            }
            QMenu {
                background-color: white;
                color: #111827;
                border: 1px solid rgba(55, 65, 110, 120);
            }
            QMenu::item:selected {
                background-color: #2563eb;
                color: white;
            }
        """)

    def paintEvent(self, event):
        # Light, nearly opaque panel: dark text stays readable over any wallpaper
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(55, 65, 110, 90), 1))
        painter.setBrush(QBrush(QColor(246, 247, 251, 238)))
        painter.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 14, 14)
        painter.end()

    def enable_blur(self):
        """Optional: enable Windows blur / acrylic behind the window (best on Win10/11)."""
        try:
            hwnd = int(self.winId())

            class ACCENTPOLICY(ctypes.Structure):
                _fields_ = [
                    ("AccentState", ctypes.c_int),
                    ("AccentFlags", ctypes.c_int),
                    ("GradientColor", ctypes.c_int),
                    ("AnimationId", ctypes.c_int)
                ]

            class WINCOMPATTRDATA(ctypes.Structure):
                _fields_ = [
                    ("Attribute", ctypes.c_int),
                    ("Data", ctypes.POINTER(ACCENTPOLICY)),
                    ("SizeOfData", ctypes.c_size_t)
                ]

            accent = ACCENTPOLICY()
            accent.AccentState = 3  # ACCENT_ENABLE_BLURBEHIND

            data = WINCOMPATTRDATA()
            data.Attribute = 19  # WCA_ACCENT_POLICY
            data.Data = ctypes.pointer(accent)
            data.SizeOfData = ctypes.sizeof(accent)

            ctypes.windll.user32.SetWindowCompositionAttribute(hwnd, ctypes.byref(data))
        except Exception as e:
            log.warning("Blur not applied: %s", e)

    def _populate_monitors(self):
        self.monitor_box.clear()
        with getattr(mss, "MSS", mss.mss)() as sct:  # mss >= 10 deprecates mss.mss
            # sct.monitors[0] is the virtual screen (all combined)
            # sct.monitors[1..n] are the individual physical monitors
            for i, m in enumerate(sct.monitors[1:], start=1):
                self._monitor_sizes.append((m["width"], m["height"]))
                self.monitor_box.addItem(
                    f"Pantalla {i}  ({m['width']}x{m['height']})"
                )

    # Black bars (letterbox / pillarbox)

    def _current_monitor_size(self):
        idx = self.monitor_box.currentIndex()
        if 0 <= idx < len(self._monitor_sizes):
            return self._monitor_sizes[idx]
        return 1920, 1080

    def current_letterbox_fracs(self):
        """Effective bar fractions on the selected display (after the safety clamp).
        In auto mode this is the crop currently detected by the running capture thread."""
        if self.letterbox_cfg["mode"] == letterbox.MODE_AUTO:
            applied = self.controller.applied_letterbox_fracs()
            return applied if applied is not None else (0.0, 0.0, 0.0, 0.0)
        w, h = self._current_monitor_size()
        crop = letterbox.crop_px(letterbox.resolve_fracs(self.letterbox_cfg, w, h), w, h)
        return letterbox.crop_fracs(crop, w, h)

    def _sync_letterbox_combo(self):
        mode = self.letterbox_cfg["mode"]
        idx = LETTERBOX_MODES.index(mode) if mode in LETTERBOX_MODES else 0
        self.letterbox_box.blockSignals(True)
        self.letterbox_box.setCurrentIndex(idx)
        self.letterbox_box.blockSignals(False)

    def _update_letterbox_label(self, *_):
        # While running, the capture thread reports the crop actually applied (on_crop_message)
        if self._running:
            return
        self.letterbox_label.setText(
            letterbox.describe(self.current_letterbox_fracs(), self.letterbox_cfg["mode"], detecting=False)
        )

    def _on_letterbox_activated(self, index):
        self.choose_letterbox_mode(LETTERBOX_MODES[index])

    def choose_letterbox_mode(self, mode):
        """Select a black-bar mode (combo or tray). "custom" opens the editor dialog."""
        cfg = dict(self.letterbox_cfg)
        if mode == letterbox.MODE_CUSTOM:
            dlg = LetterboxDialog(self.current_letterbox_fracs(), self)
            if dlg.exec() != QDialog.DialogCode.Accepted:
                self._sync_letterbox_combo()
                self.letterbox_changed.emit()  # revert tray check marks too
                return
            cfg = dlg.get_config()
        else:
            cfg["mode"] = mode
        self._apply_letterbox(cfg)

    def _apply_letterbox(self, cfg):
        self.letterbox_cfg = letterbox.normalize_config(cfg)
        self.controller.set_letterbox(self.letterbox_cfg)
        try:
            save_letterbox(self.letterbox_cfg)
        except Exception as e:
            log.warning("Could not save letterbox: %s", e)
        self._sync_letterbox_combo()
        self._update_letterbox_label()
        self.letterbox_changed.emit()

    def _on_capture_activated(self, index):
        mode = CAPTURE_MODES[index]
        self._capture_mode = mode
        self.controller.set_capture(mode)
        try:
            save_capture(mode)
        except Exception as e:
            log.warning("Could not save capture mode: %s", e)

    def _fill_effect_box(self):
        """Music effects or Christmas scenes, depending on the mode."""
        festive = self.controller.mode == MODE_XMAS
        if self._effect_list_mode == festive:
            return
        self._effect_list_mode = festive
        self.effect_box.clear()
        if festive:
            self.effect_box.addItems([label for label, _ in SCENES])
            self.effect_box.setCurrentIndex(SCENE_KEYS.index(self.controller.xmas_scene))
            self.effect_box.setToolTip(self._xmas_tooltip)
        else:
            self.effect_box.addItems([label for label, _ in EFFECTS])
            self.effect_box.setCurrentIndex(EFFECT_KEYS.index(self.controller.music_effect))
            self.effect_box.setToolTip(self._music_tooltip)

    def _sync_smoothing_enabled(self):
        """Soft, music and Christmas modes have their own motion; effects/scenes and
        palettes only apply where they are used."""
        mode = self.controller.mode
        self.smoothing_box.setEnabled(mode == MODE_VIDEO)
        self._fill_effect_box()
        self.effect_box.setEnabled(mode in (MODE_MUSIC, MODE_XMAS))
        self.palette_box.setEnabled(mode == MODE_MUSIC)
        self.color_box.setEnabled(mode != MODE_XMAS)
        self.response_box.setEnabled(mode in (MODE_VIDEO, MODE_SOFT))
        self.hold_checkbox.setEnabled(mode == MODE_VIDEO)

    def _on_effect_activated(self, index):
        if self.controller.mode == MODE_XMAS:
            key, value = "xmas_scene", SCENE_KEYS[index]
            self.controller.set_xmas_scene(value)
        else:
            key, value = "music_effect", EFFECT_KEYS[index]
            self.controller.set_music_effect(value)
        try:
            save_tuning_key(key, value)
        except Exception as e:
            log.warning("Could not save %s: %s", key, e)

    def _on_palette_activated(self, index):
        palette = PALETTE_KEYS[index]
        self.controller.set_music_palette(palette)
        try:
            save_tuning_key("music_palette", palette)
        except Exception as e:
            log.warning("Could not save music palette: %s", e)

    def _on_mode_activated(self, index):
        mode = MODE_KEYS[index]
        self.controller.set_mode(mode)
        self._sync_smoothing_enabled()
        self._update_brightness_labels()
        try:
            save_mode(mode)
        except Exception as e:
            log.warning("Could not save mode: %s", e)

    def _brightness_slider(self, text, maximum, value, grid, row, tooltip, minimum=0):
        label = QLabel(text)
        label.setStyleSheet("font-weight: bold;")
        slider = QSlider(Qt.Orientation.Horizontal)
        slider.setRange(int(minimum), int(maximum))
        slider.setSingleStep(1)
        slider.setPageStep(5)
        slider.setValue(round(value))
        slider.setToolTip(tooltip)
        label.setToolTip(tooltip)
        shown = QLabel()
        shown.setMinimumWidth(40)
        shown.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        slider.valueChanged.connect(self._on_brightness_changed)
        grid.addWidget(label, row, 0)
        grid.addWidget(slider, row, 1)
        grid.addWidget(shown, row, 2)
        return slider, shown

    def _update_brightness_labels(self):
        self.min_value.setText(f"{self.min_slider.value()} %")
        self.boost_value.setText(f"{self.boost_slider.value()}")
        self.max_value.setText(f"{self.max_slider.value()} %")
        # They act on the screen colors: no effect in the music and Christmas modes
        screen = self.controller.mode in (MODE_VIDEO, MODE_SOFT)
        for w in (self.min_slider, self.boost_slider, self.whites_checkbox):
            w.setEnabled(screen)

    def _on_brightness_changed(self, _value):
        # Applied at once (the senders read it every frame), saved shortly after dragging stops
        self.controller.set_brightness_controls(self.min_slider.value(), self.boost_slider.value(),
                                                self.max_slider.value())
        self._update_brightness_labels()
        self._save_light_timer.start(400)

    def _save_brightness_controls(self):
        try:
            save_tuning_key("min_brightness", float(self.min_slider.value()))
            save_tuning_key("dark_boost", float(self.boost_slider.value()))
            save_tuning_key("max_brightness", float(self.max_slider.value()))
        except Exception as e:
            log.warning("Could not save brightness controls: %s", e)

    def _on_on_stop_activated(self, index):
        choice = ON_STOP_KEYS[index]
        self.controller.set_on_stop(choice)
        try:
            save_tuning_key("on_stop", choice)
        except Exception as e:
            log.warning("Could not save on_stop: %s", e)

    def _on_whites_toggled(self, checked):
        self.controller.set_natural_whites(checked)
        try:
            save_tuning_key("natural_whites", bool(checked))
        except Exception as e:
            log.warning("Could not save natural_whites: %s", e)

    def _on_response_activated(self, index):
        response = RESPONSE_KEYS[index]
        self.controller.set_response(response)
        try:
            save_tuning_key("response", response)
        except Exception as e:
            log.warning("Could not save response: %s", e)

    def _on_color_activated(self, index):
        weighting = COLOR_KEYS[index]
        self.controller.set_color_weighting(weighting)
        try:
            save_tuning_key("color_weighting", weighting)
        except Exception as e:
            log.warning("Could not save color weighting: %s", e)

    def _on_hold_toggled(self, checked):
        self.controller.set_hold_flashes(checked)
        try:
            save_tuning_key("hold_flashes", bool(checked))
        except Exception as e:
            log.warning("Could not save hold_flashes: %s", e)

    def _on_smoothing_activated(self, index):
        level = SMOOTHING_MODES[index]
        self.controller.set_smoothing(level)
        try:
            save_smoothing(level)
        except Exception as e:
            log.warning("Could not save smoothing: %s", e)

    def add_row(self, ip="", type_name="Generic", mappings=None, edge="all", mac=""):
        row = DeviceRow(ip, type_name, mappings, edge, mac=mac)
        row.delete_btn.clicked.connect(lambda _, r=row: self.remove_row(r))
        self.rows.addWidget(row)

    def remove_row(self, row):
        row.setParent(None)

    def open_credentials(self):
        dlg = CredentialsDialog(self)
        dlg.exec()

    def save_and_start(self):
        if not ensure_credentials(self):
            QMessageBox.warning(self, "Falta la cuenta Tapo", "Primero cargá el correo y la contraseña de tu cuenta Tapo.")
            return

        data = []
        for i in range(self.rows.count()):
            widget = self.rows.itemAt(i).widget()
            if isinstance(widget, DeviceRow):
                d = widget.get_data()
                if d["ip"]:
                    data.append(d)
        # Keep MACs learned while running (the rows only know the ones picked with Find)
        known = {d["ip"]: d["mac"] for d in load_config()[0] if d.get("mac")}
        for d in data:
            if not d.get("mac") and known.get(d["ip"]):
                d["mac"] = known[d["ip"]]

        monitor_index = self.monitor_box.currentIndex()
        save_config(data, monitor_index, self.stats_checkbox.isChecked(), self.letterbox_cfg, self._capture_mode)
        self.controller.start(data, monitor_index)

    def quit_app(self):
        quit_after_shutdown(self.controller)

    def closeEvent(self, event):
        event.ignore()
        self.hide()

    # Controller signal handlers

    def on_device_moved(self, mac, ip):
        for i in range(self.rows.count()):
            widget = self.rows.itemAt(i).widget()
            if isinstance(widget, DeviceRow) and widget.mac == mac:
                widget.set_found_address(ip)

    def on_status_message(self, msg: str, is_error: bool):
        if is_error:
            self.status_label.setText("Estado: error")
        else:
            # For non-error messages we keep it short; detailed text shows in popups
            self.status_label.setText("Estado: " + msg.split("\n")[0])
        if is_error:
            QMessageBox.warning(self, "TapsyncSHP", msg)

    def _running_status(self):
        if self._capture_desc:
            return f"{RUNNING_STATUS} ({self._capture_desc})"
        return RUNNING_STATUS

    def on_started(self):
        self._running = True
        self.stop_btn.setEnabled(True)
        self._capture_desc = ""
        self.status_label.setText(self._running_status())

    def on_stopped(self):
        self._running = False
        self.stop_btn.setEnabled(False)
        self.on_health_message("", False)
        self._capture_desc = ""
        if self.status_label.text().startswith(RUNNING_STATUS):
            self.status_label.setText("Estado: detenida")
        self.stats_label.setText("")
        self._update_letterbox_label()

    def on_capture_message(self, desc: str):
        self._capture_desc = desc
        if self._running and desc:
            self.status_label.setText(self._running_status())

    def on_crop_message(self, text: str):
        if self._running:
            self.letterbox_label.setText(text)

    def on_health_message(self, text: str, alert: bool):
        if text and not self._running:
            return      # late news from a sync that has just been stopped
        self.health_label.setText(text)
        self.health_label.setStyleSheet("color: #b91c1c; font-weight: bold;" if alert else "opacity: 0.9;")
        self.health_label.setVisible(bool(text))

    def on_stats_message(self, line: str):
        if self.stats_checkbox.isChecked():
            self.stats_label.setText(line)

    def on_show_stats_toggled(self, checked: bool):
        self.stats_label.setVisible(checked)
        self.controller.print_stats = checked
        try:
            save_show_stats(checked)
        except Exception as e:
            log.warning("Could not save show_stats: %s", e)


# -----------------------------
# System Tray Icon
# -----------------------------

def open_support_page():
    """Open the project's "Support the project" section (donation links) in the browser."""
    QDesktopServices.openUrl(QUrl(SUPPORT_URL))


class TrayIcon(QSystemTrayIcon):
    def __init__(self, controller: AmbilightController, window: MainWindow, app_icon: QIcon | None):
        if app_icon is not None:
            super().__init__(app_icon)
        else:
            icon = window.style().standardIcon(QStyle.StandardPixmap.SP_ComputerIcon)
            super().__init__(icon)

        self.controller = controller
        self.window = window

        menu = QMenu()

        menu.addAction("Abrir la ventana", self.open_window)
        menu.addAction("Cuenta Tapo", self.open_credentials)
        menu.addAction("Iniciar", self.start_tapsyncshp)
        menu.addAction("Detener", self.stop_tapsyncshp)
        menu.addSeparator()

        bars_menu = menu.addMenu("Barras negras")
        self._letterbox_group = QActionGroup(bars_menu)
        self._letterbox_group.setExclusive(True)
        self._letterbox_actions = {}
        for label, mode in LETTERBOX_OPTIONS:
            action = bars_menu.addAction(label)
            action.setCheckable(True)
            self._letterbox_group.addAction(action)
            action.triggered.connect(lambda _, m=mode: self.window.choose_letterbox_mode(m))
            self._letterbox_actions[mode] = action
        self.window.letterbox_changed.connect(self._sync_letterbox_actions)
        self._sync_letterbox_actions()

        menu.addSeparator()
        menu.addAction("Apoyar TapsyncSHP \u2665", open_support_page)
        menu.addAction("Salir", self.quit_app)

        self._menu = menu  # keep the menu (and its submenu) alive
        self.setContextMenu(menu)
        self.setToolTip("TapsyncSHP")

        self.activated.connect(self.on_activated)

        # Listen to controller for notifications
        self.controller.status_message.connect(self.on_status_message)

        self.show()

    def _sync_letterbox_actions(self):
        action = self._letterbox_actions.get(self.window.letterbox_cfg["mode"])
        if action is not None:
            action.setChecked(True)

    def open_window(self):
        self.window.showNormal()
        self.window.raise_()
        self.window.activateWindow()

    def open_credentials(self):
        dlg = CredentialsDialog(self.window)
        dlg.exec()

    def start_tapsyncshp(self):
        if not ensure_credentials(self.window):
            QMessageBox.warning(self.window, "Falta la cuenta Tapo", "Primero cargá el correo y la contraseña de tu cuenta Tapo.")
            return

        config, monitor_index = load_config()
        if not config:
            QMessageBox.information(self.window, "No hay luces", "Todavía no hay luces cargadas. Agregá una en la ventana.")
            self.open_window()
            return

        self.controller.start(config, monitor_index)

    def start_with_windows(self):
        """Sync what is saved, from the tray; the window only opens if something is missing."""
        config, monitor_index = load_config()
        if config and credentials_exist():
            self.controller.start(config, monitor_index, patient=True)
        else:
            self.open_window()

    def stop_tapsyncshp(self):
        self.controller.stop()

    def quit_app(self):
        quit_after_shutdown(self.controller)

    def on_activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self.open_window()

    def on_status_message(self, msg: str, is_error: bool):
        icon = QSystemTrayIcon.MessageIcon.Critical if is_error else QSystemTrayIcon.MessageIcon.Information
        self.showMessage("TapsyncSHP", msg, icon, 5000)


QUIT_MAX_WAIT_S = 6.0  # extra time Quit gives the worker to turn devices off
STARTUP_FLAG = "--startup"  # the installer's "start with Windows" shortcut passes it


def quit_after_shutdown(controller):
    """Stop the controller and quit once its worker is done (bounded), without freezing the GUI."""
    QApplication.instance().setProperty("quitting", True)
    controller.stop(join=True)
    deadline = time.monotonic() + QUIT_MAX_WAIT_S

    def check():
        if controller.is_busy() and time.monotonic() < deadline:
            QTimer.singleShot(100, check)
        else:
            QApplication.quit()

    check()


# -----------------------------
# Entry + Icon Loader
# -----------------------------

def _asset_base():
    """Return the base directory for bundled assets (handles PyInstaller frozen exe)."""
    if getattr(sys, "frozen", False):
        return sys._MEIPASS
    return os.path.dirname(os.path.abspath(__file__))


def load_app_icon():
    """
    Load assets/icon.ico relative to this file, if it exists.
    Returns QIcon or None.
    """
    try:
        icon_path = os.path.join(_asset_base(), "assets", "icon.ico")
        if os.path.exists(icon_path):
            return QIcon(icon_path)
    except Exception as e:
        log.debug("App icon not loaded: %s", e)
    return None


def translate_qt(app):
    """Qt's own texts (the Yes / No buttons of the questions) in Spanish too."""
    translator = QTranslator(app)
    if translator.load("qtbase_es", QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)):
        app.installTranslator(translator)
    else:
        log.debug("Qt's Spanish translation was not found")


def main():
    app = QApplication(sys.argv)
    translate_qt(app)
    startup = STARTUP_FLAG in sys.argv[1:]

    app_icon = load_app_icon()
    if app_icon is not None:
        app.setWindowIcon(app_icon)

    # Before opening the log: two copies must not write to the same file
    only = instance.SingleInstance()
    verdict = only.claim(show=not startup)
    if verdict == instance.NO_ANSWER and not startup:
        QMessageBox.warning(None, "TapsyncSHP", "TapsyncSHP ya está abierta pero no responde.\n\n"
                            "Cerrala desde el Administrador de tareas y volvé a abrirla.")
    if verdict != instance.FIRST:
        sys.exit(0)

    setup_logging()
    # It lives in the tray: closing an error box while the window is hidden must not end it
    app.setQuitOnLastWindowClosed(False)

    controller = AmbilightController()
    window = MainWindow(controller, app_icon)
    tray = TrayIcon(controller, window, app_icon)
    only.show_requested.connect(tray.open_window)

    if startup:
        tray.start_with_windows()
    else:
        window.show()
    sys.exit(app.exec())
