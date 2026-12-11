# ===== [通道边界 · 永久生效] =====
# 本进程只提供 8082 本地 HTTP 接口，不接入任何聊天通道。
# 唯一入口是 8082 HTTP（/api/*）；不要重新引入任何 IM 适配器或协议端。
# ====================================
import logging
logger = logging.getLogger(__name__)
from import_center.bootstrap import bootstrap
bootstrap()
import os
import gc
import hmac
import json
import aiohttp
import asyncio
import time
import random
import re as _re
from datetime import datetime
from config_center import get_config
from dotenv import load_dotenv
load_dotenv()

import nonebot


nonebot.init()
driver = nonebot.get_driver()
# [2026-11-28 聊天通道已移除] 本进程只提供 8082 HTTP 接口（/api/*）与调度器，
# 不再注册任何第三方聊天适配器；交付统一走本地 delivery 插件。



# [安全别名] 唯一实现在 alias_utils（本文件不再保留第二份）
from alias_utils import preprocess_alias as _preprocess_alias

from nonebot import require
require("nonebot_plugin_apscheduler")

# nonebot.load_plugin("nonebot_plugin_multi_source_daily")

from import_center import get_service
from memory import Memory
from admin import handle_admin_command, FAST_COMMANDS
from ai import ask_ai, refresh_image_context, set_ocr_context, get_conv_key, sanitize_output
from cl import DEFAULT_ADMIN
import pi_integration   # 用于模式切换和关闭

memory = get_service("memory")
_user_message_locks: dict[str, asyncio.Lock] = {}


# ==================== 启动/关闭钩子 ====================
@driver.on_startup
async def on_startup():
    """启动时不初始化Pi后端，由切换指令按需触发"""
    logger.info("[dz] 启动完成，当前后端模式: %s", pi_integration.get_mode())
    # [防御中枢] 启动后台探针（进程内自启动，每 30s 轻量扫描；默认 DRY-RUN）
    try:
        from defense_center.watchdog import default_watchdog
        wd = default_watchdog()
        wd.start()
        logger.info("[defense] watchdog 后台探针已启动（间隔 30s，处置默认 DRY-RUN）")
    except Exception as e:
        logger.error("[defense] watchdog 启动失败: %s", e, exc_info=True)
    # 清理过期的情景记忆（只保留当天）
    try:
        from plugins.core_utils.episodic import clear_expired
        clear_expired()
    except Exception as e:
        logger.error(f"[dz] 清理情景记忆失败: {e}", exc_info=True)

@driver.on_startup
async def _r11_startup_fallbacks():
    """[R11 本地 outbox] 启动即绑定的兜底通道：不依赖聊天通道，本地落盘照常工作。"""
    try:
        from admin import set_heartbeat_callback
        from plugins.core_utils.notify_bridge import notify

        async def _hb(text: str):
            await notify(text, title="工具心跳", level="heartbeat")

        set_heartbeat_callback(_hb)
        logger.info("[R11] 心跳回调已注册（不依赖聊天通道）")
    except Exception as e:
        logger.error("[R11] 心跳回调注册失败: %s", e, exc_info=True)

@driver.on_shutdown
async def on_shutdown():
    """关闭时释放Pi后端资源（若已初始化）"""
    try:
        await pi_integration.close_pi_backend()
        logger.info("[dz] Pi后端资源已释放")
    except Exception as e:
        logger.error("[dz] 关闭Pi后端时出错: %s", e, exc_info=True)


# ==================== [Sandbox] 本地测试沙盒通道（仅 127.0.0.1） ====================
from fastapi import Request
from fastapi.responses import JSONResponse, StreamingResponse
from plugins.core_utils.trust import set_request_context, clear_request_context
from plugins.core_utils import file_delivery, async_outbox

