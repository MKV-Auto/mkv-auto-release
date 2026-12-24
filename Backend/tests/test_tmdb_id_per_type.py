"""TMDB numbers movies and TV shows separately (#959, mkv-auto-release#19).

movie/1891 is The Empire Strikes Back; tv/1891 is Rome. A stored title was
looked up by number alone, so a Rome disc was linked to the film and switched
from Series to Movie. Cases follow the reporter's patch, with thanks.
"""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from api import crud, models
from api.main import app

EMPIRE = {"name": "The Empire Strikes Back", "production_year": 1980, "tmdb_id": "1891", "tmdb_type": "movie"}
ROME = {"name": "Rome", "production_year": 2005, "tmdb_id": "1891", "tmdb_type": "tv"}


@pytest.fixture
def client(test_db, monkeypatch):
    from api import database
    from api import main as api_main

    monkeypatch.setattr(api_main, "_check_db_ready", lambda: (True, None))

    def override_get_db():
        session = test_db()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[database.get_db] = override_get_db
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture
def empire_id(test_db):
    with test_db() as db:
        movie = models.Movie(**EMPIRE)
        db.add(movie)
        db.commit()
        return movie.id


@pytest.fixture
def scrape(monkeypatch):
    """TMDB answers by type, as the real site does."""
    from core.tmdb_scraper import normalize_tmdb_type_for_scrape

    def fake(tmdb_id, tmdb_type=None, **hints):
        kind = normalize_tmdb_type_for_scrape(tmdb_type, **hints)
        return {**(ROME if kind == "tv" else EMPIRE), "cover_url": None}

    monkeypatch.setattr("api.routers.movies.fetch_tmdb_metadata_for_id", fake)
    monkeypatch.setattr("api.crud.fetch_tmdb_metadata_for_id", fake)


# -- the lookup itself ----------------------------------------------------------

def test_the_number_alone_does_not_name_a_title(test_db, empire_id):
    with test_db() as db:
        assert crud.find_movie_by_tmdb(db, "1891", "movie").id == empire_id
        assert crud.find_movie_by_tmdb(db, 1891, "tv") is None
        rome = models.Movie(**ROME)
        db.add(rome)
        db.commit()
        assert crud.find_movie_by_tmdb(db, "1891", "tv").id == rome.id
        assert crud.find_movie_by_tmdb(db, "1891", "series").id == rome.id
        assert crud.find_movie_by_tmdb(db, "1891", "movie").id == empire_id
        assert crud.find_movie_by_tmdb(db, "1891", "tv", exclude_movie_id=rome.id) is None


def test_a_row_without_a_type_answers_for_either_type(test_db):
    with test_db() as db:
        old = models.Movie(name="Rome", tmdb_id="1891")
        db.add(old)
        db.commit()
        assert crud.find_movie_by_tmdb(db, "1891", "tv").id == old.id
        assert crud.find_movie_by_tmdb(db, "1891", "movie").id == old.id
        # ...but an exact match wins over it.
        film = models.Movie(**EMPIRE)
        db.add(film)
        db.commit()
        assert crud.find_movie_by_tmdb(db, "1891", "movie").id == film.id
        assert crud.find_movie_by_tmdb(db, "1891", "tv").id == old.id


def test_a_caller_without_a_type_still_matches_by_number(test_db, empire_id):
    with test_db() as db:
        assert crud.find_movie_by_tmdb(db, "1891", None).id == empire_id
        assert crud.find_movie_by_tmdb(db, "1891", "  ").id == empire_id
        assert crud.find_movie_by_tmdb(db, None, "movie") is None
        assert crud.find_movie_by_tmdb(db, "7", "movie") is None


def test_both_titles_can_be_stored_but_not_one_twice(test_db, empire_id):
    with test_db() as db:
        db.add(models.Movie(**ROME))
        db.commit()
        db.add(models.Movie(**ROME))
        with pytest.raises(IntegrityError):
            db.commit()


# -- the Film step --------------------------------------------------------------

