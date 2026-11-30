# -*- coding: utf-8 -*-
"""
station_runner.py  (ras-https-bridge 版)

依 station_schedule.json 排程執行恆溫箱 (chamber_control) 與測項。
測項不再透過 CLI / test_sequence.py，而是 import run_ras_sequence.py，經 ras-https-bridge 呼叫 sequencer：
    每個 param json：Precheck → SetSequence(param json) → SetLimits → SetDutInputVoltage
                     → StartSequence(operator, dut_id=SN) → 等待結束 → 等客人資料夾生出 log
所有 param json 跑完後，把各自的客人 log 合併成一個：{sn}_{datetime}_{PASS/FAIL/ERROR}.json

不含任何 GUI 程式碼：執行過程透過 emit(event) 回呼通知外部 (ESS_STATION 的 UI)。

station_schedule.json 重點欄位：
    "dut_voltage": 13.5                 最上方的電壓：恆溫箱沒連上 (standalone) 時使用，也是各步驟沒寫時的預設值
    "schedule": {
        "low_temp_test": {"timing": "parallel", "start_delay_s": 300, "loop": false, "dut_voltage": 9.0,
                          "functions": ["ESS_02_can_echo_tests.json", {"name": "ESS_03_lin_echo_tests.json", "skip": true}]}
    }
functions 填分割好的 param json 檔名 (相對 param_dir，或絕對路徑)。

timing:
    "parallel" (預設)  恆溫箱步驟開始後 (等 start_delay_s 秒) 同時執行測項
    "after"            恆溫箱步驟 (含到溫 / 持溫) 完成後才執行測項
每個步驟都會等「恆溫箱動作」與「測項」都完成，才進到下一個恆溫箱步驟。
loop: true  (只對 parallel 有效) 測項跑完若恆溫箱步驟還沒結束，就重複執行直到結束。

執行模式 (每次 Run 前自動偵測恆溫箱連線)：
    恆溫箱連得上  → MODE_SCHEDULE   依 schedule 跑恆溫箱步驟 + 各步驟的 param json (各步驟的 dut_voltage)
    恆溫箱連不上  → MODE_STANDALONE 不跑恆溫箱，依序跑 standalone_functions
                     (沒填就用 schedule 裡出現過的所有 param json，去除重複)，電壓用最上方的 dut_voltage
"""

__version__ = "2026.11.30"   # ESS_STATION.py 會檢查，檔案要一起更新

import json
import os
import re
import socket
import threading
import time
from datetime import datetime
from pathlib import Path

from chamber_control import ChamberController, load_or_create_profile
import run_ras_sequence as rr
from log_merge import (norm_outcome, overall, build_merged, write_merged, load_log, outcome_from_name,
                       write_temp_csv,
                       safe_name as _safe)

REQUIRES_RR = "0.4.0"   # 最低版本；Launcher 附的較新版 (例如 0.6.6) 只要函式都在也可以用
_NEEDED = ("RasBridge", "RasError", "precheck", "stage_sequence", "stage_limits", "verify",
           "set_voltage", "start_raw", "guid_params")


def _ver(v):
    try:
        return tuple(int(x) for x in str(v).split(".")[:3])
    except ValueError:
        return (0,)


_missing = [a for a in _NEEDED if not hasattr(rr, a)]
if _ver(getattr(rr, "__version__", "0")) < _ver(REQUIRES_RR) or _missing:
    raise ImportError(f"run_ras_sequence.py {getattr(rr, '__version__', 'none')} loaded from {rr.__file__}, "
                      f"need >= {REQUIRES_RR}" + (f" (missing: {', '.join(_missing)})" if _missing else "")
                      + ". Put the matching run_ras_sequence.py next to station_runner.py.")



def setup_bridge_transport(url, cafile=""):
    """
    bridge 連線設定 (不修改客人的 run_ras_sequence.py)：
      - https：bridge 用自簽憑證。有填 bridge_cafile (bridge 資料夾的 tls\\bridge-cert.pem) 就驗證憑證，
        沒填就不驗證 (等同 curl -k)
      - localhost / 127.0.0.1：不經過 Windows / 環境變數的 proxy，避免被 proxy 擋掉
    """
    import ssl
    import urllib.parse
    import urllib.request
    u = urllib.parse.urlparse(str(url))
    handlers = []
    if u.scheme.lower() == "https":
        cafile = str(cafile or "").strip()
        if cafile:
            if not Path(cafile).is_file():
                raise RuntimeError(f"bridge_cafile not found: {cafile} "
                                   "(the bridge writes tls\\bridge-cert.pem in the folder it was started from)")
            ctx = ssl.create_default_context(cafile=cafile)
        else:
            ctx = ssl._create_unverified_context()
        handlers.append(urllib.request.HTTPSHandler(context=ctx))
    if (u.hostname or "").lower() in ("localhost", "127.0.0.1", "::1"):
        handlers.append(urllib.request.ProxyHandler({}))
    urllib.request.install_opener(urllib.request.build_opener(*handlers))


SEQUENCER_RE = re.compile(r"^[\w-]+/socket\d+/\w+_sequencer(-\w+)?$")


