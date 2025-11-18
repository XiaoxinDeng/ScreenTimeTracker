import sys
import time
import json
import threading
from pathlib import Path
from datetime import date
from typing import Dict, Tuple, Optional

import psutil
import ctypes
import ctypes.wintypes as wt

from PySide6.QtCore import Qt, QTimer, QObject, Signal
from PySide6.QtWidgets import (
    QApplication,
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QTableWidget,
    QTableWidgetItem,
    QHeaderView,
    QStackedWidget,
    QStyledItemDelegate,
    QComboBox,
    QTextEdit,
)
from PySide6.QtGui import QFont


# ===================== CONFIG =====================

LOG_FILE = Path.home() / "screen_time_log_apps.json"
CATEGORY_DB_FILE = Path.home() / ".screen_time_categories.json"

TRACK_INTERVAL = 1.0            # tracker sampling (seconds)
UPDATE_TEXT_INTERVAL = 5000     # UI refresh (ms)

MAX_CATS_TEXT = 16
MAX_PROCESSES_TABLE = 200

OTHER_CATEGORY_NAME = "other"

# Windows API
user32 = ctypes.windll.user32


# ===================== FOREGROUND APP =====================

def get_foreground_app() -> Tuple[Optional[str], Optional[str]]:
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return None, None

    pid = wt.DWORD()
    tid = user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if tid == 0:
        return None, None

    proc_name = None
    try:
        proc = psutil.Process(pid.value)
        proc_name = proc.name()
    except Exception:
        proc_name = None

    length = user32.GetWindowTextLengthW(hwnd)
    if length > 0:
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value
    else:
        title = ""

    return proc_name, title


# ===================== CATEGORY DB =====================

CATEGORY_DB: Dict[str, str] = {}


