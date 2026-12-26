#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P8 自我改进闭环 CLI。

用法（在 /home/wxh/robot 下）：
  venv310/bin/python tools/improve.py --report              # 只聚类失败，不调模型、不花钱
  venv310/bin/python tools/improve.py --report --json
  venv310/bin/python tools/improve.py --cycle               # 对最大失败簇跑一轮闭环（调 1 次模型）
  venv310/bin/python tools/improve.py --cycle --cluster clu-xxxx --model deepseek-v4.1-flash-1017
  venv310/bin/python tools/improve.py --list
  venv310/bin/python tools/improve.py --show <cycle_id>
  venv310/bin/python tools/improve.py --apply <cycle_id> [--description-file <path>]
        [--window-days 7] [--min-calls 20] [--worse-pct 10]
  venv310/bin/python tools/improve.py --rollback <cycle_id>
  venv310/bin/python tools/improve.py --reject <cycle_id> --reason "..." 
  venv310/bin/python tools/improve.py --observe-status          # 查看所有实施项的观察口径与状态
  venv310/bin/python tools/improve.py --observe-due             # 对到期观察项出报告（评估会写入轮次目录）

说明：模型只产出候选补丁，不自动改代码/上线；每条候选先过离线回归（eval 34 条 + 核心单测），
再等待用户确认；批准后用 --apply 实施（写库前备份，可 --rollback 回滚）。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import improvement_center as ic  # noqa: E402


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="HCQ P8 自我改进闭环")
    parser.add_argument("--report", action="store_true", help="输出失败簇基线报告（不调用模型）")
    parser.add_argument("--json", action="store_true", help="JSON 输出")
    parser.add_argument("--cycle", action="store_true", help="跑一轮候选补丁闭环")
    parser.add_argument("--cluster", default="", help="指定 cluster_id")
    parser.add_argument("--index", type=int, default=0, help="按排序选第 N 个簇（默认 0=最大簇）")
    parser.add_argument("--model", default=None, help="诊断用模型（models.yaml 模型名/别名；缺省用 default_model）")
    parser.add_argument("--list", action="store_true", help="列出历史闭环轮次")
    parser.add_argument("--show", default="", help="查看某一轮的报告")
    parser.add_argument("--apply", default="", help="应用某个已通过验证的 tool_description 候选（写库前备份）")
    parser.add_argument("--description-file", default="", help="新的工具说明文本文件（配合 --apply）")
    parser.add_argument("--rollback", default="", help="回滚某个已应用候选（从 backup_tool.json 恢复）")
    parser.add_argument("--reject", default="", help="拒绝某个待审批候选（只记录，不改配置）")
    parser.add_argument("--reason", default="", help="拒绝原因（配合 --reject）")
    parser.add_argument("--window-days", type=int, default=None, help="P3 观察窗口天数（默认 7）")
    parser.add_argument("--min-calls", type=int, default=None, help="P3 最小样本：该工具调用数（默认 20）")
    parser.add_argument("--worse-pct", type=float, default=None, help="P3 回滚阈值：失败率相对基线上升百分比（默认 10）")
    parser.add_argument("--observe-status", action="store_true", help="查看所有实施项的观察口径与状态")
    parser.add_argument("--observe-due", action="store_true", help="评估所有到期观察项并出报告")
    parser.add_argument("--force", action="store_true", help="配合 --observe-due：不等到期立即评估")
    parser.add_argument("--review-after-days", type=int, default=14, help="拒绝项的复核日期=拒绝日+N 天（默认 14）")
    parser.add_argument("--rejections", action="store_true", help="列出被拒绝的候选：拒绝理由 + 复核日期")
    parser.add_argument("--identity-monitor", action="store_true", help="身份监控：按天 FORBIDDEN 数、身份缺失率")
    parser.add_argument("--monitor-days", type=int, default=30, help="配合 --identity-monitor：统计天数（默认 30）")
    # ---- P9 自动化与审批卡片 ----
    parser.add_argument("--auto", action="store_true", help="P9：手动执行一次自动周期（事件扫描+到期的定时兜底）")
    parser.add_argument("--auto-event", action="store_true", help="P9：强制扫描事件通道并处理触发簇")
    parser.add_argument("--auto-timer", action="store_true", help="P9：强制执行定时兜底全量扫描")
    parser.add_argument("--force-timer", action="store_true", help="配合 --auto-timer：不到期也强制扫描（验收/测试用）")
    parser.add_argument("--automation-status", action="store_true", help="P9：查看自动循环配置、预算、冷却与最近运行状态")
    parser.add_argument("--cards", action="store_true", help="P9：列出审批卡片（可按状态/工具/日期筛选）")
    parser.add_argument("--card-state", default="", help="配合 --cards：状态筛选（pending/rejected/observing/improved/...）")
    parser.add_argument("--card-tool", default="", help="配合 --cards：工具或错误码关键词")
    parser.add_argument("--card-from", default="", help="配合 --cards：起始日期 YYYY-MM-DD")
    parser.add_argument("--card-to", default="", help="配合 --cards：结束日期 YYYY-MM-DD")
    parser.add_argument("--card-limit", type=int, default=50, help="配合 --cards：返回条数")
    parser.add_argument("--decision", default="", help="P9：对某个待审批卡片做决策（配合 --decision-type）")
    parser.add_argument("--decision-type", default="", help="P9：allow / reject / custom")
    parser.add_argument("--decision-reason", default="", help="P9：拒绝原因（B）")
    parser.add_argument("--feedback", default="", help="P9：自定义反馈原文（C）")
    parser.add_argument("--confirm", action="store_true", help="P9：允许实施（A）必须二次确认")
    parser.add_argument("--idempotency-key", default="", help="P9：幂等键（防重复提交）")
    parser.add_argument("--decided-by", default="local-admin", help="P9：审批人（审计记录 who）")
    parser.add_argument("--audit-tail", action="store_true", help="P9：查看自动触发与审批审计尾部")
    args = parser.parse_args(argv)

    # ---- P9 自动化 / 审批命令（在常规到期观察评估之前处理，避免重复） ----
    if args.automation_status:
        import improvement_automation as ia
        st = ia.automation_status()
        if args.json:
            print(json.dumps(st, ensure_ascii=False, indent=2))
        else:
            lr = st.get("last_run") or {}
            b = st.get("budget") or {}
            print("enabled=%s model=%s worker_running=%s" % (st.get("enabled"), st.get("model"), st.get("worker_running")))
            print("待审批=%s 总卡片=%s 队列=%s" % (st.get("pending_count"), st.get("total_cards"),
                                                (st.get("state") or {}).get("queue_size")))
            print("最近运行：%s %s（通道 %s）" % (lr.get("run_id"), lr.get("ts"),
                                             ",".join(c.get("channel", "") for c in (lr.get("channels") or []))))
            print("预算：调用 %s/%s，credits %s/%s %s" % (
                (lr.get("budget") or {}).get("calls_used", 0), b.get("max_model_calls_per_cycle"),
                (lr.get("budget") or {}).get("credits_used", 0), b.get("max_credit_per_cycle"),
                b.get("currency", "USD")))
            print("冷却中：%s；上次事件扫描=%s；上次定时=%s；下次定时=%s" % (
                len((st.get("state") or {}).get("cooldowns") or {}),
                (st.get("state") or {}).get("last_event_scan_at"),
                (st.get("state") or {}).get("last_timer_run_at"),
                (st.get("state") or {}).get("next_timer_due_at")))
        return 0

    if args.cards:
        import improvement_automation as ia
        cards = ia.list_cards(status=args.card_state, tool=args.card_tool,
                              date_from=args.card_from, date_to=args.card_to, limit=args.card_limit)
        if args.json:
            print(json.dumps(cards, ensure_ascii=False, indent=2))
        elif not cards:
            print("没有匹配的审批卡片。")
        else:
            for c in cards:
                print("%s | %s | %s/%s | 失败 %s 次 / %s%% | 版本 v%s | %s" % (
                    c.get("cycle_id"), c.get("state_label") or c.get("state"),
                    c.get("tool"), c.get("error_code"), c.get("failure_count"),
                    c.get("failure_rate_pct"), c.get("patch_version"),
                    c.get("candidate_summary")))
        return 0

    if args.decision:
        import improvement_automation as ia
        res = ia.decide_card(cycle_id=args.decision, decision=args.decision_type,
                             who=args.decided_by, reason=args.decision_reason, text=args.feedback,
                             confirm=args.confirm, idempotency_key=args.idempotency_key,
                             decided_via="cli", source="", reload=False)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif res.get("ok"):
            print("%s：%s（状态 %s）%s" % (
                "已处理" if not res.get("idempotent") else "幂等返回",
                res.get("message") or "", res.get("state"),
                ("；修订候选=%s" % res.get("revision_cycle_id")) if res.get("revision_cycle_id") else ""))
        else:
            print("决策失败：%s" % res.get("error"))
            if res.get("need_confirm"):
                print("提示：允许实施需要二次确认，请追加 --confirm")
        return 0 if res.get("ok") else 1

    if args.audit_tail:
        import improvement_automation as ia
        data = ia.audit_tail(limit=args.card_limit)
        if args.json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            for r in data.get("automation") or []:
                print("[auto] %s | %s/%s | %s | %s | %s" % (
                    r.get("ts"), r.get("tool"), r.get("error_code"), r.get("decision"),
                    r.get("reason"), r.get("trigger_reason_text")))
            for r in data.get("approvals") or []:
                print("[approval] %s | who=%s | %s | %s | outcome=%s | source=%s" % (
                    r.get("ts"), r.get("who"), r.get("cycle_id"), r.get("decision"),
                    r.get("outcome"), r.get("source")))
        return 0

    if args.auto or args.auto_event or args.auto_timer:
        import improvement_automation as ia
        src = "event" if args.auto_event else ("timer" if args.auto_timer else "manual")
        run = ia.run_automation(source=src, force_event=bool(args.auto_event),
                                force_timer=bool(args.force_timer or args.auto_timer),
                                model=args.model)
        if args.json:
            print(json.dumps(run, ensure_ascii=False, indent=2))
        else:
            print("run_id=%s 通道=%s 预算调用=%s/%s credits=%s/%s" % (
                run.get("run_id"),
                ",".join("%s:%s" % (c.get("channel"), c.get("triggered")) for c in (run.get("channels") or [])),
                (run.get("budget") or {}).get("calls_used"), (run.get("budget") or {}).get("max_model_calls"),
                (run.get("budget") or {}).get("credits_used"), (run.get("budget") or {}).get("max_credit")))
            for c in run.get("created") or []:
                print("待审批卡片：%s | %s/%s | %s | 验证=%s" % (
                    c.get("cycle_id"), c.get("tool"), c.get("error_code"),
                    c.get("state"), c.get("validation_ok")))
            for q in run.get("queued") or []:
                print("排队：%s/%s（%s）" % (q.get("tool"), q.get("error_code"), q.get("reason")))
            for d in run.get("decisions") or []:
                if d.get("decision") == "skipped_blocked":
                    print("跳过：%s/%s（%s）" % (d.get("tool"), d.get("error_code"), d.get("reason")))
        return 0 if run.get("ok") else 1

    if args.identity_monitor:
        mon = ic.identity_monitor(days=args.monitor_days)
        if args.json:
            print(json.dumps(mon, ensure_ascii=False, indent=2))
        else:
            print(ic.render_identity_monitor_markdown(mon))
        return 0

    if args.rejections:
        rows = ic.list_rejections()
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        elif not rows:
            print("没有被拒绝的候选。")
        else:
            for r in rows:
                print("%s | %s/%s | rejected_at=%s | 复核日期=%s（%s） | 理由=%s" % (
                    r.get("cycle_id"), r.get("tool"), r.get("error_code"), r.get("rejected_at"),
                    r.get("review_after"), "已到复核日" if r.get("review_due") else "未到复核日",
                    r.get("reject_reason")))
        return 0

    if args.observe_status:
        rows = ic.list_observations()
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        elif not rows:
            print("还没有已应用并绑定观察口径的改进项。")
        else:
            for o in rows:
                r = o.get("result") or {}
                b = o.get("baseline") or {}
                after = r.get("after") or {}
                print("%s | %s/%s | status=%s | due=%s | window=%sd min_calls=%s | baseline=%s%% | after=%s | drift=%s | verdict=%s" % (
                    o.get("cycle_id"), o.get("tool"), o.get("error_code"), o.get("status"),
                    (o.get("window") or {}).get("due_at"),
                    (o.get("window") or {}).get("days"),
                    (o.get("window") or {}).get("min_tool_calls"),
                    b.get("failure_rate_pct"), after.get("failure_rate_pct"),
                    r.get("traffic_drift") if r else "-", r.get("verdict") or "-"))
        return 0

    if args.observe_due:
        results = ic.evaluate_due_observations(force=bool(args.force))
        if args.json:
            print(json.dumps(results, ensure_ascii=False, indent=2))
        elif not results:
            print("当前没有到期需要评估的观察项。")
        else:
            for res in results:
                print(res.get("report") or "")
        return 0

    # 到期自动出报告：任意常规 CLI 调用都会顺带评估到期观察项（不调模型、不花钱）
    try:
        _auto_due = ic.evaluate_due_observations()
        if _auto_due and not args.json:
            print("（已自动生成 %d 份到期观察报告）" % len(_auto_due))
    except Exception as _exc:
        if not args.json:
            print("（观察项自动评估失败：%s）" % _exc)

    if args.reject:
        res = ic.reject_cycle(cycle_id=args.reject, reason=args.reason,
                              review_after_days=args.review_after_days)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif res.get("ok"):
            print("已拒绝 %s（未改动任何配置；复核日期：%s）" % (
                res["cycle_id"], res.get("review_after")))
        else:
            print("拒绝失败：%s" % res.get("error"))
        return 0 if res.get("ok") else 1

    if args.apply:
        new_desc = ""
        if args.description_file:
            new_desc = Path(args.description_file).read_text(encoding="utf-8").strip()
        res = ic.apply_cycle(cycle_id=args.apply, new_description=new_desc,
                             window_days=args.window_days, min_calls=args.min_calls,
                             worse_pct=args.worse_pct)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif res.get("ok"):
            obs = res.get("observation") or {}
            print("已应用 %s：%s（说明长度 %d → %d；工具宿主热加载=%s；观察到期日=%s，最小样本=%s 次，回滚阈值=失败率较基线 +%s%%）" % (
                res["cycle_id"], res["tool"], len(res["description_before"]),
                len(res["description_after"]), res.get("reloaded"),
                obs.get("due_at"), obs.get("min_tool_calls"), obs.get("worse_pct")))
        else:
            print("应用失败：%s" % res.get("error"))
        return 0 if res.get("ok") else 1

    if args.rollback:
        res = ic.rollback_cycle(cycle_id=args.rollback)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif res.get("ok"):
            print("已回滚 %s：%s（工具宿主热加载=%s）" % (
                res["cycle_id"], res["tool"], res.get("reloaded")))
        else:
            print("回滚失败：%s" % res.get("error"))
        return 0 if res.get("ok") else 1

    if args.list:
        index = ic.improvements_dir() / "index.jsonl"
        rows = ic.load_jsonl(index)
        if not rows:
            print("还没有改进轮次。")
            return 0
        for r in rows:
            print("%s | %s | %s | %s/%s | validation=%s | model=%s | tokens=%s" % (
                r.get("cycle_id"), r.get("ts"), r.get("status"),
                r.get("tool"), r.get("error_code"), r.get("validation_ok"),
                r.get("model"), (r.get("usage") or {}).get("total_tokens", "-")))
        return 0

    if args.show:
        report = ic.improvements_dir() / args.show / "report.md"
        if not report.exists():
            print("找不到报告：%s" % report)
            return 1
        print(report.read_text(encoding="utf-8"))
        return 0

    if args.report and not args.cycle:
        baseline = ic.build_baseline()
        if args.json:
            print(json.dumps(baseline, ensure_ascii=False, indent=2))
        else:
            print(ic.render_baseline_markdown(baseline))
        return 0

    if args.cycle:
        cycle = ic.run_cycle(cluster_id=args.cluster, cluster_index=args.index, model=args.model)
        if args.json:
            print(json.dumps(cycle, ensure_ascii=False, indent=2))
            return 0 if cycle.get("ok") else 1
        if not cycle.get("ok"):
            print("本轮未产生候选补丁：%s" % cycle.get("error"))
            return 1
        print(cycle.get("candidate") and open(
            Path(cycle["report_dir"]) / "report.md", encoding="utf-8").read())
        print("报告目录：%s" % cycle["report_dir"])
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())