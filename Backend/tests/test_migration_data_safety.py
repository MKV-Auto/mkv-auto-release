"""Migration data-safety gate (#709).

Two guards against a migration that would lose or mangle user data on the
unattended startup `alembic upgrade head`:

1. **Reversibility coverage** (static, no DB): every migration must have a real
   `downgrade()` — or be a merge migration, or carry an explicit
   `# irreversible:` justification. A migration with no way back is a data-loss
   trap waiting to happen.

2. **Row-preservation round-trip** (real Postgres): seed a Disc→Job chain at
   head, then reverse and re-apply the newest migration (`downgrade -1` →
   `upgrade head`). The seeded rows must still exist. This catches a newest
   migration whose down/up path deletes or recreates existing rows.

Test 2 needs a PostgreSQL server (Alembic here uses PG-only DDL). It creates and
drops its own throwaway database and skips cleanly when no server is reachable.
"""
import os
import re
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

BACKEND_DIR = Path(__file__).resolve().parents[1]
VERSIONS_DIR = BACKEND_DIR / "alembic" / "versions"


# ── 1. Reversibility coverage (static) ──────────────────────────────────────

def _downgrade_body(src: str) -> str:
    """Return the code body of downgrade(), sans comments/docstring/pass."""
    m = re.search(r"def downgrade\([^)]*\)[^:]*:\n(.*?)(?=\ndef |\Z)", src, re.DOTALL)
    if not m:
        return ""
    body = m.group(1)
    body = re.sub(r'"""[\s\S]*?"""', "", body)   # docstrings
    body = re.sub(r"'''[\s\S]*?'''", "", body)
    lines = []
    for ln in body.splitlines():
        s = ln.strip()
        if not s or s.startswith("#") or s == "pass":
            continue
        lines.append(s)
    return "\n".join(lines)


def _is_merge(src: str) -> bool:
    # Merge migrations legitimately have an empty downgrade; they carry a tuple
    # down_revision (or say so in the message).
    return bool(re.search(r"down_revision\s*=\s*\(", src)) or "merge" in src.lower()[:600]


@pytest.mark.parametrize(
    "path",
    sorted(VERSIONS_DIR.glob("*.py")),
    ids=lambda p: p.name,
)
def test_every_migration_is_reversible_or_declared_irreversible(path: Path):
    src = path.read_text(encoding="utf-8")
    if "def downgrade" not in src:
        pytest.fail(f"{path.name}: no downgrade() at all")
    if _is_merge(src) or "# irreversible:" in src:
        return  # allowed: merge, or explicitly justified as irreversible
    assert _downgrade_body(src), (
        f"{path.name}: downgrade() is empty (just pass/comments). Implement a real "
        f"reversal, or if it genuinely cannot be reversed add a comment "
        f"'# irreversible: <reason>' so the choice is deliberate and reviewed."
    )


# ── 2. Row-preservation round-trip (real Postgres) ──────────────────────────

def _base_url() -> str:
    url = os.getenv("DATABASE_URL")
    if url:
        return url
    from api import database  # app default when DATABASE_URL is unset
    return database.DATABASE_URL


def _alembic_cfg():
    from alembic.config import Config
    return Config(str(BACKEND_DIR / "alembic.ini"))


@pytest.fixture()
def throwaway_db():
    """Create an isolated database for the migration cycle; drop it after.

    Skips if no PostgreSQL server is reachable (e.g. a unit-only environment)."""
    base = make_url(_base_url())
    if not base.get_backend_name().startswith("postgresql"):
        pytest.skip("migration round-trip requires PostgreSQL")
    admin_url = base.set(database="postgres")
    dbname = f"mig_safety_{uuid.uuid4().hex[:12]}"
    try:
        admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
        conn = admin.connect()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"no PostgreSQL server reachable: {exc}")
    try:
        conn.execute(text(f'CREATE DATABASE "{dbname}"'))
    finally:
        conn.close()
    # render_as_string(hide_password=False): str(URL) masks the password as
    # "***" in SQLAlchemy 2.0, which would reach alembic/psycopg2 verbatim.
    temp_url = base.set(database=dbname).render_as_string(hide_password=False)
    try:
        yield temp_url
    finally:
        with create_engine(admin_url, isolation_level="AUTOCOMMIT").connect() as c:
            # Terminate stragglers, then drop.
            c.execute(text(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = :d AND pid <> pg_backend_pid()"
            ), {"d": dbname})
            c.execute(text(f'DROP DATABASE IF EXISTS "{dbname}"'))


