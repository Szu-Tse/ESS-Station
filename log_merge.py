# -*- coding: utf-8 -*-
"""
log_merge.py

把一輪測試產生的所有客人 log (每個 param json 一份) 合併成一個 log：
    {sn}_{datetime}_{PASS|FAIL|ERROR}.json      (ERROR > FAIL > PASS)

合併後的格式與客人 log 相同 (最外層是 "type": "sequence")：
    collection = 依執行順序放入每一份客人 log 的完整內容 (原文，不修改)
    ess        = 本工具的摘要 (每份 log 對應的恆溫箱步驟、param 檔、電壓、耗時、原始檔名)

station_runner.py 每輪測試結束會自動呼叫；也可以手動合併現有的 log：
    python log_merge.py C:\\logs\\*.json -o merged
    python log_merge.py C:\\logs\\2026-10-23 --sn 32F4907148HX21S7019 -o merged
"""

__version__ = "2026.11.26c"   # ESS_STATION.py 會檢查，檔案要一起更新
import argparse
import glob
import json
import os
import re
from datetime import datetime
from pathlib import Path


def norm_outcome(o):
    """客人 log 的 outcome → PASS / FAIL / ERROR / SKIP (LOG 視為 PASS，ABORT / 其他視為 ERROR)"""
    s = str(o or "").upper()
    if "FAIL" in s:
        return "FAIL"
    if "PASS" in s or s.endswith("LOG"):
        return "PASS"
    if "SKIP" in s:
        return "SKIP"
    return "ERROR"


def overall(statuses):
    """整體結果：有 ERROR → ERROR；其次 FAIL；都 PASS (或 SKIP / DRY-RUN) 才 PASS"""
    if "ERROR" in statuses:
        return "ERROR"
    if "FAIL" in statuses:
        return "FAIL"
    return "PASS"


def safe_name(name):
    return re.sub(r"[^\w.-]+", "_", str(name)).strip("_") or "nosn"


_NAME_RE = re.compile(r"_(\d+(?:\.\d+)?)_(PASS|FAIL|ERROR|ABORT\w*)\.json$", re.I)


def outcome_from_name(path):
    """客人 log 檔名結尾 ..._<start_time>_<PASS|FAIL|ERROR>.json → (outcome, start_time)"""
    m = _NAME_RE.search(os.path.basename(str(path)))
    return (norm_outcome(m.group(2)), float(m.group(1))) if m else (None, None)


def load_log(path):
    """讀客人 log；字串裡的控制字元也接受 (strict=False)。檔案損毀 / 還在寫入時回傳 (None, 錯誤說明)"""
    try:
        with open(path, encoding="utf-8-sig", errors="strict") as f:
            text = f.read()
        return json.loads(text, strict=False), None
    except (OSError, ValueError) as e:
        return None, f"{e.__class__.__name__}: {e}"


# ---------------------------------------------------------------------------
# 恆溫箱溫度整合
# ---------------------------------------------------------------------------
def temp_at(temps, t, max_gap_s=120.0):
    """temps = [{"t": epoch, "actual": °C, ...}] (依時間排序)；回傳時間 t 的溫度 (前後兩筆線性內插)。
    t 落在紀錄範圍外超過 max_gap_s 秒 → None"""
    pts = [x for x in temps or [] if isinstance(x.get("actual"), (int, float))]
    if not pts or not isinstance(t, (int, float)):
        return None
    if t <= pts[0]["t"]:
        return pts[0]["actual"] if pts[0]["t"] - t <= max_gap_s else None
    if t >= pts[-1]["t"]:
        return pts[-1]["actual"] if t - pts[-1]["t"] <= max_gap_s else None
    lo, hi = 0, len(pts) - 1
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if pts[mid]["t"] <= t:
            lo = mid
        else:
            hi = mid
    a, b = pts[lo], pts[hi]
    if b["t"] - a["t"] > 2 * max_gap_s:     # 中間斷訊太久，不內插
        return None
    return a["actual"] + (b["actual"] - a["actual"]) * (t - a["t"]) / (b["t"] - a["t"])


def temp_stats(temps, t0, t1):
    """t0~t1 期間的溫度：開始 / 結束 / 最低 / 最高"""
    if not isinstance(t0, (int, float)) or not isinstance(t1, (int, float)):
        return None
    vals = [x["actual"] for x in temps or [] if t0 <= x["t"] <= t1 and isinstance(x.get("actual"), (int, float))]
    start, end = temp_at(temps, t0), temp_at(temps, t1)
    vals += [v for v in (start, end) if v is not None]
    if not vals:
        return None
    r = lambda v: None if v is None else round(v, 2)  # noqa: E731
    return {"start": r(start), "end": r(end), "min": r(min(vals)), "max": r(max(vals))}


