"""
Zone-mapping UI: which strip segments follow which part of the screen.
"""

import asyncio
import threading

from PyQt6.QtCore import QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QBrush, QColor, QPainter, QPen
from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)
from tapo import ApiClient
from tapo.requests import (
    SegmentEffect,
)

from color import (
    COLUMN_COUNT,
    COLUMN_EDGES,
)
from engine import SEGMENT_EFFECT_NONE
from settings import (
    BORDER_EDGES,
    EDGES,
    _clean_mappings,
    get_credentials,
    load_zone_profiles,
    log,
    save_zone_profiles,
)

# -----------------------------
# Zone Mapping UI
# -----------------------------

EDGE_LABELS = {"bottom": "Bottom", "top": "Top", "left": "Left", "right": "Right",
               "center": "H Center", "vcenter": "V Center",
               **{e: f"Col {i}" for i, e in enumerate(COLUMN_EDGES, 1)}}
EDGE_RGB = {
    "bottom": (80, 140, 255),
    "top": (255, 130, 80),
    "left": (255, 220, 80),
    "right": (80, 220, 130),
    "center": (190, 110, 255),
    "vcenter": (255, 100, 180),
}
# HSV approximations for device preview (hue, sat, val)
EDGE_HSV = {"bottom": (220, 80, 80), "top": (25, 80, 80), "left": (50, 80, 80), "right": (150, 80, 80),
            "center": (275, 70, 80), "vcenter": (330, 65, 85)}
# Columns: a rainbow from red (col 1, left) to violet (col 12, right)
for _i, _e in enumerate(COLUMN_EDGES):
    _hue = round(_i * 300 / max(1, COLUMN_COUNT - 1))
    _c = QColor.fromHsv(_hue % 360, 150, 235)
    EDGE_RGB[_e] = (_c.red(), _c.green(), _c.blue())
    EDGE_HSV[_e] = (_hue % 360, 85, 80)
HORIZONTAL_EDGES = ("top", "bottom", "center")


def zigzag_columns(segments, n_columns=COLUMN_COUNT, first_down=True, from_right=False):
    """Split consecutive strip segments into n_columns equal runs, left to right
    (right to left when from_right: the strip starts at the right of the screen).

    The strip runs down its first column, turns, runs up the next one and so on; returns
    (edge, segment list, reverse) per column. "reverse" = the run goes bottom -> top.
    Leftover segments (when the count does not divide evenly) go to the first columns.
    """
    segments = sorted(segments)
    n = len(segments)
    n_columns = min(n_columns, n)
    out = []
    pos = 0
    for i in range(n_columns):
        size = n // n_columns + (1 if i < n % n_columns else 0)
        run = segments[pos:pos + size]
        pos += size
        going_down = (i % 2 == 0) == first_down
        edge = COLUMN_EDGES[-1 - i] if from_right else COLUMN_EDGES[i]
        out.append((edge, run, not going_down))
    return out


