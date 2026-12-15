"""Backend-only recovery must wait for the Host mutex before replaying its journal."""

import asyncio
import os
import subprocess
import sys
import threading
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from app.utils.windows.desktop_session import startup_guard, startup_recovery


async def _until(predicate):
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_still_running_backend_recovers_after_host_dies(monkeypatch):
    key = startup_guard._POLICY, "DisableCurrentUserRun"
    journal = startup_guard._JOURNAL, "Recovery"
    state = {key: [startup_guard._DWORD, 1]}
    alive = True
    attempted_while_alive = threading.Event()
    worker_threads = set()

    def set_value(path, name, data):
        if data is None:
            state.pop((path, name), None)
        else:
            state[path, name] = data

    @contextmanager
    def lock():
        worker_threads.add(threading.current_thread())
        if alive:
            attempted_while_alive.set()
        yield not alive

    monkeypatch.setattr(startup_guard, "_user_lock", lock)
    monkeypatch.setattr(
        startup_guard, "_read", lambda path, name: state.get((path, name))
    )
    monkeypatch.setattr(startup_guard, "_write", set_value)
    monkeypatch.setattr(startup_recovery, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(startup_recovery, "_POLL_SECONDS", 0.01)
    monkeypatch.setattr(startup_recovery, "_journal_present", lambda: journal in state)
    startup_guard.StartupGuard._save([[*key, None, [startup_guard._DWORD, 1]]])

    async with startup_recovery.watch_startup_recovery(Mock()):
        await _until(attempted_while_alive.is_set)
        assert journal in state and state[key] == [startup_guard._DWORD, 1]
        # No app restart, Host shutdown hook, or RDP reconnect runs.
        alive = False
        await _until(lambda: journal not in state)
        assert key not in state

    assert len(worker_threads) == 1 and threading.current_thread() not in worker_threads
    assert not any(thread in worker_threads for thread in threading.enumerate())


@pytest.mark.skipif(os.name != "nt", reason="需要真实 Windows SID 互斥体和隔离 HKCU")
@pytest.mark.asyncio
async def test_killed_host_abandons_mutex_and_backend_restores_test_registry(
    monkeypatch,
    tmp_path,
):
    import winreg

    # Isolate the two locks as well as the registry keys from any running MAS.
    from app.utils.windows.desktop_session import credentials

    test_sid = f"test-{uuid4().hex}"
    monkeypatch.setattr(credentials, "current_identity", lambda: ("test", test_sid))
    lock_path = tmp_path / "startup-recovery.lock"
    profile_lock = startup_guard._profile_lock
    monkeypatch.setattr(startup_guard, "_profile_lock", lambda: profile_lock(lock_path))
    prefix = rf"Software\AUTO-MAS-Tests-{test_sid}"
    policy, journal = prefix + r"\Policy", prefix + r"\Recovery"
    key = policy, "TestStartupValue"
    monkeypatch.setattr(startup_guard, "_SWITCHES", {key})
    monkeypatch.setattr(startup_guard, "_JOURNAL", journal)
    monkeypatch.setattr(startup_recovery, "_POLL_SECONDS", 0.05)
    code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from threading import Event\n"
        "from app.utils.windows.desktop_session import credentials, startup_guard as guard\n"
        f"credentials.current_identity = lambda: ('test', {test_sid!r})\n"
        "profile_lock = guard._profile_lock\n"
        "guard._profile_lock = lambda: profile_lock(Path(sys.argv[1]))\n"
        "with guard._user_lock() as acquired:\n"
        "    print(acquired, flush=True)\n"
        "    Event().wait(20)\n"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", code, str(lock_path)], stdout=subprocess.PIPE, text=True
    )
    try:
        async with asyncio.timeout(5):
            assert (await asyncio.to_thread(child.stdout.readline)).strip() == "True"
        startup_guard.StartupGuard._save([[*key, None, [startup_guard._DWORD, 1]]])
        startup_guard._write(*key, [startup_guard._DWORD, 1])
        async with startup_recovery.watch_startup_recovery(Mock()):
            await asyncio.sleep(0.15)
            assert startup_guard._read(*key) == [startup_guard._DWORD, 1]
            assert startup_guard._read(journal, "Recovery") is not None
            child.kill()
            await asyncio.to_thread(child.wait, 5)
            await _until(lambda: startup_guard._read(journal, "Recovery") is None)
            assert startup_guard._read(*key) is None
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)
        child.stdout.close()
        for subkey in (policy, journal, prefix):
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, subkey)
            except FileNotFoundError:
                pass


@pytest.mark.asyncio
async def test_watcher_does_not_take_mutex_for_empty_journal(monkeypatch):
    checked = threading.Event()
    raced = threading.Event()

    def empty():
        checked.set()
        return False

    @contextmanager
    def unexpected_lock():
        raced.set()
        yield False

    monkeypatch.setattr(startup_recovery, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(startup_recovery, "_journal_present", empty)
    monkeypatch.setattr(startup_guard, "_user_lock", unexpected_lock)
    async with startup_recovery.watch_startup_recovery(Mock()):
        await _until(checked.is_set)
    assert not raced.is_set()
