# -*- coding: utf-8 -*-
"""
station_runner.py

把 chamber_control (恆溫箱) 與 test_sequence (CLI 測項) 依 station_schedule.json 排程執行。
不含任何 GUI 程式碼：執行過程透過 emit(event) 回呼通知外部 (ESS_STATION 的 UI)。

排程檔 station_schedule.json 範例：
{
    "test_config": "test_config.json",          # test_sequence 的設定檔 (CLI 路徑、客戶參數檔...)
    "dry_run": false,                           # true: 不啟動 CLI，只印出指令
    "simulate_chamber": false,                  # true: 不連恆溫箱，1 分鐘以 1 秒模擬
    "schedule": {
        "initial_test": {"timing": "after", "functions": ["power_on_validation", "RVTESTREQ-4943_PZM_B_ETH_01", "fetch_firmware", "RVTESTREQ-4944_PZM_B_PZM"]},
        "low_temp_test": {"timing": "parallel", "start_delay_s": 300, "loop": false,
                          "functions": ["SpiCheck_Tests", {"name": "DiodeOR_Tests", "skip": true}]},
        ...
    }
}

timing:
    "parallel" (預設)  恆溫箱步驟開始後 (等 start_delay_s 秒) 同時執行測項
    "after"            恆溫箱步驟 (含到溫 / 持溫) 完成後才執行測項
每個步驟都會等「恆溫箱動作」與「測項」都完成，才進到下一個恆溫箱步驟。
loop: true  (只對 parallel 有效) 測項跑完若恆溫箱步驟還沒結束，就重複執行直到結束。

執行模式 (每次 Run 前自動偵測恆溫箱連線)：
    恆溫箱連得上  → MODE_SCHEDULE   依 station_schedule.json 跑恆溫箱步驟 + 排程測項
    恆溫箱連不上  → MODE_STANDALONE 不跑恆溫箱，依參數檔 (test_config.json 的 param_path) 跑全部測項
                     (setup -> collection -> teardown，與 python test_sequence.py 相同)

functions 可填：
    - 參數檔中 subsequence 的名稱 (setup / teardown 的 name 也可以)，會跑它底下所有測項
    - 單一測項的 test_case_uid 或 test_case_name
"""

import difflib
import json
import os
import re
import socket
import threading
import time
from pathlib import Path

from chamber_control import ChamberController, load_or_create_profile
import test_sequence
from test_sequence import TestSequence, CliNotResponding, CliSession

try:                                    # Windows: pip install pywinpty (與 dump_testcases 相同)
    from winpty import PtyProcess as _PtyProcess
except Exception:                       # 沒裝 pywinpty 或非 Windows → 退回 pipe 模式
    _PtyProcess = None

# (method name in ChamberController / profile key / schedule key, display name)
STEPS = [
    ("initial_test", "Initial Test"),
    ("ramp_down", "Ramp Down"),
    ("low_temp_test", "Low Temp Test"),
    ("ramp_up", "Ramp Up"),
    ("high_temp_test", "High Temp Test"),
    ("return_ambient", "Return Ambient"),
    ("final_verification", "Final Verification"),
]

DEFAULT_SCHEDULE = {
    "_help": [
        "functions: a subsequence name from the parameter file (param_path in test_config.json, incl. setup/teardown), or a single test_case_uid / test_case_name.",
        "Entry can be a string or {\"name\": \"...\", \"skip\": true}.",
        "timing: 'parallel' = run while the chamber step runs (after start_delay_s); 'after' = run after the chamber step finishes.",
        "loop: true = (parallel only) repeat the functions until the chamber step finishes.",
        "The next chamber step starts only after both the chamber step and its tests are done.",
        "If the chamber cannot be reached (chamber_probe_timeout_s), all test cases in the parameter file are run in order (setup -> collection -> teardown), without the chamber."
    ],
    "chamber_ip": "192.168.121.100",
    "chamber_port": 2049,
    "test_config": "test_config.json",
    "dry_run": False,
    "simulate_chamber": False,
    "chamber_probe_timeout_s": 3,
    "schedule": {
        "initial_test":       {"timing": "after",    "start_delay_s": 0,   "loop": False, "functions": ["power_on_validation", "RVTESTREQ-4943_PZM_B_ETH_01", "fetch_firmware", "RVTESTREQ-4944_PZM_B_PZM"]},
        "ramp_down":          {"timing": "parallel", "start_delay_s": 0,   "loop": False, "functions": []},
        "low_temp_test":      {"timing": "parallel", "start_delay_s": 300, "loop": False, "functions": []},
        "ramp_up":            {"timing": "parallel", "start_delay_s": 0,   "loop": False, "functions": []},
        "high_temp_test":     {"timing": "parallel", "start_delay_s": 300, "loop": False, "functions": []},
        "return_ambient":     {"timing": "parallel", "start_delay_s": 0,   "loop": False, "functions": []},
        "final_verification": {"timing": "after",    "start_delay_s": 0,   "loop": False, "functions": []},
    },
}