class StripSelectWidget(QWidget):
    """Clickable visual strip. Click/drag to select ranges, click assigned to deselect."""

    selectionChanged = pyqtSignal()  # emitted when selection or assignments change

    def __init__(self, total=50, parent=None):
        super().__init__(parent)
        self._total = total
        self._assignments = {}  # seg_index -> edge name
        self._selected = set()  # currently selected segment indices
        self._drag_mode = None  # "select" or "deselect"
        self._hover = -1
        self.setMinimumHeight(56)
        self.setFixedHeight(56)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def set_assignments(self, assignments):
        self._assignments = dict(assignments)
        self.update()

    def get_selected(self):
        return sorted(self._selected)

    def clear_selection(self):
        self._selected.clear()
        self.update()

    def _seg_at(self, x):
        margin = 4
        seg_w = (self.width() - 2 * margin) / self._total
        idx = int((x - margin) / seg_w)
        return max(0, min(self._total - 1, idx))

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        margin = 4
        bar_w = self.width() - 2 * margin
        bar_h = self.height() - 16
        seg_w = bar_w / self._total

        for i in range(self._total):
            x = margin + i * seg_w
            edge = self._assignments.get(i)
            in_sel = i in self._selected

            if in_sel:
                color = QColor(220, 230, 255)
                pen = QPen(QColor(255, 255, 255, 230), 1.5)
            elif edge:
                r, g, b = EDGE_RGB.get(edge, (80, 80, 80))
                color = QColor(r, g, b)
                pen = QPen(QColor(0, 0, 0, 50), 0.5)
            else:
                color = QColor(45, 50, 65)
                pen = QPen(QColor(0, 0, 0, 30), 0.5)

            if i == self._hover and not in_sel:
                color = color.lighter(130)

            p.setPen(pen)
            p.setBrush(QBrush(color))
            p.drawRoundedRect(QRectF(x, 4, seg_w - 1, bar_h), 2, 2)

        # Hover index label
        if 0 <= self._hover < self._total:
            p.setPen(QColor(200, 200, 255, 180))
            font = p.font()
            font.setPointSize(7)
            p.setFont(font)
            hx = margin + self._hover * seg_w
            edge = self._assignments.get(self._hover)
            label = f"{self._hover}"
            if edge:
                label += f" ({EDGE_LABELS.get(edge, edge)})"
            p.drawText(int(hx), int(4 + bar_h + 11), label)

        p.end()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            seg = self._seg_at(event.position().x())
            if seg in self._selected:
                self._drag_mode = "deselect"
                self._selected.discard(seg)
            else:
                self._drag_mode = "select"
                self._selected.add(seg)
            self.update()
            self.selectionChanged.emit()

    def mouseMoveEvent(self, event):
        seg = self._seg_at(event.position().x())
        self._hover = seg
        if event.buttons() & Qt.MouseButton.LeftButton and self._drag_mode:
            if self._drag_mode == "select":
                self._selected.add(seg)
            else:
                self._selected.discard(seg)
            self.selectionChanged.emit()
        self.update()

    def mouseReleaseEvent(self, event):
        self._drag_mode = None

    def leaveEvent(self, event):
        self._hover = -1
        self.update()


class MonitorPreviewWidget(QWidget):
    """Shows monitor outline with assigned segments on edges."""

    def __init__(self, total=50, parent=None):
        super().__init__(parent)
        self._total = total
        self._assignments = {}
        self._bars = (0.0, 0.0, 0.0, 0.0)  # black-bar fractions (top, bottom, left, right)
        self.setMinimumSize(280, 170)
        self.setFixedHeight(170)

    def set_assignments(self, assignments):
        self._assignments = dict(assignments)
        self.update()

    def set_bars(self, fracs):
        fracs = tuple(fracs)
        if fracs != self._bars:
            self._bars = fracs
            self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        margin = 28
        strip_t = 8
        mon = QRectF(margin, margin, self.width() - 2 * margin, self.height() - 2 * margin)

        # Monitor
        p.setPen(QPen(QColor(200, 200, 255, 100), 1))
        p.setBrush(QBrush(QColor(20, 24, 40, 80)))
        p.drawRoundedRect(mon, 6, 6)

        # Black bars (cropped away) and the active region the borders are sampled from
        top, bottom, left, right = self._bars
        active = QRectF(
            mon.left() + left * mon.width(), mon.top() + top * mon.height(),
            mon.width() * (1 - left - right), mon.height() * (1 - top - bottom),
        )
        if any(self._bars):
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(QColor(0, 0, 0, 170)))
            for rect in (
                QRectF(mon.left(), mon.top(), mon.width(), active.top() - mon.top()),
                QRectF(mon.left(), active.bottom(), mon.width(), mon.bottom() - active.bottom()),
                QRectF(mon.left(), active.top(), active.left() - mon.left(), active.height()),
                QRectF(active.right(), active.top(), mon.right() - active.right(), active.height()),
            ):
                if rect.width() > 0 and rect.height() > 0:
                    p.drawRect(rect)
            p.setPen(QPen(QColor(200, 200, 255, 120), 1, Qt.PenStyle.DashLine))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRect(active)

        p.setPen(QColor(200, 200, 255, 50))
        font = p.font()
        font.setPointSize(8)
        p.setFont(font)
        p.drawText(active.adjusted(0, 0, 0, -active.height() / 2 - 8), Qt.AlignmentFlag.AlignCenter, "Screen")

        # Group segments by edge and find contiguous runs
        edge_segs = {e: [] for e in EDGES}
        for s, e in sorted(self._assignments.items()):
            edge_segs[e].append(s)

        for edge, segs in edge_segs.items():
            if not segs:
                continue
            r, g, b = EDGE_RGB.get(edge, (80, 80, 80))
            color = QColor(r, g, b)
            total_on_edge = len(segs)

            for idx, _ in enumerate(segs):
                f0 = idx / total_on_edge
                f1 = (idx + 1) / total_on_edge
                p.setPen(QPen(QColor(0, 0, 0, 40), 0.5))
                p.setBrush(QBrush(color.lighter(100 + (idx % 2) * 12)))

                if edge == "bottom":
                    p.drawRect(QRectF(mon.left() + f0 * mon.width(), mon.bottom(), (f1 - f0) * mon.width(), strip_t))
                elif edge == "top":
                    p.drawRect(QRectF(mon.left() + f0 * mon.width(), mon.top() - strip_t, (f1 - f0) * mon.width(), strip_t))
                elif edge == "right":
                    p.drawRect(QRectF(mon.right(), mon.top() + f0 * mon.height(), strip_t, (f1 - f0) * mon.height()))
                elif edge == "left":
                    p.drawRect(QRectF(mon.left() - strip_t, mon.top() + f0 * mon.height(), strip_t, (f1 - f0) * mon.height()))
                elif edge == "center":
                    p.drawRect(QRectF(active.left() + f0 * active.width(), active.center().y() - strip_t / 2,
                                      (f1 - f0) * active.width(), strip_t))
                elif edge == "vcenter":
                    p.drawRect(QRectF(active.center().x() - strip_t / 2, active.top() + f0 * active.height(),
                                      strip_t, (f1 - f0) * active.height()))
                elif edge in COLUMN_EDGES:
                    # Middle of the column's band; drawn top (first segment) -> bottom
                    col_x = active.left() + (COLUMN_EDGES.index(edge) + 0.5) / COLUMN_COUNT * active.width()
                    col_w = min(strip_t, active.width() / COLUMN_COUNT * 0.6)
                    p.drawRect(QRectF(col_x - col_w / 2, active.top() + f0 * active.height(),
                                      col_w, (f1 - f0) * active.height()))

        # Edge labels
        p.setPen(QColor(200, 200, 255, 120))
        font.setPointSize(7)
        p.setFont(font)
        cx, cy = int(mon.center().x()), int(mon.center().y())
        p.drawText(cx - 16, int(mon.top() - strip_t - 2), "Top")
        p.drawText(cx - 16, int(mon.bottom() + strip_t + 12), "Bottom")
        p.drawText(int(mon.left() - strip_t - 20), cy + 4, "Left")
        p.drawText(int(mon.right() + strip_t + 3), cy + 4, "Right")

        p.end()