def annotate_test_cases(node, temps):
    """在每個 test_case 加上 chamber_temp_c (該測項開始時的恆溫箱溫度)，回傳加註的數量"""
    n = 0
    if isinstance(node, dict):
        if node.get("type") == "test_case" and isinstance(node.get("start_time"), (int, float)):
            v = temp_at(temps, node["start_time"])
            node["chamber_temp_c"] = None if v is None else round(v, 2)
            n += 1
        for k in ("setup", "collection", "teardown", "post_sequence"):
            n += annotate_test_cases(node.get(k), temps)
    elif isinstance(node, list):
        for x in node:
            n += annotate_test_cases(x, temps)
    return n


def _stub(rec):
    """沒有客人 log 可放時 (未啟動 / dry-run / 找不到 log) 放一個同格式的佔位節點"""
    return {"type": "sequence", "name": rec.get("sequence_name") or rec.get("param_file") or "",
            "outcome": rec.get("outcome", "ERROR"), "error": rec.get("error"),
            "status": "NOT_RUN", "start_time": None, "runtime_s": rec.get("duration_s") or 0.0,
            "guid": rec.get("guid"), "setup": None, "teardown": None, "collection": []}


def build_merged(records, sn, error=None, start=None, end=None, info=None, temps=None, annotate=True):
    """records：每個 param json 的執行紀錄 (含 "result" = 客人 log 原文)。回傳 (merged dict, outcome)
    temps：恆溫箱溫度紀錄 [{"t", "time", "step", "target", "actual"}]；有的話整合進合併 log：
        ess.temperature_log           完整溫度曲線
        ess.runs[i].chamber_temp      該 param json 執行期間的溫度 (開始 / 結束 / 最低 / 最高)
        collection 裡每個 test_case   chamber_temp_c = 該測項開始時的溫度 (annotate=True)"""
    statuses = [r.get("outcome", "ERROR") for r in records]
    result = overall(statuses + (["ERROR"] if error else []))
    logs = [r.get("result") if isinstance(r.get("result"), dict) else None for r in records]
    first = next((d for d in logs if d), {})

    starts = [d.get("start_time") for d in logs if d and isinstance(d.get("start_time"), (int, float))]
    t0 = start.timestamp() if start else (min(starts) if starts else None)
    t1 = end.timestamp() if end else None
    if t1 is None and logs:
        ends = [d["start_time"] + (d.get("runtime_s") or 0) for d in logs
                if d and isinstance(d.get("start_time"), (int, float))]
        t1 = max(ends) if ends else None

    summary = []
    for r, d in zip(records, logs):
        s = {k: v for k, v in r.items() if k != "result"}
        if s.get("customer_log"):
            s["customer_log"] = os.path.basename(s["customer_log"])
        if temps:
            a = r.get("t_trigger") or (d or {}).get("start_time")
            b = r.get("t_done") or ((d["start_time"] + (d.get("runtime_s") or 0))
                                    if d and isinstance(d.get("start_time"), (int, float)) else None)
            s["chamber_temp"] = temp_stats(temps, a, b)
        summary.append(s)
    n_annot = sum(annotate_test_cases(d, temps) for d in logs if d) if (temps and annotate) else 0

    merged = {
        "type": "sequence",
        "name": "ESS",
        "outcome": result,
        "error": str(error) if error else None,
        "start_time": t0,
        "runtime_s": round(t1 - t0, 3) if (t0 is not None and t1 is not None) else None,
        "station_id": first.get("station_id"),
        "sequencer_version": first.get("sequencer_version"),
        "metadata": dict(first.get("metadata") or {}, sn=sn),
        "ess": dict(info or {}, sn=sn, outcome=result,
                    counts={s: statuses.count(s) for s in sorted(set(statuses))},
                    runs=summary,
                    temperature_log=temps or [],
                    test_cases_with_chamber_temp=n_annot),
        "collection": [d if d else _stub(r) for d, r in zip(logs, records)],
    }
    return merged, result


def write_merged(merged, out_dir, sn, stamp, indent=2, suffix=""):
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{safe_name(sn)}_{stamp}_{merged['outcome']}{suffix}.json"
    with _staged(path) as tmp:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(merged, f, ensure_ascii=False, indent=int(indent) if indent else None)
    return path


