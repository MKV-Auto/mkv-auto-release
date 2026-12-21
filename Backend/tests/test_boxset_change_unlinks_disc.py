"""#943: "Change" on the Boxset step unlinks the disc; it never moves the release.

The client clears boxset_id but its form still names the boxset's release.
The autosave used to set release.boxset_id = None, editing a row every disc
on the release shares: prod lost a 19-disc Clone Wars release from its
boxset to one click, and the response still carried the old boxset, so the
card came back.
"""
from __future__ import annotations

import uuid

import pytest

from api import models


@pytest.fixture
def client():
    from fastapi.testclient import TestClient

    from api.main import app

    return TestClient(app)


@pytest.fixture
def boxset_release(test_db):
    """A boxset release shared by two discs, with a job on the first."""
    with test_db() as db:
        movie = models.Movie(id=str(uuid.uuid4()), name="Star Wars: The Clone Wars", tmdb_type="tv")
        box = models.Boxset(id=str(uuid.uuid4()), slug=f"box-{uuid.uuid4().hex[:6]}", name="Season 1-5")
        rel = models.Release(id=str(uuid.uuid4()), slug=f"rel-{uuid.uuid4().hex[:6]}", type="series",
                             name="Season 1-5", movie_id=movie.id, boxset_id=box.id)
        discs = [
            models.Disc(id=str(uuid.uuid4()), content_hash=f"cw-{uuid.uuid4().hex[:8]}", release_id=rel.id,
                        label_draft={"movie_id": movie.id, "release_id": rel.id, "boxset_id": box.id,
                                     "group_type": "series"})
            for _ in range(2)
        ]
        job = models.Job(id=str(uuid.uuid4()), disc_id=discs[0].id, disc_num="1", mount_point="/dev/sr0",
                         job_status="running", rip_state="completed", workflow_step="boxset")
        db.add_all([movie, box, rel, *discs, job])
        db.commit()
        return {"job": job.id, "disc": discs[0].id, "other": discs[1].id, "release": rel.id, "boxset": box.id}


def test_clearing_the_boxset_unlinks_only_this_disc(client, test_db, boxset_release):
    ids = boxset_release
    r = client.patch(f"/jobs/{ids['job']}/workflow-context", json={"labelForm": {"boxset_id": None}})
    assert r.status_code == 200, r.text

    with test_db() as db:
        rel = db.get(models.Release, ids["release"])
        assert rel is not None and rel.boxset_id == ids["boxset"], "the shared release stays in the boxset"
        assert db.get(models.Disc, ids["other"]).release_id == ids["release"], "the other disc is untouched"
        assert db.get(models.Disc, ids["disc"]).release_id is None

    form = r.json()["labelForm"]
    assert not form.get("boxset_id"), "the response must not bring the old boxset back"
    assert not form.get("release_id")


def test_choosing_another_boxset_does_not_move_the_release(client, test_db, boxset_release):
    ids = boxset_release
    with test_db() as db:
        other_box = models.Boxset(id=str(uuid.uuid4()), slug=f"box-{uuid.uuid4().hex[:6]}", name="Other")
        db.add(other_box)
        db.commit()
        other_box_id = other_box.id

    r = client.patch(f"/jobs/{ids['job']}/workflow-context", json={"labelForm": {"boxset_id": other_box_id}})
    assert r.status_code == 200, r.text
    with test_db() as db:
        assert db.get(models.Release, ids["release"]).boxset_id == ids["boxset"]
        assert db.get(models.Disc, ids["disc"]).release_id is None


def test_the_last_disc_leaving_deletes_the_empty_release(client, test_db, boxset_release):
    ids = boxset_release
    with test_db() as db:
        db.get(models.Disc, ids["other"]).release_id = None
        db.commit()
    r = client.patch(f"/jobs/{ids['job']}/workflow-context", json={"labelForm": {"boxset_id": None}})
    assert r.status_code == 200, r.text
    with test_db() as db:
        assert db.get(models.Release, ids["release"]) is None


def test_an_unchanged_boxset_keeps_the_link(client, test_db, boxset_release):
    """Every autosave carries boxset_id; the same value is not a change."""
    ids = boxset_release
    r = client.patch(f"/jobs/{ids['job']}/workflow-context",
                     json={"labelForm": {"boxset_id": ids["boxset"], "disc_name": "Disc 1"}})
    assert r.status_code == 200, r.text
    with test_db() as db:
        assert db.get(models.Disc, ids["disc"]).release_id == ids["release"]
    assert r.json()["labelForm"]["boxset_id"] == ids["boxset"]
