"""Owner-scoped coroutine cleanup and fallback sleep telemetry.

The creating caller owns cancellation and draining. It may pass its own
unstarted coroutine to close_inner_coro after relinquishing task ownership.
A CORO_CREATED object may already be queued in another event loop, so heap
inspection cannot establish that closing it is safe.
"""
from __future__ import annotations

import time
from inspect import CORO_CREATED, getcoroutinestate

OWNER_SCOPED_CLEANUP = True

# Process-global tick telemetry. Keyed by the source plugin (e.g.
# "model_fallback" for the cascade ticks) so future plugins can
# register their own tick streams without colliding.
#
# Value layout::
#     {
#         "last_tick_at": float,   # time.monotonic() of the most recent tick
#         "tick_count": int,       # how many ticks we've recorded
#         "longest_remaining_s": float,  # largest remaining_s we observed
#     }
_tick_state: dict = {}

# A coroutine that we believe is safe to .close() has a name whose
# prefix matches one of these. ``OpenAIChatCompletion.acompletion``
# is the canonical example; if we see it on the floor (cancelled by
# wait_for and never awaited), closing it releases the response
# stream, the httpx transport, and the openai client.
#
# IMPORTANT: this list is intentionally short and conservative.
# Closing the wrong coroutine can corrupt the framework's task
# tree. If you're tempted to add a prefix, ASK FIRST: would closing
# a coroutine with this prefix while the framework is still
# awaiting it cause a use-after-close?
_CLOSEABLE_CORO_NAME_PREFIXES: tuple = (
    "OpenAIChatCompletion",
    "OpenAIResponses",
    "ChatCompletion",
)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def close_inner_coro(coro) -> bool:
    """Close an unstarted provider coroutine relinquished by its owner.

    The caller must finish task cancellation and draining before calling.
    Returns True only when an allowlisted, CORO_CREATED coroutine is closed.
    """
    try:
        if coro is None:
            return False
        if getcoroutinestate(coro) != CORO_CREATED:
            return False
        # Only close coroutines whose qualname matches our allowlist.
        # This is a defensive measure: in principle ``close()`` is
        # safe on any never-awaited coroutine, but if a bug ever
        # routed a live framework coroutine through this path, we'd
        # rather no-op than corrupt the task tree.
        qualname = (
            getattr(coro, "__qualname__", "")
            or getattr(coro, "__name__", "")
            or ""
        )
        if not any(qualname.startswith(p) for p in _CLOSEABLE_CORO_NAME_PREFIXES):
            return False
        coro.close()
        return True
    except Exception:
        # If anything goes wrong, the coroutine will be GC'd
        # eventually. Don't propagate — this is a hygiene helper,
        # not a correctness helper.
        return False


def on_long_sleep_tick(remaining_seconds: float) -> None:
    """Called every 2s by ``model_fallback`` during a long cycle sleep.

    Records that the loop is alive. Pure observability — no
    side effects, no asyncio tasks, no I/O.
    """
    try:
        now = time.monotonic()
        state = _tick_state.setdefault(
            "model_fallback",
            {"last_tick_at": 0.0, "tick_count": 0, "longest_remaining_s": 0.0},
        )
        state["last_tick_at"] = now
        state["tick_count"] += 1
        if remaining_seconds > state["longest_remaining_s"]:
            state["longest_remaining_s"] = float(remaining_seconds)
    except Exception:
        pass


def get_tick_snapshot() -> dict:
    """Return the current tick state for ``/stats`` and the WebUI."""
    snapshot: dict = {}
    for source, state in _tick_state.items():
        snapshot[source] = {
            "last_tick_age_sec": (
                time.monotonic() - state["last_tick_at"]
                if state["last_tick_at"] > 0
                else None
            ),
            "tick_count": state["tick_count"],
            "longest_remaining_s": state["longest_remaining_s"],
        }
    return snapshot


def scan_unawaited_coroutines() -> int:
    """Compatibility hook for cleanup now performed by coroutine owners.

    Scheduled tasks can still report CORO_CREATED before their first step.
    Preserve ownership by leaving globally discovered coroutines to their owners.
    """
    return 0


# ---------------------------------------------------------------------------
# Plugin lifecycle — match the convention in every other helper here
# ---------------------------------------------------------------------------

def reset() -> None:
    """Clear process-global state. Called from ``hooks.uninstall``."""
    _tick_state.clear()
