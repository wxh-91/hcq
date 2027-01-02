#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""api_probe.py — HCQ 模型 API 能力探针 / 轻量压测（不打印任何密钥）。

用法：
  ./venv310/bin/python tools/api_probe.py                      # 探测 seed provider 全部模型的 chat/json/tools/vision
  ./venv310/bin/python tools/api_probe.py --provider all       # 探测 models.yaml 全部模型
  ./venv310/bin/python tools/api_probe.py --models glm-5.4,kimi-k3.2-flash --tests chat,tools
  ./venv310/bin/python tools/api_probe.py --provider seed --stress 5 --rounds 3
  ./venv310/bin/python tools/api_probe.py --json /tmp/api_probe_result.json
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import statistics
import struct
import sys
import time
import urllib.error
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _solid_png_data_url(color=b"\xff\x00\x00", size=64):
    raw = bytearray()
    for _ in range(size):
        raw.append(0)
        raw.extend(color * size)

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(
            ">I", zlib.crc32(tag + data) & 0xFFFFFFFF
        )

    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(bytes(raw), 9))
        + chunk(b"IEND", b"")
    )
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


IMG_URL = _solid_png_data_url()

TOOLS = [{
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "查询城市天气",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"],
        },
    },
}]


def _load_models():
    import models_store
    path = models_store.find_models_file()
    if path is None:
        raise SystemExit("找不到 models.yaml")
    return models_store.load_models_doc(path)


def _post(url, key, payload, timeout, max_429_retries=2):
    """POST 单次请求；遇到 429（Seed 实测 30 请求/分钟）等待后重试。"""
    for attempt in range(max_429_retries + 1):
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
            method="POST",
        )
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8", "replace")
                return {"http": r.status, "sec": round(time.monotonic() - t0, 2),
                        "json": json.loads(raw)}
        except urllib.error.HTTPError as e:
            body = e.read(400).decode("utf-8", "replace")
            if e.code == 429 and attempt < max_429_retries:
                time.sleep(12 + attempt * 12)
                continue
            return {"http": e.code, "sec": round(time.monotonic() - t0, 2), "err": body}
        except Exception as e:
            return {"http": 0, "sec": round(time.monotonic() - t0, 2),
                    "err": "%s: %s" % (type(e).__name__, str(e)[:240])}


def _text(res):
    if res.get("http") != 200:
        return ""
    try:
        return str(res["json"]["choices"][0]["message"].get("content") or "").strip()
    except Exception:
        return ""


def probe_model(model_id, cfg, tests):
    name = cfg.get("model") or model_id
    base = str(cfg.get("base_url") or "").rstrip("/")
    keys = cfg.get("api_keys") or []
    key = keys[0] if isinstance(keys, list) and keys else str(keys or "")
    timeout = int(cfg.get("timeout") or 180)
    url = base + "/chat/completions"
    out = {"model": model_id, "upstream": name, "provider": cfg.get("provider_id"), "tests": {}}
    if not base or not key:
        out["error"] = "missing base_url/api_keys"
        return out

    if "chat" in tests:
        r = _post(url, key, {"model": name, "messages": [{"role": "user", "content": "请只回复两个字母：OK"}],
                             "max_tokens": 20, "temperature": 0}, timeout)
        out["tests"]["chat"] = {"http": r["http"], "sec": r["sec"],
                                "ok": r["http"] == 200 and "OK" in _text(r).upper(),
                                "err": r.get("err", "")[:200]}

    if "json" in tests:
        r = _post(url, key, {"model": name, "messages": [{"role": "user", "content":
                        '只输出一个严格 JSON 对象，不要 markdown，不要解释：{"status":"ok","n":42}'}],
                             "max_tokens": 80, "temperature": 0}, timeout)
        txt = _text(r)
        try:
            obj = json.loads(txt)
            jok = isinstance(obj, dict) and obj.get("status") == "ok" and obj.get("n") == 42
        except Exception:
            jok = False
        out["tests"]["json"] = {"http": r["http"], "sec": r["sec"], "ok": jok, "err": r.get("err", "")[:200]}

    if "tools" in tests:
        r = _post(url, key, {"model": name, "messages": [{"role": "user", "content":
                        "请调用 get_weather 查询北京天气，不要编造天气。"}],
                             "tools": TOOLS, "tool_choice": "auto", "max_tokens": 120,
                             "temperature": 0}, timeout)
        call = None
        if r.get("http") == 200:
            try:
                tc = r["json"]["choices"][0]["message"].get("tool_calls") or []
                if tc:
                    call = {"name": tc[0].get("function", {}).get("name"),
                            "args": tc[0].get("function", {}).get("arguments")}
            except Exception:
                pass
        ok = bool(call and call.get("name") == "get_weather" and "北京" in str(call.get("args")))
        out["tests"]["tools"] = {"http": r["http"], "sec": r["sec"], "ok": ok,
                                 "call": call, "err": r.get("err", "")[:200]}

    if "vision" in tests:
        r = _post(url, key, {"model": name, "messages": [{"role": "user", "content": [
                    {"type": "text", "text": "这张图片是什么颜色？只回答中文颜色词。"},
                    {"type": "image_url", "image_url": {"url": IMG_URL}},
                ]}], "max_tokens": 30, "temperature": 0}, timeout)
        vt = _text(r)
        ok = r["http"] == 200 and any(w in vt for w in ("红", "紅", "red", "Red"))
        out["tests"]["vision"] = {"http": r["http"], "sec": r["sec"], "ok": ok,
                                  "text": vt[:80], "err": r.get("err", "")[:200]}
    return out