def bridge_precheck(ras, bridge, component):
    """
    precheck (isConnected / isSequenceRunning)；失敗時再查 IOManager/enumerateComponents，
    把原因翻成看得懂的訊息 (文件 SIQ-MTE-TPR-00005 5.4.10 / 5.5)
    """
    try:
        rr.precheck(ras)
        return
    except Exception as e:
        first = e
    msg = str(first)
    low = msg.lower()
    if "already running" in low:
        raise RuntimeError(f"{msg}\n -> Another client (LTA Tester UI / Launcher) is running a sequence. "
                           "Wait for it to finish or abort it there.")
    if isinstance(first, OSError) or "refused" in low or "timed out" in low or "urlopen error" in low:
        if "certificate" in low or "ssl" in low:
            hint = ("TLS certificate error: bridge_cafile must point to tls\\bridge-cert.pem in the folder "
                    "the bridge was started from, or leave bridge_cafile empty (no certificate check)")
        else:
            hint = (f"Cannot reach the bridge at {bridge}:\n"
                    "  1. Start RAS / LTA Tester first, then start ras-https-bridge.exe with the Launcher's "
                    "launch.bat (keep its window open)\n"
                    "  2. Make sure no other program uses port 8443; check ras-https-bridge-logs\\ for errors\n"
                    "  3. Manual test: curl.exe -k https://localhost:8443/v1/IOManager/enumerateComponents")
        raise RuntimeError(f"{msg}\n -> {hint}") from first
    # bridge answers, but the sequencer has a problem: list the sequencers on this tester
    try:
        base = str(bridge).rstrip("/")
        names = rr.RasBridge(base, "IOManager", timeout_s=30).call("enumerateComponents") or []
        seqs = [n for n in names if isinstance(n, str) and SEQUENCER_RE.match(n)]
    except Exception as e2:
        raise RuntimeError(f"{msg}\n -> IOManager/enumerateComponents also failed: {e2}\n"
                           "    Check that RAS / LTA Tester is running (the bridge needs MQTT 127.0.0.1:5001)") from first
    if component.strip("/") not in names:
        raise RuntimeError(f"{msg}\n -> Component {component!r} is not on this tester. "
                           f"Available sequencers: {', '.join(seqs) or '(none)'}\n"
                           "    Set 'component' in station_schedule.json to one of them") from first
    raise RuntimeError(f"{msg}\n -> {component} is listed but not connected (isConnected false): check that "
                       "RAS / LTA Tester and the sequencer package are running") from first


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
    "chamber_ip": "192.168.121.100",
    "chamber_port": 2049,
    "simulate_chamber": False,
    "chamber_probe_timeout_s": 3,
    "dry_run": False,
    "bridge": "https://localhost:8443/v1",
    "bridge_cafile": "",
    "component": "vw_zonals/socket0/pzm_sequencer",
    "operator": "IEC",
    "limits_file": "pzm_limits.json",
    "allow_missing_limits": False,
    "param_dir": "params",
    "customer_log_dir": "",
    "customer_log_recursive": True,
    "customer_log_watch": "auto",
    "fallback_scan_s": 30,
    "log_wait_s": 180,
    "run_timeout_min": 60,
    "poll_s": 2.0,
    "merged_log_dir": "logs",
    "merged_log_indent": 2,
    "stop_on_fail": False,
    "route_check": {"enabled": True, "dir": "C:\\MIS", "exe": "mis.exe", "input": "sn-in.json",
                    "output": "sn-out.json", "timeout_s": 60},
    "temp_log_interval_s": 10,
    "precheck_each_item": False,
    "verify_staging": False,
    "stop_chamber_on_abort": True,
    "temp_log_csv": True,
    "annotate_test_case_temp": True,
    "dut_voltage": 13.5,
    "standalone_functions": [],
    "schedule": {k: {"timing": "after" if k in ("initial_test", "final_verification") else "parallel",
                     "start_delay_s": 300 if k in ("low_temp_test", "high_temp_test") else 0,
                     "loop": False, "dut_voltage": 13.5, "functions": []} for k, _ in STEPS},
}

FAIL_STATUSES = ("FAIL", "ERROR")

TEMP_CSV_SUBDIR = "temperature"     # 溫度 CSV：merged_log_dir 底下的子資料夾

MODE_SCHEDULE = "schedule"          # 恆溫箱連線：station_schedule.json
MODE_STANDALONE = "standalone"      # 恆溫箱未連線：standalone_functions，最上方電壓
STANDALONE_STEP_NAME = "No Chamber"


def load_or_create_schedule(file_path):
    if not os.path.exists(file_path):
        print(f"Schedule '{file_path}' not found. Creating default schedule...")
        with open(file_path, "w", encoding="utf-8") as f:
            json.dump(DEFAULT_SCHEDULE, f, indent=4)
        return json.loads(json.dumps(DEFAULT_SCHEDULE))
    print(f"Loading schedule from '{file_path}'...")
    with open(file_path, "r", encoding="utf-8-sig") as f:
        return json.load(f, object_pairs_hook=_warn_duplicate_keys)


def _warn_duplicate_keys(pairs):
    """JSON 同一層出現重複的 key 時，只有最後一個會生效 → 在 Log 提醒"""
    seen = {}
    for k, v in pairs:
        if k in seen:
            print(f"[WARN] station_schedule.json: duplicate key '{k}' - only the LAST one is used. "
                  f"To test several voltages use a list, e.g. \"dut_voltage\": [13.5, 9]")
        seen[k] = v
    return seen


def voltage_list(value, default):
    """dut_voltage 可填一個數字或清單 ([13.5, 9])；沒填用 default"""
    if value in (None, "", []):
        return list(default)
    if isinstance(value, (list, tuple)):
        return [float(v) for v in value]
    return [float(value)]


def fmt_volts(volts):
    return " / ".join(f"{v:g}" for v in volts) + " V"


def iter_nodes(node):
    yield node
    for c in node.get("children", []):
        yield from iter_nodes(c)