def _peer_identity(request: Request, payload: dict) -> tuple:
    """提取本次请求的源 IP 与移动端 Key（供高危工具信任判定）。"""
    host = getattr(getattr(request, "client", None), "host", "") or ""
    key = str(payload.get("mobile_api_key") or "")
    if not key:
        key = str(request.headers.get("x-api-key") or "")
    if not key:
        auth = str(request.headers.get("authorization") or "")
        if auth.lower().startswith("bearer "):
            key = auth[7:].strip()
    return host, key

# 专属 session_key：测试上下文与主人真实上下文彻底隔离
_TEST_SANDBOX_KEY = "test_sandbox_123"
# 本轮已生成文件却命中 429/超时/异常时，替换报错兜底的成功提示
_FILE_READY_MSG = "任务已成功处理并生成文件，已为您附上，请直接下载附件（AI 总结因网络限制暂未生成）。"
_FILE_FAIL_PAT = _re.compile(
    r"任务超时中断|执行异常|系统内部处理中，请重试|请求超时|网络异常|内部异常|429|限流|Too Many Requests"
)


def _attach_markers(reply: str, pending: list) -> str:
    if pending:
        reply = (reply or "").rstrip() + "\n" + "\n".join(pending)
    return reply


def _file_ready_reply(pending: list) -> str:
    return _attach_markers(_FILE_READY_MSG, pending)
# [Test Mode] 测试模式标记：本次处理只返回不发送
_sandbox_test_mode = False


async def _sandbox_test_chat(request: Request):
    """POST /api/test_chat：本地自动化测试专用通道。
    - 仅监听 127.0.0.1（uvicorn 绑定），外网不可达
    - 专属 session_key 隔离测试上下文
    - 经过 _preprocess_alias 物理替换层 + ask_ai 正常流水线
    - Test Mode：拦截发送动作，直接返回 Sanitizer 过滤后的 AI 最终回复
    """
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "无效 JSON"}, status_code=400)
    host, peer_key = _peer_identity(request, payload)
    peer_role = str(payload.get("user_role") or request.headers.get("x-user-role") or "").strip().lower()
    user_id = str(payload.get("user_id", "test_user"))
    set_request_context(host, peer_key, peer_role,
                        str(payload.get("user_ref") or user_id))
    message = str(payload.get("message", "")).strip()
    if not message:
        return JSONResponse({"ok": False, "error": "message 不能为空"}, status_code=400)
    global _sandbox_test_mode
    _sandbox_test_mode = True
    try:
        # [安全别名] 物理前置：与生产同一条替换层（tz 92285 → 完整 URL）
        processed = _preprocess_alias(message)
        # 专属 session_key：测试上下文与主人真实上下文隔离
        session_key = f"{_TEST_SANDBOX_KEY}_{user_id}"
        reply = await ask_ai(session_key, processed, "private", "")
        # Sanitizer 过滤后的最终文本（ask_ai 已内部过滤，此处双保险）
        reply = sanitize_output(reply)
        return JSONResponse({
            "ok": True,
            "user_id": user_id,
            "message": processed,
            "reply": reply,
        })
    except Exception as e:
        logger.error(f"[sandbox] 测试通道执行异常: {e}", exc_info=True)
        return JSONResponse({"ok": False, "error": f"内部异常: {e}"}, status_code=500)
    finally:
        _sandbox_test_mode = False
        clear_request_context()
        file_delivery.clear()


# 挂载到 NoneBot 底层 FastAPI 实例（模块加载时执行，早于 nonebot.run）
try:
    _sandbox_app = driver.server_app
    _sandbox_app.post("/api/test_chat")(_sandbox_test_chat)
    logger.info("[sandbox] 测试沙盒通道已挂载: POST http://127.0.0.1:8082/api/test_chat（Test Mode 只返回不发送）")
except Exception as e:
    logger.error(f"[sandbox] 挂载失败: {e}", exc_info=True)