def stress_model(model_id, cfg, concurrency, rounds):
    name = cfg.get("model") or model_id
    base = str(cfg.get("base_url") or "").rstrip("/")
    keys = cfg.get("api_keys") or []
    key = keys[0] if isinstance(keys, list) and keys else str(keys or "")
    timeout = int(cfg.get("timeout") or 180)
    url = base + "/chat/completions"

    def one(i):
        r = _post(url, key, {"model": name, "messages": [{"role": "user", "content": f"压测第{i}次：只回复 OK"}],
                             "max_tokens": 10, "temperature": 0}, timeout)
        return {"ok": r.get("http") == 200 and "OK" in _text(r).upper(), "http": r.get("http"),
                "sec": r["sec"], "err": r.get("err", "")[:120]}

    jobs = concurrency * rounds
    rows = []
    with ThreadPoolExecutor(max_workers=concurrency) as ex:
        futs = [ex.submit(one, i) for i in range(jobs)]
        for f in as_completed(futs):
            rows.append(f.result())
    secs = sorted(x["sec"] for x in rows)
    ok = [x for x in rows if x["ok"]]
    return {
        "model": model_id, "jobs": jobs, "ok": len(ok),
        "success_rate": round(len(ok) / jobs, 3) if jobs else 0,
        "http_counts": {str(k): sum(1 for x in rows if x["http"] == k) for k in sorted(set(x["http"] for x in rows))},
        "p50_sec": round(statistics.median(secs), 2) if secs else None,
        "p95_sec": round(secs[min(len(secs) - 1, int(len(secs) * 0.95))], 2) if secs else None,
        "errors": [x["err"] for x in rows if not x["ok"]][:5],
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--provider", default="seed", help="provider id（默认 seed；all=全部）")
    ap.add_argument("--models", default="", help="逗号分隔的模型 id（覆盖 provider 过滤）")
    ap.add_argument("--tests", default="chat,json,tools,vision")
    ap.add_argument("--timeout", type=int, default=180)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--stress", type=int, default=0, help="每模型并发请求数（0=不压测）")
    ap.add_argument("--rounds", type=int, default=1)
    ap.add_argument("--json", default="", help="把结果写入 JSON 文件")
    args = ap.parse_args()

    doc = _load_models()
    all_models = doc.get("models") or {}
    if args.models:
        ids = [x.strip() for x in args.models.split(",") if x.strip()]
    else:
        ids = [mid for mid, cfg in all_models.items()
               if args.provider == "all" or str(cfg.get("provider_id")) == args.provider]
    if not ids:
        raise SystemExit("没有匹配的模型")
    tests = [x.strip() for x in args.tests.split(",") if x.strip()]

    results = []
    with ThreadPoolExecutor(max_workers=max(1, min(args.workers, len(ids)))) as ex:
        futs = {ex.submit(probe_model, mid, all_models[mid], tests): mid for mid in ids}
        for f in as_completed(futs):
            results.append(f.result())
    order = {m: i for i, m in enumerate(ids)}
    results.sort(key=lambda x: order.get(x["model"], 999))

    failed = 0
    for r in results:
        flags = []
        for t in tests:
            v = (r.get("tests") or {}).get(t) or {}
            ok = bool(v.get("ok"))
            flags.append("%s=%s" % (t, "OK" if ok else "FAIL"))
            if not ok:
                failed += 1
        print("%-26s provider=%-6s %s" % (r["model"], r.get("provider"), " ".join(flags)))

    stress = []
    if args.stress > 0:
        print("--- stress: concurrency=%s rounds=%s ---" % (args.stress, args.rounds))
        with ThreadPoolExecutor(max_workers=len(ids)) as ex:
            futs = [ex.submit(stress_model, mid, all_models[mid], args.stress, args.rounds) for mid in ids]
            for f in as_completed(futs):
                stress.append(f.result())
        stress.sort(key=lambda x: order.get(x["model"], 999))
        for s in stress:
            print("%-26s ok=%s/%s rate=%s p50=%ss p95=%ss http=%s" % (
                s["model"], s["ok"], s["jobs"], s["success_rate"], s["p50_sec"], s["p95_sec"], s["http_counts"]))

    if args.json:
        Path(args.json).write_text(json.dumps({
            "time": time.strftime("%Y-%m-%d %H:%M:%S"), "provider": args.provider,
            "models": results, "stress": stress, "failed_checks": failed,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        print("JSON_SAVED", args.json)
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
