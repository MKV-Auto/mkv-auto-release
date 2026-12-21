"""
Tests for udev change vs physical reinsert: weak media noise, busy gate, scan single-flight.
"""
import os
import stat
from unittest.mock import MagicMock, Mock, patch

import pytest

from api.main import _handle_udev_event
from core.disc_slot_state import (
    mark_slot_absent,
    mark_slot_stable,
    reset_disc_slot_state_for_tests,
    try_begin_insert_scan,
    end_insert_scan,
)


@pytest.fixture(autouse=True)
def _reset_slot_state():
    reset_disc_slot_state_for_tests()
    yield
    reset_disc_slot_state_for_tests()


_FAKE_FD = 7_000_007


def _is_optical(path) -> bool:
    return isinstance(path, (str, bytes, os.PathLike)) and os.fsdecode(path).startswith("/dev/sr")


def _fake_optical_device(monkeypatch, *, open_fails: bool):
    """Make /dev/srN look like a block device, and nothing else.

    Only optical device paths are faked; every other call reaches the real
    function. Replacing os.stat for all paths broke the whole session under
    pytest 9.2: building a failure report for an (expected) xfail reads source
    files through linecache, which got the fake stat object and crashed.
    """
    real_exists, real_stat, real_open = os.path.exists, os.stat, os.open
    real_read, real_close = os.read, os.close

    class St:
        st_mode = stat.S_IFBLK

    def _open(path, *a, **k):
        if not _is_optical(path):
            return real_open(path, *a, **k)
        if open_fails:
            raise OSError(123, "No medium found")
        return _FAKE_FD

    monkeypatch.setattr("os.path.exists", lambda p, **kw: True if _is_optical(p) else real_exists(p, **kw))
    monkeypatch.setattr("os.stat", lambda p, *a, **kw: St() if _is_optical(p) else real_stat(p, *a, **kw))
    monkeypatch.setattr("os.open", _open)
    monkeypatch.setattr("os.read", lambda fd, n, **kw: b" " if fd == _FAKE_FD else real_read(fd, n, **kw))
    monkeypatch.setattr("os.close", lambda fd, **kw: None if fd == _FAKE_FD else real_close(fd, **kw))


@pytest.fixture
def optical_change_inserts(monkeypatch):
    """Make the udev 'change' branch treat the device as media-present (insert)."""
    _fake_optical_device(monkeypatch, open_fails=False)


def test_try_begin_insert_scan_single_flight():
    assert try_begin_insert_scan("/dev/sr9")
    assert not try_begin_insert_scan("/dev/sr9")
    end_insert_scan("/dev/sr9")
    assert try_begin_insert_scan("/dev/sr9")
    end_insert_scan("/dev/sr9")


@pytest.mark.xfail(reason="udev handler signature drift after #390; tracked in #422", strict=True)
def test_weak_change_skips_insert_when_hash_matches_cache(
    optical_change_inserts, monkeypatch
):
    mark_slot_stable("1")
    mock_insert = Mock(return_value={"status": "ok", "message": "should not run"})

    with patch("core._drive_operations.handle_disc_insert", mock_insert):
        with patch("core.disc_cache.get", return_value={"disc_hash": "HASHMATCH", "content_hash": "HASHMATCH"}):
            with patch(
                "core.disc_locks.is_operation_active",
                return_value=False,
            ):
                with patch("core.utils.hash_media_disc", return_value="HASHMATCH"):
                    monkeypatch.setattr("api.main._app_instance", None)
                    result = _handle_udev_event("change", "/dev/sr1", disc_num="1")

    assert result.get("skipped_rescan") is True
    assert not mock_insert.called


def test_weak_change_calls_insert_when_hash_differs(optical_change_inserts, monkeypatch):
    mark_slot_stable("1")
    mock_insert = Mock(
        return_value={"status": "ok", "message": "Disc scan completed", "disc_num": "1", "mount_point": "/dev/sr1"}
    )

    with patch("core._drive_operations.handle_disc_insert", mock_insert):
        with patch("core.disc_cache.get", return_value={"disc_hash": "OLD", "content_hash": "OLD"}):
            with patch("core.disc_locks.is_operation_active", return_value=False):
                with patch("core.utils.hash_media_disc", return_value="NEW"):
                    monkeypatch.setattr("api.main._app_instance", None)
                    result = _handle_udev_event("change", "/dev/sr1", disc_num="1")

    assert not result.get("skipped_rescan")
    mock_insert.assert_called_once()


@pytest.mark.xfail(reason="udev handler signature drift after #390; tracked in #422", strict=True)
def test_weak_change_skips_when_drive_busy_no_hash_probe(optical_change_inserts, monkeypatch):
    mark_slot_stable("1")
    mock_insert = Mock()
    mock_hash = Mock()

    def busy_rip(dn, op):
        return op == "rip"

    with patch("core._drive_operations.handle_disc_insert", mock_insert):
        with patch("core.disc_cache.get", return_value={"disc_hash": "H", "content_hash": "H"}):
            with patch("core.disc_locks.is_operation_active", side_effect=busy_rip):
                with patch("core.utils.hash_media_disc", mock_hash):
                    monkeypatch.setattr("api.main._app_instance", None)
                    result = _handle_udev_event("change", "/dev/sr1", disc_num="1")

    assert result.get("skipped_weak_udev_busy") is True
    assert not mock_hash.called
    assert not mock_insert.called