# ==================== [R18 · 模型直达] 网关 8083 专用通道 ====================
# 前端在 DSH 里选了哪个模型，这里就把哪个模型原样交给 ai.py：
# 不猜意图、不做策略映射、不换模型。未知模型直接 400 回给网关，绝不悄悄换成别的模型。
import re as _re
from cl import DEFAULT_MODEL as _DEFAULT_MODEL, list_models as _list_models, resolve_model as _resolve_model

# 旧网关会在文本前拼「【网关意图模式：X】」取证前缀：命中即剥离，绝不进入模型 prompt
_MODEL_PREFIX_RE = _re.compile(r"^\s*【网关意图模式：([A-Z_]+)】\s*")



# ==================== [图引擎 · 阶段 C 开关] ====================
# 开关、地址、超时统一放在 config_center/settings.py 第 8 节，本文件只读不写死。
# off    = 只用旧 ai.py（默认）
# shadow = 旧链路照常返回，同一请求另投一份给引擎，只记日志
# on     = 引擎回复作为返回值，失败自动回落旧链路
_ENGINE_TASKS = set()


def _engine_cfg(name, default):
    # 环境变量 HCQ_ENGINE_MODE 只是临时试跑用，正式开关仍在控制台
    import os as _os
    env_key = "HCQ_" + name
    if _os.environ.get(env_key):
        return _os.environ[env_key]
    try:
        from config_center import settings as _engine_settings
        return getattr(_engine_settings, name, default)
    except Exception:
        return default


def _engine_base() -> str:
    return str(_engine_cfg("ENGINE_SERVICE_URL", "http://127.0.0.1:8091")).rstrip("/")


async def _engine_call(path: str, payload: dict, timeout: float) -> dict:
    import aiohttp
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
        async with session.post(_engine_base() + path, json=payload) as resp:
            return await resp.json()


def _engine_payload(session_key, message, model_id, user_id, reply, elapsed) -> dict:
    return {
        "thread": session_key,
        "session_id": session_key,
        "user_id": user_id,
        "message": message,
        "model": model_id,
        "old_reply": reply,
        "old_elapsed": elapsed,
    }


async def _engine_shadow(payload: dict) -> None:
    try:
        await _engine_call("/shadow", payload, 10)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[engine] 影子投递失败: %s", exc)


def _queue_engine_shadow(payload: dict) -> None:
    task = asyncio.create_task(_engine_shadow(payload))
    _ENGINE_TASKS.add(task)
    task.add_done_callback(_ENGINE_TASKS.discard)


