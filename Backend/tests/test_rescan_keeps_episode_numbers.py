"""A rescan keeps the season and episode numbers the first scan stored
(#960, mkv-auto-release#18).

The first scan gets its numbers from TheDiscDB. Once the disc is linked to a
release, get_discdb_data_from_db answers the lookup with no tracks, so the
rescan's tracks carry no season or episode. Reinserting a disc (for example to
retry a failed rip) then blanked every episode's number and the Titles step
could not be completed. Cases follow the reporter's patch, with thanks.
"""
from __future__ import annotations

import uuid

import pytest

from api import crud, models

MAPPING = {
    "00003.mpls": {"type": "Episode", "season": 1, "episode": 1, "title": "Pilot"},
    "00004.mpls": {"type": "Episode", "season": 1, "episode": 2, "title": "The Aftermath"},
}
STORED = {"00003.mpls": (1, 1, "Pilot"), "00004.mpls": (1, 2, "The Aftermath")}


def _scan(**extra):
    return [
        {"index": i, "source_file": src, "duration": 1300, "streams": [], **extra}
        for i, src in enumerate(MAPPING)
    ]


def _first_scan(session):
    disc = models.Disc(id=str(uuid.uuid4()), content_hash=f"h-{uuid.uuid4().hex[:12]}")
    session.add(disc)
    session.flush()
    crud._apply_scan_tracks(disc, _scan())
    crud._apply_discdb_metadata_to_titles(disc, MAPPING)
    session.commit()
    return disc


def _numbers(session, disc):
    session.commit()
    session.expire_all()
    rows = session.query(models.DiscTitle).filter_by(disc_id=disc.id).all()
    return {r.source_file: (r.season, r.episode, r.title) for r in rows}


@pytest.mark.parametrize("blank", [{}, {"season": None, "episode": None}, {"season": "", "episode": ""}])
def test_a_rescan_without_discdb_tracks_keeps_the_numbers(test_db, blank):
    with test_db() as session:
        disc = _first_scan(session)
        assert _numbers(session, disc) == STORED
        crud._apply_scan_tracks(disc, _scan(**blank))
        assert _numbers(session, disc) == STORED


def test_a_rescan_that_carries_numbers_still_updates_them(test_db):
    with test_db() as session:
        disc = _first_scan(session)
        crud._apply_scan_tracks(disc, _scan(season=2, episode=0))
        assert {v[:2] for v in _numbers(session, disc).values()} == {(2, 0)}


def test_a_rescan_updates_one_number_and_keeps_the_other(test_db):
    with test_db() as session:
        disc = _first_scan(session)
        crud._apply_scan_tracks(disc, _scan(season=3))
        assert {v[:2] for v in _numbers(session, disc).values()} == {(3, 1), (3, 2)}


def test_scanned_numbers_do_not_override_the_user(test_db):
    with test_db() as session:
        disc = _first_scan(session)
        row = next(t for t in disc.titles if t.source_file == "00004.mpls")
        crud.set_title_field(row, "episode", 9, source="user")
        crud._apply_scan_tracks(disc, _scan(season=1, episode=3))
        assert _numbers(session, disc)["00004.mpls"][:2] == (1, 9)
