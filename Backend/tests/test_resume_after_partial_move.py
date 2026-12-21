"""A post-process run interrupted after some files were moved can be run again (#949).

The rename walks the raw folder, so a file an interrupted run had already
moved was never looked at: its title silently dropped out of the result, and
before that the pre-flight wait hung (then, after #951, failed) on it.

Tests: Backend/core/disc.py (rename), Backend/core/utils.py (move_with_progress),
Backend/workers/tasks.py (_split_ripped_by_presence, _kept_titles_lost_from_raw).
"""
import hashlib
import os
import uuid
from pathlib import Path

import pytest

from core import utils
from core.disc import Disc, RippedFileLostError, expected_source_hash, ripped_names_missing_from
from workers import tasks

NAMES = ["A1_t00.mkv", "A1_t01.mkv"]


class Rip:
    """Two ripped titles in raw, with the maps the prep phase hands the rename."""

    def __init__(self, tmp_path: Path, kind: str):
        self.kind = kind
        self.raw = tmp_path / "raw"
        self.dest = tmp_path / "dest"
        self.raw.mkdir()
        self.dest.mkdir()
        self.ids = [str(uuid.uuid4()) for _ in NAMES]
        self.content = {n: n.encode() * 500 for n in NAMES}
        for n in NAMES:
            (self.raw / n).write_bytes(self.content[n])
        self.ripped = dict(zip(self.ids, NAMES))
        self.hashes = {i: hashlib.sha256(self.content[n]).hexdigest() for i, n in self.ripped.items()}
        self.job_id = str(uuid.uuid4())
        tv = kind == "tv"
        self.types = {self.ids[0]: "Episode" if tv else "MainMovie", self.ids[1]: "Episode" if tv else "Extra"}

    def rename(self, source_hashes="default"):
        disc = Disc("1", "/dev/sr0")
        disc.titles = {i: {"file": n} for i, n in enumerate(NAMES)}
        disc.db_mapping = {str(i): {"file": n} for i, n in enumerate(NAMES)}
        disc.title_type = "Series" if self.kind == "tv" else "Movie"
        disc.errors = {}
        tv = self.kind == "tv"
        out = disc.rename_outputs(
            str(self.raw),
            job_id=self.job_id,
            release_type=self.kind,
            movie_name="Test Thing",
            production_year=2020,
            final_paths=self.ripped,
            title_id_to_title={self.ids[0]: "Pilot" if tv else "Test Thing", self.ids[1]: "Second" if tv else "Making Of"},
            title_id_to_type=self.types,
            title_id_to_source_file=dict(self.ripped),
            title_id_to_season={i: 1 for i in self.ids},
            title_id_to_episode={self.ids[0]: 1, self.ids[1]: 2},
            source_hashes=self.hashes if source_hashes == "default" else source_hashes,
            dest_root=self.dest,
        )
        return out, disc

    def interrupt_after_first_move(self) -> dict:
        """Run to the end, then put the second file back in raw: the state a
        worker killed between the two moves leaves behind. Returns the full result."""
        full, _ = self.rename()
        assert set(full) == set(self.ids)
        moved = self.dest / full[self.ids[1]]
        os.rename(moved, self.raw / NAMES[1])
        assert sorted(p.name for p in self.raw.glob("*.mkv")) == [NAMES[1]]
        return full


@pytest.fixture(params=["movie", "tv"])
def rip(request, tmp_path):
    return Rip(tmp_path, request.param)


# ── the rename ─────────────────────────────────────────────────────────


def test_a_rerun_picks_up_the_file_the_first_run_moved(rip):
    full = rip.interrupt_after_first_move()

    again, disc = rip.rename()

    assert again == full, "both titles must be in the result, the earlier-moved one included"
    assert disc.errors == {}
    for rel in again.values():
        assert (rip.dest / rel).is_file()
    assert list(rip.raw.glob("*.mkv")) == []


def _nothing_moved(rip):
    return sorted(p.name for p in rip.raw.glob("*.mkv")) == [NAMES[1]]


def test_a_file_at_the_destination_with_the_wrong_content_stops_the_run(rip):
    full = rip.interrupt_after_first_move()
    (rip.dest / full[rip.ids[0]]).write_bytes(b"some other rip of the same title")

    with pytest.raises(RippedFileLostError, match="not the one that was ripped"):
        rip.rename()

    assert (rip.dest / full[rip.ids[0]]).read_bytes() == b"some other rip of the same title", "never overwritten"
    assert _nothing_moved(rip), "the run stops before moving the files it still has"


def test_without_a_rip_time_hash_the_file_is_not_claimed(rip):
    rip.interrupt_after_first_move()

    with pytest.raises(RippedFileLostError, match="no hash"):
        rip.rename(source_hashes={})

    assert _nothing_moved(rip)


def test_a_file_in_neither_place_stops_the_run_and_is_named(rip):
    full = rip.interrupt_after_first_move()
    (rip.dest / full[rip.ids[0]]).unlink()

    with pytest.raises(RippedFileLostError, match=NAMES[0]):
        rip.rename()

    assert _nothing_moved(rip)