# ----------------------------------------------------------------------------
# 模擬恆溫箱 (simulate_chamber=true)：不連線，1 分鐘以 1 秒計
# ----------------------------------------------------------------------------
class SimulatedChamber(ChamberController):
    def connect(self):
        print("[SIM] Chamber simulated (1 min = 1 s).")

    def disconnect(self):
        print("[SIM] Chamber disconnected.")

    _sim_target = 25.0
    _sim_temp = 25.0
    _sim_t = None

    def _sim_read(self):
        """模擬溫度：以 20 °C / 秒 (= 模擬時間 20 °C/min) 往目標溫度移動"""
        now = time.monotonic()
        if self._sim_t is not None:
            step = 20.0 * (now - self._sim_t)
            d = self._sim_target - self._sim_temp
            self._sim_temp += max(-step, min(step, d))
        self._sim_t = now
        return round(self._sim_temp, 2)

    def _send_command(self, cmd_id, arglist, description=""):
        args = list(arglist)
        if cmd_id == "11004":
            return f"1 | {self._sim_read()}"
        if cmd_id == "11001" and len(args) >= 2:
            self._sim_read()
            self._sim_target = float(args[1])
        print(f"[SIM][{description}] -> {cmd_id} {args}")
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
# 客人 log 監看
# ----------------------------------------------------------------------------
class CustomerLogWatcher:
    """在 customer_log_dir 找 trigger 之後新出現、而且屬於這次 run 的 log (guid 相同，或 dut_id 相同)

    方式 (customer_log_watch)：
        "auto"  (預設) 有安裝 watchdog → 看門狗收檔案事件，只檢查有變動的檔案；
                       另外每 fallback_scan_s 秒與等待超時前做一次完整掃描保底 (防止漏事件)
                       沒安裝 watchdog → 自動退回 "poll"
        "poll"         每秒完整掃描一次 (只讀修改時間，時間符合才開檔)
    """

    CORRUPT_SETTLE_S = 5.0      # 讀不出 JSON 且停止變動超過幾秒 → 視為損毀

    def __init__(self, folder, recursive=True, mode="auto", fallback_scan_s=30.0):
        self.folder = Path(folder) if folder else None
        self.recursive = recursive
        self.fallback_scan_s = float(fallback_scan_s)
        self._rejected = {}         # path -> (mtime, size)：已確認不是這次 run 的檔案，不再重複解析
        self._pending = set()       # 看門狗回報有變動、尚未確認的檔案
        self._bad = {}              # 讀不出 JSON 的檔案 -> ((mtime, size), 開始停止變動的時間)
        self._plock = threading.Lock()
        self._observer = None
        self._last_full = 0.0
        self.mode = "poll"
        if str(mode).lower() == "auto" and self.usable():
            self._start_watchdog()

    def usable(self):
        return self.folder is not None and self.folder.is_dir()

    # -- 看門狗 ----------------------------------------------------------------
    def _start_watchdog(self):
        try:
            from watchdog.observers import Observer
            from watchdog.events import FileSystemEventHandler
        except ImportError:
            print("  [INFO] watchdog not installed (pip install watchdog) - polling customer_log_dir")
            return
        watcher = self

        class _Handler(FileSystemEventHandler):
            def on_any_event(self, event):
                if event.is_directory:
                    return
                for p in (getattr(event, "dest_path", None), event.src_path):
                    if p and str(p).lower().endswith(".json"):
                        with watcher._plock:
                            watcher._pending.add(os.path.normpath(str(p)))

        try:
            self._observer = Observer()
            self._observer.schedule(_Handler(), str(self.folder), recursive=self.recursive)
            self._observer.daemon = True
            self._observer.start()
            self.mode = "watchdog"
            print(f"  Watching customer_log_dir with watchdog (full scan every {self.fallback_scan_s:g} s as backup)")
        except Exception as e:
            self._observer = None
            print(f"  [WARN] watchdog could not start ({e}) - polling customer_log_dir")

    def close(self):
        if self._observer is not None:
            try:
                self._observer.stop()
                self._observer.join(timeout=5)
            except Exception:
                pass
            self._observer = None

    def _pending_candidates(self, since):
        with self._plock:
            paths, self._pending = self._pending, set()
        out = []
        for p in paths:
            try:
                st = os.stat(p)
            except OSError:
                continue
            if st.st_mtime >= since and self._rejected.get(p) != (st.st_mtime, st.st_size):
                out.append((p, st))
        return out

    def _requeue(self, paths):
        """還在寫入 (JSON 不完整) 的檔案放回待檢查清單"""
        if self.mode == "watchdog" and paths:
            with self._plock:
                self._pending.update(paths)

    def _candidates(self, since):
        walker = os.walk(self.folder) if self.recursive else [(str(self.folder), [], os.listdir(self.folder))]
        for dirpath, _dirs, files in walker:
            for fn in files:
                if not fn.lower().endswith(".json"):
                    continue
                p = os.path.join(dirpath, fn)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                if st.st_mtime >= since and self._rejected.get(p) != (st.st_mtime, st.st_size):
                    yield p, st

    def find(self, since, guid, sn, full=False):
        """回傳 (path, data) 或 None。檔案還在寫入 (JSON 不完整) 時下次再試；
        log 損毀 (停止變動後仍不是合法 JSON) 但含這次 run 的 guid → 回傳 (path, None)。
        full=True：強制完整掃描 (等待超時前的最後一次保底)"""
        if not self.usable():
            return None
        now = time.monotonic()
        if self.mode == "watchdog" and not full and now - self._last_full < self.fallback_scan_s:
            cands = self._pending_candidates(since)
        else:
            self._pending_candidates(since)     # 完整掃描會涵蓋待檢查清單，一併清空
            cands = list(self._candidates(since))
            self._last_full = now
        retry = []
        for p, st in sorted(cands, key=lambda x: x[1].st_mtime):
            data, _err = load_log(p)
            if data is None:
                # 讀不出 JSON：通常是還在寫入 → 下一輪再讀。
                # 檔案已停止變動 CORRUPT_SETTLE_S 秒仍讀不出 → 視為損毀，用原始 bytes 比對 guid / SN
                sig = (st.st_mtime, st.st_size)
                first_seen = self._bad.get(p, (None, now))
                if first_seen[0] != sig:
                    self._bad[p] = (sig, now)
                    retry.append(p)
                    continue
                if now - first_seen[1] < self.CORRUPT_SETTLE_S:
                    retry.append(p)
                    continue
                try:
                    raw = Path(p).read_bytes()
                except OSError:
                    retry.append(p)
                    continue
                # guid 在檔案前段 (parent_guid) 就會出現；找不到時改比 SN，但只接受觸發後才寫的檔案
                by_guid = bool(guid) and guid.encode("utf-8") in raw
                by_sn = bool(sn) and str(sn).encode("utf-8") in raw and st.st_mtime >= since + 2
                if by_guid or by_sn:
                    self._requeue(retry)
                    return p, None              # 屬於這次 run，但內容損毀
                self._rejected[p] = sig
                continue
            if not isinstance(data, dict):
                self._rejected[p] = (st.st_mtime, st.st_size)
                continue
            if guid:
                ok = data.get("guid") == guid
            else:
                ok = str((data.get("metadata") or {}).get("dut_id", "")) == str(sn)
            if ok:
                self._requeue(retry)
                return p, data
            self._rejected[p] = (st.st_mtime, st.st_size)
        self._requeue(retry)
        return None


# ----------------------------------------------------------------------------
# 停止按鈕：讓恆溫箱的等待 (到溫 / 持溫) 可以被中斷
# ----------------------------------------------------------------------------
class StopRequested(Exception):
    """按下 Stop (或其他原因中止) 時，中斷恆溫箱等待用"""


def make_interruptible(controller, stop_event):
    """把 chamber_control 裡用 time.sleep 的等待改成可被 stop_event 中斷 (不修改 chamber_control.py)"""
    minute = 1.0 if isinstance(controller, SimulatedChamber) else 60.0     # 模擬：1 分鐘 = 1 秒

    def handle_duration(duration):
        if duration == "continuous":
            print(">> Continuous mode. Holding temperature until Stop is pressed.")
            stop_event.wait()
            raise StopRequested("stopped")
        if duration > 0:
            print(f">> Holding for {duration} minute(s)...")
            if stop_event.wait(duration * minute):
                raise StopRequested("stopped")
        else:
            print(">> Instant step (Duration 0).")

    controller._handle_duration = handle_duration

    if not isinstance(controller, SimulatedChamber):
        def wait_for_temp(target_temp, tolerance=0.5, poll_interval=5):
            print(f">> Waiting for temperature to reach {target_temp} °C (Tolerance: ±{tolerance} °C)...")
            while True:
                if stop_event.is_set():
                    raise StopRequested("stopped")
                current = controller.get_actual_temp()
                diff = abs(current - target_temp)
                if diff <= tolerance:
                    print(f">> Target temperature reached! Current: {current:.2f} °C")
                    return
                print(f"   Current: {current:.2f} °C | Target: {target_temp} °C (Diff: {diff:.2f} °C). "
                      f"Waiting {poll_interval}s...")
                if stop_event.wait(poll_interval):
                    raise StopRequested("stopped")

        controller.wait_for_temp = wait_for_temp
    return controller


