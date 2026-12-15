"""RDP 登录通知与终止事件必须触发不同的自启恢复行为。"""

import sys
from queue import SimpleQueue
from unittest.mock import Mock

import pytest

from app.utils.windows.desktop_session.startup_guard import StartupGuardWatchdog


@pytest.fixture
def watchdog(monkeypatch):
    guard = StartupGuardWatchdog(Mock())
    guard.done.clear()
    monkeypatch.setattr(guard.done, "wait", lambda _: True)
    return guard


@pytest.mark.parametrize(
    "code", [-1, 0, 1, -1073741715, -1073741714, -1073741276, -1073741260]
)
def test_watchdog_rolls_back_on_known_rdp_logon_failure(watchdog, code):
    watchdog.viewer_event("rdp_event", name="logon_error", native_codes=(code,))
    assert watchdog.stop.is_set()


@pytest.mark.parametrize("codes", [(-2,), (3,), (12345,), ()])
def test_nonterminal_logon_notification_keeps_guard_active(watchdog, codes):
    watchdog.viewer_event("rdp_event", name="logon_error", native_codes=codes)
    assert not watchdog.stop.is_set()
    watchdog.viewer_event("rdp_event", name="login_complete")
    assert not watchdog.stop.is_set()


@pytest.mark.parametrize(
    ("event", "state", "name"),
    [
        ("rdp_event", None, "fatal_error"),
        ("rdp_event", None, "disconnected"),
        ("state", "disconnected", None),
    ],
)
def test_fatal_error_and_disconnect_still_restore(watchdog, event, state, name):
    watchdog.viewer_event(event, state, name)
    assert watchdog.stop.is_set()


@pytest.mark.skipif(sys.platform != "win32", reason="需要 Windows RDP 查看器")
def test_viewer_and_host_share_rdp_logon_classification(watchdog):
    from app.core.desktop_session.host import Host
    from app.utils.windows.desktop_session.viewer import RdpEvents, RdpViewer

    host = Host.__new__(Host)
    host.log = Mock()
    host.report = Mock()
    host.startup_guard = watchdog
    viewer = RdpViewer.__new__(RdpViewer)
    viewer.report = host.report_viewer
    viewer.event_queue = SimpleQueue()
    viewer.preview = None
    viewer.closing = False
    viewer.login_complete = False
    viewer.logon_error = None
    events = RdpEvents(viewer)

    for code in (-2, 3):
        events.OnLogonError(code)
        viewer.handle_events()
        assert viewer.logon_error is None
        assert not watchdog.stop.is_set()
    events.OnLoginComplete()
    viewer.handle_events()
    assert viewer.login_complete
    assert not watchdog.stop.is_set()

    events.OnLogonError(0)
    viewer.handle_events()
    assert viewer.logon_error == 0
    assert watchdog.stop.is_set()
