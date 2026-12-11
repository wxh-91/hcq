# -*- coding: utf-8 -*-
"""Plugin loader owned by the host process.

Based on miaoli-plugin (0.6.1): same manifest format, same Collection/Failure
semantics, same PluginContext services and disposers, same primitives. The
orchestration differs on purpose:

* the host owns one loader and one shared service registry;
* each plugin load is bracketed by HostAPI.begin/end, so a failed plugin's
  tools/services/hooks can be dropped by owner instead of leaking;
* load/unload can happen per plugin, which the all-at-once API cannot express;
* every plugin is checked against a recorded directory hash before its code runs.
"""
import json
import tomllib
from pathlib import Path
from typing import Any, Dict, List, Optional

from miaoli_plugin import BasePlugin, PluginContext
from miaoli_plugin.core import (
    collect_plugin,
    load_plugin,
    prepare_plugin,
    tpsort_collections,
    unload_plugin,
)
from miaoli_plugin.runtimes import Failure
from miaoli_plugin.utils import remove_module

from .api import HostAPI


def _manifest_name(path: str) -> str:
    try:
        data = tomllib.loads((Path(path) / "manifest.toml").read_text(encoding="utf-8"))
        return str((data.get("metadata") or {}).get("name") or "")
    except Exception:
        return ""


