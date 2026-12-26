# -*- coding: utf-8 -*-
"""P3 工具契约 + 契约测试 + 健康度（确定性，无 LLM、无副作用）。

Run: cd /home/wxh/robot && venv310/bin/python tests/contracts/test_tools_contract.py

契约测试遍历 registry_manager 全部 is_active=1 的工具：
  1. schema_json 是对象，required ⊆ properties
  2. module_path.func_name 可 import 可调用；description 非空
  3. 必填入参缺失时抛 AUPError（而非 TypeError/AttributeError）
  4. contract_json 5 字段合法；is_danger=1 必须 impact ∈ {external, destructive} 或 reversible=false
并验证：
  5. policy.classify 优先读 contract
  6. tool_router.select_main_tools 排序 impact=read 优先、健康度降权（不改集合）
  7. tool_health 窗口/阈值/unhealthy/quarantined 口径
"""
from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path("/home/wxh/robot")
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.chdir(str(ROOT))

from aup_core import AUPError, aup_tool  # noqa: E402
from tool_center import contract as contract_mod  # noqa: E402
from tool_center import db_manager, registry_manager  # noqa: E402
from plugins.core_utils.butler import policy  # noqa: E402
from plugins.core_utils import tool_health  # noqa: E402
import tool_router  # noqa: E402

PASS = []


def ok(name, cond, note=""):
    if not cond:
        raise AssertionError("FAIL %s %s" % (name, note))
    PASS.append(name)
    print("[PASS]", name, note)


def _params_of(row) -> dict:
    """取工具 schema 的 parameters（schema_json 优先，params_desc_json 兜底）。"""
    def _from_schema(raw):
        try:
            s = json.loads(raw or "{}")
        except Exception:
            return None
        if not isinstance(s, dict):
            return None
        params = None
        if s.get("type") == "function" and isinstance(s.get("function"), dict):
            params = s["function"].get("parameters")
        elif isinstance(s.get("parameters"), dict):
            params = s["parameters"]
        elif isinstance(s.get("properties"), dict) or isinstance(s.get("required"), list):
            params = s
        if isinstance(params, dict):
            return params
        return {} if not s else None

    params = _from_schema(row.get("schema_json"))
    if params is None:
        return None
    if not params and row.get("params_desc_json"):
        try:
            pd = json.loads(row["params_desc_json"] or "{}")
        except Exception:
            pd = {}
        if isinstance(pd, dict) and isinstance(pd.get("properties"), dict):
            params = pd
    return params


async def _call_missing(fn):
    res = fn()
    if inspect.isawaitable(res):
        await res
    return res