class ZoneMappingDialog(QDialog):
    """Interactive dialog: click segments on a visual strip, light them up IRL,
    then assign the selection to a screen edge."""

    def __init__(self, ip, device_type, mappings=None, total_segments=50, parent=None, letterbox_fracs=None):
        super().__init__(parent)
        self.setWindowTitle("Map Strip Zones")
        self.setMinimumWidth(520)
        self._total = total_segments
        self._device_type = device_type
        self._assignments = {}  # seg_index -> edge
        self._directions = {}  # (edge, start_seg) → bool (True = reversed)
        self._load_mappings(mappings)

        # Background event loop for device commands
        self._loop = asyncio.new_event_loop()
        self._loop_thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._loop_thread.start()
        self._dev = None

        # --- UI ---
        layout = QVBoxLayout()

        self._status = QLabel("Connecting to device for live preview...")
        self._status.setStyleSheet("opacity: 0.7;")
        layout.addWidget(self._status)

        # Saved mapping profiles
        profile_row = QHBoxLayout()
        profile_row.addWidget(QLabel("Profile:"))
        self._profile_box = QComboBox()
        self._profile_box.setMinimumWidth(180)
        self._profile_box.setToolTip("Pick a saved profile to load its mapping")
        self._profile_box.activated.connect(self._on_profile_chosen)
        profile_row.addWidget(self._profile_box, 1)
        save_prof_btn = QPushButton("Save as…")
        save_prof_btn.setToolTip("Save the current mapping as a named profile")
        save_prof_btn.clicked.connect(self._save_profile)
        profile_row.addWidget(save_prof_btn)
        self._del_prof_btn = QPushButton("Delete")
        self._del_prof_btn.setToolTip("Delete the selected profile")
        self._del_prof_btn.clicked.connect(self._delete_profile)
        profile_row.addWidget(self._del_prof_btn)
        layout.addLayout(profile_row)
        self._reload_profiles()

        self._monitor = MonitorPreviewWidget(total_segments)
        if callable(letterbox_fracs):
            # Follow the crop in effect (auto detection changes it while TapsyncSHP runs)
            self._monitor.set_bars(letterbox_fracs())
            self._bars_timer = QTimer(self)
            self._bars_timer.timeout.connect(lambda: self._monitor.set_bars(letterbox_fracs()))
            self._bars_timer.start(500)
        elif letterbox_fracs:
            self._monitor.set_bars(letterbox_fracs)
        layout.addWidget(self._monitor)

        strip_label = QLabel("Click & drag to select segments (they light up on the real strip). "
                             "H Center / V Center = a horizontal / vertical line through the middle "
                             "of the screen:")
        strip_label.setWordWrap(True)
        layout.addWidget(strip_label)

        self._strip = StripSelectWidget(total_segments)
        self._strip.set_assignments(self._assignments)
        self._strip.selectionChanged.connect(self._on_selection_changed)
        layout.addWidget(self._strip)

        # Assign buttons
        edge_row = QHBoxLayout()
        edge_row.addWidget(QLabel("Assign to:"))
        for edge in BORDER_EDGES:
            btn = QPushButton(EDGE_LABELS[edge])
            r, g, b = EDGE_RGB[edge]
            btn.setStyleSheet(f"background-color: rgba({r},{g},{b},200); color: white; font-weight: bold;")
            btn.clicked.connect(lambda _, e=edge: self._assign_edge(e))
            edge_row.addWidget(btn)
        clear_btn = QPushButton("Clear")
        clear_btn.clicked.connect(self._clear_selected)
        edge_row.addWidget(clear_btn)
        layout.addLayout(edge_row)

        # Vertical columns (strip zigzagging down and up a wall)
        col_row = QHBoxLayout()
        col_row.addWidget(QLabel(f"{COLUMN_COUNT} columns:"))
        self._col_box = QComboBox()
        for i, edge in enumerate(COLUMN_EDGES):
            self._col_box.addItem(EDGE_LABELS[edge], edge)
            self._col_box.setItemData(i, QColor(*EDGE_RGB[edge]), Qt.ItemDataRole.DecorationRole)
        self._col_box.setToolTip(f"Column 1 = left of the screen, {COLUMN_COUNT} = right")
        col_row.addWidget(self._col_box)
        col_assign_btn = QPushButton("Assign")
        col_assign_btn.setToolTip("Assign the selected segments to this column")
        col_assign_btn.clicked.connect(lambda: self._assign_edge(self._col_box.currentData()))
        col_row.addWidget(col_assign_btn)
        col_row.addSpacing(12)
        zig_btn = QPushButton(f"Zigzag ×{COLUMN_COUNT}")
        zig_btn.setToolTip(f"Split the selected segments (or the whole strip) into {COLUMN_COUNT} equal "
                           "columns, left to right, alternating down / up")
        zig_btn.clicked.connect(self._zigzag)
        col_row.addWidget(zig_btn)
        self._zig_side = QComboBox()
        self._zig_side.addItems(["starts right", "starts left"])
        self._zig_side.setToolTip("Side of the screen where the strip (its first segment) starts")
        col_row.addWidget(self._zig_side)
        self._zig_dir = QComboBox()
        self._zig_dir.addItems(["1st goes ↓", "1st goes ↑"])
        self._zig_dir.setToolTip("Direction of the strip in its first column (from its first segment)")
        col_row.addWidget(self._zig_dir)
        mirror_btn = QPushButton("⇆ Mirror")
        mirror_btn.setToolTip(f"Swap the column order of the current mapping: Col 1 ↔ Col {COLUMN_COUNT}, "
                              f"Col 2 ↔ Col {COLUMN_COUNT - 1}…")
        mirror_btn.clicked.connect(self._mirror_columns)
        col_row.addWidget(mirror_btn)
        col_row.addStretch(1)
        layout.addLayout(col_row)

        # Mapped groups (edge, range, direction + Flip), compact and scrollable so the
        # buttons below never get pushed off the window however many groups there are
        self._groups_widget = QWidget()
        self._groups_grid = QGridLayout(self._groups_widget)
        self._groups_grid.setContentsMargins(4, 2, 4, 2)
        self._groups_grid.setHorizontalSpacing(6)
        self._groups_grid.setVerticalSpacing(2)
        self._groups_scroll = QScrollArea()
        self._groups_scroll.setWidgetResizable(True)
        self._groups_scroll.setFrameShape(QFrame.Shape.StyledPanel)
        self._groups_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._groups_scroll.setWidget(self._groups_widget)
        layout.addWidget(self._groups_scroll)

        view_btn = QPushButton("View All Mappings on Strip")
        view_btn.clicked.connect(self._preview_all)
        layout.addWidget(view_btn)

        # Global reverse toggle
        rev_all_btn = QPushButton("Reverse Entire Strip Direction")
        rev_all_btn.clicked.connect(self._reverse_all)
        layout.addWidget(rev_all_btn)

        btns = QHBoxLayout()
        ok_btn = QPushButton("Save")
        ok_btn.setDefault(True)
        ok_btn.setToolTip("Keep this mapping for the device (then Save && Start in the main window)")
        ok_btn.clicked.connect(self.accept)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        btns.addWidget(ok_btn)
        btns.addWidget(cancel_btn)
        layout.addLayout(btns)

        self.setLayout(layout)
        self._refresh_ui()

        # Connect to device
        self._connect_device(ip, device_type)

    def _load_mappings(self, mappings):
        self._assignments.clear()
        self._directions.clear()
        for m in (mappings or []):
            for s in range(m.get("start", 0), m.get("end", 0) + 1):
                if 0 <= s < self._total:
                    self._assignments[s] = m.get("edge", "bottom")
            if m.get("reverse"):
                self._directions[(m["edge"], m["start"])] = True

    # --- profiles ---

    def _reload_profiles(self, select=None):
        self._profiles = load_zone_profiles()
        box = self._profile_box
        box.blockSignals(True)
        box.clear()
        box.addItem("— choose a profile —")
        for name in sorted(self._profiles, key=str.lower):
            prof_type = self._profiles[name]["type"]
            box.addItem(name if not prof_type or prof_type == self._device_type else f"{name} ({prof_type})",
                        name)
        idx = box.findData(select) if select else -1
        box.setCurrentIndex(max(idx, 0))
        box.blockSignals(False)
        self._del_prof_btn.setEnabled(bool(self._profiles))

    def _selected_profile(self):
        return self._profile_box.currentData()

    def _on_profile_chosen(self, _index):
        name = self._selected_profile()
        prof = self._profiles.get(name) if name else None
        if not prof:
            return
        self._load_mappings(_clean_mappings(prof["mappings"], self._total))
        self._strip.set_assignments(self._assignments)
        self._strip.clear_selection()
        self._refresh_ui()
        self._preview_all()
        note = ""
        if prof["type"] and prof["type"] != self._device_type:
            note = f" (made for {prof['type']}, adjusted to {self._total} segments)"
        self._status.setText(f"Loaded profile \"{name}\"{note}.")

    def _save_profile(self):
        mappings = self.get_mappings()
        if not mappings:
            QMessageBox.information(self, "Save profile", "Map some segments first.")
            return
        name, ok = QInputDialog.getText(self, "Save profile", "Profile name:",
                                        text=self._selected_profile() or "")
        name = name.strip()
        if not ok or not name:
            return
        profiles = load_zone_profiles()
        if name in profiles and QMessageBox.question(
                self, "Save profile", f"Replace the profile \"{name}\"?") != QMessageBox.StandardButton.Yes:
            return
        profiles[name] = {"type": self._device_type, "mappings": mappings}
        try:
            save_zone_profiles(profiles)
        except OSError as e:
            QMessageBox.warning(self, "Save profile", f"Could not save the profile: {e}")
            return
        self._reload_profiles(select=name)
        self._status.setText(f"Profile \"{name}\" saved.")

    def _delete_profile(self):
        name = self._selected_profile()
        if not name:
            QMessageBox.information(self, "Delete profile", "Choose a profile in the list first.")
            return
        if QMessageBox.question(self, "Delete profile",
                                f"Delete the profile \"{name}\"?") != QMessageBox.StandardButton.Yes:
            return
        profiles = load_zone_profiles()
        profiles.pop(name, None)
        try:
            save_zone_profiles(profiles)
        except OSError as e:
            QMessageBox.warning(self, "Delete profile", f"Could not delete the profile: {e}")
            return
        self._reload_profiles()
        self._status.setText(f"Profile \"{name}\" deleted.")

    def _connect_device(self, ip, device_type):
        async def _do():
            email, password = get_credentials()
            client = ApiClient(email, password)
            if device_type == "L920":
                self._dev = await client.l920(ip)
            elif device_type == "L930":
                self._dev = await client.l930(ip)
            if self._dev:
                await self._dev.on()

        def _done(future):
            try:
                future.result()
                QTimer.singleShot(0, lambda: self._status.setText(
                    "Connected! Select segments and assign to edges."))
                QTimer.singleShot(0, self._all_off)
            except Exception as e:
                # e is unbound after the except block, so format the text now
                text = f"Live preview unavailable ({e}). You can still map visually."
                log.warning("Zone preview: could not connect %s: %s", ip, e)
                QTimer.singleShot(0, lambda: self._status.setText(text))

        f = asyncio.run_coroutine_threadsafe(_do(), self._loop)
        f.add_done_callback(_done)

    def _send_strip(self, states):
        """Send a full-strip segment effect (50 states, one per segment)."""
        if not self._dev:
            return
        NONE_TYPE = SEGMENT_EFFECT_NONE

        async def _send():
            seg_ends = list(range(self._total))
            effect = SegmentEffect(
                name="Preview", type=NONE_TYPE, is_custom=True,
                enabled=True, brightness=100, display_colors=states[:4],
            ).with_segments(seg_ends).with_states(states)
            await self._dev.set_segment_effect(effect)

        asyncio.run_coroutine_threadsafe(_send(), self._loop)

    def _all_off(self):
        """Turn all segments off."""
        self._send_strip([(0, 1, 1, 0)] * self._total)

    def _on_selection_changed(self):
        selected = self._strip.get_selected()
        if not self._dev:
            return
        if selected:
            self._preview_highlight(selected)
        else:
            self._all_off()

    def _preview_highlight(self, selected):
        """Light up selected segments white, everything else off."""
        sel_set = set(selected)
        states = []
        for i in range(self._total):
            if i in sel_set:
                states.append((0, 1, 100, 0))  # Bright white
            else:
                states.append((0, 1, 1, 0))  # Off
        self._send_strip(states)

    def _preview_all(self):
        """Show all assigned edges with their colors on the real strip."""
        states = []
        for i in range(self._total):
            edge = self._assignments.get(i)
            if edge:
                h, s, v = EDGE_HSV.get(edge, (0, 0, 10))
                states.append((h, s, v, 0))
            else:
                states.append((0, 1, 1, 0))
        self._send_strip(states)

    def _assign_edge(self, edge):
        selected = self._strip.get_selected()
        if not selected:
            return
        for s in selected:
            self._assignments[s] = edge
        self._strip.set_assignments(self._assignments)
        self._strip.clear_selection()
        self._refresh_ui()
        self._all_off()

    def _zigzag(self):
        """Lay the selected segments (or all) out as COLUMN_COUNT vertical columns that alternate
        down / up, replacing whatever those segments were mapped to."""
        selected = self._strip.get_selected()
        segments = selected or list(range(self._total))
        if len(segments) < COLUMN_COUNT:
            QMessageBox.information(self, "Zigzag",
                                    f"Select at least {COLUMN_COUNT} segments (one per column).")
            return
        if not selected and self._assignments and QMessageBox.question(
                self, "Zigzag",
                f"Map the whole strip ({self._total} segments) as {COLUMN_COUNT} columns?\n"
                "This replaces the current mapping.") != QMessageBox.StandardButton.Yes:
            return
        if not selected:
            self._assignments.clear()
            self._directions.clear()
        first_down = self._zig_dir.currentIndex() == 0
        from_right = self._zig_side.currentIndex() == 0
        for edge, run, reverse in zigzag_columns(segments, COLUMN_COUNT, first_down, from_right):
            # A column replaces any earlier mapping to it
            for s in [s for s, e in self._assignments.items() if e == edge]:
                del self._assignments[s]
            for s in run:
                self._assignments[s] = edge
            for e, start, _end in self._get_groups():
                if e == edge:
                    self._directions[(e, start)] = reverse
        self._strip.set_assignments(self._assignments)
        self._strip.clear_selection()
        self._refresh_ui()
        self._preview_all()

    def _mirror_columns(self):
        """Col 1 <-> Col 12, Col 2 <-> Col 11...: the same runs, on the other side of the screen.
        Each run keeps its direction (the strip still goes down / up the same way there)."""
        mirror = dict(zip(COLUMN_EDGES, reversed(COLUMN_EDGES)))
        if not any(e in mirror for e in self._assignments.values()):
            QMessageBox.information(self, "Mirror", "No segments are mapped to columns yet.")
            return
        self._assignments = {s: mirror.get(e, e) for s, e in self._assignments.items()}
        self._directions = {(mirror.get(e, e), s): rev for (e, s), rev in self._directions.items()}
        self._strip.set_assignments(self._assignments)
        self._refresh_ui()
        self._preview_all()

    def _clear_selected(self):
        selected = self._strip.get_selected()
        if not selected:
            return
        for s in selected:
            self._assignments.pop(s, None)
        self._strip.set_assignments(self._assignments)
        self._strip.clear_selection()
        self._refresh_ui()
        self._all_off()

    def _reverse_all(self):
        """Toggle reverse on every group."""
        groups = self._get_groups()
        for edge, start, end in groups:
            if start == end:
                continue
            cur = self._directions.get((edge, start), False)
            self._directions[(edge, start)] = not cur
        self._refresh_ui()

    def _get_groups(self):
        """Get contiguous segment groups: list of (edge, start, end)."""
        groups = []
        for edge in EDGES:
            segs = sorted(s for s, e in self._assignments.items() if e == edge)
            if not segs:
                continue
            start = prev = segs[0]
            for s in segs[1:]:
                if s == prev + 1:
                    prev = s
                else:
                    groups.append((edge, start, prev))
                    start = prev = s
            groups.append((edge, start, prev))
        return groups

    def _refresh_ui(self):
        self._monitor.set_assignments(self._assignments)
        groups = self._get_groups()

        # Clear the old rows
        grid = self._groups_grid
        while grid.count():
            item = grid.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        if not groups:
            empty = QLabel("No segments mapped yet")
            empty.setStyleSheet("font-size: 11px;")
            grid.addWidget(empty, 0, 0)

        # One short entry per group, three per row: "■ Bottom 0–12  L→R [⇄]"
        cols = 3
        for i, (edge, start, end) in enumerate(groups):
            r, c = divmod(i, cols)
            red, green, blue = EDGE_RGB[edge]
            name = EDGE_LABELS.get(edge, edge)
            rng = f"{start}–{end}" if start != end else f"{start}"
            head = (f"<span style='color: rgb({red},{green},{blue});'>■</span> "
                    f"<b>{name}</b> {rng}")
            label = QLabel()
            label.setStyleSheet("font-size: 11px;")
            grid.addWidget(label, r, c * 3)
            if start == end:
                label.setText(head)  # single segment: no direction
                continue
            fwd, rev = ("L→R", "R→L") if edge in HORIZONTAL_EDGES else ("T→B", "B→T")
            label.setToolTip("Direction on screen: L/R = left/right, T/B = top/bottom")

            def _set_text(lbl=label, h=head, f=fwd, rv=rev, e=edge, s=start):
                lbl.setText(f"{h} &nbsp;{rv if self._directions.get((e, s), False) else f}")

            _set_text()
            btn = QPushButton("⇄")
            btn.setFixedWidth(28)
            btn.setToolTip("Flip direction")

            def _flip(_, e=edge, s=start, upd=_set_text):
                self._directions[(e, s)] = not self._directions.get((e, s), False)
                upd()

            btn.clicked.connect(_flip)
            grid.addWidget(btn, r, c * 3 + 1)
        # Spacer columns between the entries of a row
        for c in range(cols - 1):
            grid.setColumnMinimumWidth(c * 3 + 2, 16)
        grid.setColumnStretch(cols * 3, 1)

        # Show at most ~4 rows, scroll for the rest
        rows = max(1, -(-len(groups) // cols))
        row_h = 30
        self._groups_scroll.setFixedHeight(min(rows, 4) * row_h + 8)

    def get_mappings(self):
        if not self._assignments:
            return []
        mappings = []
        for edge, start, end in self._get_groups():
            m = {"start": start, "end": end, "edge": edge}
            if self._directions.get((edge, start), False):
                m["reverse"] = True
            mappings.append(m)
        return sorted(mappings, key=lambda m: m["start"])

    def done(self, result):
        self._loop.call_soon_threadsafe(self._loop.stop)
        super().done(result)