class _staged:
    """先寫在 log 資料夾「外面」的 .ess_tmp，寫完再整個搬進 log 資料夾。
    監看 log 資料夾的程式 (watchdog 等) 會收到完整檔案的 created 事件，
    不會看到 .tmp 改名 (moved) 或寫到一半的檔案。同一磁碟內搬移是瞬間完成的。"""

    def __init__(self, final_path, stage_parent=None):
        self.final = Path(final_path)
        # 暫存資料夾放在 log 資料夾外面 (stage_parent 預設 = 檔案所在資料夾的上一層)
        stage = Path(stage_parent or self.final.parent.parent) / ".ess_tmp"
        try:
            stage.mkdir(exist_ok=True)
            if os.name == "nt":
                import ctypes
                ctypes.windll.kernel32.SetFileAttributesW(str(stage), 0x02)     # 隱藏資料夾
        except Exception:
            stage = None
        self.tmp = (stage / self.final.name) if stage else self.final.with_name(self.final.name + ".part")

    def __enter__(self):
        return self.tmp

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None:
            try:
                os.remove(self.tmp)
            except OSError:
                pass
            return False
        try:
            os.replace(self.tmp, self.final)
        except OSError:                     # 無法跨資料夾搬 (權限 / 不同磁碟)：直接複製
            import shutil
            shutil.copyfile(self.tmp, self.final)
            os.remove(self.tmp)
        return False


def write_temp_csv(temps, path, stage_parent=None):
    """溫度紀錄另存 CSV (方便用 Excel 畫圖)；跟合併 log 一樣先寫在外面再搬進來"""
    import csv
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with _staged(path, stage_parent) as tmp, open(tmp, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["time", "epoch", "chamber_step", "target_c", "actual_c"])
        for x in temps:
            w.writerow([x.get("time"), x.get("t"), x.get("step"), x.get("target"), x.get("actual")])
    return path


def load_temp_csv(path):
    import csv
    out = []
    with open(path, encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            try:
                out.append({"t": float(row["epoch"]), "time": row.get("time"), "step": row.get("chamber_step"),
                            "target": float(row["target_c"]) if row.get("target_c") else None,
                            "actual": float(row["actual_c"])})
            except (KeyError, ValueError):
                continue
    return sorted(out, key=lambda x: x["t"])


def records_from_files(paths):
    """現有的客人 log 檔 → records (依 log 的 start_time 排序)"""
    recs = []
    for p in paths:
        d, err = load_log(p)
        if d is None:                           # 損毀的 log：結果取檔名結尾，內容放佔位節點
            out, t = outcome_from_name(p)
            print(f"[WARN] {os.path.basename(p)} is not valid JSON ({err}) - outcome taken from file name")
            recs.append({"param_file": None, "sequence_name": os.path.basename(p), "chamber_step": None,
                         "guid": None, "outcome": out or "ERROR",
                         "error": f"customer log is not valid JSON: {err}", "customer_log": str(p),
                         "duration_s": None, "result": None, "_t": t or 0})
            continue
        recs.append({"param_file": None, "sequence_name": d.get("name"), "chamber_step": None,
                     "guid": d.get("guid"), "outcome": norm_outcome(d.get("outcome")),
                     "error": d.get("error"), "customer_log": str(p),
                     "duration_s": d.get("runtime_s"), "result": d, "_t": d.get("start_time") or 0})
    recs.sort(key=lambda r: r.pop("_t"))
    for i, r in enumerate(recs, 1):
        r["index"] = i
    return recs


def main():
    ap = argparse.ArgumentParser(description="Merge customer result logs into one {sn}_{datetime}_{RESULT}.json")
    ap.add_argument("inputs", nargs="+", help="log files, wildcards, or folders")
    ap.add_argument("-o", "--out", default="logs")
    ap.add_argument("--sn", help="SN for the file name (default: metadata.dut_id of the logs)")
    ap.add_argument("--indent", type=int, default=2)
    ap.add_argument("--temp-csv", help="temperature CSV (time, epoch, chamber_step, target_c, actual_c) to integrate")
    a = ap.parse_args()
    files = []
    for x in a.inputs:
        if os.path.isdir(x):
            files += sorted(glob.glob(os.path.join(x, "*.json")))
        else:
            files += sorted(glob.glob(x)) or [x]
    recs = records_from_files(files)
    if not recs:
        raise SystemExit("no log files")
    sn = a.sn or (next((r["result"] for r in recs if r["result"]), {}).get("metadata") or {}).get("dut_id") or "nosn"
    first = next((r["result"] for r in recs if r["result"]), {})
    t0 = first.get("start_time")
    stamp = datetime.fromtimestamp(t0).strftime("%Y%m%d_%H%M%S") if t0 else datetime.now().strftime("%Y%m%d_%H%M%S")
    temps = load_temp_csv(a.temp_csv) if a.temp_csv else None
    merged, result = build_merged(recs, sn, info={"source": "log_merge.py"}, temps=temps)
    path = write_merged(merged, a.out, sn, stamp, a.indent)
    print(f"{len(recs)} log(s) -> {path}  ({result})")
    for r in recs:
        print(f"  {r['index']:>2}. {r['outcome']:<5} {r['sequence_name']}")


if __name__ == "__main__":
    main()
