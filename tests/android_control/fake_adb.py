#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Fake adb for bridge parser tests. Only implements the bridge's fixed commands."""
import json
import os
import sys

SERIAL = "fake-001"
STATE_PATH = os.getenv("FAKE_ADB_STATE", "/tmp/fake_adb_state.json")
PACKAGES = {
    "com.android.systemui": "/system/priv-app/SystemUI/SystemUI.apk",
    "com.android.settings": "/system/priv-app/Settings/Settings.apk",
    "com.android.packageinstaller": "/system/priv-app/PackageInstaller/PackageInstaller.apk",
    "com.miui.securitycenter": "/system/priv-app/SecurityCenter/SecurityCenter.apk",
    "com.google.android.gms": "/system/priv-app/GmsCore/GmsCore.apk",
    "com.miui.msa": "/system/priv-app/Msa/Msa.apk",
    "com.miui.analytics": "/system/priv-app/Analytics/Analytics.apk",
    "com.miui.systemAdSolution": "/system/priv-app/SystemAd/SystemAd.apk",
    "com.xiaomi.mipicks": "/system/priv-app/Mipicks/Mipicks.apk",
    "com.vendor.browser": "/system/priv-app/Browser/Browser.apk",
}
PROTECTED = {"com.android.systemui", "com.android.settings",
             "com.android.packageinstaller", "com.miui.securitycenter",
             "com.google.android.gms"}

XML = """<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
<hierarchy rotation="0">
  <node index="0" text="" resource-id="" class="android.widget.FrameLayout" package="com.android.settings" clickable="false" enabled="true" visible-to-user="true" bounds="[0,0][1080,1920]">
    <node index="1" text="Settings" resource-id="com.android.settings:id/title" class="android.widget.TextView" package="com.android.settings" clickable="false" enabled="true" visible-to-user="true" bounds="[0,100][1080,200]" />
    <node index="2" text="Developer options" resource-id="com.android.settings:id/dev" class="android.widget.TextView" package="com.android.settings" clickable="true" enabled="true" visible-to-user="true" bounds="[0,300][1080,400]" />
  </node>
</hierarchy>"""


def _state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"disabled": [], "uninstalled": []}


def _save(state):
    try:
        with open(STATE_PATH, "w", encoding="utf-8") as f:
            json.dump(state, f)
    except OSError:
        pass


def _pkg_lines(state, flags):
    include_uninstalled = "-u" in flags
    only_disabled = "-d" in flags
    only_enabled = "-e" in flags
    with_path = "-f" in flags
    out = []
    for pkg, path in PACKAGES.items():
        if pkg in state["uninstalled"] and not include_uninstalled:
            continue
        if only_disabled and pkg not in state["disabled"]:
            continue
        if only_enabled and (pkg in state["disabled"] or pkg in state["uninstalled"]):
            continue
        if "-s" in flags and not path.startswith("/system/"):
            continue
        if with_path:
            out.append("package:%s=%s" % (path, pkg))
        else:
            out.append("package:%s" % pkg)
    return "\n".join(out)


def _pm(args):
    state = _state()
    if not args:
        sys.exit(2)
    if args[0] == "list" and len(args) > 1 and args[1] == "packages":
        print(_pkg_lines(state, args[2:]))
        return
    if args[0] == "path" and len(args) > 1:
        pkg = args[1]
        if pkg in PACKAGES and pkg not in state["uninstalled"]:
            print("package:%s" % PACKAGES[pkg])
        return
    if args[0] == "disable-user" and len(args) > 1:
        pkg = args[-1]
        if pkg in PROTECTED:
            print("Error: java.lang.SecurityException: Package %s is protected" % pkg)
            return
        if pkg not in PACKAGES:
            print("Error: package not found: %s" % pkg)
            return
        if pkg not in state["disabled"]:
            state["disabled"].append(pkg)
            _save(state)
        print("Package %s new state: disabled-user" % pkg)
        return
    if args[0] == "enable" and len(args) > 1:
        pkg = args[-1]
        state["disabled"] = [x for x in state["disabled"] if x != pkg]
        _save(state)
        print("Package %s new state: enabled" % pkg)
        return
    if args[0] == "uninstall" and len(args) > 1:
        pkg = args[-1]
        if pkg in PROTECTED:
            print("Error: java.lang.SecurityException: Package %s is protected" % pkg)
            return
        if pkg not in state["uninstalled"]:
            state["uninstalled"].append(pkg)
            _save(state)
        print("Success")
        return
    sys.exit(4)


