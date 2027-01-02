# -*- coding: utf-8 -*-
"""Regression for turn-41ffecfc1b: quoted material is not a new work order."""
import unittest

from agent_runtime.detector import detect_long_task, text_transformation_reason


REAL_REWRITE_REQUEST = """我想把以下内容发到动态上，但是这不是日，所以我应该把一些敏感参数和一些非常详细的信息给省略掉，只包含概括内容和结果内容，括号内的就是你要把它精简的内容（交付两份可直接查看的结果：更新后的实施清单，以及 20 条真实样本生成的影子对比 JSON 报告。

已完成本轮任务，**P4、P7 均已落地并通过验收，P5/P6 未动**。

### P4：统一 trace + token 预算

- 已串起 `turn → agent_task/plan → subtask → llm_call/tool_call` 父子调用树。
- token 直接读取真实响应的 usage，按长任务累计。
- 默认预算 **400,000 token**，可用 `HCQ_AGENT_TOKEN_BUDGET` 调整。
- 专项测试证明：超预算后，尚未启动的子任务会标记为 `skipped`，不会继续调用 replan 或总结模型，回复会明确说明预算耗尽。
- 日报包含任务成功率、工具成功率、证据通过率、replan 率和 token 成本；三个真实 turn 的调用树及工具账本对账均已通过。

### P7：真实影子报告 + 分桶灰度

- 旧链路的工具名和状态已按 `turn_id` 对齐，不复制工具参数。
- 报告支持按模型、会话前缀分桶，包含成功率、错误率差、耗时、工具集合差和空回复率。
- 修复了引擎开关绕过控制台热更新层的问题。
- **20 条真实样本：引擎成功 20 条、空回复 0 条、错误率差 0pp。**
- 线上日志已确认：命中桶确实由引擎接管，未命中桶保持旧链路，同桶引擎断连后成功回落。
- 影子回复不会再污染真实会话记录；当前已恢复 **`ENGINE_MODE=off`**。

### 模型与运行状态

- 主链路已切换到新的中转站，不再使用 DeepSeek 官方站。
- 新密钥实际只开放 **1214**，因此使用 `deepseek-v4.1-flash-1214`，没有配置无法调用的 1017。
- 六个服务均由 `wxh` 运行并正常监听；项目内 root 所有文件数为 **0**。

回归结果：**eval 34/34、P2 28 项、P3 18 项、P4 15 项、P7 14 项，全部通过。**

需要保留的判断边界：这批真实样本以短对话为主，虽然结果全部成功，但还不能据此证明复杂工具编排已经完全等价；历史旧耗时也只有 1 条可信记录，报告没有把缺失耗时伪造成 0。）"""


class TextTransformDetectionTest(unittest.TestCase):
    def test_real_turn_is_text_transform(self):
        self.assertIn("纯文本", text_transformation_reason(REAL_REWRITE_REQUEST))

    def test_real_turn_does_not_enter_long_task(self):
        intent = detect_long_task(REAL_REWRITE_REQUEST)
        self.assertFalse(intent.is_long, intent.as_dict())
        self.assertIn("纯文本", "；".join(intent.reasons))

    def test_colon_material_is_also_data(self):
        prompt = "把以下日志改成通俗的动态文案，只保留结果：先排查报告，再生成清单并修复脚本。"
        self.assertTrue(text_transformation_reason(prompt))
        self.assertFalse(detect_long_task(prompt).is_long)

    def test_explicit_file_output_is_not_fast_path(self):
        prompt = "把以下内容精简并保存为 report.md（生成一份排查报告，再修复脚本）"
        self.assertEqual("", text_transformation_reason(prompt))

    def test_code_optimization_is_not_text_rewrite(self):
        prompt = "优化以下 Python 函数并修复 bug：def add(a, b): return a - b"
        self.assertEqual("", text_transformation_reason(prompt))

    def test_genuine_long_task_is_unchanged(self):
        self.assertTrue(detect_long_task("帮我做一份排查报告：查看系统状态并给出结论").is_long)


class TextTransformEntryTest(unittest.IsolatedAsyncioTestCase):
    async def test_real_input_uses_one_model_response_and_zero_tools(self):
        import os
        from tests.eval.run_eval import _setup_sandbox, run_case

        old_env = {k: os.environ.get(k) for k in ("PROJECT_ROOT", "HCQ_CONVERSATION_DIR", "HCQ_RECORD_LLM")}
        old_cwd = os.getcwd()
        sandbox = _setup_sandbox()
        try:
            await self._run_real_input_case(run_case, sandbox)
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            os.chdir(old_cwd)

    async def _run_real_input_case(self, run_case, sandbox):
        case = {
            "case_id": "real-turn-41ffecfc1b-text-rewrite",
            "kind": "chat",
            "model": "deepseek-flash-official",
            "prompt": REAL_REWRITE_REQUEST,
            "llm_responses": [{
                "model": "deepseek-flash",
                "content": "P4 和 P7 已完成并通过验收，P5、P6 暂未改动。20 条真实样本全部成功，复杂编排仍需继续验证。",
            }],
            "expect": {
                "must_contain": ["P4 和 P7 已完成", "20 条真实样本全部成功"],
                "reply_equals": "P4 和 P7 已完成并通过验收，P5、P6 暂未改动。20 条真实样本全部成功，复杂编排仍需继续验证。",
                "non_empty": True,
                "tool_called_not_required": True,
            },
        }
        result = await run_case(case, sandbox)
        self.assertTrue(result["ok"], result)
        self.assertEqual([], result["tools"], result)


if __name__ == "__main__":
    unittest.main()
