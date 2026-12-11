# -*- coding: utf-8 -*-
"""HCQ Sentinel: mobile-side perception and guard unit.

The phone is the sensor; this package is the PC-side inbox and rule brain.
It deliberately does not execute phone actions itself — the phone owns the
privileged call, this side only records, classifies and returns advice.
"""
from .rules import (
    AD_SDK_HINTS,
    PROTECTED_PACKAGES,
    PROTECTED_PREFIXES,
    classify_package,
    evaluate_event,
    rules_snapshot,
)

__all__ = [
    "AD_SDK_HINTS", "PROTECTED_PACKAGES", "PROTECTED_PREFIXES",
    "classify_package", "evaluate_event", "rules_snapshot",
]
