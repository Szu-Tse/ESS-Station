# -*- coding: utf-8 -*-
"""
split_param.py

把一個大的參數檔 (例如 ESS_param.json) 依第一層 collection 的群組拆成多個 param json：
每個檔案都帶原本的 Setup Subsequence 與 Teardown Subsequence (與 parametric_uid_sequence_eol_split 相同格式)。

    python split_param.py ESS_param.json                 # 輸出到 params/
    python split_param.py ESS_param.json -o params --prefix ESS

輸出：
    params/ESS_01_ethernet_tests.json
    params/ESS_02_can_echo_tests.json
    ...
    params/_index.csv        (order, block, file, test_cases, skip, parallel)
"""
import argparse
import copy
import csv
import json
import re
from pathlib import Path


def slug(name):
    s = re.sub(r"[^0-9a-zA-Z]+", "_", str(name)).strip("_").lower()
    return s or "group"


def count_cases(node):
    n = 0
    for item in node.get("collection", []) or []:
        if item.get("type") == "test_case":
            n += 1
        elif item.get("type") == "subsequence":
            n += count_cases(item)
    return n


def split(param_path, out_dir, prefix=None):
    param_path = Path(param_path)
    root = json.loads(param_path.read_text(encoding="utf-8-sig"))
    setup, teardown = root.get("setup"), root.get("teardown")
    if not setup or not teardown:
        print(f"[WARN] {param_path.name}: setup or teardown is missing - split files will not have it")
    prefix = prefix or param_path.stem
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    rows, files = [], []
    groups = root.get("collection", []) or []
    width = max(2, len(str(len(groups))))
    for i, item in enumerate(groups, 1):
        name = item.get("name") or item.get("test_case_uid") or item.get("test_case_name") or f"group_{i}"
        if item.get("type") == "subsequence":
            body = copy.deepcopy(item)
        else:                                   # 第一層是單一 test_case → 包成 subsequence
            body = {"type": "subsequence", "name": name, "collection": [copy.deepcopy(item)]}
        seq = {"type": "sequence", "name": name}
        if setup:
            seq["setup"] = copy.deepcopy(setup)
        seq["collection"] = [body]
        if teardown:
            seq["teardown"] = copy.deepcopy(teardown)

        fname = f"{prefix}_{i:0{width}d}_{slug(name)}.json"
        (out_dir / fname).write_text(json.dumps(seq, indent=4, ensure_ascii=False), encoding="utf-8")
        files.append(fname)
        rows.append([i, name, fname, count_cases(body),
                     "skip" if item.get("skip") is True else "",
                     "parallel" if item.get("parallel") else ""])

    with open(out_dir / "_index.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["order", "block", "file", "test_cases", "skip", "parallel"])
        w.writerows(rows)
    print(f"{param_path.name}: {len(files)} file(s) -> {out_dir}")
    return files


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Split a parameter file into one json per group (with setup/teardown)")
    p.add_argument("param")
    p.add_argument("-o", "--out", default="params")
    p.add_argument("--prefix", help="file name prefix (default: input file name without .json)")
    a = p.parse_args()
    split(a.param, a.out, a.prefix)