def load_category_db() -> Dict[str, str]:
    global CATEGORY_DB
    if CATEGORY_DB:
        return CATEGORY_DB
    if CATEGORY_DB_FILE.exists():
        try:
            data = json.loads(CATEGORY_DB_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    else:
        data = {}
    CATEGORY_DB = {k.lower(): v for k, v in data.items()}
    return CATEGORY_DB


def save_category_db() -> None:
    global CATEGORY_DB
    CATEGORY_DB_FILE.write_text(json.dumps(CATEGORY_DB, indent=2), encoding="utf-8")


def auto_guess_category(proc_name: str) -> Optional[str]:
    name = proc_name.lower()
    if any(k in name for k in ["chrome", "edge", "firefox", "opera", "brave"]):
        return "browser"
    if any(k in name for k in ["code", "pycharm", "idea", "clion", "devenv", "vscode", 'terminal', 'cmd', 'powershell', 'bash', 'zsh', 'git']):
        return "code"
    if any(k in name for k in ["wechat", "discord", "teams", "slack", "zoom",
                               "skype", "qq", "whatsapp", "telegram"]):
        return "communication"
    if any(k in name for k in ["spotify", "vlc", "player", "mpc", "music"]):
        return "media"
    if any(k in name for k in ["word", "excel", "powerpnt", "outlook",
                               "onenote", "acrobat", "acrord"]):
        return "docs"
    if any(k in name for k in ["explorer", "taskmgr", "search", "systemsettings"]):
        return "system"
    return None


def get_category_for_process(proc_name: str) -> str:
    global CATEGORY_DB
    db = load_category_db()
    key = proc_name.lower()
    if key in db:
        return db[key]
    guessed = auto_guess_category(proc_name)
    if guessed is None:
        guessed = OTHER_CATEGORY_NAME
    db[key] = guessed
    CATEGORY_DB = db
    save_category_db()
    return guessed


def get_all_categories(extra_from_data: Optional[Dict[str, float]] = None):
    load_category_db()
    cats = set(CATEGORY_DB.values())
    if extra_from_data:
        for proc in extra_from_data.keys():
            cats.add(get_category_for_process(proc))
    cats.add(OTHER_CATEGORY_NAME)
    return sorted(cats)


def group_by_category(per_app_dict: Dict[str, float]):
    category_totals: Dict[str, float] = {}
    category_details: Dict[str, Dict[str, float]] = {}
    for proc, sec in per_app_dict.items():
        cat = get_category_for_process(proc)
        category_totals[cat] = category_totals.get(cat, 0.0) + sec
        category_details.setdefault(cat, {})
        category_details[cat][proc] = category_details[cat].get(proc, 0.0) + sec
    return category_totals, category_details


# ===================== TRACKER THREAD =====================

class ScreenTimeTracker(QObject):
    """Background worker: attributes time to last foreground process."""
    tick = Signal()  # very light "data updated" signal

    def __init__(self):
        super().__init__()
        print("[Tracker] Initializing...")
        self.current_day = date.today()
        self.lock = threading.Lock()
        self.per_app_today: Dict[str, float] = {}
        self.last_app_key: Optional[str] = None
        self.last_check_ts = time.time()
        self.running = True
        self.log_data = self.load_log()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()
        print("[Tracker] Thread started")

    def load_log(self):
        if LOG_FILE.exists():
            try:
                return json.loads(LOG_FILE.read_text(encoding="utf-8"))
            except Exception:
                return {}
        return {}

    def save_log(self):
        tmp = LOG_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.log_data, indent=2), encoding="utf-8")
        tmp.replace(LOG_FILE)

    def _merge_day_entry(self, old_entry, new_entry):
        merged = dict(old_entry) if isinstance(old_entry, dict) else {}
        for app, sec in new_entry.items():
            merged[app] = merged.get(app, 0.0) + float(sec)
        return merged

    def _save_day_final(self):
        day_str = self.current_day.isoformat()
        old = self.log_data.get(day_str, {})
        self.log_data[day_str] = self._merge_day_entry(old, self.per_app_today)
        self.save_log()

    def get_today_stats(self):
        with self.lock:
            per_app_copy = dict(self.per_app_today)
        total = sum(per_app_copy.values())
        return total, per_app_copy

    def get_log_data(self):
        return dict(self.log_data)

    def stop(self):
        self.running = False
        with self.lock:
            self._save_day_final()

    def _loop(self):
        print("[Tracker] Entering loop")
        while self.running:
            time.sleep(TRACK_INTERVAL)
            now = time.time()
            with self.lock:
                dt = now - self.last_check_ts
                self.last_check_ts = now

                today = date.today()
                if today != self.current_day:
                    self._save_day_final()
                    self.current_day = today
                    self.per_app_today.clear()
                    self.last_app_key = None

                proc_name, title = get_foreground_app()
                if proc_name:
                    app_key = proc_name
                elif title:
                    app_key = title
                else:
                    app_key = "Unknown"

                if self.last_app_key is None:
                    self.last_app_key = app_key

                self.per_app_today[self.last_app_key] = (
                    self.per_app_today.get(self.last_app_key, 0.0) + dt
                )
                self.last_app_key = app_key

            self.tick.emit()


# ===================== UTIL & DELEGATE =====================

def format_hms(seconds: float) -> str:
    sec = int(seconds)
    h = sec // 3600
    m = (sec % 3600) // 60
    s = sec % 60
    return f"{h:02d}h {m:02d}m {s:02d}s"


class CategoryComboDelegate(QStyledItemDelegate):
    def __init__(self, parent=None, get_categories_callback=None):
        super().__init__(parent)
        self.get_categories_callback = get_categories_callback

    def createEditor(self, parent, option, index):
        combo = QComboBox(parent)
        cats = self.get_categories_callback() if self.get_categories_callback else []
        for c in cats:
            combo.addItem(c)
        return combo

    def setEditorData(self, editor, index):
        value = index.model().data(index, Qt.EditRole) or ""
        i = editor.findText(value)
        if i >= 0:
            editor.setCurrentIndex(i)
        else:
            editor.setEditText(value)

    def setModelData(self, editor, model, index):
        text = editor.currentText().strip() or OTHER_CATEGORY_NAME
        model.setData(index, text, Qt.EditRole)


# ===================== VIEWS =====================

