"""Every angle of a multi-angle playlist is its own title (#904, mkv-auto-release#16).

Fixtures (tests/fixtures/angles): a real scan of Star Wars: A New Hope, whose
nine angles of 00850.mpls are localized opening crawls, and TheDiscDB's entry
for Star Trek TOS season 1 disc 1, whose two angles per playlist are the
remastered and original-effects versions of an episode.
"""
import json
import logging
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from api import crud, models
from core import angles
from core.utils import build_discdb_track_mapping, parse_log, parse_title_metadata

FIXTURES = Path(__file__).parent / "fixtures" / "angles"
A_NEW_HOPE = (FIXTURES / "a_new_hope_scan.log").read_text()
TOS_SCAN = (FIXTURES / "star_trek_tos_s1d1_scan.log").read_text()
TOS_DISCDB = json.loads((FIXTURES / "star_trek_tos_s1d1_discdb.json").read_text())


def _disc(db):
    d = models.Disc(id=str(uuid.uuid4()), content_hash=f"ang-{uuid.uuid4().hex[:8]}")
    db.add(d)
    db.flush()
    return d


def _rows(db, disc_id):
    return (
        db.query(models.DiscTitle)
        .filter_by(disc_id=disc_id)
        .order_by(models.DiscTitle.index)
        .all()
    )


# -- parsing ------------------------------------------------------------------

def test_each_angle_is_parsed_as_its_own_title():
    tracks = {t["index"]: t for t in parse_title_metadata(A_NEW_HOPE)}
    feature = [t for t in tracks.values() if t["source_file"] == "00850.mpls"]

    assert [(t["index"], t["angle"]) for t in sorted(feature, key=lambda t: t["index"])] == [
        (i, i - 1) for i in range(2, 11)
    ]
    # Only the first segment differs between angles: the localized crawl.
    assert len({t["segment_map"] for t in feature}) == 9
    assert len({t["segment_map"].split(",", 1)[1] for t in feature}) == 1


def test_a_single_angle_title_carries_no_angle():
    tracks = parse_title_metadata(A_NEW_HOPE)
    assert all("angle" not in t for t in tracks if t["source_file"] != "00850.mpls")


def test_the_angle_line_is_never_read_as_a_title_line():
    """MSG:3308 ends "<file>","<title#>","<angle>". Read with the MSG:3307
    pattern it would say title 1 is a file called "2"."""
    line = (
        'MSG:3308,16777216,3,"File 00850.mpls (angle 1) was added as title #2",'
        '"File %1 (angle %3) was added as title #%2","00850.mpls","2","1"'
    )
    assert parse_log(line) == {}
    assert parse_title_metadata(line) == []


def test_an_angle_is_not_flagged_as_a_likely_decoy():
    """MSG:3308 carries the flag bit on a genuine feature's angles; fed into
    the decoy check it would mark the main feature as fake."""
    tracks = parse_title_metadata(A_NEW_HOPE)
    assert not any(t.get("obfuscation_flag") for t in tracks if t["source_file"] == "00850.mpls")


# -- stored rows ----------------------------------------------------------------

def test_a_scan_stores_one_row_per_angle(test_db):
    with test_db() as db:
        d = _disc(db)
        crud._apply_scan_tracks(d, parse_title_metadata(A_NEW_HOPE))
        db.commit()
        feature = [t for t in _rows(db, d.id) if t.source_file == "00850.mpls"]
        got = [(t.index, t.angle, t.type) for t in feature]

    assert got == [(2, 1, None)] + [(i, i - 1, "ignore") for i in range(3, 11)]


def test_single_angle_titles_are_stored_as_angle_one(test_db):
    with test_db() as db:
        d = _disc(db)
        crud._apply_scan_tracks(d, parse_title_metadata(A_NEW_HOPE))
        db.commit()
        others = [t for t in _rows(db, d.id) if t.source_file != "00850.mpls"]
        assert others and all(t.angle == 1 for t in others)


def test_a_rescan_moves_the_existing_row_to_angle_one_and_keeps_its_label(test_db):
    """Prod today: one row for 00850.mpls holding the LAST angle's title number
    (10), labelled MainMovie. The file that was copied is angle 1 (_t02)."""
    with test_db() as db:
        d = _disc(db)
        row = models.DiscTitle(
            id=str(uuid.uuid4()), disc_id=d.id, index=10, order_index=2,
            source_file="00850.mpls", type="MainMovie", user_type="MainMovie",
            title="Star Wars",
        )
        db.add(row)
        db.commit()
        db.refresh(d)
        row_id = row.id

        crud._apply_scan_tracks(d, parse_title_metadata(A_NEW_HOPE))
        db.commit()
        feature = [t for t in _rows(db, d.id) if t.source_file == "00850.mpls"]
        kept = next(t for t in feature if t.id == row_id)

        assert (kept.index, kept.angle, kept.type, kept.title) == (2, 1, "MainMovie", "Star Wars")
        assert sorted(t.angle for t in feature) == list(range(1, 10))
        assert all(t.type == "ignore" for t in feature if t.id != row_id)