FAIL_STATUSES = ("FAIL", "ERROR")

MODE_SCHEDULE = "schedule"          # 恆溫箱連線：station_schedule.json
MODE_STANDALONE = "standalone"      # 恆溫箱未連線：參數檔全部測項
STANDALONE_STEP_NAME = "No Chamber"


def load_or_create_schedule(file_path):
    if not os.path.exists(file_path):
        print(f"Schedule '{file_path}' not found. Creating default schedule...")
        with open(file_path, "w", encoding="utf-8") as f:
            json.dump(DEFAULT_SCHEDULE, f, indent=4)
        return json.loads(json.dumps(DEFAULT_SCHEDULE))
    print(f"Loading schedule from '{file_path}'...")
    with open(file_path, "r", encoding="utf-8") as f:
        return json.load(f)


def aggregate(statuses):
    """群組狀態：有 FAIL/ERROR → FAIL；全部 SKIP → SKIP；否則依 UNKNOWN > DRY-RUN > PASS"""
    statuses = [s for s in statuses if s]
    if not statuses:
        return "SKIP"
    if any(s in FAIL_STATUSES for s in statuses):
        return "FAIL" if "FAIL" in statuses else "ERROR"
    ran = [s for s in statuses if s != "SKIP"]
    if not ran:
        return "SKIP"
    for s in ("UNKNOWN", "DRY-RUN"):
        if s in ran:
            return s
    return "PASS"


def iter_nodes(node):
    yield node
    for c in node.get("children", []):
        yield from iter_nodes(c)


# ----------------------------------------------------------------------------
# 用虛擬終端機 (pseudo-terminal) 啟動 CLI
# ----------------------------------------------------------------------------
# VW_ZONALS_cli.exe 是互動式 shell：stdin/stdout 用 pipe 連接時，它不會印出 "RAS CLI >"
# 提示字元，test_sequence 就會一直等到逾時。dump_testcases.py 用 winpty 開虛擬終端機，
# CLI 以為有人在操作，提示字元才會出現。這裡用相同方式，介面與 CliSession 相同。
_PTY_ANSI_RE = re.compile(
    r"\x1b\[\d*;?\d*H"                          # 游標定位 → 視為換行
    r"|(\x1b\[[0-?]*[ -/]*[@-~]"                 # 其他 CSI (顏色、清除...)
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"          # OSC (視窗標題...)
    r"|\x1b[0-~])"                              # 其他 ESC x，例如 ESC 7 / ESC 8 (儲存 / 還原游標)
)
_LONG_SPACES_RE = re.compile(r" {20,}")         # 虛擬終端機重畫畫面時送出的大量空白
_TRAILING_WS_RE = re.compile(r"[ \t]+\n")
_BLANK_LINES_RE = re.compile(r"\n{3,}")


