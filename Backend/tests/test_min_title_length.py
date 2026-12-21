"""Minimum title length (mkv-auto-release#17).

MakeMKV numbers titles after dropping those under ``--minlength``, so every
MakeMKV call for a job must reuse the value its scan ran with. The selective
rip used to hard-code 0: with ``MKVAUTO_MIN_TITLE_LENGTH=120`` the scan's
title 5 could be a different title in the rip.
"""
from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest

from api import crud, models
from core import settings
from core.disc import Disc, scanned_min_title_length
from core.env_settings import ENV_SETTINGS


@pytest.fixture(autouse=True)
def isolated_settings(tmp_path, monkeypatch):
    """Never touch the developer's real settings.json."""
    monkeypatch.setattr(settings, "_SETTINGS_FILE", tmp_path / "settings.json")
    monkeypatch.delenv("MKVAUTO_MIN_TITLE_LENGTH", raising=False)


@pytest.fixture
def disc():
    d = Disc(disc_num="1", mount_point="/dev/sr1")
    d.titles = {}
    d.db_mapping = {}
    d.errors = []
    return d


def _rip_args(disc, tmp_path, **kwargs):
    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    with patch("core.disc.run_makemkv") as run_mk:
        run_mk.return_value = ("", None)
        disc.rip(str(out), mode="copy", **kwargs)
    return [c[0][0] for c in run_mk.call_args_list]


# -- the setting --------------------------------------------------------------

@pytest.mark.parametrize("stored, expected", [
    (None, 0),          # unset: today's behaviour, every title listed
    (120, 120),
    (-5, 0),
    (99999, 3600),
    ("junk", 0),
])
def test_setting_is_clamped_and_defaults_to_zero(stored, expected):
    data = {} if stored is None else {"makemkv_min_title_length": stored}
    with patch("core.settings.load_settings", return_value=data):
        assert settings.get_makemkv_min_title_length() == expected


def test_setting_persists():
    settings.save_settings({"makemkv_min_title_length": 90})
    assert settings.get_makemkv_min_title_length() == 90


def test_env_var_manages_the_setting():
    entry = {e.env: e for e in ENV_SETTINGS}["MKVAUTO_MIN_TITLE_LENGTH"]
    assert entry.path == "makemkv_min_title_length"
    assert entry.parse("120") == 120


# -- what a job's scan ran with ----------------------------------------------

@pytest.mark.parametrize("payload, expected", [
    ({"makemkv_min_title_length": 120}, 120),
    ({"makemkv_min_title_length": "60"}, 60),
    ({"makemkv_min_title_length": 0}, 0),
    ({"makemkv_min_title_length": "x"}, 0),
])
def test_recorded_value_wins(payload, expected, monkeypatch):
    monkeypatch.setenv("MKVAUTO_MIN_TITLE_LENGTH", "300")
    assert scanned_min_title_length(payload) == expected


def test_scan_from_before_the_setting_used_the_env_var(monkeypatch):
    """An older scan ran with MKVAUTO_MIN_TITLE_LENGTH, not 0."""
    monkeypatch.setenv("MKVAUTO_MIN_TITLE_LENGTH", "120")
    assert scanned_min_title_length({}) == 120
    assert scanned_min_title_length(None) == 120


def test_scan_from_before_the_setting_without_env_var_used_zero():
    assert scanned_min_title_length({"disc_hash": "abc"}) == 0


# -- every MakeMKV call for the disc uses it ----------------------------------

def test_selective_rip_uses_the_scan_value(disc, tmp_path):
    disc.min_title_length = 120
    args = _rip_args(disc, tmp_path, rip_set=[3, 5])
    assert len(args) == 2
    assert all("--minlength=120" in a for a in args)


def test_full_rip_uses_the_scan_value(disc, tmp_path):
    disc.min_title_length = 45
    (args,) = _rip_args(disc, tmp_path)
    assert " all " in args and "--minlength=45" in args


def test_scan_value_beats_a_changed_setting(disc, tmp_path):
    """Raising the setting after the scan must not renumber this job's rip."""
    settings.save_settings({"makemkv_min_title_length": 300})
    disc.min_title_length = 0
    (args,) = _rip_args(disc, tmp_path, rip_set=[7])
    assert "--minlength=0" in args


