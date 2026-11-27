import logging
import os
import sys
import threading
import queue
import time
from datetime import datetime
from pathlib import Path

# ---------------------------------------------------------------------------
# 閃退紀錄：打包成 exe (--noconsole) 時錯誤訊息沒地方顯示，看起來像「閃退」。
# 所有未處理的錯誤 (含 import 失敗、背景執行緒、Tk 事件、程式本身崩潰) 都寫到
# exe 旁邊的 ess_crash.log，並跳出視窗顯示。
# ---------------------------------------------------------------------------
import faulthandler
import traceback

_APP_DIR = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
CRASH_LOG = _APP_DIR / "ess_crash.log"


def _log_crash(text):
    try:
        with open(CRASH_LOG, "a", encoding="utf-8") as f:
            f.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} =====\n{text}\n")
    except Exception:
        pass


def _show_crash(title, text):
    msg = f"{text[-1500:]}\n\nDetails saved to:\n{CRASH_LOG}"
    try:
        if os.name == "nt":     # 不依賴 tkinter (tkinter 本身壞掉時也能顯示)
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, msg, title, 0x10)
            return
    except Exception:
        pass
    try:
        sys.__stderr__.write(f"{title}\n{msg}\n")
    except Exception:
        pass


def _excepthook(exc_type, exc, tb):
    if issubclass(exc_type, (KeyboardInterrupt, SystemExit)):
        return
    text = "".join(traceback.format_exception(exc_type, exc, tb))
    _log_crash(text)
    _show_crash("ESS Test Controller - error", text)


def _thread_excepthook(args):
    if args.exc_type is SystemExit:
        return
    text = f"[thread {getattr(args.thread, 'name', '?')}]\n" + "".join(
        traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback))
    _log_crash(text)


sys.excepthook = _excepthook
threading.excepthook = _thread_excepthook
try:    # Python / Tk 本身崩潰 (沒有 traceback 的閃退) 也記錄
    _fault_file = open(CRASH_LOG, "a", encoding="utf-8")
    faulthandler.enable(_fault_file)
except Exception:
    pass

from tkinter import messagebox, filedialog

import customtkinter as ctk

# 測項經 ras-https-bridge 執行：station_runner 會 import run_ras_sequence.py (需放在同一資料夾)
# 版本檢查：ESS_STATION.py 與 station_runner.py / route_check.py / log_merge.py 必須是同一版，
# 只換其中一個檔案會用到舊邏輯 (例如 dut_voltage 清單會出現 float() ... not list)
APP_VERSION = "2026.11.26c"


def _check_versions():
    import importlib
    bad = []
    for mod in ("station_runner", "route_check", "log_merge"):
        try:
            m = importlib.import_module(mod)
            v = getattr(m, "__version__", "none")
            if v != APP_VERSION:
                bad.append(f"{mod}.py  version {v}  ({getattr(m, '__file__', '?')})")
        except Exception as e:      # noqa
            bad.append(f"{mod}.py  cannot load: {e}")
    if bad:
        msg = (f"ESS_STATION.py is version {APP_VERSION}, but these files are different / old:\n\n"
               + "\n".join(bad) + "\n\nCopy ALL files from the same package into this folder.")
        try:
            import tkinter as _tk
            _r = _tk.Tk(); _r.withdraw(); messagebox.showerror("ESS Test Controller - version mismatch", msg); _r.destroy()
        finally:
            raise SystemExit(msg)


_check_versions()
from station_runner import StationRunner, MODE_STANDALONE, iter_nodes
from route_check import run_route_check

# 打包成 exe 後，json 設定檔 / logs 都以「exe 所在資料夾」為準 (不受捷徑的「開始位置」影響)
BASE_DIR = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
os.chdir(BASE_DIR)

# 程式圖示：打包時用 --add-data 放進 exe (sys._MEIPASS)；用 python 執行時讀同資料夾的 ess.ico
ICON_FILE = "ess.ico"


def resource_path(name):
    return Path(getattr(sys, "_MEIPASS", BASE_DIR)) / name


if os.name == "nt":
    try:    # 讓工作列顯示本程式的圖示，而不是 python 的圖示
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("ESS.TestController")
    except Exception:
        pass

CHAMBER_IP = '192.168.121.100'     # 預設值；實際以 station_schedule.json 的 chamber_ip / chamber_port 為準
CHAMBER_PORT = 2049
PROFILE_FILE = 'chamber_profile.json'
SCHEDULE_FILE = 'station_schedule.json'     # 恆溫箱步驟 ↔ 測項 排程

UI_SCALE = 1.2      # 介面放大倍率
MAX_HEIGHT_PX = 1080  # 視窗實際高度上限 (螢幕像素)

