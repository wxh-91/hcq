import os
from dotenv import load_dotenv
load_dotenv()   # 加载.env
CHECKIN_ENABLED = os.getenv("CHECKIN_ENABLED", "true").strip().lower() in ("true", "1", "yes", "on")
MEMORY_FILE = 'memory.json'
DEFAULT_ADMIN = '1556998894'
# 本地沙盒 / DSH 桌面通道会话前缀（与 dz.py _TEST_SANDBOX_KEY 对齐）。
# 该通道仅绑定 127.0.0.1，是本机操作者自己的控制面板；
# 网关 / 移动端等非本机请求不会带此前缀。本地会话在危险工具上视同主管理员。
LOCAL_SANDBOX_PREFIX = "test_sandbox_123_"


def is_main_admin(user_id) -> bool:
    """统一主管理员判定（本机单用户部署：唯一主管理员 DEFAULT_ADMIN）。

    兼容 QQ Bridge 经 /api/model_chat 传入的会话键：
    test_sandbox_123_qq:<QQ号> / qq:<QQ号> / private_<QQ号>。
    只还原显式账号，不把任意带本地沙盒前缀的会话当成主管理员。
    """
    s = str(user_id or '').strip()
    if s.startswith(LOCAL_SANDBOX_PREFIX):
        s = s[len(LOCAL_SANDBOX_PREFIX):]
    if s.startswith('qq:'):
        s = s[3:]
    if s.startswith('private_'):
        s = s[len('private_'):]
    return s == str(DEFAULT_ADMIN)


def is_local_sandbox_session(user_id) -> bool:
    """判定是否为本机沙盒 / DSH 桌面通道会话（本地回环，操作者即机主）。"""
    return str(user_id or "").startswith(LOCAL_SANDBOX_PREFIX)


NEWAPI_BASE = os.getenv("NEWAPI_BASE")

# 读取多个 API Key，支持 NEWAPI_KEY_1, NEWAPI_KEY_2, ...
NEWAPI_KEYS = []
idx = 1
while True:
    key = os.getenv(f"NEWAPI_KEY_{idx}")
    if not key:
        break
    NEWAPI_KEYS.append(key)
    idx += 1

# 如果未配置多 Key，回退到单 Key
if not NEWAPI_KEYS:
    single_key = os.getenv("NEWAPI_KEY")
    if single_key:
        NEWAPI_KEYS = [single_key]
    else:
        raise ValueError("未配置任何 API Key，请设置 NEWAPI_KEY 或 NEWAPI_KEY_1")

# 兼容旧引用：环境变量 MODEL_NAME 不再作为任何模型的默认值（模型唯一来源是 models.yaml）。
MODEL_NAME = os.getenv("MODEL_NAME", "")
BACKUP_BASE = os.getenv("BACKUP_BASE")
BACKUP_KEY = os.getenv("BACKUP_KEY")
# 当前使用的 Key 索引（全局状态）
CURRENT_KEY_INDEX = 0
KEY_FAILURE_COUNT = {}  # key -> 连续失败次数
KEY_COOLDOWN_UNTIL = {} # key -> 冷却到期时间戳

# ==================== R18 · 模型配置加载层（models.yaml 为唯一可编辑源） ====================
# 配置格式与校验见 models_store.py；本模块只做进程内缓存 + 按文件 mtime 热刷新。
from models_store import (
    ModelsConfigError,
    find_models_file,
    load_models_doc,
    models_file_mtime_key,
    models_public_list,
    resolve_model_in_doc,
)

_DEFAULT_CONFIG_NAME = "models.yaml"
_MODELS_CONFIG_PATH_OBJ = find_models_file()
MODELS_CONFIG_PATH = str(_MODELS_CONFIG_PATH_OBJ or os.path.join(os.path.dirname(os.path.abspath(__file__)), _DEFAULT_CONFIG_NAME))
MODELS_CONFIG = {}
MODELS_CONFIG_ERROR = ""
_MODELS_LOADED_KEY = None


def load_models_config(path=None):
    """读取并归一化 models.yaml（或回退 models.json）。

    失败时记录 MODELS_CONFIG_ERROR 并返回 None；调用方保留上一份有效配置，
    绝不使用硬编码模型名兜底。
    """
    global MODELS_CONFIG_ERROR
    try:
        doc = load_models_doc(path)
        MODELS_CONFIG_ERROR = ""
        return doc
    except Exception as exc:
        MODELS_CONFIG_ERROR = str(exc)
        print(f"[WARN] 加载模型配置失败（{path or find_models_file() or '未找到文件'}）: {exc}")
        return None


