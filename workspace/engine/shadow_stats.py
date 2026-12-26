import json, os

BASE = "/home/wxh/robot/workspace/engine"
SRC = os.path.join(BASE, "shadow.jsonl")
OUT = os.path.join(BASE, "shadow_stats.json")
REQ = ["thread", "session_id", "model", "engine_reply", "engine_elapsed", "trace"]


def load():
    rows, bad = [], 0
    with open(SRC, encoding="utf-8") as f:
        for i, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except Exception:
                bad += 1
                continue
            if isinstance(d, dict):
                rows.append((i, d))
            else:
                bad += 1
    return rows, bad


def complete(d):
    return all(k in d for k in REQ) and d.get("thread") and d.get("session_id") and d.get("model")


def sort_key(item):
    i, d = item
    return (str(d.get("ts") or ""), i)


def pick(rows, mode):
    if mode == "strict":
        cand = [r for r in rows if complete(r[1])]
    else:  # relaxed: trace 存在
        cand = [r for r in rows if "trace" in r[1] and r[1].get("trace") is not None]
    cand.sort(key=sort_key)
    sel = cand[-20:]
    return sel, len(cand)


def stats(sel, mode, total_rows, parse_fail, cand_n):
    def prefix(s):
        s = str(s or "")
        for p in ("private_test_sandbox_123_dsh", "test_sandbox_123"):
            if s.startswith(p):
                return p
        return s.split("_")[0] if s else "(empty)"

    success = sum(1 for _, d in sel if d.get("engine_ok") is True or (
        not d.get("engine_error") and str(d.get("engine_reply") or "").strip()))
    empty = sum(1 for _, d in sel if not str(d.get("engine_reply") or "").strip())
    err = sum(1 for _, d in sel if str(d.get("engine_error") or "").strip())
    el = [d.get("engine_elapsed") for _, d in sel if isinstance(d.get("engine_elapsed"), (int, float))]
    old = [d.get("old_elapsed") for _, d in sel if isinstance(d.get("old_elapsed"), (int, float)) and d.get("old_elapsed") > 0]

    groups = {}
    for _, d in sel:
        for key in (prefix(d.get("thread")), prefix(d.get("session_id"))):
            g = groups.setdefault(key, {"sample_count": 0, "engine_success": 0, "empty_reply": 0,
                                        "error_count": 0, "elapsed_list": []})
            ok = d.get("engine_ok") is True or (not d.get("engine_error") and str(d.get("engine_reply") or "").strip())
            g["sample_count"] += 1
            g["engine_success"] += 1 if ok else 0
            g["empty_reply"] += 1 if not str(d.get("engine_reply") or "").strip() else 0
            g["error_count"] += 1 if str(d.get("engine_error") or "").strip() else 0
            if isinstance(d.get("engine_elapsed"), (int, float)):
                g["elapsed_list"].append(round(float(d["engine_elapsed"]), 3))
    for k, g in groups.items():
        e = g.pop("elapsed_list")
        g["elapsed_min"] = min(e) if e else None
        g["elapsed_max"] = max(e) if e else None
        g["elapsed_avg"] = round(sum(e) / len(e), 3) if e else None

    res = {
        "source": SRC,
        "generated_at": __import__("datetime").datetime.now().isoformat(timespec="seconds"),
        "selection_mode": mode,
        "total_records_in_file": total_rows,
        "parse_fail_lines": parse_fail,
        "candidate_records": cand_n,
        "sample_count": len(sel),
        "selected_lines": [i for i, _ in sel],
        "engine_success": success,
        "empty_reply": empty,
        "error_count": err,
        "engine_elapsed": {
            "count": len(el),
            "min": round(min(el), 3) if el else None,
            "max": round(max(el), 3) if el else None,
            "avg": round(sum(el) / len(el), 3) if el else None,
        },
        "old_elapsed_trusted": len(old),
        "old_elapsed_range": [round(min(old), 3), round(max(old), 3)] if old else None,
        "group_by_prefix": groups,
        "models": sorted({str(d.get("model")) for _, d in sel}),
        "time_range": [str(sel[0][1].get("ts")) if sel else None, str(sel[-1][1].get("ts")) if sel else None],
    }
    return res


rows, bad = load()
sel, cand_n = pick(rows, "strict")
mode = "strict: complete fields, latest 20 by ts"
if len(sel) < 20:
    sel, cand_n = pick(rows, "relaxed")
    mode = "relaxed: has trace, latest 20 by ts"

res = stats(sel, mode, len(rows), bad, cand_n)
with open(OUT, "w", encoding="utf-8") as f:
    json.dump(res, f, ensure_ascii=False, indent=2)
print(json.dumps({k: res[k] for k in ("selection_mode", "sample_count", "engine_success", "empty_reply",
                                       "error_count", "engine_elapsed", "old_elapsed_trusted")},
                 ensure_ascii=False))
print("selected_lines", res["selected_lines"])
print("groups", json.dumps(res["group_by_prefix"], ensure_ascii=False))