def _cmd(args):
    state = _state()
    if args[:2] == ["package", "install-existing"] and len(args) > 3:
        pkg = args[-1]
        if pkg in state["uninstalled"]:
            state["uninstalled"] = [x for x in state["uninstalled"] if x != pkg]
            _save(state)
            print("Package %s installed for user 0" % pkg)
        else:
            print("Package %s already installed" % pkg)
        return
    sys.exit(4)


def _dump_package(pkg):
    print("Packages:")
    print("  Package [%s] (abc):" % pkg)
    print("    userId=10001")
    print("    pkg=Package{abc %s}" % pkg)
    print("    codePath=%s" % PACKAGES.get(pkg, "/system/priv-app/X/X.apk"))
    print("    versionName=1.0")
    print("    versionCode=1")
    print("    installerPackageName=null")
    print("    flags=[ SYSTEM HAS_CODE ALLOW_CLEAR_USER_DATA ]")
    print("    stopped=false")
    print("    grantedPermissions:")
    print("      android.permission.INTERNET")
    print("      android.permission.ACCESS_NETWORK_STATE")


def main():
    args = sys.argv[1:]
    if "-s" in args:
        i = args.index("-s")
        del args[i:i + 2]

    if not args:
        sys.exit(2)
    if args[0] == "version":
        print("Android Debug Bridge version 1.0.41")
        print("Version 37.0.1-fake")
        return
    if args[0] == "devices":
        print("List of devices attached")
        print("fake-001\tdevice product:fake model:Fake_Phone device:fake transport_id:1")
        return
    if args[0] == "shell":
        sub = args[1] if len(args) > 1 else ""
        if sub == "getprop":
            for k, v in {
                "ro.product.manufacturer": "FakeCorp",
                "ro.product.brand": "fake",
                "ro.product.model": "Fake Phone",
                "ro.product.device": "fake",
                "ro.product.name": "fake_product",
                "ro.build.version.release": "15",
                "ro.build.version.sdk": "35",
                "ro.build.fingerprint": "fake/fake_product/fake:15/AP1/1:user/release-keys",
                "ro.product.cpu.abi": "arm64-v8a",
                "ro.boot.slot_suffix": "_a",
                "ro.boot.flash.locked": "1",
                "ro.boot.verifiedbootstate": "green",
                "ro.boot.vbmeta.device_state": "locked",
                "ro.secure": "1",
            }.items():
                print("[%s]: [%s]" % (k, v))
            return
        if sub == "pm":
            _pm(args[2:])
            return
        if sub == "cmd":
            _cmd(args[2:])
            return
        if sub == "dumpsys" and len(args) > 2 and args[2] == "package":
            _dump_package(args[3] if len(args) > 3 else "")
            return
        if sub == "dumpsys" and len(args) > 2 and args[2] == "window":
            print("mCurrentFocus=Window{123 u0 com.android.settings/com.android.settings.Settings}")
            print("mShowingLockscreen=false")
            print("Physical size: 1080x1920")
            return
        if sub == "dumpsys" and len(args) > 2 and args[2] == "input":
            print("SurfaceOrientation: 0")
            return
        if sub == "uiautomator":
            print("UI hierchary dumped to: /sdcard/window_dump.xml")
            return
    if args[0] == "exec-out" and len(args) > 1:
        if args[1] == "cat":
            print(XML)
            return
        if args[1] == "screencap":
            path = os.getenv("FAKE_SCREENSHOT")
            if not path or not os.path.isfile(path):
                sys.exit(3)
            with open(path, "rb") as f:
                sys.stdout.buffer.write(f.read())
            return
    sys.exit(4)


if __name__ == "__main__":
    main()