class DashboardView(QWidget):
    """Dashboard: total today + category summary table."""
    def __init__(self, tracker: ScreenTimeTracker, parent=None):
        super().__init__(parent)
        self.tracker = tracker

        layout = QVBoxLayout(self)
        title = QLabel("Dashboard")
        title.setFont(QFont("Arial", 18, QFont.Bold))
        layout.addWidget(title)

        self.total_label = QLabel("Today: 00h 00m 00s")
        self.total_label.setFont(QFont("Consolas", 20))
        self.total_label.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.total_label)

        # category summary table
        self.cat_table = QTableWidget()
        self.cat_table.setColumnCount(2)
        self.cat_table.setHorizontalHeaderLabels(["Category", "Time Today"])
        self.cat_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.cat_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.cat_table.setEditTriggers(QTableWidget.NoEditTriggers)
        layout.addWidget(self.cat_table, stretch=1)

        # manual refresh button
        btn = QPushButton("Refresh Now")
        btn.clicked.connect(self.refresh_view)
        layout.addWidget(btn)

        # periodic refresh
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh_view)
        self.timer.start(UPDATE_TEXT_INTERVAL)

        self.refresh_view()

    def refresh_view(self):
        total_sec, per_app = self.tracker.get_today_stats()
        self.total_label.setText(f"Today: {format_hms(total_sec)}")

        cat_totals, _ = group_by_category(per_app)
        sorted_cats = sorted(cat_totals.items(), key=lambda kv: kv[1], reverse=True)

        self.cat_table.setRowCount(min(len(sorted_cats), MAX_CATS_TEXT))
        for row, (cat, sec) in enumerate(sorted_cats[:MAX_CATS_TEXT]):
            self.cat_table.setItem(row, 0, QTableWidgetItem(cat))
            self.cat_table.setItem(row, 1, QTableWidgetItem(format_hms(sec)))


