"""桌面分身的自启更改应限定在短窗口内，且可从异常退出恢复。"""

import os
import subprocess
import sys
from contextlib import contextmanager, nullcontext, suppress
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from app.utils.windows.desktop_session import startup_guard as guard


@pytest.fixture
def sandbox(monkeypatch):
    store = {}
    writes = []
    clock = [1_000_000_000_000]
    acquired = [False]

    @contextmanager
    def lock():
        if acquired[0]:
            yield False
            return
        acquired[0] = True
        try:
            yield True
        finally:
            acquired[0] = False

    def write(path, name, data):
        writes.append((path, name, data))
        if data is None:
            store.pop((path, name), None)
        else:
            store[(path, name)] = data

    monkeypatch.setattr(guard, "_user_lock", lock)
    monkeypatch.setattr(guard, "_read", lambda path, name: store.get((path, name)))
    monkeypatch.setattr(guard, "_write", write)
    monkeypatch.setattr(guard, "_primary_logon_age", lambda: 900)
    monkeypatch.setattr(guard, "_startup_entries", lambda: ["tool.lnk"])
    monkeypatch.setattr(guard.time, "monotonic_ns", lambda: clock[0])
    return store, writes, clock, acquired


def test_journal_failure_never_touches_startup(sandbox, monkeypatch):
    store, writes, _, acquired = sandbox
    monkeypatch.setattr(guard.StartupGuard, "_save", Mock(side_effect=OSError))
    guard.StartupGuard(Mock()).begin_if_fresh(None, None)
    assert not store and not writes and not acquired[0]


@pytest.mark.parametrize(
    ("approved", "existing", "age"),
    [(None, None, 179), (None, None, None), (4, 4, 900), (None, 4, 900)],
)
def test_skip_primary_logon_or_existing_session(
    sandbox, monkeypatch, approved, existing, age
):
    _, writes, _, acquired = sandbox
    monkeypatch.setattr(guard, "_primary_logon_age", lambda: age)
    guard.StartupGuard(Mock()).begin_if_fresh(approved, existing)
    assert not writes and not acquired[0]


@pytest.mark.parametrize(
    "stop", ["cancel", "logon_error", "disconnected", "fatal_error", "timeout"]
)
def test_exit_restores_immediately_and_retry_does_not_extend_window(sandbox, stop):
    store, writes, clock, acquired = sandbox
    switch = guard._POLICY, "DisableCurrentUserRun"
    enabled = guard._FOLDER, "tool.lnk"
    already_disabled = guard._CLICK, "DisableClickToDo"
    store[switch] = [guard._DWORD, 0]
    store[already_disabled] = [guard._DWORD, 1]
    host = guard.StartupGuard(Mock())
    host.begin_if_fresh(None, None)
    assert writes[0][:2] == (guard._JOURNAL, "Recovery")
    assert store[switch] == [guard._DWORD, 1] and acquired[0]
    assert not any(write[:2] == already_disabled for write in writes)
    user_change = [guard._BINARY, "020000001100000000000000"]
    store[enabled] = user_change
    initial_deadline = host.deadline

    if stop == "cancel":
        host.restore()
    elif stop == "logon_error":
        host.viewer_event("rdp_event", name="logon_error", native_codes=(0,))
    elif stop == "timeout":
        clock[0] = initial_deadline
        host.tick()
    else:
        host.viewer_event(
            "state", stop
        ) if stop == "disconnected" else host.viewer_event(stop)
    assert not acquired[0] and host.deadline is None
    assert store[switch] == [guard._DWORD, 0]
    assert store[enabled] == user_change
    assert (guard._JOURNAL, "Recovery") not in store


def test_crash_recovery_does_not_race_active_host_and_is_idempotent(sandbox):
    store, writes, _, acquired = sandbox
    host = guard.StartupGuard(Mock())
    recovery = guard.StartupGuard(Mock())
    switch = guard._POLICY, "DisableCurrentUserRun"
    host.begin_if_fresh(None, None)
    recovery.recover_after_crash()
    assert store[switch] == [guard._DWORD, 1]
    # Simulate the OS releasing the lock when the Host is killed; registry remains.
    acquired[0] = False
    recovery.recover_after_crash()
    assert switch not in store
    writes.clear()
    recovery.recover_after_crash()
    assert not writes