def _pty_clean(text):
    text = _PTY_ANSI_RE.sub(lambda m: "" if m.group(1) else "\n", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _LONG_SPACES_RE.sub(" ", text)
    text = _TRAILING_WS_RE.sub("\n", text)
    return _BLANK_LINES_RE.sub("\n\n", text)


def _split_partial_escape(data):
    """chunk 結尾若是不完整的 ESC 序列 (被 4096 bytes 切斷)，留到下一次再處理"""
    idx = data.rfind("\x1b")
    if idx < 0 or idx < len(data) - 64:
        return data, ""
    tail = data[idx:]
    if len(tail) == 1:
        complete = False                                        # 只有 ESC
    elif tail[1] == "[":
        complete = re.match(r"\x1b\[[0-?]*[ -/]*[@-~]", tail) is not None
    elif tail[1] == "]":
        complete = "\x07" in tail or "\x1b\\" in tail[1:]
    else:
        complete = True                                         # ESC + 單一字元
    return (data, "") if complete else (data[:idx], tail)


class PtyCliSession:
    ECHO_IDLE_S = 0.4       # 打完指令後，等 CLI 回顯結束 (無輸出) 幾秒
    PROMPT_SETTLE_S = 0.5   # 看到提示字元後，再等幾秒沒有新輸出才算完成
    ROWS, COLS = 300, 1000  # 虛擬終端機大小：寬一點避免表格折行；行數太多 CLI 每次重畫會送出大量空白

    def __init__(self, exe_path, prompt_regex, log_fp=None, dry_run=False, pty_class=None):
        self.exe_path = str(exe_path)
        self.prompt_re = re.compile(prompt_regex.rstrip("$").replace(r"\s*$", ""))   # 不要求在結尾
        self.log_fp = log_fp
        self.dry_run = dry_run
        self.pty_class = pty_class or _PtyProcess
        self.proc = None
        self.ready = False
        self._buf = ""
        self._last_rx = time.monotonic()
        self._lock = threading.Lock()
        self._event = threading.Event()
        self._reader_thread = None

    def _log(self, text):
        if self.log_fp:
            self.log_fp.write(text)
            self.log_fp.flush()

    def _reader(self):
        carry = ""
        while True:
            try:
                data = self.proc.read(4096)
            except Exception:
                break
            if data:
                data, carry = _split_partial_escape(carry + data)
                text = _pty_clean(data)
                if not text:
                    continue
                with self._lock:
                    self._buf += text
                    self._last_rx = time.monotonic()
                self._log(text)
                self._event.set()
            elif not self.proc.isalive():
                break
        self._event.set()

    def _alive(self):
        return self.proc is not None and self.proc.isalive()

    def _wait_idle(self, idle, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                quiet = time.monotonic() - self._last_rx
            if quiet >= idle:
                return
            self._event.wait(min(idle - quiet, 0.1))
            self._event.clear()

    def _prompt_at_end(self, text):
        """最後一個提示字元之後只剩空白 (排除 'RAS CLI > testcase ...' 這種重畫的輸入列)"""
        last = None
        for last in self.prompt_re.finditer(text):
            pass
        return last is not None and not text[last.end():].strip()

    def _wait_prompt(self, timeout, settle=None):
        settle = self.PROMPT_SETTLE_S if settle is None else settle
        deadline = time.monotonic() + timeout
        while True:
            with self._lock:
                quiet = time.monotonic() - self._last_rx
                if quiet >= settle and self._prompt_at_end(self._buf.rstrip()[-2000:]):
                    output, self._buf = self._buf, ""
                    self.ready = True
                    return output
            if not self._alive() and not self._reader_thread.is_alive():
                raise CliNotResponding("CLI exited")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                with self._lock:
                    partial = self._buf
                raise TimeoutError("Timed out waiting for CLI prompt (%.0fs). Last output:\n%s"
                                   % (timeout, partial[-1000:]))
            self._event.wait(min(remaining, 0.2))
            self._event.clear()

    def start(self, timeout=60):
        if self.dry_run:
            print("[DRY-RUN] Launch %s" % self.exe_path)
            self.ready = True
            return ""
        exe = Path(self.exe_path)
        if not exe.is_file():
            raise FileNotFoundError("CLI not found: %s" % exe)
        self._log("### Launch %s via pseudo-terminal\n" % exe)
        self.proc = self.pty_class.spawn([str(exe)], cwd=str(exe.parent), dimensions=(self.ROWS, self.COLS))
        self._reader_thread = threading.Thread(target=self._reader, daemon=True)
        self._reader_thread.start()
        try:
            out = self._wait_prompt(timeout, settle=1.0)
        except TimeoutError as e:
            raise CliNotResponding("CLI started but no 'RAS CLI >' prompt was seen.\n%s" % e)
        print("  [OK] CLI ready (prompt detected)")
        return out

    def send(self, cmd, timeout=300):
        if self.dry_run:
            self._log("\n>>> %s\n" % cmd)
            print("[DRY-RUN] %s" % cmd)
            return ""
        if not self.ready:
            print("  [WAIT] previous command not finished, waiting for 'RAS CLI >' ...")
            try:
                self._wait_prompt(timeout)
            except TimeoutError:
                raise CliNotResponding("CLI did not return to 'RAS CLI >', cannot send: %s" % cmd)
        if not self._alive():
            raise CliNotResponding("CLI exited, cannot send: %s" % cmd)
        self.ready = False
        self._log("\n>>> %s\n" % cmd)
        # 先打字，等回顯結束後清掉 (回顯時 CLI 會重畫提示字元)，再按 Enter
        self.proc.write(cmd)
        self._wait_idle(self.ECHO_IDLE_S, 5)
        with self._lock:
            self._buf = ""
        self.proc.write("\r")
        out = self._wait_prompt(timeout)
        # 去掉結尾的提示字元，只留指令輸出
        matches = list(self.prompt_re.finditer(out))
        return out[:matches[-1].start()] if matches else out

    def close(self):
        if self.dry_run or self.proc is None:
            return
        try:
            if self.proc.isalive():
                self._log("\n>>> quit\n")
                self.proc.write("quit\r")
                end = time.monotonic() + 5
                while self.proc.isalive() and time.monotonic() < end:
                    time.sleep(0.1)
        except Exception:
            pass
        try:
            if self.proc.isalive():
                self.proc.terminate(force=True)
        except Exception:
            pass
        self.proc = None


# ----------------------------------------------------------------------------
# TestSequence 擴充：保留參數檔的巢狀結構，供排程對照與 UI 顯示可展開的樹
# ----------------------------------------------------------------------------
def _norm(name):
    """'SpiCheck Tests' / 'SpiCheck_Tests' / 'spicheck-tests' 視為相同"""
    return re.sub(r"\W+", "_", str(name), flags=re.ASCII).strip("_").lower()


class StationSequence(TestSequence):
    def __init__(self, config_path, dry_run=False):
        self.sn = ""
        self.subsequences = {}      # subsequence 名稱 -> (原始 dict, section)
        self.cases = {}             # test_case uid/name -> (section, subsequence)
        self.top = []               # 參數檔第一層: [(原始 dict, section, kind)]
        super().__init__(config_path, dry_run=dry_run)
        self._index_param_file()

    def _index_param_file(self):
        path = self._resolve(self.cfg.get("param_path") or self.cfg.get("customer_param_path"))
        self.param_file = path.name
        with open(path, encoding="utf-8") as f:
            root = json.load(f)

        def walk(node, section):
            for item in node.get("collection", []):
                if item.get("skip") is True:
                    continue
                if item.get("type") == "subsequence":
                    if item.get("name"):
                        self.subsequences.setdefault(item["name"], (item, section))
                    walk(item, section)

        for sec in ("setup", "teardown"):
            node = root.get(sec)
            if node and node.get("skip") is not True:
                self.subsequences.setdefault(node.get("name") or sec, (node, sec))
                walk(node, sec)
        walk(root, "main")
        for it in self.items:
            self.cases.setdefault(it["testcase"], (it["section"], it["subsequence"]))

        # 第一層結構 (未連線模式顯示整份參數檔用)
        if root.get("setup") and root["setup"].get("skip") is not True:
            self.top.append((root["setup"], "setup", "group"))
        for item in root.get("collection", []):
            if item.get("skip") is not True and item.get("type") in ("subsequence", "test_case"):
                self.top.append((item, "main", "group" if item["type"] == "subsequence" else "case"))
        if root.get("teardown") and root["teardown"].get("skip") is not True:
            self.top.append((root["teardown"], "teardown", "group"))

    # -- 名稱對照 ------------------------------------------------------------
    def resolve(self, name):
        """排程中的名稱 → ("group", subsequence 名稱) / ("case", 測項) / (None, None)"""
        if name in self.subsequences:
            return "group", name
        if name in self.cases:
            return "case", name
        key = _norm(name)
        for sub in self.subsequences:
            if _norm(sub) == key:
                return "group", sub
        for tc in self.cases:
            if _norm(tc) == key:
                return "case", tc
        return None, None

    def suggest(self, name):
        hint = difflib.get_close_matches(name, list(self.subsequences) + list(self.cases), n=1)
        return hint[0] if hint else None

    # -- 建立樹節點 ----------------------------------------------------------
    def case_node(self, tc, nid, section=None, subsequence=None):
        sec, sub = self.cases.get(tc, ("main", ""))
        return {"id": nid, "kind": "case", "uid": tc, "name": tc,
                "section": section or sec, "subsequence": sub if subsequence is None else subsequence,
                "children": []}

    def group_node(self, raw, section, nid, kind="group"):
        """subsequence → 樹節點 (略過 skip=true 與空的 subsequence)，空的回傳 None"""
        name = raw.get("name") or section
        children = []
        for i, item in enumerate(raw.get("collection", [])):
            if item.get("skip") is True:
                continue
            cid = f"{nid}.{i}"
            if item.get("type") == "test_case":
                tc = item.get("test_case_uid") or item.get("test_case_name")
                if tc:
                    children.append(self.case_node(tc, cid, section, name))
            elif item.get("type") == "subsequence":
                sub = self.group_node(item, section, cid, kind="sub")
                if sub:
                    children.append(sub)
        if not children:
            return None
        return {"id": nid, "kind": kind, "uid": None, "name": name, "section": section,
                "subsequence": name, "children": children}

    def full_tree(self, prefix):
        """整份參數檔 (setup -> collection -> teardown) 的第一層節點"""
        nodes = []
        for i, (raw, section, kind) in enumerate(self.top):
            nid = f"{prefix}.e{i}"
            if kind == "case":
                tc = raw.get("test_case_uid") or raw.get("test_case_name")
                if tc:
                    nodes.append(self.case_node(tc, nid, section, ""))
            else:
                node = self.group_node(raw, section, nid)
                if node:
                    nodes.append(node)
        return nodes

    # -- log 檔名加上 SN ------------------------------------------------------
    def _make_cli(self, exe_path, prompt_regex, log_fp=None, dry_run=False):
        """test_config.json 可設 "cli_backend": "auto" (預設) / "pty" / "pipe" """
        backend = str(self.cfg.get("cli_backend", "auto")).lower()
        if backend == "pipe" or dry_run:
            return CliSession(exe_path, prompt_regex, log_fp, dry_run)
        if _PtyProcess is None:
            if backend == "pty":
                raise RuntimeError("cli_backend=pty but pywinpty is not installed (pip install pywinpty)")
            print("  [WARN] pywinpty not installed, using pipes (CLI may not show 'RAS CLI >')")
            return CliSession(exe_path, prompt_regex, log_fp, dry_run)
        return PtyCliSession(exe_path, prompt_regex, log_fp, dry_run)

    def initial(self):
        # 沿用 test_sequence 的 initial()，只把 CLI 連線換成虛擬終端機版本
        orig = test_sequence.CliSession
        test_sequence.CliSession = self._make_cli
        try:
            super().initial()
        finally:
            test_sequence.CliSession = orig
        if self.sn and self._json_path:
            safe = re.sub(r"[^\w.-]+", "_", self.sn)
            self._json_path = self._json_path.with_name(
                self._json_path.name.replace("result_", f"result_{safe}_", 1))
            self._run_info["sn"] = self.sn


# ----------------------------------------------------------------------------
# 模擬恆溫箱 (simulate_chamber=true)：不連線，1 分鐘以 1 秒計
# ----------------------------------------------------------------------------
class SimulatedChamber(ChamberController):
    def connect(self):
        print("[SIM] Chamber simulated (1 min = 1 s).")

    def disconnect(self):
        print("[SIM] Chamber disconnected.")

    def _send_command(self, cmd_id, arglist, description=""):
        print(f"[SIM][{description}] -> {cmd_id} {list(arglist)}")
        return "1 | 0"

    def wait_for_temp(self, target_temp, tolerance=0.5, poll_interval=5):
        print(f"[SIM] Temperature reached {target_temp} °C")

    def _handle_duration(self, duration):
        if duration == "continuous":
            print("[SIM] Continuous mode skipped in simulation.")
        elif duration > 0:
            print(f"[SIM] Holding {duration} min -> {duration} s")
            time.sleep(duration)


# ----------------------------------------------------------------------------
# 排程執行器
# ----------------------------------------------------------------------------
class StationRunner:
    """
    emit(event_tuple) 事件：
        ("status", text)
        ("chamber_start", step_idx, t)
        ("chamber_wait", step_idx)                 恆溫箱動作完成，等待測項結束
        ("chamber_done", step_idx, t)
        ("iteration", step_idx, n)                 loop 模式開始第 n 輪 (n >= 2)
        ("reset_step", step_idx)                   loop 新一輪，將該步驟的測項狀態清回 Pending
        ("node_start", node_id, t)
        ("node_done", node_id, t, status)          status: PASS/FAIL/ERROR/SKIP/UNKNOWN/DRY-RUN
    """

    def __init__(self, schedule_path, profile_path, chamber_ip, chamber_port, emit=None):
        self.schedule_path = Path(schedule_path).resolve()
        self.profile_path = profile_path
        self.default_ip = self.chamber_ip = chamber_ip          # station_schedule.json 沒寫時的預設值
        self.default_port = self.chamber_port = chamber_port
        self.emit = emit or (lambda ev: None)
        self.mode = MODE_SCHEDULE
        self.schedule = {}
        self.seq = None
        self.plan = []
        self.nodes = {}
        self.abort = threading.Event()
        self.abort_reason = ""
        self.param_file = ""
        self._stopped = False       # stop_on_fail 觸發後，跳過剩下的測項 (teardown 照跑)

    # -- 載入排程並建立執行計畫 ------------------------------------------------
    def _resolve(self, p):
        p = Path(os.path.expandvars(str(p)))
        return p if p.is_absolute() else (self.schedule_path.parent / p)

    def _load_schedule(self):
        """讀取排程檔，並套用其中的恆溫箱 IP / port (chamber_ip / chamber_port)"""
        self.schedule = load_or_create_schedule(str(self.schedule_path))
        self.chamber_ip = str(self.schedule.get("chamber_ip") or self.default_ip).strip()
        try:
            self.chamber_port = int(self.schedule.get("chamber_port") or self.default_port)
        except (TypeError, ValueError):
            print(f"[WARN] Invalid chamber_port {self.schedule.get('chamber_port')!r}, using {self.default_port}")
            self.chamber_port = int(self.default_port)
        return self.schedule

    def probe_chamber(self):
        """測試恆溫箱 TCP 連線，回傳 (是否連得上, 說明)。simulate_chamber=true 時視為連線。"""
        if not self.schedule:
            self._load_schedule()
        if self.schedule.get("simulate_chamber"):
            return True, "simulated"
        timeout = float(self.schedule.get("chamber_probe_timeout_s", 3) or 3)
        try:
            with socket.create_connection((self.chamber_ip, self.chamber_port), timeout=timeout):
                pass
            return True, "online"
        except OSError as e:
            return False, str(e) or e.__class__.__name__

    def detect_and_load(self):
        """偵測恆溫箱連線並依結果載入對應的執行計畫，回傳 mode"""
        self._load_schedule()
        print(f">> Checking chamber connection {self.chamber_ip}:{self.chamber_port} ...")
        ok, info = self.probe_chamber()
        if ok:
            print(f">> Chamber {info}. Mode: chamber schedule ({self.schedule_path.name})")
        else:
            print(f">> Chamber not reachable ({info}). Mode: all test cases in the parameter file (no chamber)")
        self.load(MODE_SCHEDULE if ok else MODE_STANDALONE)
        return self.mode

    def load(self, mode=MODE_SCHEDULE):
        self.mode = mode
        self._load_schedule()
        config_path = self._resolve(self.schedule.get("test_config", "test_config.json"))
        dry_run = bool(self.schedule.get("dry_run", False))
        self.plan, self.nodes = [], {}

        if mode == MODE_STANDALONE:
            self.seq = StationSequence(config_path, dry_run=dry_run)
            self.param_file = self.seq.param_file
            self.plan.append({"key": None, "name": STANDALONE_STEP_NAME, "timing": "standalone",
                              "start_delay_s": 0, "loop": False, "nodes": self.seq.full_tree("s0")})
        else:
            sched = self.schedule.get("schedule", {})
            has_functions = any(
                any(not (isinstance(e, dict) and e.get("skip") is True) for e in (sched.get(k) or {}).get("functions", []))
                for k, _ in STEPS)
            self.seq = StationSequence(config_path, dry_run=dry_run) if has_functions else None
            self.param_file = self.seq.param_file if self.seq else ""

            for s_idx, (key, display) in enumerate(STEPS):
                cfg = sched.get(key) or {}
                timing = str(cfg.get("timing", "parallel")).lower()
                if timing not in ("parallel", "after"):
                    print(f"[WARN] {key}: unknown timing '{timing}', using 'parallel'")
                    timing = "parallel"
                self.plan.append({
                    "key": key, "name": display, "timing": timing,
                    "start_delay_s": float(cfg.get("start_delay_s", 0) or 0),
                    "loop": bool(cfg.get("loop", False)) and timing == "parallel",
                    "nodes": self._build_nodes(cfg.get("functions", []), s_idx, display) if self.seq else []})

        # 建立索引與 parent 關係 (UI 展開 / 跟隨用)
        for s_idx, step in enumerate(self.plan):
            for top in step["nodes"]:
                self._index(top, None, s_idx, top.get("function", ""))
        return self.plan

    def _build_nodes(self, entries, s_idx, label):
        """functions 清單 → 樹節點 (支援字串或 {"name": ..., "skip": true})"""
        nodes = []
        for e_idx, entry in enumerate(entries or []):
            if isinstance(entry, dict):
                name = str(entry.get("name", ""))
                if entry.get("skip") is True:
                    print(f"[SKIP] {label}: {name}")
                    continue
            else:
                name = str(entry)
            kind, ref = self.seq.resolve(name)
            nid = f"s{s_idx}.e{e_idx}"
            if kind == "group":
                raw, section = self.seq.subsequences[ref]
                node = self.seq.group_node(raw, section, nid)
                if node:
                    nodes.append(node)
                else:
                    print(f"[WARN] {label}: subsequence '{ref}' has no test cases, skipped")
            elif kind == "case":
                nodes.append(self.seq.case_node(ref, nid))
            else:
                hint = self.seq.suggest(name)
                print(f"[WARN] {label}: '{name}' is not a subsequence or test case in {self.seq.param_file}"
                      f"{' (did you mean ' + repr(hint) + '?)' if hint else ''}, skipped")
        return nodes

    def _index(self, node, parent_id, s_idx, function):
        node["parent"] = parent_id
        node["step"] = s_idx
        node["function"] = function
        self.nodes[node["id"]] = node
        for c in node["children"]:
            self._index(c, node["id"], s_idx, function)

    def case_count(self):
        return sum(1 for n in self.nodes.values() if n["kind"] == "case")

    # -- 執行 ----------------------------------------------------------------
    def stop(self):
        self.abort.set()

    def run(self, sn):
        """依目前模式執行，回傳 {status: count}"""
        self.abort.clear()
        self.abort_reason = ""
        self._stopped = False
        if self.mode == MODE_STANDALONE:
            return self._run_standalone(sn)
        has_tests = any(step["nodes"] for step in self.plan)
        profile = load_or_create_profile(self.profile_path)
        if self.schedule.get("simulate_chamber"):
            controller = SimulatedChamber(ip=self.chamber_ip, port=self.chamber_port)
        else:
            controller = ChamberController(ip=self.chamber_ip, port=self.chamber_port)

        connected = False
        try:
            if has_tests:
                self.seq.sn = sn
                self.seq.results = []
                self.emit(("status", f"SN: {sn}  |  Launching test CLI..."))
                self.seq.initial()
                self.seq.set_voltage()

            self.emit(("status", f"SN: {sn}  |  Connecting to chamber..."))
            controller.connect()
            connected = True

            for idx, step in enumerate(self.plan):
                self._run_step(idx, step, controller, profile[step["key"]], sn)
        finally:
            if connected:
                controller.disconnect()
            if has_tests and self.seq is not None:
                try:
                    self.seq.write_summary()
                except Exception as e:
                    print(f"[WARN] Failed to write summary: {e}")
                self.seq.close()

        counts = {}
        for r in (self.seq.results if (has_tests and self.seq) else []):
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        return counts

    def _run_standalone(self, sn):
        """恆溫箱未連線：依序跑參數檔全部測項"""
        step = self.plan[0]
        if not step["nodes"]:
            raise RuntimeError(f"Chamber not connected and no test cases in {self.param_file}")
        self.seq.sn = sn
        self.seq.results = []
        try:
            self.emit(("status", f"SN: {sn}  |  No chamber  |  Launching test CLI..."))
            self.seq.initial()
            self.seq.set_voltage()
            self.emit(("chamber_start", 0, time.monotonic()))
            self._run_tests(0, step, threading.Event(), sn)
            if self.abort.is_set():
                raise RuntimeError(self.abort_reason or "Test aborted")
            self.emit(("chamber_done", 0, time.monotonic()))
        finally:
            try:
                self.seq.write_summary()
            except Exception as e:
                print(f"[WARN] Failed to write summary: {e}")
            self.seq.close()
        counts = {}
        for r in self.seq.results:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        return counts

    def _run_step(self, idx, step, controller, params, sn):
        self.emit(("chamber_start", idx, time.monotonic()))
        chamber_done = threading.Event()
        tests_active = threading.Event()
        errors = []

        def chamber_job():
            try:
                getattr(controller, step["key"])(params)
            except BaseException as e:      # noqa: 包含 KeyboardInterrupt 以外的所有錯誤
                errors.append(e)
                self.abort.set()
            finally:
                chamber_done.set()
                if tests_active.is_set() and not errors:
                    self.emit(("chamber_wait", idx))

        if not step["nodes"]:
            chamber_job()
        elif step["timing"] == "after":
            chamber_job()
            if not errors and not self.abort.is_set():
                self.emit(("chamber_wait", idx))
                self._run_tests(idx, step, chamber_done, sn)
        else:
            th = threading.Thread(target=chamber_job, daemon=True, name=f"chamber-{step['key']}")
            th.start()
            if step["start_delay_s"] > 0:
                print(f">> Tests for '{step['name']}' start in {step['start_delay_s']:g}s")
                chamber_done.wait(step["start_delay_s"])     # 恆溫箱先結束就提早開始
            if not self.abort.is_set():
                tests_active.set()
                if chamber_done.is_set() and not errors:
                    self.emit(("chamber_wait", idx))
                self._run_tests(idx, step, chamber_done, sn)
                tests_active.clear()
            if not (self.abort.is_set() and not errors):
                th.join()           # 測項中止 (CLI 無回應) 時不等恆溫箱持溫結束

        if errors:
            raise errors[0]
        if self.abort.is_set():
            raise RuntimeError(self.abort_reason or "Test aborted")
        self.emit(("chamber_done", idx, time.monotonic()))

    def _run_tests(self, idx, step, chamber_done, sn):
        iteration = 1
        while True:
            if iteration > 1:
                self.emit(("reset_step", idx))
                self.emit(("iteration", idx, iteration))
                print(f"\n>> {step['name']}: loop iteration {iteration}")
            for top in step["nodes"]:
                print(f"\n=== [{step['name']}] {top['name']} ===")
                ctx = {"stopped": False, "sn": sn, "step": step["name"], "iteration": iteration}
                self._run_node(top, ctx)
            if not step["loop"] or chamber_done.is_set() or self.abort.is_set():
                break
            iteration += 1

    def _run_node(self, node, ctx):
        if self.abort.is_set():
            self._skip(node)
            return "SKIP"
        if self._stopped and not any(n["kind"] == "case" and n["section"] == "teardown"
                                     for n in iter_nodes(node)):
            self._skip(node)        # stop_on_fail 之後只剩 teardown 會執行
            return "SKIP"
        self.emit(("node_start", node["id"], time.monotonic()))
        if node["kind"] == "case":
            status = self._run_case(node, ctx)
        else:
            status = aggregate([self._run_node(c, ctx) for c in node["children"]])
        self.emit(("node_done", node["id"], time.monotonic(), status))
        return status

    def _run_case(self, node, ctx):
        try:
            res = self.seq.run_testcase(node["uid"], node["subsequence"], node["section"])
        except CliNotResponding as e:
            # CLI 沒有回到提示字元，無法再送指令 → 整個流程中止
            self.abort_reason = f"CLI not responding: {e}"
            self.seq._run_info["aborted"] = str(e)
            print(f"\n[ABORT] {e}")
            self.abort.set()
            return "ERROR"
        res.update(sn=ctx["sn"], chamber_step=ctx["step"], iteration=ctx["iteration"])
        status = res["status"]
        if (self.seq.cfg.get("stop_on_fail") and not self._stopped
                and node["section"] != "teardown" and status in FAIL_STATUSES):
            self._stopped = True
            self.seq._run_info["aborted"] = f"stop_on_fail at {node['uid']}"
            print("  stop_on_fail=true, skipping remaining tests (teardown will still run)")
        return status

    def _skip(self, node):
        for n in iter_nodes(node):
            self.emit(("node_done", n["id"], None, "SKIP"))