_initial_doc = load_models_config(_MODELS_CONFIG_PATH_OBJ)
if isinstance(_initial_doc, dict):
    MODELS_CONFIG.update(_initial_doc)
    _MODELS_LOADED_KEY = models_file_mtime_key(_MODELS_CONFIG_PATH_OBJ)


def reload_models_config(force: bool = False) -> bool:
    """按 mtime 热刷新模型配置（force=True 忽略 mtime，主要用于脚本/测试）。"""
    global _MODELS_LOADED_KEY, MODELS_CONFIG_PATH, _MODELS_CONFIG_PATH_OBJ
    path = find_models_file()
    key = models_file_mtime_key(path)
    if key is None:
        return False
    if not force and key == _MODELS_LOADED_KEY:
        return False
    _MODELS_LOADED_KEY = key
    fresh = load_models_config(path)
    if not isinstance(fresh, dict):
        if MODELS_CONFIG:
            print("[WARN] 新模型配置无效，继续保留上一份有效配置")
        return False
    MODELS_CONFIG.clear()
    MODELS_CONFIG.update(fresh)
    _MODELS_CONFIG_PATH_OBJ = path
    MODELS_CONFIG_PATH = str(path)
    return True


def _reload_models_config_if_changed():
    reload_models_config(force=False)


# ==================== R18 · 模型解析层（唯一的路由依据是模型名） ====================

def _models_table() -> dict:
    """models.yaml 里的 models 表（已合并 provider 配置）."""
    _reload_models_config_if_changed()
    if not MODELS_CONFIG:
        return {}
    return MODELS_CONFIG.get("models") or {}


def _alias_table() -> dict:
    """role_aliases 兼容表：历史调用点写的是岗位名，这里只做「岗位名 -> 真实模型」的翻译。"""
    _reload_models_config_if_changed()
    if not MODELS_CONFIG:
        return {}
    return {str(k).strip().lower(): str(v) for k, v in (MODELS_CONFIG.get("role_aliases") or {}).items()}


def get_default_model() -> str:
    """当前生效的默认模型（实时读取，热改 models.yaml 的 default_model 立即生效）。

    没有默认模型时返回空字符串：调用方应如实报错，不得回退到硬编码模型名。
    """
    _reload_models_config_if_changed()
    return str(MODELS_CONFIG.get("default_model") or "")


def get_models_public() -> list:
    """供后端 /v1/models 使用的公开模型清单（不含密钥）。"""
    _reload_models_config_if_changed()
    return models_public_list(MODELS_CONFIG)


def get_models_config_error() -> str:
    """最近一次加载失败的告警信息；当前配置有效时为空字符串。"""
    return MODELS_CONFIG_ERROR


def __getattr__(name: str):
    # 兼容旧代码 ``cl.DEFAULT_MODEL``：始终返回当前默认模型，避免 import 时静态冻结。
    if name == "DEFAULT_MODEL":
        return get_default_model()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def list_models() -> list:
    """当前可选的模型名列表（前端 /v1/models 与日志取证用）。"""
    return list(_models_table().keys())


def resolve_model(name: str) -> dict | None:
    """把「真实模型名 / 历史岗位别名」解析成一份可直接发请求的模型配置。

    顺序：真实模型名精确匹配 -> 大小写不敏感匹配 -> role_aliases 兼容表（递归解析）。
    全部落空返回 None：调用方必须如实报错，禁止静默换模型。
    """
    if not name:
        return None
    _reload_models_config_if_changed()
    canonical = resolve_model_in_doc(MODELS_CONFIG, str(name))
    if not canonical:
        return None
    cfg = dict((MODELS_CONFIG.get("models") or {}).get(canonical) or {})
    cfg.setdefault("id", canonical)
    cfg.setdefault("model", canonical)
    return cfg


def get_strategy_config(name: str) -> dict | None:
    """历史入口（名字保留以兼容旧调用点；新任务走 agent_runtime）：
    等价于 resolve_model，返回结构仍是 model / base_url / api_keys / timeout。"""
    cfg = resolve_model(name)
    if not cfg:
        return None
    cfg.setdefault("model", cfg.get("id"))
    return cfg


def detect_strategy(prompt: str) -> str:
    """[已废弃 R18] 自动策略分类彻底下线，恒返回空字符串。

    保留函数只为兼容历史 import；任何调用方都不得据此选择模型。
    """
    return ""