def stop_chamber(controller):
    """中止時讓恆溫箱回到安全狀態：清除升降溫斜率並停止恆溫箱"""
    for cmd, args, desc in (("11072", ["1", "0.0"], "Reset Gradient Down"),
                            ("11068", ["1", "0.0"], "Reset Gradient Up"),
                            ("14001", ["1", "0"], "Stop Chamber")):
        try:
            controller._send_command(cmd, args, desc)
        except Exception as e:
            print(f"  [WARN] {desc} failed: {e}")


# ----------------------------------------------------------------------------
# 恆溫箱溫度紀錄
# ----------------------------------------------------------------------------
def make_thread_safe(controller):
    """恆溫箱只有一條 TCP 連線：恆溫箱步驟與溫度紀錄兩個執行緒共用，送指令時加鎖避免回應錯亂"""
    lock = threading.RLock()
    orig = controller._send_command

    def locked(cmd_id, arglist, description=""):
        with lock:
            return orig(cmd_id, arglist, description)

    controller._send_command = locked
    controller._io_lock = lock
    controller._raw_send = orig
    return controller


def read_temp_quiet(controller):
    """讀實際溫度 (11004)，不印到 Log (每 N 秒一次，避免洗版)"""
    if isinstance(controller, SimulatedChamber):
        return controller._sim_read()
    with controller._io_lock:
        cmd = b"11004" + controller.delim + b"1" + controller.delim + b"1" + controller.cr
        controller.client_socket.send(cmd)
        data = controller.client_socket.recv(512)
    parts = data.replace(controller.delim, b" | ").decode("latin-1").strip().split("|")
    if len(parts) >= 2 and parts[0].strip() == "1":
        return float(parts[1].strip())
    raise RuntimeError(f"bad temperature reply: {data!r}")