def test_newest_migration_preserves_existing_rows(throwaway_db, monkeypatch):
    from alembic import command

    temp_url = throwaway_db
    # alembic/env.py reads DATABASE_URL first — point the whole cycle at the temp DB.
    monkeypatch.setenv("DATABASE_URL", temp_url)
    cfg = _alembic_cfg()

    command.upgrade(cfg, "head")

    # Seed a realistic Disc -> Job chain via the ORM (applies model defaults).
    from api import models
    from sqlalchemy.orm import sessionmaker

    eng = create_engine(temp_url)
    Session = sessionmaker(bind=eng)
    s = Session()
    try:
        disc = models.Disc(content_hash=f"safety-{uuid.uuid4().hex}")
        s.add(disc)
        s.flush()
        job = models.Job(disc_id=disc.id, disc_num="1", mount_point="/dev/sr-test")
        s.add(job)
        s.commit()
        disc_id, job_id = disc.id, job.id
    finally:
        s.close()

    # Reverse and re-apply the NEWEST migration — the one that changes between
    # releases and would run on a populated user DB.
    command.downgrade(cfg, "-1")
    command.upgrade(cfg, "head")

    # Rows must survive (assert by id via raw SQL — robust to column changes).
    with eng.connect() as c:
        discs = c.execute(text("SELECT count(*) FROM discs WHERE id = :i"), {"i": disc_id}).scalar()
        jobs = c.execute(text("SELECT count(*) FROM jobs WHERE id = :i"), {"i": job_id}).scalar()
    assert discs == 1, "newest migration's down/up dropped the seeded disc row"
    assert jobs == 1, "newest migration's down/up dropped the seeded job row"
    eng.dispose()


def test_angle_migration_keeps_every_title_and_its_label(throwaway_db, monkeypatch):
    """202612210000 (#904): every existing title becomes angle 1 with its label
    intact, a second angle of the same playlist can then be stored, and the
    (declared lossy) downgrade removes only the alternate-angle rows."""
    from alembic import command
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy.orm import sessionmaker

    from api import models

    monkeypatch.setenv("DATABASE_URL", throwaway_db)
    cfg = _alembic_cfg()
    command.upgrade(cfg, "202612210000")

    eng = create_engine(throwaway_db)
    Session = sessionmaker(bind=eng)
    with Session() as s:
        disc = models.Disc(content_hash=f"angle-{uuid.uuid4().hex}")
        s.add(disc)
        s.flush()
        feature = models.DiscTitle(disc_id=disc.id, source_file="00850.mpls", index=2,
                                   title="A New Hope", type="movie")
        alternate = models.DiscTitle(disc_id=disc.id, source_file="00850.mpls", index=3,
                                     angle=2, type="ignore")
        other = models.DiscTitle(disc_id=disc.id, source_file="00650.mpls", index=0, title="Extra")
        s.add_all([feature, alternate, other])
        s.flush()
        s.add(models.TitleStream(disc_id=disc.id, title_id=alternate.id, stream_index=0))
        s.commit()
        disc_id, feature_id, alternate_id, other_id = disc.id, feature.id, alternate.id, other.id

    # One row per (playlist, angle) is still enforced.
    with Session() as s:
        s.add(models.DiscTitle(disc_id=disc_id, source_file="00850.mpls", index=9))
        with pytest.raises(IntegrityError):
            s.commit()

    command.downgrade(cfg, "-1")
    with eng.connect() as c:
        rows = dict(c.execute(text("SELECT id, title FROM disc_titles WHERE disc_id = :d"),
                              {"d": disc_id}).all())
    assert rows == {feature_id: "A New Hope", other_id: "Extra"}, "downgrade must drop only the alternate angle"

    command.upgrade(cfg, "head")
    with eng.connect() as c:
        rows = c.execute(text("SELECT id, title, angle FROM disc_titles WHERE disc_id = :d ORDER BY title"),
                         {"d": disc_id}).all()
    assert [tuple(r) for r in rows] == [(feature_id, "A New Hope", 1), (other_id, "Extra", 1)]
    assert alternate_id not in {r[0] for r in rows}
    eng.dispose()


def _movie_rows(conn):
    return [tuple(r) for r in conn.execute(
        text("SELECT name, tmdb_id, tmdb_type FROM movies ORDER BY name")
    ).all()]