def test_pasting_a_series_url_does_not_return_the_movie(client, empire_id, scrape):
    resp = client.post("/movies/lookup", json={"tmdb_url": "https://www.themoviedb.org/tv/1891-rome"})
    assert resp.status_code == 200, resp.text
    assert (resp.json()["name"], resp.json()["tmdb_type"]) == ("Rome", "tv")

    resp = client.post("/movies/lookup", json={"tmdb_url": "https://www.themoviedb.org/movie/1891"})
    assert resp.status_code == 200, resp.text
    assert (resp.json()["name"], resp.json()["tmdb_type"]) == ("The Empire Strikes Back", "movie")


def test_lookup_of_an_untyped_row_reports_the_type_in_the_url(client, test_db, scrape):
    with test_db() as db:
        db.add(models.Movie(name="Rome (stored)", tmdb_id="1891"))
        db.commit()
    resp = client.post("/movies/lookup", json={"tmdb_url": "https://www.themoviedb.org/tv/1891-rome"})
    assert resp.status_code == 200, resp.text
    assert (resp.json()["name"], resp.json()["tmdb_type"]) == ("Rome (stored)", "tv")


def test_linking_a_series_to_a_disc_keeps_it_a_series(client, test_db, empire_id):
    with test_db() as db:
        disc_id = crud.persist_disc_scan_with_discdb(
            db, "hash-rome", {"info_title": "ROME_S1_DISC1", "disc_hash": "hash-rome"}
        ).id

    ids = []
    for _ in range(2):  # the second call reuses the row the first one made
        resp = client.post(f"/discs/{disc_id}/movies", json=ROME)
        assert resp.status_code == 200, resp.text
        assert resp.json()["movie"]["name"] == "Rome"
        ids.append(resp.json()["movie"]["id"])
    assert ids[0] == ids[1] != empire_id

    with test_db() as db:
        draft = db.get(models.Disc, disc_id).label_draft
        assert (draft["movie_id"], draft["group_type"]) == (ids[0], "series")
        assert db.query(models.Movie).count() == 2


def test_create_and_update_refuse_only_a_same_type_duplicate(client, empire_id):
    rome = client.post("/movies", json=ROME)
    assert rome.status_code == 200, rome.text
    assert client.post("/movies", json=ROME).status_code == 400
    assert client.post("/movies", json=EMPIRE).status_code == 400

    rome_id = rome.json()["id"]
    # Changing only the type would make it a second copy of the film.
    assert client.patch(f"/movies/{rome_id}", json={"tmdb_type": "movie"}).status_code == 400
    # An edit that leaves number and type alone is not a duplicate of itself.
    renamed = client.patch(f"/movies/{rome_id}", json={"name": "Rome (2005)", "tmdb_id": "1891"})
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["name"] == "Rome (2005)"


# -- TheDiscDB / label payloads ---------------------------------------------------

@pytest.mark.parametrize("hint", [{"tmdb_type": "tv"}, {"title_type": "Series"}, {"group_type": "series"}])
def test_a_discdb_series_does_not_reuse_the_movie(test_db, empire_id, scrape, hint):
    with test_db() as db:
        movie_id = crud._ensure_movie_from_discdb(db, {"tmdb_id": 1891, **hint})
        assert movie_id != empire_id
        stored = db.get(models.Movie, movie_id)
        assert (stored.name, stored.tmdb_type) == ("Rome", "tv")
        # Asking again finds the series, and makes no third row.
        assert crud._ensure_movie_from_discdb(db, {"tmdb_id": 1891, **hint}) == movie_id
        assert db.query(models.Movie).count() == 2


def test_a_series_created_without_a_scrape_still_stores_its_type(test_db, empire_id, monkeypatch):
    monkeypatch.setattr("api.crud.fetch_tmdb_metadata_for_id", lambda *a, **k: None)
    with test_db() as db:
        payload = {"tmdb_id": "1891", "group_type": "series", "movie_name": "Rome"}
        movie_id = crud._ensure_movie_from_discdb(db, payload)
        assert movie_id != empire_id
        assert db.get(models.Movie, movie_id).tmdb_type == "tv"


@pytest.mark.parametrize("hint", [{}, {"group_type": "movie"}])
def test_a_payload_that_names_no_type_reuses_the_only_match(test_db, hint):
    # group_type "movie" is the form's default, not evidence of a type.
    with test_db() as db:
        rome = models.Movie(**ROME)
        db.add(rome)
        db.commit()
        assert crud._ensure_movie_from_discdb(db, {"tmdb_id": "1891", **hint}) == rome.id