class PluginHost:
    def __init__(self, root: Path, api: Optional[HostAPI] = None,
                 config_dir: Optional[Path] = None, trust: bool = False) -> None:
        self.root = Path(root)
        self.api = api or HostAPI()
        self.config_dir = Path(config_dir) if config_dir else None
        self.services: Dict[str, Any] = {}
        self.instances: Dict[str, BasePlugin] = {}
        self.failures: List[Failure] = []
        self.last_action = ""
        if trust:
            from .trust import TrustStore

            self.trust = TrustStore()
        else:
            self.trust = None

    # ---------------------------------------------------------------- discovery
    def discover(self, disabled: Optional[set] = None) -> Dict[str, dict]:
        disabled = disabled or set()
        found: Dict[str, dict] = {}
        if not self.root.is_dir():
            return found
        for manifest in sorted(self.root.glob("*/manifest.toml")):
            plugin_dir = manifest.parent
            try:
                data = tomllib.loads(manifest.read_text(encoding="utf-8"))
            except Exception:
                continue
            meta = data.get("metadata") or {}
            name = str(meta.get("name") or "")
            if not name or name in disabled:
                continue
            block = data.get("plugin") or {}
            if block.get("enabled") is False:
                continue
            found[str(plugin_dir)] = {"plugins": dict(block)}
        return found

    # ---------------------------------------------------------------- config
    def _config_for(self, name: str, block: dict) -> dict:
        """插件配置 = manifest 的 [plugin] 段 + 可热改的 JSON 文件。"""
        config: Dict[str, Any] = {"manifest": dict(block), "settings": {}}
        if self.config_dir is None:
            return config
        path = self.config_dir / ("%s.json" % name)
        try:
            self.config_dir.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                path.write_text("{}\n", encoding="utf-8")
            config["settings"] = json.loads(path.read_text(encoding="utf-8") or "{}")
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError("插件配置读取失败 %s: %s" % (path, exc))
        return config

    # ---------------------------------------------------------------- loading
    async def load(self, descriptors: Dict[str, dict]) -> List[Failure]:
        collections = [collect_plugin(path, config) for path, config in descriptors.items()]
        ordered = tpsort_collections(collections)

        failed: set = set()
        failures: List[Failure] = []

        if self.services.get("host") is not self.api:
            if "host" in self.services:
                raise RuntimeError("服务名 host 已被占用，拒绝启动插件系统")
            self.services["host"] = self.api

        for collection in ordered:
            name, root, config, manifest = (
                collection.name, collection.root, collection.config, collection.manifest)

            if name in self.instances:
                continue

            waiting = [dep for dep in collection.dependence.mpm if dep in failed]
            if waiting:
                failures.append(Failure(name=name, root=root,
                                        reason="插件下游依赖加载失败: %s" % waiting))
                failed.add(name)
                self.api.drop_owner(name)
                continue

            if self.trust is not None:
                ok, reason = self.trust.check(name, root)
                if not ok:
                    failures.append(Failure(name=name, root=root,
                                            reason="插件未通过信任检查: %s" % reason))
                    failed.add(name)
                    self.api.drop_owner(name)
                    continue

            context = PluginContext.shared(self.services)
            before = set(self.services)
            self.api.begin(name)
            try:
                config = self._config_for(name, config.get("plugins") or {})
                cls = prepare_plugin(root, manifest)
                instance = await load_plugin(cls, root, config, context, manifest)
            except Exception as exc:  # noqa: BLE001
                failures.append(Failure(name=name, root=root, exception=exc,
                                        reason="插件加载失败"))
                failed.add(name)
                self.api.drop_owner(name)
                # 插件在 onload 里 provide 之后才报错：把这一轮新增的服务一起撤掉
                for key in set(self.services) - before:
                    self.services.pop(key, None)
                remove_module(name)
            else:
                self.instances[name] = instance
            finally:
                self.api.end()

        self.failures = failures
        self.last_action = "load"
        return failures

    # ---------------------------------------------------------------- unload
    async def unload_all(self) -> List[Failure]:
        failures: List[Failure] = []
        for name, instance in reversed(list(self.instances.items())):
            failures.extend(await self._unload_one(name, instance))
        self.instances.clear()
        self.services.clear()
        return failures

    async def _unload_one(self, name: str, instance: BasePlugin) -> List[Failure]:
        failures: List[Failure] = []
        try:
            await unload_plugin(instance)
        except Exception as exc:  # noqa: BLE001
            failures.append(Failure(name=name, root=getattr(instance, "root", ""),
                                    exception=exc, reason="插件卸载失败"))
        self.api.drop_owner(name)
        remove_module(name)
        # 插件 provide 的服务在正常卸载时由 disposer 摘除，这里兜底清理异常情况
        for key in [key for key in list(self.services)
                    if self.services.get(key) is instance or key == name]:
            self.services.pop(key, None)
        return failures

    # ---------------------------------------------------------------- reload
    async def reload(self, disabled: Optional[set] = None,
                     only: Optional[str] = None) -> List[Failure]:
        if only:
            instance = self.instances.pop(only, None)
            if instance is not None:
                await self._unload_one(only, instance)
            found = {path: cfg for path, cfg in self.discover(disabled).items()
                     if _manifest_name(path) == only}
            if not found:
                self.last_action = "reload:%s" % only
                return [Failure(name=only, root="", reason="插件不存在或已被禁用")]
            failures = await self.load(found)
            self.last_action = "reload:%s" % only
            return failures

        await self.unload_all()
        self.api.purge()
        failures = await self.load(self.discover(disabled))
        self.last_action = "reload"
        return failures

    # ---------------------------------------------------------------- reporting
    def summary(self) -> dict:
        return {
            "root": str(self.root),
            "plugins": [
                {
                    "name": name,
                    "version": instance.manifest.metadata.version,
                    "path": instance.root,
                    "tools": [tool.name for tool in self.api.tools() if tool.owner == name],
                    "config": str(self.config_dir / ("%s.json" % name)) if self.config_dir else "",
                }
                for name, instance in self.instances.items()
            ],
            "services": sorted(self.services),
            "tools": self.api.names(),
            "hooks": self.api.events(),
            "trust": "on" if self.trust is not None else "off",
            "failures": [
                {"name": item.name, "root": item.root, "reason": item.reason,
                 "error": str(item.exception)[:200] if item.exception else ""}
                for item in self.failures
            ],
            "action": self.last_action,
        }
