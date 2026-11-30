# Compatibility dispatch for owner-scoped coroutine cleanup.
# A queued coroutine can still report CORO_CREATED before its first step.
from __future__ import annotations

import logging
import time
from typing import Any, Optional

from helpers.extension import Extension
from helpers import plugins

from usr.plugins.memory_hardening.helpers import (
    coroutine_guard as cg,
    telemetry as tm,
)

log = logging.getLogger("memory_hardening.coroutine_guard_sweep")

# Module-level throttle: we only sweep every 60 seconds regardless of
# how often the framework calls us. The framework invokes the
# job_loop extension point on its own schedule; throttling here keeps
# the sweep predictable.
_LAST_SWEEP_AT: float = 0.0
# Retain the existing interval for helper and extension refresh compatibility.
_SWEEP_INTERVAL_S: float = 300.0


def _read_cfg(agent):
    try:
        return plugins.get_plugin_config("memory_hardening", agent) or {}
    except Exception:
        return {}


class CoroutineGuardSweep(Extension):
    """Compatibility dispatch for owner-scoped coroutine cleanup.

    Disabled when ``hardening_enabled`` is False OR when
    ``coroutine_guard_enabled`` (a new Phase-4 key) is explicitly
    False. Defaults to enabled when hardening is on.
    """

    def execute(self, **kwargs: Any) -> None:
        global _LAST_SWEEP_AT

        try:
            cfg = _read_cfg(self.agent)
        except Exception:
            cfg = {}

        if not cfg.get("hardening_enabled", True):
            return
        if not cfg.get("coroutine_guard_enabled", True):
            return
        # A fresh extension may still reference the pre-fix cached helper.
        if not getattr(cg, "OWNER_SCOPED_CLEANUP", False):
            return

        now = time.monotonic()
        if (now - _LAST_SWEEP_AT) < _SWEEP_INTERVAL_S:
            return
        _LAST_SWEEP_AT = now

        try:
            closed = cg.scan_unawaited_coroutines()
        except Exception as e:
            log.debug("coroutine_guard sweep failed: %s", e)
            return

        if closed > 0:
            log.info("coroutine_guard sweep closed %d leaked coroutine(s)", closed)
            try:
                # The telemetry module exposes `record_health_warning()`, not
                # `record()`. The old call raised AttributeError and was
                # swallowed by the bare `except`, so this log line never
                # reached the dashboard at all.
                tm.record_health_warning()
            except Exception:
                pass