def test_absent_slot_runs_full_insert_even_if_hash_would_match(optical_change_inserts, monkeypatch):
    """After eject (absent), a change is a strong insert — weak short-circuit does not apply."""
    mark_slot_absent("1")
    mock_insert = Mock(
        return_value={"status": "ok", "message": "Disc scan completed", "disc_num": "1", "mount_point": "/dev/sr1"}
    )

    with patch("core._drive_operations.handle_disc_insert", mock_insert):
        with patch("core.disc_cache.get", return_value={"disc_hash": "SAME", "content_hash": "SAME"}):
            with patch("core.disc_locks.is_operation_active", return_value=False):
                with patch("core.utils.hash_media_disc", return_value="SAME"):
                    monkeypatch.setattr("api.main._app_instance", None)
                    _handle_udev_event("change", "/dev/sr1", disc_num="1")

    mock_insert.assert_called_once()


def test_explicit_insert_not_weak_skipped(optical_change_inserts, monkeypatch):
    """action=insert (not from change) always runs handle_disc_insert when not blocked by cooldown."""
    mark_slot_stable("1")
    mock_insert = Mock(
        return_value={"status": "ok", "message": "Disc scan completed", "disc_num": "1", "mount_point": "/dev/sr1"}
    )

    with patch("core._drive_operations.handle_disc_insert", mock_insert):
        with patch("core.disc_cache.get", return_value={"disc_hash": "SAME", "content_hash": "SAME"}):
            with patch("core.disc_locks.is_operation_active", return_value=False):
                with patch("core.utils.hash_media_disc", return_value="SAME"):
                    monkeypatch.setattr("api.main._app_instance", None)
                    _handle_udev_event("insert", "/dev/sr1", disc_num="1")

    mock_insert.assert_called_once()


@pytest.mark.xfail(reason="disc-eject handler signature drift after #390; tracked in #422", strict=True)
def test_handle_disc_eject_marks_slot_absent():
    from core.disc_cache import set_payload as cache_set
    from core._drive_operations import handle_disc_eject
    from core.disc_slot_state import get_slot_state

    reset_disc_slot_state_for_tests()
    cache_set("2", {"disc_num": "2", "disc_hash": "eh", "mount_point": "/dev/sr2"})
    mark_slot_stable("2")
    assert get_slot_state("2") == "stable"

    handle_disc_eject("2")
    assert get_slot_state("2") == "absent"


@pytest.fixture
def optical_change_probe_fails(monkeypatch):
    """Every physical-presence probe fails: open() raises, blkid/blockdev say no media."""
    _fake_optical_device(monkeypatch, open_fails=True)
    monkeypatch.setattr("subprocess.run", lambda *_a, **_k: Mock(returncode=2, stdout=""))


def test_change_with_failed_probe_is_ignored_while_makemkvcon_holds_the_device(
    optical_change_probe_fails, monkeypatch
):
    """A rip's sequential reads starve our probes; that is not an eject.
    2026-09-09 prod: a mid-rip change event classified as EJECT and revoked
    a rip that was streaming fine at 4%."""
    mark_slot_stable("1")
    monkeypatch.setattr("api.main._app_instance", None)
    fail_jobs = Mock(return_value=[])

    with patch("core.drive_registry._device_in_active_use", return_value=True), patch(
        "api.routers.jobs._fail_jobs_for_disc", fail_jobs
    ), patch("core._drive_operations.handle_disc_eject_for_device") as eject:
        result = _handle_udev_event("change", "/dev/sr1", disc_num="1")

    assert result.get("skipped_active_use") is True
    assert not fail_jobs.called
    assert not eject.called


def test_change_with_failed_probe_is_still_an_eject_when_drive_is_idle(
    optical_change_probe_fails, monkeypatch
):
    mark_slot_stable("1")
    monkeypatch.setattr("api.main._app_instance", None)
    fail_jobs = Mock(return_value=[])

    with patch("core.drive_registry._device_in_active_use", return_value=False), patch(
        "api.routers.jobs._fail_jobs_for_disc", fail_jobs
    ), patch(
        "core._drive_operations.handle_disc_eject_for_device",
        return_value={"status": "ok", "message": "Eject processed"},
    ), patch("core.media_diagnostics.medium_present_but_unreadable", return_value=False), patch(
        "api.database.SessionLocal", return_value=MagicMock()
    ):
        result = _handle_udev_event("change", "/dev/sr1", disc_num="1")

    assert result.get("skipped_active_use") is None
    fail_jobs.assert_called_once()