def test_all_active_tools():
    db_manager.init_db()
    rows = db_manager.fetch_all(active_only=True)
    ok("active_tools_present", len(rows) >= 80, "active=%d" % len(rows))
    failures = []
    for row in rows:
        name = row["name"]
        # 1) description 非空
        if not (row.get("description") or "").strip():
            failures.append((name, "description 为空"))
        # 2) schema 是对象，required ⊆ properties
        schema_raw = row.get("schema_json") or ""
        try:
            schema_obj = json.loads(schema_raw or "{}")
        except Exception:
            schema_obj = None
        if not isinstance(schema_obj, dict):
            failures.append((name, "schema_json 不是对象"))
            continue
        params = _params_of(row)
        if params is None:
            failures.append((name, "schema 缺 parameters/properties"))
            continue
        props = params.get("properties")
        req = params.get("required", [])
        if not isinstance(props, dict):
            failures.append((name, "schema.properties 不是对象"))
            continue
        if not isinstance(req, list):
            failures.append((name, "schema.required 不是数组"))
            continue
        miss = [x for x in req if x not in props]
        if miss:
            failures.append((name, "required 不在 properties: %s" % miss))
        # 3) module_path.func_name 可 import 可调用
        mod_path = row.get("module_path") or ""
        func_name = row.get("func_name") or ""
        try:
            mod = importlib.import_module(mod_path)
            raw_fn = getattr(mod, func_name)
            if not callable(raw_fn):
                failures.append((name, "module_path.func_name 不可调用"))
        except Exception as exc:
            failures.append((name, "import 失败: %s" % type(exc).__name__))
            continue
        # 3b) registry 入口可调用 + 必填缺失抛 AUPError
        info = registry_manager.get_tool_info(name)
        if not info or not callable(info.get("func")):
            failures.append((name, "registry func 不可调用"))
            continue
        eff = info["func"]
        if req:
            meta_schema = None
            if hasattr(eff, "_aup_meta"):
                meta_schema = (eff._aup_meta or {}).get("params_schema") or {}
            if meta_schema is not None:
                eff_req = meta_schema.get("required") or []
                if not eff_req:
                    failures.append((name, "AUP 元数据缺 required，无法触发 AUPError"))
                    continue
            try:
                asyncio.run(_call_missing(eff))
                failures.append((name, "缺必填参数未抛错"))
            except AUPError:
                pass
            except TypeError as exc:
                failures.append((name, "缺参抛 TypeError: %s" % exc))
            except AttributeError as exc:
                failures.append((name, "缺参抛 AttributeError: %s" % exc))
            except Exception as exc:
                # 参数校验层应先于执行；其他异常一律记缺陷
                failures.append((name, "缺参抛 %s: %s" % (type(exc).__name__, str(exc)[:40])))
        # 4) 契约 5 字段合法 + is_danger 规则
        c = info.get("contract") or {}
        if not isinstance(c, dict) or not all(k in c for k in contract_mod.CONTRACT_KEYS):
            failures.append((name, "contract_json 缺字段"))
            continue
        if c.get("impact") not in contract_mod.IMPACTS:
            failures.append((name, "impact 非法: %r" % c.get("impact")))
        if c.get("cost") not in contract_mod.COSTS:
            failures.append((name, "cost 非法: %r" % c.get("cost")))
        if not isinstance(c.get("idempotent"), bool) or not isinstance(c.get("reversible"), bool):
            failures.append((name, "idempotent/reversible 不是 bool"))
        if not str(c.get("precondition") or "").strip():
            failures.append((name, "precondition 为空"))
        if int(row.get("is_danger") or 0) == 1:
            if not (c.get("impact") in ("external", "destructive") or c.get("reversible") is False):
                failures.append((name, "is_danger=1 但 impact=%s reversible=%s" % (c.get("impact"), c.get("reversible"))))
    if failures:
        print("\n[FAIL] 契约检查失败（缺字段清单）：")
        for name, msg in failures:
            print("  - %-28s %s" % (name, msg))
    ok("all_active_tools_contract", not failures, "checked=%d failures=%d" % (len(rows), len(failures)))


def test_explicit_contract_declaration():
    """显式 contract 优先于推导；@aup_tool(contract=...) 写入 meta。"""
    c = contract_mod.normalize_contract({"impact": "destructive", "cost": "high"},
                                        "read_file", False)
    ok("contract_explicit_overrides_derive",
       c["impact"] == "destructive" and c["reversible"] is True and c["cost"] == "high", str(c))

    @aup_tool(name="p3_dummy_tool", description="仅用于单测", category="test",
              contract={"idempotent": True, "reversible": True, "impact": "read",
                        "cost": "low", "precondition": "无"})
    async def _dummy():
        return "ok"

    meta = getattr(_dummy, "_aup_meta", {})
    ok("aup_tool_accepts_contract", isinstance(meta.get("contract"), dict)
       and meta["contract"].get("impact") == "read", str(meta.get("contract")))


def test_policy_prefers_contract():
    a_read = policy.classify("read_file", {})
    ok("policy_read_contract", a_read.level == 0 and a_read.reversible is True, a_read.reason)
    a_write = policy.classify("write_file", {})
    ok("policy_danger_write_contract", a_write.level == 2 and a_write.reversible is False, a_write.reason)
    a_del = policy.classify("delete_file", {})
    ok("policy_destructive_contract", a_del.level == 2 and a_del.reversible is False
       and a_del.reason.startswith("工具契约"), a_del.reason)
    a_http = policy.classify("http_request", {"url": "http://127.0.0.1"})
    ok("policy_external_contract", a_http.level == 1 and "外部" in a_http.reason, a_http.reason)
    a_custom = policy.classify("p3_custom_tool", {}, contract={"impact": "read", "reversible": True})
    ok("policy_contract_param_priority", a_custom.level == 0, a_custom.reason)
    a_cmd = policy.classify("execute_shell", {"cmd": "rm -rf /"})
    ok("policy_command_still_trumps", a_cmd.level == 3, a_cmd.reason)