class CategoriesView(QWidget):
    """Full per-category table: category, time today, #processes."""
    def __init__(self, tracker: ScreenTimeTracker, parent=None):
        super().__init__(parent)
        self.tracker = tracker

        layout = QVBoxLayout(self)
        title = QLabel("Categories")
        title.setFont(QFont("Arial", 18, QFont.Bold))
        layout.addWidget(title)

        self.table = QTableWidget()
        self.table.setColumnCount(3)
        self.table.setHorizontalHeaderLabels(["Category", "Time Today", "# Processes"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        layout.addWidget(self.table, stretch=1)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh_view)
        self.timer.start(UPDATE_TEXT_INTERVAL)

        self.refresh_view()

    def refresh_view(self):
        _, per_app = self.tracker.get_today_stats()
        cat_totals, cat_details = group_by_category(per_app)
        sorted_cats = sorted(cat_totals.items(), key=lambda kv: kv[1], reverse=True)

        self.table.setRowCount(len(sorted_cats))
        for row, (cat, sec) in enumerate(sorted_cats):
            self.table.setItem(row, 0, QTableWidgetItem(cat))
            self.table.setItem(row, 1, QTableWidgetItem(format_hms(sec)))
            self.table.setItem(row, 2, QTableWidgetItem(str(len(cat_details.get(cat, {})))))


class ProcessesView(QWidget):
    """Per-process time + editable category column."""
    categories_changed = Signal()

    def __init__(self, tracker: ScreenTimeTracker, parent=None):
        super().__init__(parent)
        self.tracker = tracker

        layout = QVBoxLayout(self)
        title = QLabel("Processes")
        title.setFont(QFont("Arial", 18, QFont.Bold))
        layout.addWidget(title)

        self.table = QTableWidget()
        self.table.setColumnCount(3)
        self.table.setHorizontalHeaderLabels(["Process", "Category", "Time Today"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        layout.addWidget(self.table, stretch=1)

        delegate = CategoryComboDelegate(self.table, get_categories_callback=lambda: get_all_categories())
        self.table.setItemDelegateForColumn(1, delegate)
        self.table.itemChanged.connect(self.on_item_changed)

        info = QLabel(
            "Double-click a category cell to edit.\n"
            "Changes are saved to ~/.screen_time_categories.json."
        )
        info.setWordWrap(True)
        layout.addWidget(info)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh_view)
        self.timer.start(UPDATE_TEXT_INTERVAL)

        self.refresh_view()

    def refresh_view(self):
        _, per_app = self.tracker.get_today_stats()
        sorted_procs = sorted(per_app.items(), key=lambda kv: kv[1], reverse=True)[:MAX_PROCESSES_TABLE]

        self.table.blockSignals(True)
        self.table.setRowCount(len(sorted_procs))
        for row, (proc, sec) in enumerate(sorted_procs):
            p_item = QTableWidgetItem(proc)
            p_item.setFlags(p_item.flags() & ~Qt.ItemIsEditable)
            c_item = QTableWidgetItem(get_category_for_process(proc))
            t_item = QTableWidgetItem(format_hms(sec))
            t_item.setFlags(t_item.flags() & ~Qt.ItemIsEditable)

            self.table.setItem(row, 0, p_item)
            self.table.setItem(row, 1, c_item)
            self.table.setItem(row, 2, t_item)
        self.table.blockSignals(False)

    def on_item_changed(self, item: QTableWidgetItem):
        if item.column() != 1:
            return
        row = item.row()
        proc_item = self.table.item(row, 0)
        if not proc_item:
            return
        proc_name = proc_item.text()
        new_cat = item.text().strip() or OTHER_CATEGORY_NAME

        load_category_db()
        CATEGORY_DB[proc_name.lower()] = new_cat
        save_category_db()
        self.categories_changed.emit()


class SettingsView(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        title = QLabel("Settings")
        title.setFont(QFont("Arial", 18, QFont.Bold))
        layout.addWidget(title)

        info = QTextEdit()
        info.setReadOnly(True)
        info.setPlainText(
            "Settings (placeholder)\n\n"
            f"Tracking interval: {TRACK_INTERVAL} s\n"
            f"UI refresh interval: {UPDATE_TEXT_INTERVAL/1000:.0f} s\n\n"
            f"Log file: {LOG_FILE}\n"
            f"Category DB: {CATEGORY_DB_FILE}\n\n"
            "You can edit the JSON category DB manually to rename\n"
            "categories or reassign processes."
        )
        layout.addWidget(info, stretch=1)


# ===================== MAIN WINDOW =====================

class MainWindow(QMainWindow):
    def __init__(self, tracker: ScreenTimeTracker):
        super().__init__()
        self.tracker = tracker

        self.setWindowTitle("Screen Time Tracker")
        self.resize(900, 600)

        central = QWidget()
        h_layout = QHBoxLayout(central)
        h_layout.setContentsMargins(0, 0, 0, 0)
        self.setCentralWidget(central)

        # sidebar
        self.sidebar = QListWidget()
        self.sidebar.setFixedWidth(180)
        for name in ["Dashboard", "Categories", "Processes", "Settings"]:
            self.sidebar.addItem(QListWidgetItem(name))
        self.sidebar.setCurrentRow(0)
        h_layout.addWidget(self.sidebar)

        # stack
        self.stack = QStackedWidget()
        h_layout.addWidget(self.stack, stretch=1)

        self.dashboard_view = DashboardView(tracker)
        self.categories_view = CategoriesView(tracker)
        self.processes_view = ProcessesView(tracker)
        self.settings_view = SettingsView()

        self.stack.addWidget(self.dashboard_view)
        self.stack.addWidget(self.categories_view)
        self.stack.addWidget(self.processes_view)
        self.stack.addWidget(self.settings_view)

        self.sidebar.currentRowChanged.connect(self.stack.setCurrentIndex)

        # when categories changed in Processes view, update other views
        self.processes_view.categories_changed.connect(self.dashboard_view.refresh_view)
        self.processes_view.categories_changed.connect(self.categories_view.refresh_view)


# ===================== MAIN =====================

def main():
    app = QApplication(sys.argv)
    tracker = ScreenTimeTracker()
    win = MainWindow(tracker)
    win.show()
    ret = app.exec()
    tracker.stop()
    return ret


if __name__ == "__main__":
    sys.exit(main())