def _movie_unique_keys(conn):
    return sorted(
        (r[0], r[1]) for r in conn.execute(text(
            "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conrelid = 'movies'::regclass AND contype = 'u'"
        )).all()
    )


def test_tmdb_per_type_migration_keeps_every_title(throwaway_db, monkeypatch):
    """202612230000 (#959): existing titles are untouched, a movie and a show
    with one TMDB number can both be stored afterwards, and the downgrade
    refuses (changing nothing) rather than choose which of them to lose."""
    from alembic import command
    from sqlalchemy.exc import IntegrityError

    monkeypatch.setenv("DATABASE_URL", throwaway_db)
    cfg = _alembic_cfg()
    command.upgrade(cfg, "202610200001")

    eng = create_engine(throwaway_db)
    insert = text("INSERT INTO movies (id, name, tmdb_id, tmdb_type) VALUES (:i, :n, :t, :k)")

    def add(name, tmdb_id, kind):
        with eng.begin() as c:
            c.execute(insert, {"i": str(uuid.uuid4()), "n": name, "t": tmdb_id, "k": kind})

    add("The Empire Strikes Back", "1891", "movie")
    add("Untyped", "42", None)
    add("No number", None, "movie")
    with pytest.raises(IntegrityError):  # the old rule: one title per number
        add("Rome", "1891", "tv")
    with eng.connect() as c:
        before = _movie_rows(c)

    command.upgrade(cfg, "202612230000")
    with eng.connect() as c:
        assert _movie_rows(c) == before
        assert _movie_unique_keys(c) == [("uq_movies_tmdb_id_type", "UNIQUE (tmdb_id, tmdb_type)")]

    # Round trip with nothing shared: the old rule comes back under its old name.
    command.downgrade(cfg, "-1")
    with eng.connect() as c:
        assert _movie_rows(c) == before
        assert _movie_unique_keys(c) == [("films_tmdb_id_key", "UNIQUE (tmdb_id)")]
    command.upgrade(cfg, "202612230000")

    add("Rome", "1891", "tv")
    add("No number either", None, "movie")
    with pytest.raises(IntegrityError):
        add("Rome again", "1891", "tv")
    with eng.connect() as c:
        both = _movie_rows(c)
    assert len(both) == len(before) + 2

    with pytest.raises(Exception, match="1891"):
        command.downgrade(cfg, "-1")
    with eng.connect() as c:
        assert _movie_rows(c) == both, "a refused downgrade must leave every title"
        assert _movie_unique_keys(c) == [("uq_movies_tmdb_id_type", "UNIQUE (tmdb_id, tmdb_type)")]

    command.upgrade(cfg, "head")
    with eng.connect() as c:
        assert _movie_rows(c) == both
    eng.dispose()


def test_tmdb_per_type_migration_accepts_a_database_that_already_has_the_rule(throwaway_db, monkeypatch):
    """A reporter's fork ran a migration with this revision id before we wrote
    ours. Two shapes must upgrade cleanly: a database stamped at this revision
    (only later migrations run), and one that has the new constraint but not
    the stamp (upgrade() must not try to create it twice)."""
    from alembic import command

    monkeypatch.setenv("DATABASE_URL", throwaway_db)
    cfg = _alembic_cfg()
    command.upgrade(cfg, "202610200001")
    eng = create_engine(throwaway_db)
    with eng.begin() as c:
        c.execute(text("ALTER TABLE movies DROP CONSTRAINT films_tmdb_id_key"))
        c.execute(text("ALTER TABLE movies ADD CONSTRAINT uq_movies_tmdb_id_type UNIQUE (tmdb_id, tmdb_type)"))
        c.execute(text("INSERT INTO movies (id, name, tmdb_id, tmdb_type) VALUES "
                       "('m1', 'The Empire Strikes Back', '1891', 'movie'), ('m2', 'Rome', '1891', 'tv')"))

    command.upgrade(cfg, "202612230000")  # constraint present, stamp absent
    with eng.connect() as c:
        assert _movie_unique_keys(c) == [("uq_movies_tmdb_id_type", "UNIQUE (tmdb_id, tmdb_type)")]

    command.upgrade(cfg, "head")  # stamped at this revision: the fork's state
    with eng.connect() as c:
        assert len(_movie_rows(c)) == 2
        assert c.execute(text("SELECT COUNT(*) FROM information_schema.columns "
                              "WHERE table_name = 'disc_titles' AND column_name = 'angle'")).scalar() == 1
    eng.dispose()