def test_router_read_first_and_health():
    rows = db_manager.fetch_all(active_only=True)
    names = [r["name"] for r in rows]
    cmap = contract_mod.contracts_map(active_only=True)

    os.environ.pop("HCQ_TOOL_LEDGER_PATH", None)
    tool_health.reset_cache()

    # 1) read 优先：排序中 impact=read 的工具全部排在非 read 之前
    out = tool_router.select_main_tools("你好", names)
    ok("router_selection_nonempty", len(out) > 0 and set(out) <= set(names), "n=%d" % len(out))
    flags = [1 if (cmap.get(n) or {}).get("impact") == "read" else 0 for n in out]
    ok("router_read_first", flags == sorted(flags, reverse=True),
       "first_non_read_index=%d" % (flags.index(0) if 0 in flags else -1))
    full_out = tool_router.select_main_tools("x" * 260, names)
    full_flags = [1 if (cmap.get(n) or {}).get("impact") == "read" else 0 for n in full_out]
    ok("router_full_registry_read_first",
       set(full_out) == set(names) and full_flags == sorted(full_flags, reverse=True),
       "n=%d" % len(full_out))

    # 2) 健康度：5 条失败 → quarantined 且排序后移、集合不变
    tmp = Path(tempfile.mkdtemp(prefix="hcq_p3_health_"))
    ledger = tmp / "tool_ledger.jsonl"
    os.environ["HCQ_TOOL_LEDGER_PATH"] = str(ledger)
    tool_health.reset_cache()
    out_before = tool_router.select_main_tools("你好", names)
    idx_before = out_before.index("read_file")

    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    with open(ledger, "w", encoding="utf-8") as f:
        for i in range(5):
            f.write(json.dumps({
                "ts": now, "receipt_id": "rc-test%06d" % i, "turn_id": "t", "tool": "read_file",
                "status": "error", "args": {}, "result": "执行失败",
            }, ensure_ascii=False) + "\n")
    tool_health.reset_cache()
    st = tool_health.state("read_file")
    ok("health_quarantined_5_fail", st == "quarantined", st)

    out_after = tool_router.select_main_tools("你好", names)
    idx_after = out_after.index("read_file")
    ok("health_demotes_in_router", idx_after > idx_before and set(out_after) == set(out_before),
       "before=%d after=%d" % (idx_before, idx_after))
    from plugins.core_utils import scores
    ok("scores_health_multiplier", scores._health_multiplier("read_file") == 0.1
       and scores._health_multiplier("web_search") == 1.0)

    # 3) 4 败 1 成 → unhealthy（calls=5, bad_rate=0.8>0.5，但最近 5 次非全败）
    with open(ledger, "w", encoding="utf-8") as f:
        for i in range(5):
            f.write(json.dumps({
                "ts": now, "receipt_id": "rc-testb%05d" % i, "turn_id": "t", "tool": "list_dir",
                "status": "error" if i < 4 else "success",
                "args": {}, "result": "执行失败" if i < 4 else "OK",
            }, ensure_ascii=False) + "\n")
    tool_health.reset_cache()
    ok("health_unhealthy_threshold", tool_health.state("list_dir") == "unhealthy",
       tool_health.state("list_dir"))

    # 4) 少于 5 次失败不降级
    with open(ledger, "w", encoding="utf-8") as f:
        for i in range(3):
            f.write(json.dumps({
                "ts": now, "receipt_id": "rc-testc%05d" % i, "turn_id": "t", "tool": "web_search",
                "status": "error", "args": {}, "result": "执行失败",
            }, ensure_ascii=False) + "\n")
    tool_health.reset_cache()
    ok("health_min_calls_guard", tool_health.state("web_search") == "healthy",
       tool_health.state("web_search"))

    os.environ.pop("HCQ_TOOL_LEDGER_PATH", None)
    tool_health.reset_cache()


def main() -> int:
    tests = [
        test_all_active_tools,
        test_explicit_contract_declaration,
        test_policy_prefers_contract,
        test_router_read_first_and_health,
    ]
    try:
        for fn in tests:
            fn()
    except AssertionError as exc:
        print("\n%s" % exc)
        return 1
    print("\nALL %d CHECKS PASSED" % len(PASS))
    return 0


if __name__ == "__main__":
    sys.exit(main())