# 各狀態的列底色 / 文字色 / 狀態標籤 (light, dark)
_GREEN = {"bg": ("#DDF5E3", "#1F3D2A"), "fg": ("#1E3A27", "#CDEFD7"), "badge_bg": ("#2EAD5B", "#2E9E55")}
_RED = {"bg": ("#FBDADA", "#4A2222"), "fg": ("#5A1A1A", "#F6CFCF"), "badge_bg": ("#D64545", "#C23B3B")}
ROW_STYLE = {
    "idle":    {"bg": ("#F4F5F7", "#2B2D31"), "fg": ("#3A3D44", "#C9CCD3"), "badge": "Pending",  "badge_bg": ("#DADDE3", "#3C3F46")},
    "running": {"bg": ("#FFE9A8", "#5C4A12"), "fg": ("#1E1E1E", "#FFF4D0"), "badge": "Running",  "badge_bg": ("#F5B700", "#C99700")},
    "waiting": {"bg": ("#DCEBFF", "#1E3350"), "fg": ("#14284A", "#D3E4FF"), "badge": "Wait Tests", "badge_bg": ("#3B82F6", "#2F6FD6")},
    "done":    dict(_GREEN, badge="Done"),
    "error":   dict(_RED, badge="Error"),
    # 測項結果
    "pass":    dict(_GREEN, badge="PASS"),
    "fail":    dict(_RED, badge="FAIL"),
    "t_error": dict(_RED, badge="ERROR"),
    "skip":    {"bg": ("#ECEDF0", "#26282C"), "fg": ("#8A8F98", "#7D828B"), "badge": "SKIP", "badge_bg": ("#A9AEB7", "#555A63")},
    "unknown": {"bg": ("#FFE8D6", "#4A3220"), "fg": ("#5A3415", "#F6DCC6"), "badge": "UNKNOWN", "badge_bg": ("#E8892F", "#C9741F")},
    "dryrun":  {"bg": ("#E6EEF8", "#24303D"), "fg": ("#2B3A4D", "#CFDBEA"), "badge": "DRY-RUN", "badge_bg": ("#7A8FA8", "#5E7186")},
}
# 最終結果框：(文字, 底色)
RESULT_STYLE = {
    "idle":    ("—",       ("#DADDE3", "#3C3F46"), ("#6B7079", "#9AA0A9")),
    "testing": ("TESTING", ("#F5B700", "#C99700"), ("white", "white")),
    "PASS":    ("PASS",    ("#2EAD5B", "#2E9E55"), ("white", "white")),
    "FAIL":    ("FAIL",    ("#D64545", "#C23B3B"), ("white", "white")),
    "ERROR":   ("ERROR",   ("#D64545", "#C23B3B"), ("white", "white")),
    "STOPPED": ("STOPPED", ("#E8892F", "#C9741F"), ("white", "white")),
    "ROUTE":   ("ROUTE NG", ("#D64545", "#C23B3B"), ("white", "white")),
}
STATUS_STYLE = {"PASS": "pass", "FAIL": "fail", "ERROR": "t_error", "SKIP": "skip",
                "UNKNOWN": "unknown", "DRY-RUN": "dryrun"}