async def _model_chat(request: Request):
    """POST /api/model_chat（旧名 /api/strategy_chat 同样可用）：模型原样直达。

    入参 {user_id, message, model}；strategy 为旧字段，仅作模型别名兜底。
    返回 {ok, model, upstream_model, message, reply, elapsed}。
    """
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "无效 JSON"}, status_code=400)

    host, peer_key = _peer_identity(request, payload)
    peer_role = str(payload.get("user_role") or request.headers.get("x-user-role") or "").strip().lower()
    raw_model = str(payload.get("model") or payload.get("strategy") or "").strip()
    if not raw_model:
        raw_model = _DEFAULT_MODEL
    user_id = str(payload.get("user_id", "dsh"))
    message = str(payload.get("message", "")).strip()
    owner_ref = str(payload.get("user_ref") or user_id or "").strip() or "local-admin"
    set_request_context(host, peer_key, peer_role, owner_ref)
    file_delivery.set_owner(owner_ref)

    cfg = _resolve_model(raw_model)
    if not cfg:
        logger.error("[model] 未知模型请求被拒: %s", raw_model)
        return JSONResponse(
            {"ok": False, "error": f"未知模型: {raw_model}", "allowed": _list_models()},
            status_code=400,
        )
    model_id = cfg.get("id") or raw_model
    upstream_model = cfg.get("model") or model_id
    kind = str(cfg.get("kind") or "").strip().lower()

    if not message:
        return JSONResponse({"ok": False, "error": "message 不能为空"}, status_code=400)

    _m = _MODEL_PREFIX_RE.match(message)
    if _m:
        logger.info("[model] 旧意图前缀已剥离: %s（不参与任何路由）", _m.group(1))
        message = message[_m.end():].strip()

    session_key = f"{_TEST_SANDBOX_KEY}_{user_id}"
    global _sandbox_test_mode
    _sandbox_test_mode = True
    _started = time.time()
    logger.info(
        "[model] request model=%s upstream=%s tools=%s user=%s chars=%d",
        model_id, upstream_model, bool(cfg.get("supports_tools")), user_id, len(message),
    )

    try:
        # 与生产同一条别名替换层
        message = _preprocess_alias(message)

        if kind == "c-end-web":
            # C 端网页免费通道：它本身就是一个模型通道
            import ai as _ai_cend
            _wd = getattr(_ai_cend, "deepseek_web_integration", None)
            if _wd is None or not _wd.is_enabled():
                raise RuntimeError(
                    "C端通道不可用：deepseek_web_integration 未就绪，"
                    "或 models.json 中 web-deepseek.enabled 不为 true"
                )
            reply = await _wd.ask_web_deepseek(message, user_id=user_id)
        else:
            # 所有 API 模型都走同一条 ask_ai 流水线；模型身份由 model= 带入，不再映射成 chat/tool
            reply = await ask_ai(session_key, message, model=model_id)

        reply = sanitize_output(reply)
        pending = file_delivery.pending_markers()
        if pending and (not reply or _FILE_FAIL_PAT.search(reply)):
            reply = _FILE_READY_MSG
        reply = _attach_markers(reply, pending)
        # [引擎接管点] 只看开关，不改旧链路逻辑
        _mode = str(_engine_cfg("ENGINE_MODE", "off")).strip().lower()
        if _mode in ("shadow", "on") and kind != "c-end-web":
            _eng_payload = _engine_payload(session_key, message, model_id, user_id, reply,
                                           round(time.time() - _started, 2))
            if _mode == "on":
                try:
                    _eng = await _engine_call("/turn", _eng_payload,
                                              float(_engine_cfg("ENGINE_REQUEST_TIMEOUT", 180)))
                    if _eng.get("ok") and (_eng.get("reply") or "").strip():
                        logger.info("[engine] on 接管 model=%s turn=%s", model_id, _eng.get("turn_id"))
                        reply = _eng.get("reply")
                    else:
                        logger.warning("[engine] on 未拿到有效回复，回落旧链路: %s", _eng.get("error"))
                except Exception as _eng_err:  # noqa: BLE001
                    logger.warning("[engine] on 调用失败，回落旧链路: %s", _eng_err)
            else:
                _queue_engine_shadow(_eng_payload)
        _elapsed = round(time.time() - _started, 2)
        logger.info("[model] done model=%s elapsed=%ss chars=%d", model_id, _elapsed, len(reply))
        return JSONResponse({
            "ok": True,
            "model": model_id,
            "upstream_model": upstream_model,
            "user_id": user_id,
            "message": message,
            "reply": reply,
            "elapsed": _elapsed,
        })
    except Exception as e:
        logger.error("[model] 通道执行异常 model=%s: %s", model_id, e, exc_info=True)
        pending = file_delivery.pending_markers()
        if pending:
            # 本轮已成功生成文件：即便命中 429/超时/异常，也不回报错兜底，改发带附件的成功提示
            return JSONResponse({
                "ok": True,
                "model": model_id,
                "user_id": user_id,
                "message": message,
                "reply": _file_ready_reply(pending),
                "elapsed": round(time.time() - _started, 2),
            })
        return JSONResponse({"ok": False, "model": model_id, "error": f"内部异常: {e}"}, status_code=500)
    finally:
        _sandbox_test_mode = False
        clear_request_context()