class TempLogger:
    """測試期間每 interval 秒記錄一次恆溫箱實際溫度"""

    def __init__(self, controller, interval_s, step_info, on_sample=None):
        self.controller = controller
        self.on_sample = on_sample      # 每讀到一筆溫度就回呼 (UI 顯示當前溫度)
        self.interval_s = float(interval_s)
        self.step_info = step_info      # () -> (步驟名稱, 目標溫度)
        self.samples = []
        self._stop = threading.Event()
        self._th = None
        self._errors = 0

    def sample(self):
        try:
            v = read_temp_quiet(self.controller)
        except Exception as e:      # noqa: 讀不到就略過這筆，不影響測試
            self._errors += 1
            if self._errors in (1, 10, 100):
                print(f"  [WARN] chamber temperature read failed ({self._errors}x): {e}")
            return None
        step, target = self.step_info()
        now = time.time()
        self.samples.append({"t": round(now, 3), "time": datetime.fromtimestamp(now).isoformat(timespec="seconds"),
                             "step": step, "target": target, "actual": v})
        if self.on_sample:
            self.on_sample(v)
        return v

    def _loop(self):
        while not self._stop.is_set():
            self.sample()
            self._stop.wait(self.interval_s)

    def start(self):
        if self.interval_s > 0:
            self._th = threading.Thread(target=self._loop, daemon=True, name="temp-logger")
            self._th.start()
            print(f">> Logging chamber temperature every {self.interval_s:g} s")

    def stop(self):
        self._stop.set()
        if self._th:
            self._th.join(timeout=5)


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
        ("reset_step", step_idx)                   loop 新一輪，將該步驟的項目狀態清回 Pending
        ("node_start", node_id, t)                 一個 param json 開始 (觸發)
        ("node_done", node_id, t, status)          客人 log 生出 (t = log 出現時間)；status: PASS/FAIL/ERROR/SKIP/DRY-RUN
    """

    def __init__(self, schedule_path, profile_path, chamber_ip, chamber_port, emit=None):
        self.schedule_path = Path(schedule_path).resolve()
        self.profile_path = profile_path
        self.default_ip = self.chamber_ip = chamber_ip
        self.default_port = self.chamber_port = chamber_port
        self.emit = emit or (lambda ev: None)
        self.mode = MODE_SCHEDULE
        self.schedule = {}
        self.plan = []
        self.nodes = {}
        self.abort = threading.Event()
        self.abort_reason = ""
        self.param_file = ""            # UI 相容：顯示用
        self.ras = None
        self.active_guid = None         # 執行中的 run (False = 沒有)
        self.records = []               # 每個 param json 的執行紀錄 (合併 log 用)
        self.temp_logger = None         # 恆溫箱溫度紀錄 (只有恆溫箱模式)
        self._cur_step = ("", None)     # (目前恆溫箱步驟, 目標溫度)
        self.last_merged = None
        self.last_overall = None
        self._stopped = False
        self._lock = threading.Lock()

    # -- 設定 ------------------------------------------------------------------
    def _resolve(self, p, base=None):
        p = Path(os.path.expandvars(str(p)))
        return p if p.is_absolute() else ((base or self.schedule_path.parent) / p)

    def cfg(self, key, default=None):
        v = self.schedule.get(key, DEFAULT_SCHEDULE.get(key, default))
        return default if v is None else v

    def top_voltages(self):
        """最上方的 dut_voltage (數字或清單)"""
        return voltage_list(self.cfg("dut_voltage", 13.5), [13.5])

    def top_voltage(self):
        return self.top_voltages()[0]

    def _load_schedule(self):
        self.schedule = load_or_create_schedule(str(self.schedule_path))
        self.chamber_ip = str(self.schedule.get("chamber_ip") or self.default_ip).strip()
        try:
            self.chamber_port = int(self.schedule.get("chamber_port") or self.default_port)
        except (TypeError, ValueError):
            print(f"[WARN] Invalid chamber_port {self.schedule.get('chamber_port')!r}, using {self.default_port}")
            self.chamber_port = int(self.default_port)
        return self.schedule

    def probe_chamber(self):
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
        self._load_schedule()
        print(f">> Checking chamber connection {self.chamber_ip}:{self.chamber_port} ...")
        ok, info = self.probe_chamber()
        if ok:
            print(f">> Chamber {info}. Mode: chamber schedule ({self.schedule_path.name})")
        else:
            print(f">> Chamber not reachable ({info}). Mode: no chamber, "
                  f"all param files at {fmt_volts(self.top_voltages())}")
        self.load(MODE_SCHEDULE if ok else MODE_STANDALONE)
        return self.mode

    # -- 執行計畫 --------------------------------------------------------------
    def load(self, mode=MODE_SCHEDULE):
        self.mode = mode
        self._load_schedule()
        self.param_dir = self._resolve(self.cfg("param_dir", "params"))
        self.limits_path = self._resolve(self.cfg("limits_file", "pzm_limits.json"))
        self.plan, self.nodes = [], {}
        sched = self.schedule.get("schedule", {})

        if mode == MODE_STANDALONE:
            entries = self.schedule.get("standalone_functions") or []
            if not entries:                     # 沒填 → schedule 中所有出現過的 param json (去重複)
                seen = set()
                for key, _ in STEPS:
                    st = sched.get(key) or {}
                    for e in st.get("functions", []) + [f for cp in st.get("checkpoints") or []
                                                        if isinstance(cp, dict) for f in cp.get("functions", [])]:
                        name = e.get("name") if isinstance(e, dict) else e
                        if isinstance(e, dict) and e.get("skip") is True:
                            continue
                        if name and name not in seen:
                            seen.add(name)
                            entries.append(name)
            volts = self.top_voltages()
            self.param_file = f"{len(entries)} param file(s)"
            self.plan.append({"key": None, "name": STANDALONE_STEP_NAME, "timing": "standalone",
                              "start_delay_s": 0, "loop": False, "voltages": volts,
                              "voltage_text": fmt_volts(volts),
                              "nodes": self._nodes_for_voltages(entries, 0, STANDALONE_STEP_NAME, volts)})
        else:
            for key, display in STEPS:
                cfg = sched.get(key) or {}
                timing = str(cfg.get("timing", "parallel")).lower()
                if timing not in ("parallel", "after"):
                    print(f"[WARN] {key}: unknown timing '{timing}', using 'parallel'")
                    timing = "parallel"
                volts = voltage_list(cfg.get("dut_voltage"), self.top_voltages())
                common = {"key": key, "timing": timing,
                          "start_delay_s": float(cfg.get("start_delay_s", 0) or 0),
                          "loop": bool(cfg.get("loop", False)) and timing == "parallel",
                          "functions": cfg.get("functions", []), "voltages": volts}
                cps = self._checkpoints(key, cfg)
                if not cps:
                    self._add_step(dict(common, name=display, chamber=("step",)))
                    continue
                # 升降溫中途的 checkpoint：分段升降溫 → 到點持溫跑 checkpoint 測項 → 繼续下一段
                prev = None                     # None = chamber_profile 的 start_temp / target_temp
                # loop=false：ramp 的 functions 整段只跑一輪 (放在第一段)，後面的升降溫段不再重跑
                later = dict(common, functions=[]) if not common["loop"] else common
                for c_idx, cp in enumerate(cps):
                    self._add_step(dict(common if c_idx == 0 else later, name=f"{display} → {cp['temp']:g}°C",
                                        chamber=("segment", prev, cp["temp"])))
                    prev = cp["temp"]
                    cp_volts = voltage_list(cp.get("dut_voltage"), volts)
                    self._add_step({"key": key, "name": f"{cp['name']} @ {cp['temp']:g}°C",
                                    "timing": "after", "start_delay_s": 0, "loop": False,
                                    "functions": cp.get("functions", []), "voltages": cp_volts,
                                    "chamber": ("hold", cp["temp"], cp.get("soak_min", 0),
                                                float(cp.get("tolerance", 1.0)))})
                self._add_step(dict(later, name=f"{display} → end", chamber=("segment", prev, None)))
            self.param_file = self.param_dir.name

        for s_idx, step in enumerate(self.plan):
            for n in step["nodes"]:
                n["parent"], n["step"] = None, s_idx
                self.nodes[n["id"]] = n
        if self.case_count() and not self.limits_path.is_file() and not self.cfg("dry_run"):
            print(f"[WARN] limits_file not found: {self.limits_path}")
        return self.plan

    RAMP_KEYS = ("ramp_down", "ramp_up", "return_ambient")

    def _checkpoints(self, key, cfg):
        """ramp 步驟的 checkpoints：依升降溫方向排序；不在 ramp 範圍內的會被忽略"""
        raw = cfg.get("checkpoints") or []
        if not raw:
            return []
        if key not in self.RAMP_KEYS:
            print(f"[WARN] {key}: checkpoints only work on ramp steps {self.RAMP_KEYS}, ignored")
            return []
        prof = load_or_create_profile(self.profile_path).get(key, {})
        start, end = float(prof.get("start_temp", 0)), float(prof.get("target_temp", 0))
        lo, hi = min(start, end), max(start, end)
        cps = []
        for i, cp in enumerate(raw):
            if not isinstance(cp, dict) or cp.get("skip") is True or "temp" not in cp:
                continue
            t = float(cp["temp"])
            if not lo < t < hi:
                print(f"[WARN] {key}: checkpoint {t:g}°C is outside {start:g} → {end:g}°C, ignored")
                continue
            cps.append(dict(cp, temp=t, name=str(cp.get("name") or f"Checkpoint {i + 1}")))
        cps.sort(key=lambda c: c["temp"], reverse=end < start)
        return cps

    def _add_step(self, step):
        s_idx = len(self.plan)
        step["nodes"] = self._nodes_for_voltages(step.pop("functions"), s_idx, step["name"], step["voltages"])
        used = list(dict.fromkeys(n["voltage"] for n in step["nodes"]))     # 實際用到的電壓 (依執行順序)
        step["voltage_text"] = fmt_volts(used or step["voltages"])
        self.plan.append(step)

    def _nodes_for_voltages(self, entries, s_idx, label, volts):
        """
        dut_voltage 是清單時：整串 functions 依序每個電壓各跑一輪 (先全部 13.5 V，再全部 9 V ...)
        個別項目寫 {"name": "...", "dut_voltage": 9} 時，該項目只用自己的電壓 (清單 = 依序各跑一次)，
        放在第一輪的原位置，不會跟著步驟電壓重複跑
        """
        own = any(isinstance(e, dict) and e.get("dut_voltage") not in (None, "", []) for e in entries or [])
        nodes = []
        for v_idx, v in enumerate(volts):
            nodes += self._build_nodes(entries, s_idx, label, v, tag=f"v{v_idx}",
                                       show_v=len(volts) > 1 or own, first_pass=v_idx == 0)
        return nodes

    def _build_nodes(self, entries, s_idx, label, voltage, tag="v0", show_v=False, first_pass=True):
        """functions → 每個 param json 一個節點 (沒有子節點)"""
        nodes = []
        for e_idx, entry in enumerate(entries or []):
            if isinstance(entry, dict):
                name = str(entry.get("name") or entry.get("file") or "")
                if entry.get("skip") is True:
                    if first_pass:
                        print(f"[SKIP] {label}: {name}")
                    continue
                if entry.get("dut_voltage") not in (None, "", []):
                    if not first_pass:
                        continue
                    for o_idx, ov in enumerate(voltage_list(entry["dut_voltage"], [voltage])):
                        nodes += [dict(n, id=f"{n['id']}.o{o_idx}") for n in
                                  self._build_nodes([name], s_idx, label, ov, tag=f"{tag}.e{e_idx}", show_v=True)]
                    continue
            else:
                name = str(entry)
            if not name:
                continue
            path = self._resolve(name, self.param_dir)
            if not path.is_file() and not name.lower().endswith(".json"):
                path = self._resolve(name + ".json", self.param_dir)
            if not path.is_file():
                print(f"[WARN] {label}: param file not found: {path}, skipped")
                continue
            try:
                seq = json.loads(path.read_text(encoding="utf-8-sig"))
            except ValueError as e:
                print(f"[WARN] {label}: {path.name} is not valid JSON ({e}), skipped")
                continue
            if not seq.get("setup") or not seq.get("teardown"):
                print(f"[WARN] {label}: {path.name} has no setup or teardown subsequence")
            nodes.append({"id": f"s{s_idx}.{tag}.e{e_idx}", "kind": "case",
                          "name": f"{path.name}  @ {voltage:g} V" if show_v else path.name,
                          "file": path.name, "seq_name": seq.get("name", ""), "path": str(path),
                          "voltage": voltage, "children": []})
        return nodes

    def case_count(self):
        return len(self.nodes)

    # -- 控制 ------------------------------------------------------------------
    def stop(self, reason="Stopped by operator"):
        """Stop 按鈕 / 關閉視窗：中止測試。執行中的 sequence 會送 AbortSequence，恆溫箱等待會被中斷"""
        if not self.abort.is_set():
            self.abort_reason = reason
            print(f"\n[STOP] {reason}")
        self.abort.set()

    def abort_active(self):
        """關閉視窗時呼叫：送 AbortSequence 給執行中的 run"""
        guid = self.active_guid
        if guid is False or guid is None and self.ras is None:
            return
        try:
            self.ras.call("AbortSequence", rr.guid_params(guid))
            print("  AbortSequence sent")
        except Exception as e:
            print(f"  [WARN] AbortSequence failed: {e}")

    # -- 執行 ------------------------------------------------------------------
    def run(self, sn):
        """依目前模式執行；回傳 (counts, overall, merged_log_path)"""
        self.abort.clear()
        self.abort_reason = ""
        self._stopped = False
        self.records = []
        self.temp_logger = None
        self.active_guid = False
        self.last_merged, self.last_overall = None, None
        self.sn = sn
        self.t_begin = datetime.now()
        setup_bridge_transport(self.cfg("bridge"), self.cfg("bridge_cafile", ""))
        self.ras = rr.RasBridge(self.cfg("bridge"), self.cfg("component"))
        # 在第一個 StartSequence 之前就開始監看，避免漏掉事件
        self.watcher = CustomerLogWatcher(self.cfg("customer_log_dir", ""),
                                          bool(self.cfg("customer_log_recursive", True)),
                                          mode="poll" if self.cfg("dry_run") else self.cfg("customer_log_watch", "auto"),
                                          fallback_scan_s=float(self.cfg("fallback_scan_s", 30)))
        if not self.cfg("dry_run"):
            if not self.watcher.usable():
                print(f"[WARN] customer_log_dir not set or not found ({self.cfg('customer_log_dir')!r}) - "
                      "using GetSequenceResult instead; item time = trigger -> run finished")
            else:
                print(f">> Customer log folder: {self.watcher.folder}")

        error = None
        try:
            if self.mode == MODE_STANDALONE:
                self._run_standalone(sn)
            else:
                self._run_schedule(sn)
        except BaseException as e:
            error = e
            raise
        finally:
            self.watcher.close()
            self._write_merged(sn, error)

        counts = {}
        for r in self.records:
            counts[r["outcome"]] = counts.get(r["outcome"], 0) + 1
        return counts, self.last_overall, self.last_merged

    def _run_schedule(self, sn):
        has_tests = any(step["nodes"] for step in self.plan)
        profile = load_or_create_profile(self.profile_path)
        if self.schedule.get("simulate_chamber"):
            controller = SimulatedChamber(ip=self.chamber_ip, port=self.chamber_port)
        else:
            controller = ChamberController(ip=self.chamber_ip, port=self.chamber_port)
        if has_tests and not self.cfg("dry_run"):
            self.emit(("status", f"SN: {sn}  |  Checking sequencer..."))
            bridge_precheck(self.ras, self.cfg("bridge"), self.cfg("component"))
        connected = False
        try:
            self.emit(("status", f"SN: {sn}  |  Connecting to chamber..."))
            controller.connect()
            connected = True
            make_thread_safe(controller)
            make_interruptible(controller, self.abort)
            self.temp_logger = TempLogger(controller, float(self.cfg("temp_log_interval_s", 10) or 0),
                                          lambda: self._cur_step,
                                          on_sample=lambda v: self.emit(("temp", v)))
            self.temp_logger.start()
            for idx, step in enumerate(self.plan):
                params = profile[step["key"]]
                target = params.get("temp", params.get("target_temp"))
                ch = step.get("chamber", ("step",))
                if ch[0] == "segment" and ch[2] is not None:
                    target = ch[2]
                elif ch[0] == "hold":
                    target = ch[1]
                self._cur_step = (step["name"], target)
                self._run_step(idx, step, controller, params, sn)
        finally:
            if self.temp_logger:
                self.temp_logger.stop()
            if connected and self.abort.is_set() and self.cfg("stop_chamber_on_abort", True):
                print(">> Test stopped - resetting gradients and stopping the chamber")
                stop_chamber(controller)
            if connected:
                controller.disconnect()

    def _run_standalone(self, sn):
        step = self.plan[0]
        if not step["nodes"]:
            raise RuntimeError("Chamber not connected and no param files to run "
                               "(standalone_functions / schedule functions are empty)")
        if not self.cfg("dry_run"):
            self.emit(("status", f"SN: {sn}  |  No chamber  |  Checking sequencer..."))
            bridge_precheck(self.ras, self.cfg("bridge"), self.cfg("component"))
        self.emit(("chamber_start", 0, time.monotonic()))
        self._run_tests(0, step, threading.Event(), sn)
        if self.abort.is_set():
            raise RuntimeError(self.abort_reason or "Test aborted")
        self.emit(("chamber_done", 0, time.monotonic()))

    def _chamber_action(self, controller, step, params):
        """
        ("step",)                      → chamber_control 原本的步驟 (initial_test / ramp_down ...)
        ("segment", from, to)          → ramp 的一段：用原本整段的斜率 (K/min) 升降溫到 to (None = 終點)
        ("hold", temp, soak_min, tol)  → checkpoint：設定 temp、等實際溫度到達 (±tol)、再持溫 soak_min 分鐘
        """
        ch = step.get("chamber", ("step",))
        if ch[0] == "step":
            getattr(controller, step["key"])(params)
        elif ch[0] == "segment":
            rate = controller._calculate_rate(params["start_temp"], params["target_temp"], params["duration"])
            a = float(params["start_temp"] if ch[1] is None else ch[1])
            b = float(params["target_temp"] if ch[2] is None else ch[2])
            minutes = round(abs(b - a) / rate, 2) if rate else 0
            up = b > a
            cmd, word = ("11068", "Up") if up else ("11072", "Down")
            print(f"\n=== {step['name']}: {a:g} → {b:g} °C at {rate} K/min ({minutes:g} min) ===")
            controller._send_command(cmd, ["1", rate], f"Set Gradient {word} ({rate} K/min)")
            controller._send_command("11001", ["1", b], "Set Target Temp")
            controller._handle_duration(minutes)
            controller._send_command(cmd, ["1", "0.0"], f"Reset Gradient {word}")
        elif ch[0] == "hold":
            temp, soak, tol = ch[1], ch[2], ch[3]
            print(f"\n=== {step['name']}: hold {temp:g} °C ===")
            controller._send_command("11001", ["1", temp], "Set Target Temp")
            controller.wait_for_temp(target_temp=temp, tolerance=tol, poll_interval=5)
            if soak:
                controller._handle_duration(soak)

    def _run_step(self, idx, step, controller, params, sn):
        self.emit(("chamber_start", idx, time.monotonic()))
        chamber_done = threading.Event()
        tests_active = threading.Event()
        errors = []

        def chamber_job():
            try:
                self._chamber_action(controller, step, params)
            except StopRequested:
                pass                        # Stop 按鈕：原因已記在 abort_reason
            except BaseException as e:      # noqa
                errors.append(e)
                if not self.abort.is_set():
                    self.abort_reason = f"Chamber error in {step['name']}: {e}"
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
            th = threading.Thread(target=chamber_job, daemon=True, name=f"chamber-{idx}")
            th.start()
            if step["start_delay_s"] > 0:
                print(f">> Tests for '{step['name']}' start in {step['start_delay_s']:g}s")
                end = time.monotonic() + step["start_delay_s"]
                while not chamber_done.is_set() and not self.abort.is_set() and time.monotonic() < end:
                    chamber_done.wait(0.5)          # 恆溫箱先結束就提早開始；按 Stop 立即中斷
            if not self.abort.is_set():
                tests_active.set()
                if chamber_done.is_set() and not errors:
                    self.emit(("chamber_wait", idx))
                self._run_tests(idx, step, chamber_done, sn)
                tests_active.clear()
            th.join(15 if self.abort.is_set() else None)   # 中止時恆溫箱等待會被中斷，最多等 15 秒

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
            for node in step["nodes"]:
                self._run_node(node, step, iteration, sn)
            if not step["loop"] or chamber_done.is_set() or self.abort.is_set():
                break
            iteration += 1

    def _run_node(self, node, step, iteration, sn):
        if self.abort.is_set() or self._stopped:
            self.emit(("node_done", node["id"], None, "SKIP"))
            return "SKIP"
        t0 = time.monotonic()
        self.emit(("node_start", node["id"], t0))
        print(f"\n=== [{step['name']}] {node.get('file', node['name'])}  @ {node['voltage']:g} V ===")
        if self.temp_logger and self.temp_logger.interval_s > 0:
            self.temp_logger.sample()           # 每個 param json 開始時多記一筆
        rec = {"index": len(self.records) + 1, "chamber_step": step["name"], "iteration": iteration,
               "t_trigger": round(time.time(), 3), "t_done": None,
               "param_file": node.get("file", node["name"]), "sequence_name": node.get("seq_name", ""),
               "dut_voltage": node["voltage"], "trigger_time": datetime.now().isoformat(timespec="seconds"),
               "guid": None, "outcome": "ERROR", "error": None, "customer_log": None,
               "log_time": None, "duration_s": None, "result": None}
        t_end = None
        try:
            if self.cfg("dry_run"):
                print(f"[DRY-RUN] SetSequence {node['path']} / SetLimits / SetDutInputVoltage "
                      f"{node['voltage']:g} / StartSequence dut_id={sn}")
                time.sleep(1.0)
                rec["outcome"] = "DRY-RUN"
            else:
                t_end = self._run_on_sequencer(node, sn, rec)
        except Exception as e:
            rec["error"] = str(e)
            rec["outcome"] = "ERROR"
            print(f"  [ERROR] {node['name']}: {e}")
        t_end = t_end or time.monotonic()
        rec["duration_s"] = round(t_end - t0, 3)
        rec["t_done"] = round(time.time() - (time.monotonic() - t_end), 3)
        if self.temp_logger and self.temp_logger.interval_s > 0:
            self.temp_logger.sample()           # 結束時多記一筆
        self.records.append(rec)
        status = rec["outcome"]
        print(f"  -> {node['name']}: {status}  ({rec['duration_s']:.1f} s)"
              + (f"  log: {Path(rec['customer_log']).name}" if rec["customer_log"] else ""))
        self.emit(("node_done", node["id"], t_end, status))
        if self.cfg("stop_on_fail") and status in FAIL_STATUSES and not self._stopped:
            self._stopped = True
            print("  stop_on_fail=true, skipping remaining param files")
        return status

    def _run_on_sequencer(self, node, sn, rec):
        """回傳客人 log 出現的 monotonic 時間 (找不到 log 時為 run 結束時間)"""
        ras = self.ras
        trigger_wall = time.time()
        t_a = time.monotonic()
        # 每個 bridge 呼叫約 2 秒，只送必要的：整輪開始前已做過 precheck；verify 預設省略 (SetSequence 失敗本來就會報錯)
        if self.cfg("precheck_each_item", False):
            rr.precheck(ras)
        self.emit(("status", f"SN: {sn}  |  {node['name']}  |  Loading sequence / limits..."))
        rr.stage_sequence(ras, node["path"])
        rr.stage_limits(ras, str(self.limits_path), bool(self.cfg("allow_missing_limits", False)))
        if self.cfg("verify_staging", False):
            rr.verify(ras)
        rr.set_voltage(ras, node["voltage"])
        t_b = time.monotonic()
        # metadata 只帶 operator + dut_id (帶 ecu 會讓 StartSequence 卡死)
        meta = {"dut_id": sn}
        if self.cfg("operator"):
            meta["operator"] = str(self.cfg("operator"))
        self.emit(("status", f"SN: {sn}  |  {node['name']}  |  Starting..."))
        guid = rr.start_raw(ras, json.dumps({"metadata": meta}))
        t_c = time.monotonic()
        self.active_guid = guid
        rec["guid"] = guid
        gp = rr.guid_params(guid)
        self.emit(("status", f"SN: {sn}  |  {node['name']}  |  Running ({node['voltage']:g} V)"))

        # 等 run 結束
        poll_s = float(self.cfg("poll_s", 2.0))
        deadline = time.monotonic() + float(self.cfg("run_timeout_min", 60)) * 60
        warned = set()
        aborted = None
        found = None
        n_poll = 0
        while True:
            n_poll += 1
            try:
                if not ras.call("isSequenceRunning", gp):
                    break
                # 客人 log 一出現就代表 run 結束，不必等下一次輪詢
                if self.watcher.usable():
                    found = self.watcher.find(trigger_wall - 2, guid, sn)
                    if found:
                        break
                prompts = ras.call("GetActivePrompts") if n_poll % 3 == 0 else []   # prompt 少見，每 3 輪查一次
                for p in prompts or []:
                    pid = str(p.get("id", p.get("prompt_id", p))) if isinstance(p, dict) else str(p)
                    if pid not in warned:
                        warned.add(pid)
                        print(f"  [PROMPT] waiting for operator (answer in LTA Tester UI): {json.dumps(p)[:300]}")
            except (rr.RasError, OSError) as e:      # bridge 暫時沒回應：繼續等 (run_timeout_min 為上限)
                print(f"  [WARN] poll: {e}")
            if self.abort.is_set() and not aborted:
                aborted = self.abort_reason or "Test aborted"
            elif time.monotonic() > deadline and not aborted:
                aborted = f"timeout after {self.cfg('run_timeout_min')} min"
            if aborted:
                print(f"  [ABORT] {aborted} - sending AbortSequence")
                try:
                    ras.call("AbortSequence", gp)
                except rr.RasError as e:
                    print(f"  [WARN] AbortSequence: {e}")
                break
            time.sleep(poll_s)
        if self.abort.is_set() and not aborted:     # Stop 已直接送出 AbortSequence，run 在輪詢發現前就結束
            aborted = self.abort_reason or "Test aborted"
        t_run_end = time.monotonic()

        # GetSequenceOutcome / GetSequenceError 只在沒有客人 log 可用時才查 (結果以客人 log 為準)
        outcome = err = None

        def query_outcome():
            nonlocal outcome, err
            try:
                outcome = ras.call("GetSequenceOutcome", gp)
                err = ras.call("GetSequenceError", gp)
            except (rr.RasError, OSError) as e:
                print(f"  [WARN] {e}")

        # 等客人資料夾生出 log
        if self.watcher.usable() and not found:
            self.emit(("status", f"SN: {sn}  |  {node['name']}  |  Waiting for customer log..."))
            log_deadline = time.monotonic() + float(self.cfg("log_wait_s", 180))
            interval = 0.5 if self.watcher.mode == "watchdog" else 1.0
            while time.monotonic() < log_deadline:
                found = self.watcher.find(trigger_wall - 2, guid, sn)
                if found:
                    break
                if self.abort.is_set() and time.monotonic() - t_run_end > 15:
                    break
                time.sleep(interval)
            if not found:                       # 放棄前最後完整掃描一次 (看門狗漏事件時的保底)
                found = self.watcher.find(trigger_wall - 2, guid, sn, full=True)
            if not found:
                print(f"  [WARN] no customer log appeared within {self.cfg('log_wait_s')} s - using GetSequenceResult")
        t_log = time.monotonic()
        self.active_guid = False

        print(f"  timing: load {t_b - t_a:.1f} s | start {t_c - t_b:.1f} s | run {t_run_end - t_c:.1f} s"
              f" | log wait {t_log - t_run_end:.1f} s")
        if not found or found[1] is None:
            query_outcome()
        if found and found[1] is None:          # 客人 log 有生出來但內容損毀
            path = found[0]
            rec["customer_log"] = path
            rec["log_time"] = datetime.fromtimestamp(os.path.getmtime(path)).isoformat(timespec="seconds")
            rec["log_note"] = "customer log is not valid JSON - result from GetSequenceResult"
            print(f"  [WARN] {Path(path).name} is not valid JSON - using GetSequenceResult")
            try:
                rec["result"] = ras.call("GetSequenceResult", gp)
            except rr.RasError as e:
                print(f"  [WARN] GetSequenceResult: {e}")
            name_outcome, _t = outcome_from_name(path)
            rec["outcome"] = name_outcome or norm_outcome(outcome)
            rec["error"] = err
            t_done = t_log
        elif found:
            path, data = found
            rec["customer_log"] = path
            rec["result"] = data
            rec["log_time"] = datetime.fromtimestamp(os.path.getmtime(path)).isoformat(timespec="seconds")
            rec["outcome"] = norm_outcome(data.get("outcome", outcome))
            rec["error"] = data.get("error") or err
            t_done = t_log
        else:
            try:
                rec["result"] = ras.call("GetSequenceResult", gp)
            except rr.RasError as e:
                print(f"  [WARN] GetSequenceResult: {e}")
            rec["outcome"] = norm_outcome(outcome)
            rec["error"] = err
            # 有設定 log 資料夾卻沒等到 log → ERROR
            if self.watcher.usable() and rec["outcome"] != "ERROR":
                rec["error"] = "; ".join(x for x in (rec["error"], "customer log not found") if x)
                rec["outcome"] = "ERROR"
            t_done = t_run_end if not self.watcher.usable() else t_log
        if aborted:
            rec["outcome"] = "ERROR"
            rec["error"] = rec["error"] or aborted
        if rec["error"]:
            print(f"  error: {rec['error']}")
        return t_done

    # -- 合併 log ----------------------------------------------------------------
    def _write_merged(self, sn, error):
        """所有客人 log 合併成一個 (客人 log 格式，collection 依序放每份 log 原文)"""
        if not self.records and not error:
            self.last_overall = "PASS"
            return
        reason = (self.abort_reason or str(error)) if error else None
        info = {"mode": self.mode, "operator": self.cfg("operator"),
                "station_schedule": self.schedule_path.name, "limits_file": str(self.limits_path),
                "start": self.t_begin.isoformat(timespec="seconds"),
                "end": datetime.now().isoformat(timespec="seconds")}
        temps = sorted(self.temp_logger.samples, key=lambda x: x["t"]) if self.temp_logger else []
        merged, result = build_merged(self.records, sn, error=reason, start=self.t_begin,
                                      end=datetime.now(), info=info, temps=temps,
                                      annotate=bool(self.cfg("annotate_test_case_temp", True)))
        self.last_overall = result
        path = write_merged(merged, self._resolve(self.cfg("merged_log_dir", "logs")), sn,
                            self.t_begin.strftime("%Y%m%d_%H%M%S"), self.cfg("merged_log_indent", 2),
                            "_DRYRUN" if self.cfg("dry_run") else "")
        self.last_merged = str(path)
        print(f"\n>> Merged log: {path}")
        if temps and self.cfg("temp_log_csv", True):
            # 溫度 CSV 放在 logs 底下的 temperature 子資料夾，合併 log 的 .json 留在 logs
            csv_dir = path.parent / TEMP_CSV_SUBDIR
            csv_path = csv_dir / f"{_safe(sn)}_{self.t_begin.strftime('%Y%m%d_%H%M%S')}_temperature.csv"
            write_temp_csv(temps, csv_path, stage_parent=path.parent.parent)
            print(f">> Temperature log: {csv_path} ({len(temps)} samples)")