def test_a_second_rescan_adds_nothing(test_db):
    with test_db() as db:
        d = _disc(db)
        tracks = parse_title_metadata(A_NEW_HOPE)
        crud._apply_scan_tracks(d, tracks)
        db.commit()
        db.refresh(d)
        before = [(t.id, t.index, t.angle, t.type) for t in _rows(db, d.id)]
        crud._apply_scan_tracks(d, tracks)
        db.commit()
        assert [(t.id, t.index, t.angle, t.type) for t in _rows(db, d.id)] == before


def test_a_ticked_angle_stays_ticked_across_a_rescan(test_db):
    with test_db() as db:
        d = _disc(db)
        tracks = parse_title_metadata(A_NEW_HOPE)
        crud._apply_scan_tracks(d, tracks)
        db.commit()
        db.refresh(d)
        angle2 = next(t for t in d.titles if t.source_file == "00850.mpls" and t.angle == 2)
        crud.set_title_type(angle2, "", source="user")
        db.commit()
        db.refresh(d)

        crud._apply_scan_tracks(d, tracks)
        db.commit()
        db.refresh(angle2)
        assert angle2.type != "ignore"


# -- TheDiscDB labels -----------------------------------------------------------

def _tos_disc(db):
    d = _disc(db)
    crud._apply_scan_tracks(d, parse_title_metadata(TOS_SCAN))
    db.flush()
    crud._apply_discdb_metadata_to_titles(d, build_discdb_track_mapping(TOS_DISCDB["titles"]))
    db.commit()
    db.refresh(d)
    return d


def test_each_star_trek_angle_gets_its_own_label(test_db):
    """The reported disc: every episode is one playlist with two angles, the
    remastered and the original-effects version."""
    with test_db() as db:
        d = _tos_disc(db)
        episodes = [t for t in _rows(db, d.id) if t.source_file in
                    ("00000.mpls", "00001.mpls", "00002.mpls", "00003.mpls")]
        labels = [(t.source_file, t.angle, t.title, t.season, t.episode) for t in episodes]

    assert len(labels) == 8 and len({l[2] for l in labels}) == 8
    assert ("00000.mpls", 1, "The Man Trap (Remastered)", 1, 1) in labels
    assert ("00000.mpls", 2, "The Man Trap (Original Effects)", 1, 1) in labels
    assert all("Remastered" in l[2] for l in labels if l[1] == 1)
    assert all("Original Effects" in l[2] for l in labels if l[1] == 2)


def test_an_angle_thediscdb_names_is_selected_and_copied_by_title(test_db):
    """All eight episode files are wanted, so the copy runs per title."""
    with test_db() as db:
        d = _tos_disc(db)
        rows = _rows(db, d.id)
        by_angle = {(t.source_file, t.angle): (t.type or "").lower() for t in rows}
        rip_set = angles.rip_set_for_selected_angles(rows)
        episode_indexes = {t.index for t in rows if (t.type or "").lower() == "episode"}

    assert by_angle[("00000.mpls", 1)] == "episode"
    assert by_angle[("00000.mpls", 2)] == "episode"
    assert len(episode_indexes) == 8 and episode_indexes <= set(rip_set)


def test_an_angle_nothing_names_stays_unselected(test_db):
    """Star Wars: TheDiscDB lists the feature once, so only angle 1 is labelled."""
    with test_db() as db:
        d = _new_hope_titles(db)
        crud._apply_discdb_metadata_to_titles(
            d, {"00850.mpls": {"type": "MainMovie", "title": "A New Hope"}}
        )
        db.commit()
        feature = [(t.angle, t.type, t.title) for t in _rows(db, d.id) if t.source_file == "00850.mpls"]

    assert feature[0][0] == 1 and feature[0][1] != "ignore" and feature[0][2] == "A New Hope"
    assert all(kind == "ignore" and title is None for _a, kind, title in feature[1:])


