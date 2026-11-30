import asyncio
import hashlib
import os
from types import SimpleNamespace

import pytest

from usr.plugins.memory_hardening.extensions.python.job_loop import _30_memory_health
from usr.plugins.memory_hardening.helpers import faiss_health


@pytest.fixture
def memory_root(monkeypatch, tmp_path):
    monkeypatch.setattr(faiss_health.files, "_base_dir", str(tmp_path))
    monkeypatch.setattr(faiss_health, "_HASH_CACHE", {})
    monkeypatch.setattr(
        faiss_health.plugins, "get_plugin_config",
        lambda *_args, **_kwargs: {"project_memory_isolation": True},
    )
    return tmp_path


def make_index(path, *, old=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    content = b"fake index bytes" * 100  # the health scan checks size and hash
    path.write_bytes(content)
    path.with_suffix(".faiss.sha256").write_text(hashlib.sha256(content).hexdigest())
    if old:
        then = path.stat().st_mtime - 120 * 86400
        os.utime(path, (then, then))
    return path


def test_project_index_replaces_only_legacy_age_warning(memory_root):
    legacy = make_index(memory_root / "usr/memory/trading_bot_g7/index.faiss", old=True)
    project = make_index(
        memory_root / "usr/projects/trading_bot_g7/.a0proj/memory/index.faiss", old=True
    )
    nested = make_index(memory_root / "usr/memory/knowledge/demo/index.faiss", old=True)
    legacy.with_suffix(".faiss.sha256").write_text("bad digest")

    report = faiss_health.probe_all()
    rows = {row["path"]: row for row in report["results"]}
    assert report["stale_count"] == 2
    assert rows[str(project)]["warning"] == "|stale"
    assert rows[str(nested)]["warning"] == "|stale"
    assert rows[str(legacy)]["age_days"] > 90
    assert rows[str(legacy)]["superseded_by"] == str(project)
    assert rows[str(legacy)]["warning"] == "|hash_mismatch"


@pytest.mark.parametrize("reason", ["missing_project_index", "isolation_off", "global_shared"])
def test_shared_index_keeps_its_age_warning(memory_root, monkeypatch, reason):
    legacy = make_index(memory_root / "usr/memory/demo/index.faiss", old=True)
    if reason != "missing_project_index":
        make_index(memory_root / "usr/projects/demo/.a0proj/memory/index.faiss")

    def memory_config(_plugin, project_name=None):
        if not project_name and reason == "global_shared":
            return {"agent_memory_subdir": "demo"}
        return {"project_memory_isolation": reason != "isolation_off"}

    monkeypatch.setattr(faiss_health.plugins, "get_plugin_config", memory_config)
    rows = {row["path"]: row for row in faiss_health.probe_all()["results"]}
    assert rows[str(legacy)]["warning"] == "|stale"


def test_health_tick_ignores_legacy_age_on_repeated_scans(memory_root, monkeypatch, caplog):
    legacy = make_index(memory_root / "usr/memory/trading_bot_g7/index.faiss", old=True)
    project = make_index(memory_root / "usr/projects/trading_bot_g7/.a0proj/memory/index.faiss")
    default = make_index(memory_root / "usr/memory/default/index.faiss", old=True)
    health = _30_memory_health
    monkeypatch.setattr(health, "_read_cfg", lambda _agent: {"health_probe_interval_sec": 0})
    monkeypatch.setattr(health, "_last_run_at", 0)
    monkeypatch.setattr(health, "_last_faiss_check_at", 0)
    monkeypatch.setattr(health.wd.WatchdogRegistry, "flag_aging", lambda _: 0)
    monkeypatch.setattr(health.wd.WatchdogRegistry, "reap_stale", lambda _: 0)
    counts = []
    monkeypatch.setattr(health.tm, "record_health_warning", lambda: counts.append(1))

    async def run_ticks():
        scanner = health.MemoryHealth(SimpleNamespace())
        await scanner.execute()
        await scanner.execute()

    asyncio.run(run_ticks())
    assert len(counts) == 2
    assert all(str(legacy) not in record.message for record in caplog.records)
    assert all(str(project) not in record.message for record in caplog.records)
    assert sum(str(default) in record.message for record in caplog.records) == 2