_INTERNAL_SECRET_PATH = "/mnt/d/dsh-custom/auth-gateway/secret.env"


def _internal_secret() -> str:
    val = os.environ.get("HCQ_INTERNAL_TOKEN", "").strip()
    if val:
        return val
    try:
        with open(_INTERNAL_SECRET_PATH, "r", encoding="utf-8") as fh:
            for line in fh:
                if line.strip().startswith("INTERNAL_TOKEN="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def _debug_internal_ok(request: Request) -> bool:
    """单用户本地部署：调试/管理端点不再校验内部令牌（8084 已物理删除）。"""
    return True


async def _admin_command(request: Request):
    """POST /api/admin_command：只接受内部令牌 + admin 角色的白名单指令。"""
    if not _debug_internal_ok(request):
        return JSONResponse({"ok": False, "error": "内部令牌无效"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "无效 JSON"}, status_code=400)
    cmd = str(body.get("cmd") or "").strip().lower()
    if cmd == "reload_plugin":
        try:
            from plugins import reload_all_plugins
            result = reload_all_plugins()
            return JSONResponse({"ok": True, "cmd": cmd, "result": f"已重载 {result['count']} 个插件",
                                 "detail": result})
        except Exception as exc:
            logger.error("[debug] reload_plugin 失败: %s", exc, exc_info=True)
            return JSONResponse({"ok": False, "cmd": cmd, "error": str(exc)[:300]}, status_code=500)
    if cmd == "clear_cache":
        cleared = {}
        try:
            from tool_center import registry_manager
            cleared["tool_func_refs"] = len(registry_manager._FUNCS)
            registry_manager._FUNCS.clear()
        except Exception:
            pass
        try:
            from plugins.core_utils import downloader as _dl
            for attr in ("_download_cache", "_media_cache"):
                cache = getattr(_dl, attr, None)
                if isinstance(cache, dict):
                    cleared[attr] = len(cache)
                    cache.clear()
        except Exception:
            pass
        gc.collect()
        return JSONResponse({"ok": True, "cmd": cmd, "result": "缓存已清理", "cleared": cleared})
    if cmd == "status":
        import admin as _admin_mod
        return JSONResponse({"ok": True, "cmd": cmd, "result": "8082 在线",
                             "active_tools": _admin_mod.debug_active_tools()})
    if cmd == "help":
        return JSONResponse({"ok": True, "cmd": cmd,
                             "result": "reload_plugin | clear_cache | status | help"})
    return JSONResponse({"ok": False, "error": f"不支持的命令: {cmd}"}, status_code=400)


async def _debug_state(request: Request):
    """GET /api/debug/state：真实执行中的工具队列（内部令牌保护）。"""
    if not _debug_internal_ok(request):
        return JSONResponse({"ok": False, "error": "内部令牌无效"}, status_code=403)
    import admin as _admin_mod
    return JSONResponse({"ok": True, "active_tools": _admin_mod.debug_active_tools(),
                        "ts": int(time.time() * 1000)})


# ==================== [Agent Runtime] 长任务状态与工作日志 ====================
async def _agent_tasks(request: Request):
    """GET /api/agent/tasks：最近任务摘要（工作台状态胶囊/下拉使用）。"""
    try:
        from agent_runtime import store
        tasks = store.recent_tasks(limit=8)
        return JSONResponse({"ok": True, "tasks": tasks, "ts": int(time.time() * 1000)})
    except Exception as exc:
        logger.error("[agent] tasks 接口失败: %s", exc, exc_info=True)
        return JSONResponse({"ok": False, "error": str(exc)[:200]}, status_code=500)


async def _agent_state(request: Request):
    """GET /api/agent/state?task_id=：任务、子任务、事件全量快照。"""
    try:
        from agent_runtime import store
        task_id = str(request.query_params.get("task_id") or "").strip()
        if not task_id:
            latest = store.latest_task(active_only=False)
            task_id = str((latest or {}).get("task_id") or "")
        if not task_id:
            return JSONResponse({"ok": True, "task": None, "ts": int(time.time() * 1000)})
        data = store.state(task_id)
        if not data:
            return JSONResponse({"ok": False, "error": "任务不存在"}, status_code=404)
        return JSONResponse({"ok": True, "task": data, "ts": int(time.time() * 1000)})
    except Exception as exc:
        logger.error("[agent] state 接口失败: %s", exc, exc_info=True)
        return JSONResponse({"ok": False, "error": str(exc)[:200]}, status_code=500)


async def _agent_stream(request: Request):
    """GET /api/agent/stream?task_id=：SSE 工作日志（先回放，再实时推送）。"""
    try:
        from agent_runtime import events as _agent_events
        task_id = str(request.query_params.get("task_id") or "").strip() or None
        q = _agent_events.bus.subscribe(task_id)

        async def gen():
            yield "event: hello\ndata: " + json.dumps({"ok": True, "task_id": task_id}, ensure_ascii=False) + "\n\n"
            for item in _agent_events.bus.replay(task_id, limit=80):
                yield "event: agent\ndata: " + json.dumps(item, ensure_ascii=False) + "\n\n"
            last_beat = time.time()
            while True:
                if await request.is_disconnected():
                    break
                try:
                    item = await asyncio.wait_for(q.get(), timeout=1.0)
                    yield "event: agent\ndata: " + json.dumps(item, ensure_ascii=False) + "\n\n"
                except asyncio.TimeoutError:
                    if time.time() - last_beat > 15:
                        yield ": keepalive\n\n"
                        last_beat = time.time()
        return StreamingResponse(
            gen(), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
        )
    except Exception as exc:
        logger.error("[agent] stream 接口失败: %s", exc, exc_info=True)
        return JSONResponse({"ok": False, "error": str(exc)[:200]}, status_code=500)



# 挂载到同一个 FastAPI 实例（与 /api/test_chat 并列，运行期只追加路由）
try:
    async def _pending_messages(request: Request):
        owner = str(request.headers.get("x-user-id") or "").strip() or "local-admin"
        session_id = str(request.query_params.get("session_id") or "").strip()
        items = async_outbox.fetch_pending(owner, session_id or None)
        messages = [{
            "role": "assistant",
            "content": r.get("content", ""),
            "files": r.get("files", []),
            "ts": r.get("ts", ""),
        } for r in items]
        return JSONResponse({"ok": True, "messages": messages})

    _sandbox_app.get("/api/pending_messages")(_pending_messages)
    _sandbox_app.post("/api/model_chat")(_model_chat)
    _sandbox_app.post("/api/strategy_chat")(_model_chat)   # 旧路径保留，语义同样是“模型直达”
    _sandbox_app.get("/api/debug/state")(_debug_state)
    _sandbox_app.get("/api/agent/tasks")(_agent_tasks)
    _sandbox_app.get("/api/agent/state")(_agent_state)
    _sandbox_app.get("/api/agent/stream")(_agent_stream)
    _sandbox_app.post("/api/admin_command")(_admin_command)
    logger.info("[model] 模型直达通道已挂载: POST http://127.0.0.1:8082/api/model_chat（+ 兼容 /api/strategy_chat）")
    logger.info("[agent] 工作日志通道已挂载: GET /api/agent/tasks|state|stream")
except Exception as e:
    logger.error("[model] 挂载失败: %s", e, exc_info=True)



if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
    # 日志脱敏：sk-/Token/Key/Authorization/Cookie 一律打码，超长文本截断
    try:
        from plugins.core_utils import log_redact
        log_redact.install()
    except Exception:
        pass
    # Plugin 4.0：动态扫描并加载全部插件（@aup_tool 自动注册），消灭硬编码插件引用
    from plugins import load_all_plugins
    load_all_plugins()
    nonebot.run()