@pytest.mark.skipif(os.name != "nt", reason="需要 Windows SID 命名互斥体")
def test_named_mutex_serializes_processes(monkeypatch):
    from app.utils.windows.desktop_session import credentials

    test_sid = f"test-{uuid4().hex}"
    monkeypatch.setattr(credentials, "current_identity", lambda: ("test", test_sid))
    code = (
        "from contextlib import nullcontext\n"
        "from app.utils.windows.desktop_session import credentials, startup_guard as guard\n"
        f"credentials.current_identity = lambda: ('test', {test_sid!r})\n"
        "guard._profile_lock = lambda: nullcontext(True)\n"
        "with guard._user_lock() as acquired:\n"
        "    print(acquired)"
    )
    monkeypatch.setattr(guard, "_profile_lock", lambda: nullcontext(True))
    with guard._user_lock() as acquired:
        assert acquired
        process = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        assert process.stdout.strip().splitlines()[-1] == "False"


@pytest.mark.skipif(os.name != "nt", reason="需要 Windows 原生文件共享锁")
def test_profile_file_serializes_without_a_shared_session_mutex(tmp_path):
    path = tmp_path / "StartupGuard.lock"
    code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from app.utils.windows.desktop_session.startup_guard import _profile_lock\n"
        "with _profile_lock(Path(sys.argv[1])) as acquired:\n"
        "    print(acquired)"
    )

    def other_process():
        process = subprocess.run(
            [sys.executable, "-c", code, str(path)],
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        return process.stdout.strip().splitlines()[-1]

    with guard._profile_lock(path) as acquired:
        assert acquired
        assert other_process() == "False"
    assert path.stat().st_size == 0
    assert other_process() == "True"


def test_profile_file_lock_contention_fails_closed_and_releases_handle(monkeypatch):
    class FileError(Exception):
        def __init__(self, winerror):
            self.winerror = winerror

    path = Path("profile/StartupGuard.lock")
    handle = Mock()
    create = Mock(side_effect=[handle, FileError(32), FileError(5)])
    monkeypatch.setitem(sys.modules, "pywintypes", SimpleNamespace(error=FileError))
    monkeypatch.setitem(
        sys.modules, "winerror", SimpleNamespace(ERROR_SHARING_VIOLATION=32)
    )
    monkeypatch.setitem(
        sys.modules,
        "win32file",
        SimpleNamespace(CreateFile=create, FILE_FLAG_OPEN_REPARSE_POINT=0x00200000),
    )
    monkeypatch.setitem(
        sys.modules,
        "win32con",
        SimpleNamespace(
            GENERIC_READ=0x80000000, GENERIC_WRITE=0x40000000, OPEN_ALWAYS=4
        ),
    )
    with guard._profile_lock(path) as acquired:
        assert acquired
        with guard._profile_lock(path) as other:
            assert not other
        handle.Close.assert_not_called()
    handle.Close.assert_called_once_with()
    with pytest.raises(FileError):
        with guard._profile_lock(path):
            pytest.fail("permission failures must not allow journal access")
    assert all(
        call.args == (str(path), 0xC0000000, 0, None, 4, 0x00200000, None)
        for call in create.call_args_list
    )


def test_watchdog_restores_while_host_does_not_tick(sandbox, monkeypatch):
    store, _, _, acquired = sandbox
    monkeypatch.setattr(guard, "_GRACE", 1)
    host = guard.StartupGuardWatchdog(Mock())
    switch = guard._POLICY, "DisableCurrentUserRun"
    host.begin_if_fresh(None, lambda: None)
    assert store[switch] == [guard._DWORD, 1]
    assert host.done.wait(2)
    assert switch not in store and not acquired[0]


def test_actual_fatal_event_and_retry_budget(sandbox):
    store, _, clock, _ = sandbox
    host = guard.StartupGuardWatchdog(Mock())
    switch = guard._POLICY, "DisableCurrentUserRun"
    host.begin_if_fresh(None, lambda: None)
    original_deadline = host.deadline
    assert switch in store
    for event, codes in (("fatal_error", ()), ("logon_error", (0,))):
        host.viewer_event("rdp_event", name=event, native_codes=codes)
        assert host.done.wait(1) and switch not in store
        assert (guard._JOURNAL, "Recovery") not in store
        clock[0] += 45 * 10**9
        host.begin_if_fresh(None, lambda: None)
        assert switch in store and host.deadline == original_deadline
    host.restore()
    clock[0] = original_deadline
    host.begin_if_fresh(None, lambda: None)
    assert host.done.wait(1) and switch not in store
    assert (guard._JOURNAL, "Recovery") not in store


def test_optional_probe_failure_does_not_start_watchdog(sandbox):
    _, writes, _, _ = sandbox
    host = guard.StartupGuardWatchdog(Mock())
    host.begin_if_fresh(None, Mock(side_effect=OSError))
    assert not writes and host.deadline is None and host.done.is_set()


def test_unrecognized_recovery_path_is_never_replayed(sandbox):
    store, writes, _, _ = sandbox
    path = r"Software\Other"
    store[path, "Unrelated"] = [guard._DWORD, 1]
    guard.StartupGuard._save([[path, "Unrelated", None, [guard._DWORD, 1]]])
    writes.clear()
    host = guard.StartupGuardWatchdog(Mock())
    host.begin_if_fresh(None, lambda: None)
    assert host.done.wait(1)
    assert not writes
    assert store[path, "Unrelated"] == [guard._DWORD, 1]
    assert (guard._JOURNAL, "Recovery") in store


def test_restore_failure_preserves_record_for_later_recovery(sandbox, monkeypatch):
    store, _, _, _ = sandbox
    switch = guard._POLICY, "DisableCurrentUserRun"
    host = guard.StartupGuardWatchdog(Mock())
    host.begin_if_fresh(None, lambda: None)
    previous = guard._write

    def blocked(path, name, data):
        if (path, name) == switch:
            raise PermissionError
        previous(path, name, data)

    monkeypatch.setattr(guard, "_write", blocked)
    host.restore()
    assert host.done.wait(1)
    assert store[switch] == [guard._DWORD, 1]
    assert "DisableCurrentUserRun" in store[guard._JOURNAL, "Recovery"][1]
    monkeypatch.setattr(guard, "_write", previous)
    guard.StartupGuard(Mock()).recover_after_crash()
    assert switch not in store


@pytest.mark.parametrize("profile_available", [True, False])
def test_mutex_native_calls_use_parent_session_namespace(
    monkeypatch, profile_available
):
    profile_lock = Mock(return_value=nullcontext(profile_available))
    monkeypatch.setattr(guard, "_profile_lock", profile_lock)
    handle = Mock()
    create = Mock(return_value=handle)
    wait = Mock(side_effect=[0, 258])
    release = Mock()
    monkeypatch.setitem(
        sys.modules,
        "win32event",
        SimpleNamespace(
            CreateMutex=create, WaitForSingleObject=wait, ReleaseMutex=release
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "app.utils.windows.desktop_session.credentials",
        SimpleNamespace(current_identity=lambda: ("user", "S-1-test")),
    )
    with guard._user_lock() as acquired:
        assert acquired == profile_available
    with guard._user_lock() as acquired:
        assert not acquired
    assert all(
        call.args == (None, False, r"Local\AUTO-MAS.StartupGuard.S-1-test")
        for call in create.call_args_list
    )
    release.assert_called_once_with(handle)
    profile_lock.assert_called_once_with()
    assert handle.Close.call_count == 2


def test_exit_wait_for_replay_is_bounded(monkeypatch):
    host = guard.StartupGuardWatchdog(Mock())
    host.done = Mock()
    host.done.is_set.return_value = False
    host.done.wait.return_value = False
    host.restore(timeout=2.5)
    assert host.stop.is_set()
    host.done.wait.assert_called_once_with(2.5)
    host.log.assert_called_once_with(
        "startup_guard", level="warning", reason="restore_pending_at_exit"
    )


@pytest.mark.parametrize("value", [None, [guard._SZ, "{}"]])
def test_journal_refresh_has_query_and_set_access(monkeypatch, value):
    hive, handle = object(), object()
    calls = []
    open_key = Mock(return_value=nullcontext(handle))
    create_key = Mock(return_value=nullcontext(handle))
    monkeypatch.setitem(
        sys.modules,
        "winreg",
        SimpleNamespace(
            HKEY_CURRENT_USER=hive,
            KEY_QUERY_VALUE=1,
            KEY_SET_VALUE=2,
            CreateKeyEx=create_key,
            OpenKey=open_key,
            SetValueEx=lambda key, name, reserved, kind, data: calls.append(
                ("set", key, name, reserved, kind, data)
            ),
            DeleteValue=lambda key, name: calls.append(("delete", key, name)),
            FlushKey=lambda key: calls.append(("flush", key)),
        ),
    )
    guard._write(guard._JOURNAL, "Recovery", value)
    if value is None:
        open_key.assert_called_once_with(hive, guard._JOURNAL, 0, 3)
        assert calls == [("delete", handle, "Recovery"), ("flush", handle)]
    else:
        create_key.assert_called_once_with(hive, guard._JOURNAL, 0, 3)
        assert calls == [
            ("set", handle, "Recovery", 0, *value),
            ("flush", handle),
        ]


@pytest.mark.skipif(os.name != "nt", reason="需要 Windows 临时 HKCU 子键")
def test_journal_flush_round_trip_on_windows(monkeypatch):
    import winreg

    path = rf"Software\AUTO-MAS-StartupGuardTest-{uuid4().hex}"
    monkeypatch.setattr(guard, "_JOURNAL", path)
    flush = Mock(wraps=winreg.FlushKey)
    monkeypatch.setattr(winreg, "FlushKey", flush)
    rows = [[guard._POLICY, "DisableCurrentUserRun", None, [guard._DWORD, 1]]]
    host = guard.StartupGuard(Mock())
    try:
        host._save(rows)
        assert host._load() == rows
        host._save([])
        assert host._load() is None and flush.call_count == 2
    finally:
        with suppress(FileNotFoundError):
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, path)


def test_grace_skip_does_not_start_retry_budget(sandbox, monkeypatch):
    store, _, clock, _ = sandbox
    age = [179]
    monkeypatch.setattr(guard, "_primary_logon_age", lambda: age[0])
    host = guard.StartupGuardWatchdog(Mock())
    host.begin_if_fresh(None, lambda: None)
    assert host.done.wait(1) and host.deadline is None and not store
    clock[0] += 10**9
    age[0] = 180
    host.begin_if_fresh(None, lambda: None)
    assert host.deadline == clock[0] + 180 * 10**9
    host.restore()
    assert host.done.wait(1) and not store


def test_skipped_write_does_not_undo_concurrent_change_to_temporary_value(
    sandbox, monkeypatch
):
    store, writes, _, acquired = sandbox
    target = (guard._POLICY, "DisableCurrentUserRun")
    journal = (guard._JOURNAL, "Recovery")
    store[target] = [guard._DWORD, 0]
    temporary = [guard._DWORD, 1]
    original = guard._write

    def write(path, name, value):
        original(path, name, value)
        if (path, name) == journal and value is not None:
            store[target] = temporary

    monkeypatch.setattr(guard, "_write", write)
    host = guard.StartupGuard(Mock())
    host.begin_if_fresh(None, None)
    host.restore()
    assert not any(write[:2] == target for write in writes)
    assert store[target] == temporary
    assert journal not in store and not acquired[0]


@pytest.mark.parametrize("interrupt", ["cancel", "flush_failure"])
def test_ordinary_rollback_does_not_replay_a_pending_but_unattempted_write(
    sandbox, monkeypatch, interrupt
):
    store, writes, _, acquired = sandbox
    first = (guard._POLICY, "DisableCurrentUserRun")
    pending = (guard._CLICK, "DisableClickToDo")
    journal = (guard._JOURNAL, "Recovery")
    temporary = [guard._DWORD, 1]
    original = guard._write
    cancelled = Event()

    def write(path, name, value):
        original(path, name, value)
        if (path, name) == journal and value is not None and first in store:
            store[pending] = temporary
            if interrupt == "flush_failure":
                raise OSError("journal was set, but its flush failed")
            cancelled.set()

    monkeypatch.setattr(guard, "_write", write)
    guard.StartupGuard(Mock()).begin(cancelled)
    assert first not in store and not acquired[0]
    assert store[pending] == temporary
    assert not any(write[:2] == pending for write in writes)
    assert journal not in store


@pytest.mark.parametrize("crash_at", ["journal", "target"])
def test_crash_recovers_attempted_prefix_and_at_most_one_pending_write(
    sandbox, monkeypatch, crash_at
):
    store, _, _, acquired = sandbox
    first = (guard._POLICY, "DisableCurrentUserRun")
    pending = (guard._CLICK, "DisableClickToDo")
    journal = (guard._JOURNAL, "Recovery")
    temporary = [guard._DWORD, 1]
    original = guard._write

    class HostKilled(BaseException):
        pass

    def write(path, name, value):
        original(path, name, value)
        if crash_at == "journal":
            if (path, name) == journal and value is not None and first in store:
                raise HostKilled
        elif (path, name) == pending and value == temporary:
            raise HostKilled

    monkeypatch.setattr(guard, "_write", write)
    host = guard.StartupGuard(Mock())
    with pytest.raises(HostKilled):
        host.begin_if_fresh(None, None)
    assert store[first] == temporary
    assert host._load() == [[*first, None, temporary], [*pending, None, temporary]]
    assert (pending in store) == (crash_at == "target")

    # The watchdog's stack is gone; only its durable record is available.
    acquired[0] = False
    guard.StartupGuard(Mock()).recover_after_crash()
    assert not store and not acquired[0]


def test_ordinary_rollback_includes_a_write_that_failed_after_changing_value(
    sandbox, monkeypatch
):
    store, _, _, acquired = sandbox
    first = (guard._POLICY, "DisableCurrentUserRun")
    original = guard._write

    def write(path, name, value):
        original(path, name, value)
        if (path, name) == first and value == [guard._DWORD, 1]:
            raise OSError("write outcome is uncertain")

    monkeypatch.setattr(guard, "_write", write)
    guard.StartupGuard(Mock()).begin_if_fresh(None, None)
    assert not store and not acquired[0]
