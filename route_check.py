# -*- coding: utf-8 -*-
"""
route_check.py  —  卡站 (route check)

按 Run 後、開始測試前：
    1. sn-in.json 由人員在外部準備好 (action / fixtureId / station / opid ...)；
       程式只把 "sn" 欄位換成介面輸入的 SN，其他欄位不動
    2. 執行  mis.exe -i sn-in.json -o sn-out.json  (mis.exe 會覆蓋 sn-out.json)
    3. 讀 sn-out.json：data[].flag
         "S" → 可以測試
         "F" → 不能測試 (Route check fail)，msg 顯示給作業員
       mis.exe 執行失敗 / 逾時 / 沒產生 sn-out.json / 沒有 flag → 也視為不能測試

station_schedule.json：
    "route_check": {
        "enabled": true,
        "dir": "C:\\MIS",                 # mis.exe 所在資料夾 (sn-in / sn-out 也放這裡)
        "exe": "mis.exe",
        "input": "sn-in.json",
        "output": "sn-out.json",
        "timeout_s": 60
    }

單獨測試：python route_check.py <SN> [station_schedule.json]
"""

__version__ = "2026.11.26c"   # ESS_STATION.py 會檢查，檔案要一起更新
import json
import os
import subprocess
import sys
from pathlib import Path

DEFAULT_ROUTE_CHECK = {
    "enabled": True,
    "dir": "C:\\MIS",
    "exe": "mis.exe",
    "input": "sn-in.json",
    "output": "sn-out.json",
    "timeout_s": 60,
}


def parse_output(data):
    """sn-out.json 內容 → (ok, msg)。任何一筆 flag 不是 S 都不能測"""
    items = data.get("data") if isinstance(data, dict) else None
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list) or not items:
        err = data.get("errMsg") if isinstance(data, dict) else None
        return False, f"sn-out.json has no data/flag ({err or 'unknown format'})"
    flags = [str(x.get("flag", "")).strip().upper() for x in items if isinstance(x, dict)]
    msgs = [str(x.get("msg", "")).strip() for x in items if isinstance(x, dict) and x.get("msg")]
    if flags and all(f == "S" for f in flags):
        return True, "; ".join(msgs)
    if not flags or any(f not in ("S", "F") for f in flags):
        return False, "; ".join(msgs) or f"unexpected flag {flags}"
    return False, "; ".join(msgs) or "flag = F"


def run_route_check(sn, cfg):
    """回傳 (ok, msg)。cfg = station_schedule.json 的 route_check 區塊"""
    c = dict(DEFAULT_ROUTE_CHECK, **(cfg or {}))
    if not c.get("enabled", True):
        return True, "route check disabled"
    folder = Path(os.path.expandvars(str(c["dir"])))
    exe = folder / c["exe"] if not Path(c["exe"]).is_absolute() else Path(c["exe"])
    out_path = folder / c["output"]
    if not exe.is_file():
        return False, f"{exe} not found (check route_check.dir in station_schedule.json)"

    # 把輸入的 SN 帶入 sn-in.json 的 "sn" 欄位 (其他欄位保留原值)
    in_path = folder / c["input"]
    if not in_path.is_file():
        return False, f"{in_path} not found (prepare sn-in.json first)"
    try:
        raw = in_path.read_text(encoding="utf-8-sig")
        data_in = json.loads(raw, strict=False)
        if not isinstance(data_in, dict):
            return False, f"{c['input']} is not a JSON object"
        data_in["sn"] = sn
        in_path.write_text(json.dumps(data_in, ensure_ascii=False, indent=3) + "\n", encoding="utf-8")
        print(f">> {c['input']}: sn = {sn}")
    except (OSError, ValueError) as e:
        return False, f"cannot update {c['input']}: {e}"

    import time
    t_start = time.time()

    cmd = [str(exe), "-i", c["input"], "-o", c["output"]]
    print(f">> Route check: {' '.join(cmd)}  (in {folder})")
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = 0x08000000    # CREATE_NO_WINDOW：不跳出黑色主控台
    try:
        p = subprocess.run(cmd, cwd=str(folder), capture_output=True, text=True,
                           timeout=float(c.get("timeout_s", 60)), **kw)
    except subprocess.TimeoutExpired:
        return False, f"{c['exe']} did not finish within {c.get('timeout_s', 60)} s"
    except OSError as e:
        return False, f"cannot run {c['exe']}: {e}"
    if p.stdout.strip():
        print("   " + p.stdout.strip().replace("\n", "\n   "))
    if p.stderr.strip():
        print("   [stderr] " + p.stderr.strip().replace("\n", "\n   "))

    if not out_path.is_file():
        return False, f"{c['output']} was not created ({c['exe']} exit code {p.returncode})"
    # 不刪舊檔；改用修改時間確認是這次 mis.exe 寫的，避免 mis.exe 失敗時讀到上一顆的結果
    if out_path.stat().st_mtime < t_start - 2:
        return False, f"{c['output']} was not updated by {c['exe']} (exit code {p.returncode})"
    try:
        data = json.loads(out_path.read_text(encoding="utf-8-sig"), strict=False)
    except (OSError, ValueError) as e:
        return False, f"cannot read {c['output']}: {e}"
    ok, msg = parse_output(data)
    print(f">> Route check {'PASS' if ok else 'FAIL'}: {msg}")
    return ok, msg


if __name__ == "__main__":
    sn = sys.argv[1] if len(sys.argv) > 1 else "TEST-SN"
    sched = sys.argv[2] if len(sys.argv) > 2 else "station_schedule.json"
    cfg = json.load(open(sched, encoding="utf-8-sig")).get("route_check") if os.path.exists(sched) else None
    print(run_route_check(sn, cfg))
