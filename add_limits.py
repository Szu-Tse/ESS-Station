# -*- coding: utf-8 -*-
"""
add_limits.py  —  把 params 裡用到、但 limits 檔沒有的測項補進 limits

用法：
    python add_limits.py limits.json                 # 讀 params\\*.json，結果寫回 limits.json (原檔備份成 limits.json.bak)
    python add_limits.py limits.json -o new.json     # 另存新檔
    python add_limits.py limits.json --check         # 只列出缺少的測項，不寫檔

補上的 limit 來源：客人文件 (vw_zonals_2.4.5_pzm_report.html) 的 measurement 名稱。
客人文件沒有給上下限的，用 "log" (只記錄、不判斷)，並加 "note": "added by ESS - ..."，方便之後找出來改。
已經存在的 limit 不會被修改。
"""
import argparse
import glob
import json
import os
import shutil
import sys

NOTE_LOG = "added by ESS - no limit in customer doc, log only"
NOTE_SET = "added by ESS - pass = 1 (same as other success flags)"


def lim(name, low=None, high=None, note=None):
    if low is None:
        return {"measurement_name": name, "validator": {"type": "log"}, "note": note or NOTE_LOG}
    return {"measurement_name": name, "validator": {"type": "in_range", "low": low, "high": high},
            "note": note or NOTE_SET}


# test_case_name / test_case_uid → measurement limits
TEMPLATES = {
    # ESS_01：ping 成功 = 1
    "ping_test": [lim("ping_success", 1, 1)],
    # ESS_06：DCPS 讀值；電壓會依步驟 9 / 14 / 16 V 變動，先只記錄
    "read_dcps_values": [lim("dcps_current"), lim("dcps_voltage")],
}

# ESS_20：HSD static load 版本 (UID 結尾 :STATIC)
HSD_STATIC = ["voltage_initial_disable_hsd", "outst_state_initial_disable_hsd",
              "voltage_enable_hsd", "current_enable_hsd", "outst_state_enable_hsd",
              "voltage_disable_hsd_after_enable_hsd", "outst_state_disable_hsd_after_enable_hsd",
              "voltage_disable_hsd_enable_open_load"]


def template_for(key):
    if key in TEMPLATES:
        return TEMPLATES[key]
    if key.endswith(":STATIC") and "_HSD_OPEN_LOAD_EN" in key:
        return [lim(n) for n in HSD_STATIC]
    return None


def needed_cases(param_dir):
    """params 資料夾所有 param json 用到的測項 (含 setup / teardown)，依出現順序"""
    out = {}
    for f in sorted(glob.glob(os.path.join(param_dir, "*.json"))):
        try:
            d = json.load(open(f, encoding="utf-8-sig"))
        except ValueError:
            continue

        def walk(x):
            for it in (x or {}).get("collection", []):
                if it.get("type") == "test_case":
                    if it.get("test_case_uid"):
                        out.setdefault(("test_case_uid", it["test_case_uid"]), os.path.basename(f))
                    elif it.get("test_case_name"):
                        out.setdefault(("test_case_name", it["test_case_name"]), os.path.basename(f))
                else:
                    walk(it)
        walk(d.get("setup"))
        walk(d)
        walk(d.get("teardown"))
    return out


def main():
    ap = argparse.ArgumentParser(description="Add missing test cases to a limits file")
    ap.add_argument("limits")
    ap.add_argument("-p", "--params", default="params")
    ap.add_argument("-o", "--output")
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()

    data = json.load(open(a.limits, encoding="utf-8-sig"))
    # 兩種格式都支援：{"test_case_measurements": [...]} (工廠 limits.json) 或 {"data": {"test_case_measurements": [...]}} (backup)
    if isinstance(data.get("data"), dict) and "test_case_measurements" in data["data"]:
        entries = data["data"]["test_case_measurements"]
    else:
        entries = data.setdefault("test_case_measurements", [])
    # uid 和 name 都算 (客人 sequence 裡 ecu_sleep_check 寫在 test_case_uid，limits 寫在 test_case_name)
    have = {e[k] for e in entries for k in ("test_case_uid", "test_case_name") if e.get(k)}

    added, unknown = [], []
    for (kind, key), src in needed_cases(a.params).items():
        if key in have:
            continue
        t = template_for(key)
        if t is None:
            unknown.append((src, key))
            continue
        added.append((src, key))
        entries.append({kind: key, "measurement_limits": json.loads(json.dumps(t))})

    for src, key in added:
        print(f"[ADD]  {src}: {key}")
    for src, key in unknown:
        print(f"[MISS] {src}: {key}  (no template - add it by hand)")
    print(f"added {len(added)}, still missing {len(unknown)}")
    if a.check or not added:
        return 1 if unknown else 0

    out = a.output or a.limits
    if out == a.limits:
        shutil.copy2(a.limits, a.limits + ".bak")
        print(f"backup: {a.limits}.bak")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4, ensure_ascii=False)
    print(f"written: {out}")
    return 1 if unknown else 0


if __name__ == "__main__":
    sys.exit(main())