def fmt_dur(sec):
    """< 60 s → '12.3 s'；< 1 h → 'm:ss'；其他 → 'h:mm:ss'"""
    if sec is None:
        return ""
    if sec < 60:
        return f"{sec:.1f} s"
    m, s = divmod(int(sec), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


CHAMBER_COL_W = 179     # 「CHAMBER SCHEDULE」欄寬
STATUS_COL_W = 72       # 「STATUS」欄寬
TIME_COL_W = 72         # 「TIME」欄寬
GRID_LINE = ("#C9CDD4", "#44474E")


class ChamberCell(ctk.CTkFrame):
    """表格左側的合併儲存格 (跨該步驟所有測項列)：步驟名稱 / 排程說明 / 當前溫度 / 狀態 / 執行時間"""

    def __init__(self, master, index, name, note, show_temp=True):
        super().__init__(master, corner_radius=0)
        self.grid_columnconfigure(0, weight=1)

        self.name_lbl = ctk.CTkLabel(self, text=f"{index}   {name}", anchor="w", width=CHAMBER_COL_W - 20,
                                     font=ctk.CTkFont(size=14, weight="bold"))
        self.name_lbl.grid(row=0, column=0, columnspan=2, sticky="w", padx=10, pady=(6, 0))

        self.note_lbl = ctk.CTkLabel(self, text=note, anchor="w", height=16,
                                     font=ctk.CTkFont(size=11))
        self.note_lbl.grid(row=1, column=0, columnspan=2, sticky="w", padx=10)

        # 當前溫度 (讀秒上方)；未連恆溫箱時不顯示
        self.temp_lbl = ctk.CTkLabel(self, text="-- °C", width=70, height=18, anchor="e",
                                     font=ctk.CTkFont(family="Consolas", size=12))
        if show_temp:
            self.temp_lbl.grid(row=2, column=1, sticky="e", padx=(4, 10), pady=(2, 0))

        self.badge = ctk.CTkLabel(self, text="", width=84, height=22, corner_radius=11,
                                  text_color="white", font=ctk.CTkFont(size=11, weight="bold"))
        self.badge.grid(row=3, column=0, sticky="w", padx=10, pady=(2, 8))

        self.time_lbl = ctk.CTkLabel(self, text="", width=70, anchor="e",
                                     font=ctk.CTkFont(family="Consolas", size=13, weight="bold"))
        self.time_lbl.grid(row=3, column=1, sticky="e", padx=(4, 10), pady=(2, 8))

        self.set_state("idle")

    def set_note(self, note):
        self.note_lbl.configure(text=note)

    def set_temp(self, value):
        self.temp_lbl.configure(text="-- °C" if value is None else f"{value:.1f} °C")

    def set_state(self, state, elapsed=None):
        s = ROW_STYLE[state]
        self.configure(fg_color=s["bg"])
        for lbl in (self.name_lbl, self.note_lbl, self.temp_lbl, self.time_lbl):
            lbl.configure(text_color=s["fg"])
        self.badge.configure(text=s["badge"], fg_color=s["badge_bg"])
        self.time_lbl.configure(text=fmt_dur(elapsed))


class TreeNodeView:
    """測項樹的一個節點：一列 + (展開後才建立的) 子節點容器"""

    INDENT = 16

    def __init__(self, gui, master, node, depth):
        self.gui, self.node, self.depth = gui, node, depth
        self.expanded = False
        self.auto_expanded = False      # 由「跟隨執行」自動展開，群組結束後自動收合
        self.children_frame = None

        self.container = ctk.CTkFrame(master, fg_color="transparent")
        self.container.pack(fill="x")

        self.row = ctk.CTkFrame(self.container, corner_radius=0, height=30)
        self.row.pack(fill="x", pady=(0, 1))
        self.row.grid_columnconfigure(1, weight=1)

        has_children = bool(node["children"])
        self.arrow = ctk.CTkLabel(self.row, text="▶" if has_children else "•", width=18,
                                  font=ctk.CTkFont(size=11 if has_children else 12))
        self.arrow.grid(row=0, column=0, padx=(6 + depth * self.INDENT, 2), pady=3)

        weight = "bold" if node["kind"] == "group" else "normal"
        label = node["name"]
        if has_children:
            n_cases = sum(1 for n in iter_nodes(node) if n["kind"] == "case")
            label = f"{label}  ({n_cases})"
        self.name_lbl = ctk.CTkLabel(self.row, text=label, anchor="w",
                                     font=ctk.CTkFont(size=13, weight=weight))
        self.name_lbl.grid(row=0, column=1, sticky="w", padx=2)

        self.badge = ctk.CTkLabel(self.row, text="", width=STATUS_COL_W, height=22, corner_radius=11,
                                  text_color="white", font=ctk.CTkFont(size=11, weight="bold"))
        self.badge.grid(row=0, column=2, padx=6)

        self.time_lbl = ctk.CTkLabel(self.row, text="", width=TIME_COL_W, anchor="e",
                                     font=ctk.CTkFont(family="Consolas", size=13, weight="bold"))
        self.time_lbl.grid(row=0, column=3, padx=(2, 10))

        if has_children:
            for w in (self.row, self.arrow, self.name_lbl, self.badge, self.time_lbl):
                w.bind("<Button-1>", lambda e: self.toggle(user=True))
                try:
                    w.configure(cursor="hand2")
                except Exception:
                    pass

        self.refresh()

    def refresh(self):
        n = self.node
        s = ROW_STYLE[n.get("state", "idle")]
        self.row.configure(fg_color=s["bg"])
        for lbl in (self.arrow, self.name_lbl, self.time_lbl):
            lbl.configure(text_color=s["fg"])
        self.badge.configure(text=s["badge"], fg_color=s["badge_bg"])
        self.time_lbl.configure(text=fmt_dur(n.get("elapsed")))

    def expand(self, auto=False):
        if self.expanded or not self.node["children"]:
            return
        if self.children_frame is None:          # 第一次展開才建立子列，避免一次建立上千個元件
            self.children_frame = ctk.CTkFrame(self.container, fg_color="transparent")
            for child in self.node["children"]:
                self.gui.node_views[child["id"]] = TreeNodeView(
                    self.gui, self.children_frame, child, self.depth + 1)
        self.children_frame.pack(fill="x")
        self.expanded = True
        self.auto_expanded = auto
        self.arrow.configure(text="▼")

    def collapse(self):
        if not self.expanded:
            return
        self.children_frame.pack_forget()
        self.expanded = False
        self.auto_expanded = False
        self.arrow.configure(text="▶")

    def toggle(self, user=False):
        if self.expanded:
            self.collapse()
        else:
            self.expand()
        if user:
            self.auto_expanded = False


class QueueWriter:
    """取代 sys.stdout / sys.stderr：把 print 內容加上時間戳記後送進 queue，同時保留原本的終端機輸出。
    每個執行緒各自緩衝，避免恆溫箱與測項兩個執行緒的輸出混在同一行。"""

    def __init__(self, msg_queue, original):
        self.msg_queue = msg_queue
        self.original = original
        self._local = threading.local()

    def write(self, text):
        if self.original is not None:
            try:
                self.original.write(text)
            except Exception:
                pass
        buf = getattr(self._local, "buf", "") + text
        while "\n" in buf:
            line, buf = buf.split("\n", 1)
            stamp = datetime.now().strftime("%H:%M:%S")
            self.msg_queue.put(("log", f"[{stamp}] {line}\n"))
        self._local.buf = buf

    def flush(self):
        if self.original is not None:
            try:
                self.original.flush()
            except Exception:
                pass


class ChamberGUI(ctk.CTk):
    def report_callback_exception(self, exc, val, tb):
        """Tk 事件 (按鈕、after 迴圈) 裡的錯誤：記錄到 ess_crash.log，並顯示在 Log 分頁"""
        text = "".join(traceback.format_exception(exc, val, tb))
        _log_crash("[Tk callback]\n" + text)
        try:
            print(f"[ERROR] {val}  (details in {CRASH_LOG.name})")
        except Exception:
            pass

    def __init__(self):
        super().__init__()
        self.title("ESS Test Controller")
        self._set_icon()
        # 實際像素 = 邏輯尺寸 × UI_SCALE × Windows 顯示縮放，換算出不超過 1080 px 的邏輯高度
        max_h = int(MAX_HEIGHT_PX / self._get_window_scaling())
        height = min(680, max_h)
        self.geometry(f"1180x{height}")
        self.minsize(960, min(500, max_h))
        self.maxsize(10000, max_h)

        self.msg_queue = queue.Queue()
        self.running = False
        self.current_idx = None
        self.step_start = None
        self.test_start = None
        self.rows = []
        self.current_sn = ""
        self.loading = False        # 背景偵測恆溫箱 / 載入計畫中
        self.last_temp = None       # 最近一次讀到的恆溫箱溫度
        self.stopping = False       # 已按 Stop，等待流程結束

        self.runner = StationRunner(SCHEDULE_FILE, PROFILE_FILE, CHAMBER_IP, CHAMBER_PORT,
                                    emit=self.msg_queue.put)
        self.node_views = {}        # node_id -> TreeNodeView (只有已建立的)
        self.running_nodes = set()  # 執行中的 node_id (動態更新秒數)
        self.step_notes = []
        self.case_total = 0
        self.case_counts = {}

        self._build_ui()

        # 將所有 print 訊息 (與 run_ras_sequence 的 logging) 導向 Log 分頁
        sys.stdout = QueueWriter(self.msg_queue, sys.__stdout__)
        sys.stderr = QueueWriter(self.msg_queue, sys.__stderr__)
        ras_log = logging.getLogger("ras")
        ras_log.setLevel(logging.INFO)
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("  %(message)s"))
        ras_log.addHandler(handler)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self._reload()
        self._poll()

    def _set_icon(self):
        ico = resource_path(ICON_FILE)
        if not ico.is_file():
            return
        if os.name == "nt":
            try:    # 工作列顯示本程式的圖示 (用 python 執行時不會顯示成 python.exe 的圖示)
                import ctypes
                ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("ESS.TestController")
            except Exception:
                pass

        def apply():
            try:
                self.iconbitmap(str(ico))
            except Exception:
                pass
        apply()
        self.after(300, apply)      # customtkinter 約 200 ms 後會換回預設圖示，再設一次

    # ------------------ UI ------------------
    def _build_ui(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        # 標題列
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=20, pady=(14, 4))
        header.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(header, text="ESS Test Controller",
                     font=ctk.CTkFont(size=22, weight="bold")).grid(row=0, column=0, sticky="w")
        self.subtitle_lbl = ctk.CTkLabel(header, text="", text_color=("gray40", "gray60"),
                                         font=ctk.CTkFont(size=12))
        self.subtitle_lbl.grid(row=1, column=0, sticky="w")
        self._update_subtitle()
        self.chamber_lbl = ctk.CTkLabel(header, text="", height=26, corner_radius=13, text_color="white",
                                        font=ctk.CTkFont(size=12, weight="bold"))
        self.chamber_lbl.grid(row=0, column=1, rowspan=2, sticky="e", ipadx=10)
        self._set_chamber_badge("checking")

        # SN 輸入 + Run 按鈕
        ctrl = ctk.CTkFrame(self, corner_radius=12)
        ctrl.grid(row=1, column=0, sticky="ew", padx=20, pady=6)
        ctrl.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(ctrl, text="SN", font=ctk.CTkFont(size=15, weight="bold")).grid(
            row=0, column=0, padx=(16, 8), pady=10)
        self.sn_entry = ctk.CTkEntry(ctrl, placeholder_text="Enter serial number",
                                     height=38, font=ctk.CTkFont(size=14))
        self.sn_entry.grid(row=0, column=1, sticky="ew", pady=10)
        self.sn_entry.bind("<Return>", lambda e: self.on_run())
        self.sn_entry.focus()

        self.reload_btn = ctk.CTkButton(ctrl, text="⟳  Reload", width=100, height=38,
                                        fg_color="gray50", hover_color="gray40",
                                        font=ctk.CTkFont(size=14), command=self._reload)
        self.reload_btn.grid(row=0, column=2, padx=(12, 0), pady=10)

        self.run_btn = ctk.CTkButton(ctrl, text="▶  Run", width=120, height=38,
                                     font=ctk.CTkFont(size=15, weight="bold"),
                                     command=self.on_run)
        self.run_btn.grid(row=0, column=3, padx=(16, 6), pady=10)

        # 停止：中止執行中的 sequence (AbortSequence)、中斷恆溫箱等待並停止恆溫箱
        self.stop_btn = ctk.CTkButton(ctrl, text="■  Stop", width=100, height=38,
                                      fg_color=("#D64545", "#C23B3B"), hover_color=("#B83636", "#A32F2F"),
                                      font=ctk.CTkFont(size=15, weight="bold"),
                                      state="disabled", command=self.on_stop)
        self.stop_btn.grid(row=0, column=4, padx=(0, 10), pady=10)

        # 最終結果 PASS / FAIL
        self.result_lbl = ctk.CTkLabel(ctrl, text="", width=150, height=46, corner_radius=10,
                                       font=ctk.CTkFont(size=24, weight="bold"))
        self.result_lbl.grid(row=0, column=5, padx=(0, 12), pady=6)
        self._set_result("idle")

        # 分頁：Test Steps / Log
        self.tabs = ctk.CTkTabview(self, corner_radius=12)
        self.tabs.grid(row=2, column=0, sticky="nsew", padx=20, pady=(0, 6))
        steps_tab = self.tabs.add("Test Steps")
        log_tab = self.tabs.add("Log")
        self.tabs.set("Test Steps")

        # ---- Test Steps 分頁：單一表格 CHAMBER SCHEDULE | TEST SEQUENCE | STATUS | TIME ----
        steps_tab.grid_columnconfigure(0, weight=1)
        steps_tab.grid_rowconfigure(2, weight=1)
        hfont = ctk.CTkFont(size=12, weight="bold")
        hcolor = ("gray35", "gray65")

        tools = ctk.CTkFrame(steps_tab, fg_color="transparent")
        tools.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        tools.grid_columnconfigure(0, weight=1)
        self.plan_lbl = ctk.CTkLabel(tools, text="", anchor="w", text_color=hcolor,
                                     font=ctk.CTkFont(size=12))
        self.plan_lbl.grid(row=0, column=0, sticky="w", padx=6)
        self.follow_var = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(tools, text="Follow running", variable=self.follow_var,
                        checkbox_width=18, checkbox_height=18,
                        font=ctk.CTkFont(size=12)).grid(row=0, column=1, padx=8)

        # 表頭固定不動，右側多留捲軸寬度讓欄位對齊
        head = ctk.CTkFrame(steps_tab, corner_radius=0, fg_color=GRID_LINE)
        head.grid(row=1, column=0, sticky="ew", padx=(0, 22))
        head.grid_columnconfigure(1, weight=1)
        hbg = ("#E6E8EC", "#33363C")
        ctk.CTkLabel(head, text="CHAMBER SCHEDULE", width=CHAMBER_COL_W, anchor="w", font=hfont,
                     text_color=hcolor, fg_color=hbg).grid(row=0, column=0, sticky="nsew", padx=(1, 1), pady=1, ipadx=8)
        hrow = ctk.CTkFrame(head, corner_radius=0, fg_color=hbg)
        hrow.grid(row=0, column=1, sticky="nsew", padx=(0, 1), pady=1)
        hrow.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(hrow, text="TEST SEQUENCE", anchor="w", font=hfont, text_color=hcolor).grid(row=0, column=0, sticky="w", padx=10)
        ctk.CTkLabel(hrow, text="STATUS", width=STATUS_COL_W, font=hfont, text_color=hcolor).grid(row=0, column=1, padx=6)
        ctk.CTkLabel(hrow, text="TIME", width=TIME_COL_W, anchor="e", font=hfont, text_color=hcolor).grid(row=0, column=2, padx=(2, 10))

        # 每個恆溫箱步驟一個區塊：左側合併儲存格 + 右側測項列 (可展開)
        self.table = ctk.CTkScrollableFrame(steps_tab, fg_color="transparent", corner_radius=0)
        self.table.grid(row=2, column=0, sticky="nsew")
        self.table.grid_columnconfigure(0, weight=1)

        # ---- Log 分頁：所有 print 訊息 ----
        log_tab.grid_columnconfigure(0, weight=1)
        log_tab.grid_rowconfigure(0, weight=1)
        self.log_box = ctk.CTkTextbox(log_tab, wrap="none", corner_radius=8,
                                      font=ctk.CTkFont(family="Consolas", size=12))
        self.log_box.grid(row=0, column=0, sticky="nsew")
        self.log_box.configure(state="disabled")

        log_btns = ctk.CTkFrame(log_tab, fg_color="transparent")
        log_btns.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        log_btns.grid_columnconfigure(0, weight=1)
        self.autoscroll_var = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(log_btns, text="Auto-scroll", variable=self.autoscroll_var).grid(
            row=0, column=0, sticky="w")
        ctk.CTkButton(log_btns, text="Save Log", width=100, command=self._save_log).grid(
            row=0, column=1, padx=(0, 8))
        ctk.CTkButton(log_btns, text="Clear", width=80, fg_color="gray50", hover_color="gray40",
                      command=self._clear_log).grid(row=0, column=2)

        # 狀態列 + 測項統計 + 總時間
        footer = ctk.CTkFrame(self, corner_radius=12)
        footer.grid(row=3, column=0, sticky="ew", padx=20, pady=(6, 14))
        footer.grid_columnconfigure(0, weight=1)

        self.status_lbl = ctk.CTkLabel(footer, text="Ready", anchor="w",
                                       font=ctk.CTkFont(size=13))
        self.status_lbl.grid(row=0, column=0, sticky="w", padx=16, pady=(10, 2))
        self.count_lbl = ctk.CTkLabel(footer, text="", anchor="e",
                                      font=ctk.CTkFont(family="Consolas", size=13))
        self.count_lbl.grid(row=0, column=1, sticky="e", padx=8, pady=(10, 2))
        self.total_lbl = ctk.CTkLabel(footer, text="Total: 0.0 s", anchor="e",
                                      font=ctk.CTkFont(family="Consolas", size=13, weight="bold"))
        self.total_lbl.grid(row=0, column=2, sticky="e", padx=16, pady=(10, 2))

        self.progress = ctk.CTkProgressBar(footer, height=8)
        self.progress.grid(row=1, column=0, columnspan=3, sticky="ew", padx=16, pady=(4, 12))
        self.progress.set(0)

    # ------------------ Test Sequence 樹 ------------------
    CHAMBER_BADGE = {
        "checking":   ("●  Chamber: checking...", ("#8A8F98", "#5E636C")),
        "online":     ("●  Chamber online  ·  station_schedule.json", ("#2EAD5B", "#2E9E55")),
        "simulated":  ("●  Chamber simulated  ·  station_schedule.json", ("#7A8FA8", "#5E7186")),
        "offline":    ("●  Chamber offline  ·  all param files, no chamber", ("#E8892F", "#C9741F")),
        "error":      ("●  Load failed", ("#D64545", "#C23B3B")),
    }

    def _update_subtitle(self):
        r = self.runner
        bridge = r.schedule.get("bridge", "") if r.schedule else ""
        self.subtitle_lbl.configure(
            text=f"Weiss Chamber  ·  {r.chamber_ip}:{r.chamber_port}  ·  Schedule: {SCHEDULE_FILE}"
                 + (f"  ·  Bridge: {bridge}" if bridge else ""))

    def _set_result(self, key):
        text, bg, fg = RESULT_STYLE[key]
        self.result_lbl.configure(text=text, fg_color=bg, text_color=fg)

    def _set_chamber_badge(self, key):
        text, color = self.CHAMBER_BADGE[key]
        self.chamber_lbl.configure(text=text, fg_color=color)

    def _reload(self):
        """背景偵測恆溫箱連線並載入對應計畫 (不卡住畫面)，完成後由 _poll 收到 ("plan", err) 重建表格"""
        if self.running or self.loading:
            return
        self.loading = True
        self.run_btn.configure(state="disabled")
        self.reload_btn.configure(state="disabled")
        self._set_chamber_badge("checking")
        self.plan_lbl.configure(text="Checking chamber connection...")

        def job():
            try:
                self.runner.detect_and_load()
                self.msg_queue.put(("plan", None))
            except Exception as e:
                print(f"[ERROR] Failed to load schedule / param files: {e}")
                self.msg_queue.put(("plan", str(e)))

        threading.Thread(target=job, daemon=True).start()

    def _render_plan(self, error=None):
        """依 runner.plan 重建表格 (恆溫箱模式：7 個步驟，ramp 有 checkpoint 時會再分段；未連線：單一 No Chamber 區塊)"""
        for child in self.table.winfo_children():
            child.destroy()
        self.node_views.clear()
        self.running_nodes.clear()
        self.rows, self.step_notes = [], []
        self.count_lbl.configure(text="")

        if error:
            self._set_chamber_badge("error")
            ctk.CTkLabel(self.table, text=f"Failed to load schedule / param files:\n{error}", justify="left",
                         wraplength=700, text_color=("#B42318", "#F97066"),
                         anchor="w").grid(row=0, column=0, sticky="ew", padx=8, pady=8)
            self.plan_lbl.configure(text="Load failed  ·  see Log tab")
            return

        standalone = self.runner.mode == MODE_STANDALONE
        if standalone:
            self._set_chamber_badge("offline")
        else:
            self._set_chamber_badge("simulated" if self.runner.schedule.get("simulate_chamber") else "online")

        plan = self.runner.plan
        for s_idx, step in enumerate(plan):
            volt = step["voltage_text"]
            if standalone:
                note = f"all params · {volt}"
            elif not step["nodes"]:
                note = "no tests"
            elif step["timing"] == "after":
                note = f"after chamber · {volt}"
            else:
                note = "parallel"
                if step["start_delay_s"]:
                    note += f" +{step['start_delay_s']:g}s"
                if step["loop"]:
                    note += ", loop"
                note += f" · {volt}"
            self.step_notes.append(note)

            # 區塊底色 = 格線色，內部儲存格留 1px 間隙形成表格線
            block = ctk.CTkFrame(self.table, corner_radius=0, fg_color=GRID_LINE)
            block.grid(row=s_idx + 1, column=0, sticky="ew")
            block.grid_columnconfigure(1, weight=1)

            cell = ChamberCell(block, "–" if standalone else s_idx + 1, step["name"], note,
                               show_temp=not standalone)
            cell.grid(row=0, column=0, sticky="nsew", padx=(1, 1), pady=(0 if s_idx else 1, 1))
            self.rows.append(cell)

            tests = ctk.CTkFrame(block, corner_radius=0, fg_color=GRID_LINE)
            tests.grid(row=0, column=1, sticky="nsew", padx=(0, 1), pady=(0 if s_idx else 1, 0))
            if step["nodes"]:
                for node in step["nodes"]:
                    self.node_views[node["id"]] = TreeNodeView(self, tests, node, 0)
            else:
                empty = ctk.CTkFrame(tests, corner_radius=0, height=30, fg_color=ROW_STYLE["idle"]["bg"])
                empty.pack(fill="both", expand=True, pady=(0, 1))
                msg = "—  (no param files to run)" if standalone else "—"
                ctk.CTkLabel(empty, text=msg, anchor="w", text_color=("gray55", "gray50")).pack(
                    side="left", padx=12, pady=3)

        self.case_total = self.runner.case_count()
        dry = "  ·  DRY-RUN" if self.runner.schedule.get("dry_run") else ""
        self.plan_lbl.configure(
            text=f"{self.case_total} param file run(s)  ·  limits: {self.runner.limits_path.name}{dry}")

    def _set_node(self, node_id, state, elapsed=None, keep_elapsed=False):
        node = self.runner.nodes.get(node_id)
        if node is None:
            return
        node["state"] = state
        if not keep_elapsed:
            node["elapsed"] = elapsed
        view = self.node_views.get(node_id)
        if view:
            view.refresh()

    def _reveal(self, node_id):
        """跟隨模式：捲動到執行中的 param json"""
        view = self.node_views.get(node_id)
        if view:
            self._scroll_into_view(self.table, view.row)

    def _scroll_into_view(self, scroll_frame, widget):
        """widget 若不在 CTkScrollableFrame 可視範圍內，自動捲動讓它出現"""
        self.update_idletasks()
        canvas = scroll_frame._parent_canvas
        total_h = scroll_frame.winfo_height()
        if total_h <= 0:
            return
        top = widget.winfo_rooty() - scroll_frame.winfo_rooty()
        bottom = top + widget.winfo_height()
        view_top, view_bottom = (f * total_h for f in canvas.yview())
        if top < view_top:
            canvas.yview_moveto(top / total_h)
        elif bottom > view_bottom:
            canvas.yview_moveto((bottom - (view_bottom - view_top)) / total_h)

    def _update_counts(self):
        done = sum(self.case_counts.values())
        parts = [f"{k} {v}" for k, v in sorted(self.case_counts.items()) if k != "SKIP"]
        if self.case_counts.get("SKIP"):
            parts.append(f"SKIP {self.case_counts['SKIP']}")
        self.count_lbl.configure(text=f"Params {done}/{self.case_total}   " + "  ".join(parts))

    # ------------------ Log ------------------
    def _append_log(self, text):
        self.log_box.configure(state="normal")
        self.log_box.insert("end", text)
        self.log_box.configure(state="disabled")
        if self.autoscroll_var.get():
            self.log_box.see("end")

    def _clear_log(self):
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")

    def _save_log(self):
        sn = self.current_sn or "chamber"
        default = f"{sn}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
        path = filedialog.asksaveasfilename(defaultextension=".log", initialfile=default,
                                            filetypes=[("Log files", "*.log"), ("Text files", "*.txt"),
                                                       ("All files", "*.*")])
        if path:
            with open(path, "w", encoding="utf-8") as f:
                f.write(self.log_box.get("1.0", "end"))
            messagebox.showinfo("Saved", f"Log saved to:\n{path}")

    def _on_close(self):
        if self.running and not messagebox.askyesno(
                "Test running", "A test is still running. Close anyway?\n"
                                "(AbortSequence will be sent to the running sequence.)"):
            return
        self.runner.stop("Window closed")
        if self.running:
            self.runner.abort_active()
        sys.stdout, sys.stderr = sys.__stdout__, sys.__stderr__
        self.destroy()

    # ------------------ Actions ------------------
    def on_run(self):
        if self.running:
            return
        sn = self.sn_entry.get().strip()
        if not sn:
            messagebox.showwarning("Input Required", "Please enter SN.")
            return
        if self.loading:
            return

        self.running = True
        self.current_sn = sn
        print(f"===== SN: {sn} | Test started =====")
        self.run_btn.configure(state="disabled", text="Running...")
        self.stop_btn.configure(state="normal", text="■  Stop")
        self.stopping = False
        self.reload_btn.configure(state="disabled")
        self.sn_entry.configure(state="disabled")
        self.case_counts = {}
        self.last_temp = None
        self._update_counts()
        self._set_result("testing")
        self.progress.set(0)
        self.test_start = time.monotonic()
        self.status_lbl.configure(text=f"SN: {sn}  |  Checking chamber connection...")
        self._set_chamber_badge("checking")

        threading.Thread(target=self._worker, args=(sn,), daemon=True).start()

    def on_stop(self):
        if not self.running or self.stopping:
            return
        msg = "Stop the test?\n\nThe running sequence will be aborted (AbortSequence)"
        if self.runner.mode != MODE_STANDALONE and self.runner.cfg("stop_chamber_on_abort", True):
            msg += "\nand the chamber will be stopped."
        else:
            msg += "."
        if not messagebox.askyesno("Stop", msg):
            return
        self.stopping = True
        self.stop_btn.configure(state="disabled", text="Stopping...")
        self.status_lbl.configure(text=f"SN: {self.current_sn}  |  Stopping...")
        self.runner.stop("Stopped by operator")
        # 立即送 AbortSequence (不必等輪詢)；在背景送，避免卡住畫面
        threading.Thread(target=self.runner.abort_active, daemon=True).start()

    def _worker(self, sn):
        """背景執行緒：偵測恆溫箱 → 載入計畫 (連線: schedule 各步驟 / 未連線: 全部 param json) → 執行 → 合併 log"""
        try:
            # 卡站：先執行 mis.exe 檢查這顆 DUT 能不能測 (flag S = 可以，F = 不行)
            self.runner._load_schedule()
            rc = self.runner.schedule.get("route_check")
            if rc is None or rc.get("enabled", True):
                self.msg_queue.put(("status", f"SN: {sn}  |  Route check (mis.exe)..."))
                ok, msg = run_route_check(sn, rc)
                if not ok:
                    self.msg_queue.put(("route_fail", sn, msg))
                    return
            # 每次 Run 都重新偵測並讀取 json，修改設定後不必重開程式
            try:
                self.runner.detect_and_load()
            except Exception as e:
                self.msg_queue.put(("plan", str(e)))
                raise
            self.msg_queue.put(("plan", None))      # GUI 依偵測結果重建表格 (排在所有執行事件之前)
            counts, result, merged = self.runner.run(sn)
            detail = "  ".join(f"{k}={v}" for k, v in sorted(counts.items()))
            text = f"SN: {sn}  |  Completed  |  Result: {result}" + (f"  ({detail})" if detail else "")
            if merged:
                text += f"\nLog: {Path(merged).name}"
            self.msg_queue.put(("finished", text, result))
        except Exception as e:
            text = f"SN: {sn}  |  Error: {e}"
            if self.runner.last_merged:
                text += f"\nLog: {Path(self.runner.last_merged).name}"
            self.msg_queue.put(("error", text))

    # ------------------ GUI 更新迴圈 ------------------
    def _poll(self):
        try:
            while True:
                msg = self.msg_queue.get_nowait()
                kind = msg[0]

                if kind == "log":
                    self._append_log(msg[1])

                elif kind == "status":
                    self.status_lbl.configure(text=msg[1])

                elif kind == "plan":
                    self._update_subtitle()             # 顯示 json 中的恆溫箱 IP
                    self._render_plan(msg[1])
                    if self.loading:            # Reload / 啟動時的偵測完成
                        self.loading = False
                        self.run_btn.configure(state="normal")
                        self.reload_btn.configure(state="normal")

                elif kind == "chamber_start":
                    self.current_idx, self.step_start = msg[1], msg[2]
                    self.rows[self.current_idx].set_state("running", 0)
                    if self.last_temp is not None:
                        self.rows[self.current_idx].set_temp(self.last_temp)
                    self._scroll_into_view(self.table, self.rows[self.current_idx])
                    self.status_lbl.configure(
                        text=self._step_title(self.current_idx))

                elif kind == "chamber_wait":
                    idx = msg[1]
                    if idx == self.current_idx:
                        self.rows[idx].set_state("waiting", time.monotonic() - self.step_start)
                        self.status_lbl.configure(
                            text=f"{self._step_title(idx)}  |  Chamber holding, waiting for tests")

                elif kind == "temp":
                    # 恆溫箱當前溫度：顯示在執行中步驟的讀秒上方 (步驟結束後保留最後讀值)
                    self.last_temp = msg[1]
                    if self.current_idx is not None and self.current_idx < len(self.rows):
                        self.rows[self.current_idx].set_temp(msg[1])

                elif kind == "chamber_done":
                    idx, end = msg[1], msg[2]
                    self.rows[idx].set_state("done", end - self.step_start)
                    self.progress.set((idx + 1) / len(self.runner.plan))
                    self.current_idx = None

                elif kind == "node_start":
                    node_id, t = msg[1], msg[2]
                    node = self.runner.nodes[node_id]
                    node["t_start"] = t
                    self.running_nodes.add(node_id)
                    self._set_node(node_id, "running", 0.0)
                    if self.follow_var.get():
                        self._reveal(node_id)

                elif kind == "node_done":
                    node_id, t, status = msg[1], msg[2], msg[3]
                    node = self.runner.nodes[node_id]
                    self.running_nodes.discard(node_id)
                    elapsed = (t - node["t_start"]) if (t is not None and node.get("t_start")) else None
                    self._set_node(node_id, STATUS_STYLE.get(status, "unknown"), elapsed)
                    if node["kind"] == "case":
                        self.case_counts[status] = self.case_counts.get(status, 0) + 1
                        self._update_counts()
                    view = self.node_views.get(node_id)
                    if view and view.auto_expanded and self.follow_var.get():
                        view.collapse()

                elif kind == "reset_step":
                    for top in self.runner.plan[msg[1]]["nodes"]:
                        for n in iter_nodes(top):
                            n.pop("t_start", None)
                            self._set_node(n["id"], "idle", None)

                elif kind == "iteration":
                    idx = msg[1]
                    self.rows[idx].set_note(f"{self.step_notes[idx]}  ·  #{msg[2]}")
                    # loop 每多一輪，總測項數也加上該步驟的測項數
                    self.case_total += sum(1 for top in self.runner.plan[idx]["nodes"]
                                           for n in iter_nodes(top) if n["kind"] == "case")
                    self._update_counts()

                elif kind == "finished":
                    self._set_result(msg[2])
                    self._finish(msg[1])        # 結果顯示在結果框與狀態列，不跳視窗

                elif kind == "route_fail":
                    # 卡站失敗：不測試，跳警告視窗並顯示 msg
                    sn, msg_text = msg[1], msg[2]
                    self._set_result("ROUTE")
                    self._set_chamber_badge("checking")
                    self._finish(f"SN: {sn}  |  Route check FAIL  |  {msg_text}")
                    self._reload()          # 恢復恆溫箱狀態顯示
                    messagebox.showerror("Route check fail", f"SN: {sn}\n\n{msg_text}")
                    self.sn_entry.focus()
                    self.sn_entry.select_range(0, "end")

                elif kind == "error":
                    if self.current_idx is not None:
                        self.rows[self.current_idx].set_state(
                            "error", time.monotonic() - self.step_start)
                    for node_id in list(self.running_nodes):
                        self._set_node(node_id, "t_error", keep_elapsed=True)
                    self.running_nodes.clear()
                    stopped = self.stopping
                    self._set_result("STOPPED" if stopped else "ERROR")
                    self._finish(msg[1])        # 結果顯示在結果框與狀態列，不跳視窗
        except queue.Empty:
            pass

        # 動態更新執行中步驟 / 測項的時間與總時間
        if self.running:
            now = time.monotonic()
            self.total_lbl.configure(text=f"Total: {fmt_dur(now - self.test_start)}")
            if self.current_idx is not None:
                self.rows[self.current_idx].time_lbl.configure(text=fmt_dur(now - self.step_start))
            for node_id in self.running_nodes:
                node = self.runner.nodes[node_id]
                node["elapsed"] = now - node["t_start"]
                view = self.node_views.get(node_id)
                if view:
                    view.time_lbl.configure(text=fmt_dur(node["elapsed"]))

        self.after(200, self._poll)

    def _step_title(self, idx):
        if self.runner.mode == MODE_STANDALONE:
            step_v = self.runner.plan[0]["voltage_text"] if self.runner.plan else ""
            return f"Running all param files (no chamber, {step_v})"
        return f"Running Step {idx + 1}: {self.runner.plan[idx]['name']}"

    def _finish(self, status_text):
        print(f"===== {status_text} =====")
        self.running = False
        self.current_idx = None
        self.status_lbl.configure(text=status_text)
        self.run_btn.configure(state="normal", text="▶  Run")
        self.stop_btn.configure(state="disabled", text="■  Stop")
        self.stopping = False
        self.reload_btn.configure(state="normal")
        self.sn_entry.configure(state="normal")


def main():
    ctk.set_appearance_mode("System")       # "Light" / "Dark" / "System"
    ctk.set_default_color_theme("blue")
    ctk.set_widget_scaling(UI_SCALE)        # 元件與字型放大 1.2 倍
    ctk.set_window_scaling(UI_SCALE)        # 視窗尺寸放大 1.2 倍
    app = ChamberGUI()
    app.mainloop()


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except BaseException:
        _excepthook(*sys.exc_info())
        raise SystemExit(1)