def test_disc_without_a_recorded_scan_uses_the_setting(disc, tmp_path):
    settings.save_settings({"makemkv_min_title_length": 30})
    (args,) = _rip_args(disc, tmp_path)
    assert "--minlength=30" in args


def test_rebuilt_title_map_uses_the_scan_value(disc, tmp_path):
    """Post-process rescans when titles_map.json is missing (seen in
    mkv-auto-release#15's logs); that scan must number titles like the rip."""
    disc.min_title_length = 120
    disc.skip_autoscan = False
    with patch("core.disc.run_makemkv", return_value=("", None)) as run_mk, \
            patch("core.disc.parse_log", return_value={}):
        disc.load_disc_map(str(tmp_path))
    assert "--minlength=120" in run_mk.call_args[0][0]


# -- persistence --------------------------------------------------------------

def test_rescan_drops_an_index_now_owned_by_another_title(test_db):
    """Raise the minimum and rescan: title B (00002.mpls) drops out, and its
    old index 1 now belongs to C. B must not keep claiming index 1, or C's
    rip output would be matched to B's label."""
    with test_db() as db:
        d = models.Disc(id=str(uuid.uuid4()), content_hash=f"ml-{uuid.uuid4().hex[:8]}")
        db.add(d)
        db.flush()
        for idx, sf in enumerate(["00001.mpls", "00002.mpls", "00003.mpls"]):
            db.add(models.DiscTitle(id=str(uuid.uuid4()), disc_id=d.id, index=idx,
                                    source_file=sf, order_index=idx))
        db.commit()
        db.refresh(d)

        crud._apply_scan_tracks(d, [
            {"source_file": "00001.mpls", "index": 0},
            {"source_file": "00003.mpls", "index": 1},
        ])
        db.commit()
        rows = {t.source_file: t.index for t in db.query(models.DiscTitle).filter_by(disc_id=d.id)}

    assert rows == {"00001.mpls": 0, "00002.mpls": None, "00003.mpls": 1}


def test_rescan_keeps_an_index_nobody_else_took(test_db):
    with test_db() as db:
        d = models.Disc(id=str(uuid.uuid4()), content_hash=f"ml-{uuid.uuid4().hex[:8]}")
        db.add(d)
        db.flush()
        for idx, sf in enumerate(["00001.mpls", "00002.mpls"]):
            db.add(models.DiscTitle(id=str(uuid.uuid4()), disc_id=d.id, index=idx,
                                    source_file=sf, order_index=idx))
        db.commit()
        db.refresh(d)

        crud._apply_scan_tracks(d, [{"source_file": "00001.mpls", "index": 0}])
        db.commit()
        rows = {t.source_file: t.index for t in db.query(models.DiscTitle).filter_by(disc_id=d.id)}

    assert rows == {"00001.mpls": 0, "00002.mpls": 1}


def test_scan_field_is_stored_with_the_disc_scan():
    assert crud._extract_disc_scan_info(
        {"raw_info_log": "x", "makemkv_min_title_length": 120, "movie_name": "M"}
    ) == {"raw_info_log": "x", "makemkv_min_title_length": 120}


# -- API ----------------------------------------------------------------------

@pytest.fixture
def client(test_db):
    from fastapi.testclient import TestClient

    from api.main import app

    return TestClient(app)


def test_copy_settings_round_trip(client):
    assert client.get("/system/discdb-lookup/config").json()["makemkv_min_title_length"] == 0

    body = {"discdb_miss_workflow_with_prefill": True, "eject_after_copy": False,
            "failed_rip_retention_days": 7, "makemkv_min_title_length": 120}
    r = client.post("/system/discdb-lookup/config", json=body)
    assert r.status_code == 200, r.text
    assert r.json()["makemkv_min_title_length"] == 120


def test_older_client_does_not_reset_it(client):
    settings.save_settings({"makemkv_min_title_length": 120})
    body = {"discdb_miss_workflow_with_prefill": True, "eject_after_copy": False,
            "failed_rip_retention_days": 7}
    r = client.post("/system/discdb-lookup/config", json=body)
    assert r.status_code == 200, r.text
    assert settings.get_makemkv_min_title_length() == 120


def test_out_of_range_is_rejected(client):
    body = {"discdb_miss_workflow_with_prefill": True, "eject_after_copy": False,
            "failed_rip_retention_days": 7, "makemkv_min_title_length": -1}
    assert client.post("/system/discdb-lookup/config", json=body).status_code == 422
