# -*- coding: utf-8 -*-
"""Runtime permission handling for the Android build.

Android 12+ (API 31) replaced the install-time BLUETOOTH/BLUETOOTH_ADMIN pair
with runtime-blaced BLUETOOTH_CONNECT / BLUETOOTH_SCAN, and classic Bluetooth
*discovery* additionally requires location permission on every Android version
- hence ACCESS_FINE_LOCATION is requested too, exactly as the brief requires.

The buildozer.spec declares all of them in ``android.permissions`` (manifest);
this module performs the *runtime* request at connect time.
"""

from __future__ import annotations

import logging
from typing import Callable, List

from android.permissions import check_permission, request_permissions

logger = logging.getLogger(__name__)

_LEGACY = [
    "android.permission.BLUETOOTH",
    "android.permission.BLUETOOTH_ADMIN",
]
_MODERN = [
    "android.permission.BLUETOOTH_CONNECT",   # API 31+: sockets + bonded list
    "android.permission.BLUETOOTH_SCAN",      # API 31+: discovery
]
_LOCATION = [
    "android.permission.ACCESS_FINE_LOCATION",  # required for BT discovery
    "android.permission.ACCESS_COARSE_LOCATION",
]


def _sdk_int() -> int:
    try:
        from jnius import autoclass

        return int(autoclass("android.os.Build").VERSION.SDK_INT)
    except Exception:  # noqa: BLE001 - desktop/tests
        return 0


def required_permissions() -> List[str]:
    perms = list(_LOCATION)
    if _sdk_int() >= 31:
        perms += _MODERN
    else:
        perms += _LEGACY
    return perms


def missing_permissions() -> List[str]:
    return [p for p in required_permissions() if not check_permission(p)]


def ensure(callback: Callable[[bool], None]) -> None:
    """Request anything missing, then call ``callback(granted_all)``.

    Runs the Kivy-safe pattern: if everything is already granted the callback
    fires synchronously; otherwise it fires from p4a's permission listener
    (possibly off the UI thread - callers should hop to the main thread).
    """
    missing = missing_permissions()
    if not missing:
        callback(True)
        return

    logger.info("requesting permissions: %s", ", ".join(missing))

    def _done(results: dict) -> None:
        granted = all(results.get(p, False) for p in missing)
        if not granted:
            denied = [p for p in missing if not results.get(p, False)]
            logger.warning("permissions denied: %s", denied)
        callback(granted)

    request_permissions(missing, _done)
