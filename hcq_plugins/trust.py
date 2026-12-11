# -*- coding: utf-8 -*-
"""插件信任边界：目录哈希登记，未登记或被改过就拒绝加载。

用法（宿主侧）：
    python -m hcq_plugins.trust list
    python -m hcq_plugins.trust approve clock
    python -m hcq_plugins.trust approve all
    python -m hcq_plugins.trust revoke clock
"""
import hashlib
import json
import sys
import time
from pathlib import Path
from typing import Optional, Tuple

from .paths import ROOT, get as _get, plugin_root as _plugin_root, trust_enabled


def _store_path() -> Path:
    from .paths import trust_file

    return trust_file()


def dir_hash(path: str | Path) -> str:
    """目录内容的稳定哈希：相对路径 + 文件字节，按路径排序。"""
    root = Path(path)
    digest = hashlib.sha256()
    for item in sorted(root.rglob("*")):
        if item.is_dir():
            continue
        if "__pycache__" in item.parts:
            continue
        rel = item.relative_to(root).as_posix()
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(item.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


class TrustStore:
    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = path or _store_path()
        self.data = self._load()

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")

    def check(self, name: str, root: str) -> Tuple[bool, str]:
        record = self.data.get(name)
        if not record:
            return False, "插件未登记（先运行 hcq_engine.sh plugins-approve %s）" % name
        current = dir_hash(root)
        if record.get("hash") != current:
            return False, "插件内容与登记哈希不一致（改动后需重新 approve）"
        return True, ""

    def approve(self, name: str, root: str) -> dict:
        record = {
            "name": name,
            "path": str(root),
            "hash": dir_hash(root),
            "approved_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        self.data[name] = record
        self._save()
        return record

    def revoke(self, name: str) -> bool:
        if name in self.data:
            self.data.pop(name)
            self._save()
            return True
        return False


def enabled() -> bool:
    return str(_get("ENGINE_PLUGIN_TRUST", "strict")).strip().lower() != "off"


def _discover() -> dict:
    import tomllib

    found = {}
    root = _plugin_root()
    for manifest in sorted(root.glob("*/manifest.toml")):
        try:
            data = tomllib.loads(manifest.read_text(encoding="utf-8"))
            name = str((data.get("metadata") or {}).get("name") or "")
            if name:
                found[name] = str(manifest.parent)
        except Exception:
            continue
    return found


def main(argv: list) -> int:
    store = TrustStore()
    action = argv[0] if argv else "list"

    if action == "list":
        found = _discover()
        for name, path in found.items():
            ok, reason = store.check(name, path)
            print("%-16s %-45s %s" % (name, path, "OK" if ok else reason))
        if not found:
            print("（没有发现插件）")
        return 0

    if action == "approve":
        target = argv[1] if len(argv) > 1 else "all"
        found = _discover()
        picks = found.items() if target == "all" else [(target, found.get(target))]
        for name, path in picks:
            if not path:
                print("没有这个插件: %s" % name)
                continue
            record = store.approve(name, path)
            print("approved %s %s" % (name, record["hash"][:12]))
        return 0

    if action == "revoke":
        target = argv[1] if len(argv) > 1 else ""
        print("revoked %s" % target if store.revoke(target) else "没有这个登记: %s" % target)
        return 0

    print("usage: python -m hcq_plugins.trust list|approve <name|all>|revoke <name>")
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