def test_a_playlist_thediscdb_lists_once_labels_angle_one_only():
    mapping = {"00850.mpls": {"type": "MainMovie", "title": "A New Hope"}}
    one = {"source_file": "00850.mpls", "angle": 1, "segment_map": "1,2"}
    three = {"source_file": "00850.mpls", "angle": 3, "segment_map": "5,2"}
    assert angles.discdb_entry_for_title(mapping, "00850.mpls", one)["title"] == "A New Hope"
    assert angles.discdb_entry_for_title(mapping, "00850.mpls", three) is None


def test_angles_are_matched_by_segment_map_not_by_position():
    mapping = build_discdb_track_mapping(TOS_DISCDB["titles"])
    variants = mapping["00000.mpls"]["angles"]
    # A scan that numbers the angles the other way round still gets the right names.
    swapped = {"source_file": "00000.mpls", "angle": 1, "segment_map": variants[1]["segment_map"]}
    assert angles.discdb_entry_for_title(mapping, "00000.mpls", swapped)["title"] == (
        "The Man Trap (Original Effects)"
    )


# -- the copy -------------------------------------------------------------------

def _new_hope_titles(db):
    d = _disc(db)
    crud._apply_scan_tracks(d, parse_title_metadata(A_NEW_HOPE))
    db.commit()
    db.refresh(d)
    return d


def test_copy_all_is_kept_while_no_alternate_angle_is_selected(test_db):
    with test_db() as db:
        d = _new_hope_titles(db)
        assert angles.rip_set_for_selected_angles(d.titles) is None


def test_selecting_an_angle_copies_by_title_number(test_db):
    with test_db() as db:
        d = _new_hope_titles(db)
        for t in d.titles:
            if t.angle == 1:
                crud.set_title_type(t, "extra", source="user")
        french = next(t for t in d.titles if t.source_file == "00850.mpls" and t.angle == 3)
        crud.set_title_type(french, "movie", source="user")
        db.commit()
        db.refresh(d)
        rip_set = angles.rip_set_for_selected_angles(d.titles)
        kept = sorted(t.index for t in d.titles
                      if t.type != "ignore" and not t.subsumed_by_title_id)

    assert rip_set == kept
    assert 4 in rip_set and 2 in rip_set          # the selected angle and angle 1
    assert not {3, 5, 6, 7, 8, 9, 10} & set(rip_set)  # the angles left unselected


def test_the_worker_stores_the_per_title_list_on_the_job(test_db):
    from workers.tasks import _apply_selected_angles_to_rip_set

    with test_db() as db:
        d = _new_hope_titles(db)
        for t in d.titles:
            if t.angle == 1:
                crud.set_title_type(t, "extra", source="user")
        job = models.Job(id=str(uuid.uuid4()), disc_id=d.id, disc_num="1", mount_point="/dev/sr0",
                         job_status="running", rip_state="running")
        db.add(job)
        db.commit()
        log = logging.getLogger("test")

        assert _apply_selected_angles_to_rip_set(job, db, None, "copy", log) is None
        assert job.rip_set is None

        angle2 = next(t for t in d.titles if t.source_file == "00850.mpls" and t.angle == 2)
        crud.set_title_type(angle2, "movie", source="user")
        db.commit()
        db.refresh(job)
        chosen = _apply_selected_angles_to_rip_set(job, db, None, "copy", log)
        db.refresh(job)

        assert chosen and 3 in chosen and job.rip_set == chosen

        # Unselected again before a retry: back to "copy all".
        crud.set_title_type(angle2, "ignore", source="user")
        db.commit()
        db.refresh(job)
        assert _apply_selected_angles_to_rip_set(job, db, job.rip_set, "copy", log) is None
        db.refresh(job)
        assert job.rip_set is None

        # A backup, and a segment-reorder job's own list, are left alone.
        crud.set_title_type(angle2, "movie", source="user")
        db.commit()
        assert _apply_selected_angles_to_rip_set(job, db, [1], "backup", log) == [1]
        job.segment_reorder_state = {"stage": "rip_the_rest"}
        assert _apply_selected_angles_to_rip_set(job, db, [1], "copy", log) == [1]


def test_copy_all_expects_one_file_per_playlist_not_per_angle(test_db):
    """A New Hope's nine angles are one file. Expecting nine would fail every copy."""
    with test_db() as db:
        d = _new_hope_titles(db)
        job = SimpleNamespace(rip_set=None, segment_reorder_state=None)
        expected = angles.titles_expected_from_copy(d.titles, job)

        assert len([t for t in d.titles if t.source_file == "00850.mpls"]) == 9
        assert len(expected) == len(d.titles) - 8
        assert [t.angle for t in expected if t.source_file == "00850.mpls"] == [1]

        job = SimpleNamespace(rip_set=[0, 2, 4], segment_reorder_state=None)
        assert sorted(t.index for t in angles.titles_expected_from_copy(d.titles, job)) == [0, 2, 4]

        # A per-title list from the segment-reorder workflow keeps its old
        # expectations: everything except the angles it did not ask for.
        job = SimpleNamespace(rip_set=[0], segment_reorder_state={"stage": "rip_the_rest"})
        assert len(angles.titles_expected_from_copy(d.titles, job)) == len(d.titles) - 8


