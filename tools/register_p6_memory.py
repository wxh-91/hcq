#!/usr/bin/env python3
"""Register the P6 cross-date, lossless recall contract (idempotent)."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import admin
from tool_center.registry_manager import register_tool


PARAMS = {
    "keyword": "从用户原话中提取实际关键词，搜索滚动摘要、无损原文和长期记忆",
    "date": "可选，YYYY-MM-DD；留空搜索全部日期",
    "session_id": "可选，限定会话；留空搜索全部会话",
    "limit": "可选，返回条数 1-20；full=True 时最多 3 条",
    "full": "可选，是否返回未截断原文；仅确需逐字细节时设为 true",
}


def main():
    func = admin.recall_conversation
    schema = admin.build_tool_schema("recall_conversation", func, PARAMS)
    tool_id = register_tool(
        name="recall_conversation",
        func=func,
        description="检索跨日滚动摘要、永久无损原文和长期记忆，可按日期与会话过滤",
        category="knowledge",
        schema_json=json.dumps(schema, ensure_ascii=False),
        is_danger=False,
        is_active=True,
        need_confirm=False,
        params_desc=PARAMS,
        roles=["admin", "member"],
        module_path="admin",
        func_name="recall_conversation",
        aup_required=False,
        contract={"idempotent": True, "reversible": True, "impact": "read",
                  "cost": "low", "precondition": "无特殊前置条件"},
    )
    print("recall_conversation P6 schema registered, tool_id=", tool_id)


if __name__ == "__main__":
    main()