def test_a_lost_file_of_an_ignored_title_is_nobodys_problem(rip):
    full = rip.interrupt_after_first_move()
    (rip.dest / full[rip.ids[0]]).unlink()
    rip.types[rip.ids[0]] = "Ignore"

    again, _disc = rip.rename()

    assert list(again) == [rip.ids[1]]


def test_an_untouched_rip_is_unaffected(rip):
    out, disc = rip.rename()
    assert set(out) == set(rip.ids) and disc.errors == {}


def test_legacy_hash_keys_still_verify(rip):
    """Older rips keyed source_hashes by raw file name, not title id."""
    full = rip.interrupt_after_first_move()
    by_name = {rip.ripped[i]: h for i, h in rip.hashes.items()}

    again, disc = rip.rename(source_hashes=by_name)

    assert again == full and disc.errors == {}


def test_missing_names_come_only_from_bare_ripped_names():
    listing = ["A1_t00.mkv", "disc_info.json"]
    ripped = {
        "a": "A1_t00.mkv",              # still there
        "b": "A1_t01.mkv",              # gone
        "c": "Movies/X (2020)/X.mkv",   # a post-move path, not a raw name
        "d": "notes.txt",
        "e": None,
        "f": "A1_t01.mkv",              # same file twice
    }
    assert ripped_names_missing_from(listing, ripped) == ["A1_t01.mkv"]
    assert ripped_names_missing_from(listing, None) == []


def test_expected_hash_tries_each_key_in_order():
    hashes = {"tid": "h-tid", "00800.mpls": "h-playlist"}
    assert expected_source_hash(hashes, "tid", "00800.mpls") == "h-tid"
    assert expected_source_hash(hashes, None, "00800.mpls", "A1_t00.mkv") == "h-playlist"
    assert expected_source_hash(hashes, "other") is None
    assert expected_source_hash(None, "tid") is None


# ── the prep phase's gates ─────────────────────────────────────────────


def test_only_files_still_in_raw_are_waited_on(tmp_path):
    (tmp_path / "A1_t01.mkv").write_bytes(b"x")
    present, gone = tasks._split_ripped_by_presence(tmp_path, {"A1_t00.mkv", "A1_t01.mkv", ""})
    assert present == ["A1_t01.mkv"] and gone == ["A1_t00.mkv"]


def test_lost_means_gone_before_the_rename_and_not_accounted_for():
    ripped = {"kept-found": "a_t00.mkv", "kept-lost": "a_t01.mkv", "ignored": "a_t02.mkv", "moved-now": "a_t03.mkv"}
    gone_before = ["a_t00.mkv", "a_t01.mkv", "a_t02.mkv"]
    renamed = {"kept-found": "Movies/X/X.mkv"}  # "moved-now" left unrecorded on purpose
    types = {"ignored": "Ignore", "kept-lost": "Extra"}

    assert tasks._kept_titles_lost_from_raw(ripped, gone_before, renamed, types) == ["a_t01.mkv"]
    assert tasks._kept_titles_lost_from_raw(ripped, [], renamed, types) == []


def test_the_whole_resume_leaves_nothing_lost(rip):
    """The two halves together: what the prep phase computes around the rename."""
    rip.interrupt_after_first_move()
    _present, gone = tasks._split_ripped_by_presence(rip.raw, rip.ripped.values())
    assert gone == [NAMES[0]]

    again, _disc = rip.rename()

    assert tasks._kept_titles_lost_from_raw(rip.ripped, gone, again, rip.types) == []


# ── the copy itself ────────────────────────────────────────────────────


def _force_exdev(_src, _dest):
    raise OSError(getattr(os, "EXDEV", 18), "cross-device")


def test_the_final_name_never_holds_a_partial_copy(tmp_path, monkeypatch):
    src, dest = tmp_path / "src.mkv", tmp_path / "dest.mkv"
    src.write_bytes(os.urandom(64 * 1024))
    monkeypatch.setattr(utils.os, "rename", _force_exdev)
    seen_during_copy: list[bool] = []

    utils.move_with_progress(
        str(src), str(dest), buffer_size=8 * 1024,
        progress_cb=lambda pct: seen_during_copy.append(dest.exists()) if pct < 100 else None,
    )

    assert seen_during_copy and not any(seen_during_copy)
    assert dest.is_file() and not src.exists()
    assert not Path(str(dest) + ".part").exists()


def test_an_interrupted_copy_leaves_the_source_and_no_destination(tmp_path, monkeypatch):
    src, dest = tmp_path / "src.mkv", tmp_path / "dest.mkv"
    data = os.urandom(64 * 1024)
    src.write_bytes(data)
    monkeypatch.setattr(utils.os, "rename", _force_exdev)

    def die_halfway(pct):
        if pct >= 50:
            raise KeyboardInterrupt  # what a stopping worker raises into the task

    with pytest.raises(KeyboardInterrupt):
        utils.move_with_progress(str(src), str(dest), buffer_size=8 * 1024, progress_cb=die_halfway)

    assert src.read_bytes() == data
    assert not dest.exists() and not Path(str(dest) + ".part").exists()

    monkeypatch.undo()
    utils.move_with_progress(str(src), str(dest))
    assert dest.read_bytes() == data and not src.exists()