def test_the_rip_log_names_which_angle_each_title_is():
    from workers.tasks import RIP_TITLE_ADDED_RE, rip_added_line_angle

    angle = ('MSG:3308,16777216,3,"File 00850.mpls (angle 4) was added as title #5",'
             '"File %1 (angle %3) was added as title #%2","00850.mpls","5","4"')
    plain = ('MSG:3307,0,2,"File 00650.mpls was added as title #0",'
             '"File %1 was added as title #%2","00650.mpls","0"')
    assert RIP_TITLE_ADDED_RE.match(angle).groups() == ("00850.mpls", "5")
    assert rip_added_line_angle(angle) == 4
    assert rip_added_line_angle(plain) == 1


def test_angles_of_one_playlist_are_distinct_titles_to_the_rip(test_db):
    from workers.tasks import _build_title_id_maps

    with test_db() as db:
        d = _new_hope_titles(db)
        job = models.Job(id=str(uuid.uuid4()), disc_id=d.id, disc_num="1", mount_point="/dev/sr0",
                         job_status="running", rip_state="running")
        db.add(job)
        db.commit()
        db.refresh(job)
        maps = _build_title_id_maps(job, {})
        ids = {(t.source_file, t.angle): str(t.id) for t in d.titles}

    assert maps["source_angle_to_id"][("00850.mpls", 4)] == ids[("00850.mpls", 4)]
    assert maps["source_to_id"]["00850.mpls"] == ids[("00850.mpls", 1)]   # bare name = angle 1
    assert "00850.mpls" not in maps["ambiguous_source_files"]


def test_ignoring_one_angle_does_not_drop_the_angle_that_is_kept(test_db):
    from core.stage_validation import generate_expected_transfer_prep_output

    with test_db() as db:
        d = _new_hope_titles(db)
        angle1 = next(t for t in d.titles if t.source_file == "00850.mpls" and t.angle == 1)
        crud.set_title_type(angle1, "movie", source="user")
        job = models.Job(id=str(uuid.uuid4()), disc_id=d.id, disc_num="1", mount_point="/dev/sr0",
                         job_status="running", rip_state="completed",
                         post_paths={str(angle1.id): "A New Hope (1977)/A New Hope (1977).mkv"})
        db.add(job)
        db.commit()
        db.refresh(job)
        expected = generate_expected_transfer_prep_output(job, db)

        assert str(angle1.id) in expected["expected_files"]


# -- what the Titles step is given ----------------------------------------------

@pytest.fixture
def client(test_db):
    from fastapi.testclient import TestClient

    from api import database
    from api.main import app

    def override_get_db():
        session = test_db()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[database.get_db] = override_get_db
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.mark.integration
def test_every_title_payload_the_titles_step_reads_carries_the_angle(client, test_db):
    """The screen folds and badges angles from this field. The job's workflow
    payload once left it out, so nine angles showed as nine unexplained rows."""
    with test_db() as db:
        d = _new_hope_titles(db)
        job = models.Job(id=str(uuid.uuid4()), disc_id=d.id, disc_num="1", mount_point="/dev/sr0",
                         job_status="running", rip_state="completed", label_state="pending")
        db.add(job)
        db.commit()
        disc_id, job_id = d.id, job.id

    def feature_angles(titles):
        return sorted(t.get("angle") for t in titles if t.get("source_file") == "00850.mpls")

    want = list(range(1, 10))
    ctx = client.get(f"/jobs/{job_id}/workflow-context")
    assert ctx.status_code == 200, ctx.text
    assert feature_angles(ctx.json()["titles"]) == want

    listed = client.get(f"/discs/{disc_id}/titles", params={"limit": 100})
    assert listed.status_code == 200, listed.text
    assert feature_angles(listed.json()["items"]) == want

    disc_ctx = client.get(f"/discs/{disc_id}/workflow-context", params={"include": "label,job"})
    if disc_ctx.status_code == 200 and disc_ctx.json().get("titles"):
        assert feature_angles(disc_ctx.json()["titles"]) == want
