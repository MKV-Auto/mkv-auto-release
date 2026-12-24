"""movies.tmdb_id is unique per tmdb_type, not on its own (#959, mkv-auto-release#19).

TMDB numbers movies and TV shows separately: movie/1891 is The Empire Strikes
Back, tv/1891 is Rome. With ``tmdb_id`` unique alone the two could not both be
stored, and a Rome disc was linked to the film.

No data changes. Every pair of rows that satisfied the old rule satisfies the
new one, so the swap cannot fail on existing rows.

Rows with no ``tmdb_type``: Postgres treats NULLs as distinct in a unique key,
so the database no longer stops two untyped rows with one number. The
application does: every lookup goes through ``crud.find_movie_by_tmdb``, where
an untyped row answers for either type.

Revision id, parent and resulting schema match the migration in the reporter's
fork, which already ran on their database. Their database is therefore at this
revision when it meets this code, and only later migrations run. That is why
this revision sits *before* the angle migration (202612210000) despite its
later date, and why upgrade() tolerates the new constraint already existing.

Downgrade restores the old rule. It fails, changing nothing, if a movie and a
show that share a number have been stored since: the old rule cannot hold
both, and deleting one is not a migration's call.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "202612230000"
down_revision: str | None = "202610200001"
branch_labels = None
depends_on = None

NEW_NAME = "uq_movies_tmdb_id_type"
OLD_NAME = "films_tmdb_id_key"  # named when the table was still "films"


def _unique_constraints() -> list[dict]:
    return sa.inspect(op.get_bind()).get_unique_constraints("movies")


def upgrade() -> None:
    constraints = _unique_constraints()
    # Look the old constraint up by its columns, not its name: a database
    # built another way may have named it differently.
    for constraint in constraints:
        if constraint["column_names"] == ["tmdb_id"]:
            op.drop_constraint(constraint["name"], "movies", type_="unique")
    if not any(c["name"] == NEW_NAME for c in constraints):
        op.create_unique_constraint(NEW_NAME, "movies", ["tmdb_id", "tmdb_type"])


def downgrade() -> None:
    shared = op.get_bind().execute(
        sa.text(
            "SELECT tmdb_id FROM movies WHERE tmdb_id IS NOT NULL "
            "GROUP BY tmdb_id HAVING COUNT(*) > 1 ORDER BY tmdb_id LIMIT 5"
        )
    ).scalars().all()
    if shared:
        raise RuntimeError(
            "Cannot restore the one-title-per-TMDB-number rule: more than one "
            f"title is stored for TMDB number(s) {', '.join(shared)}. Remove or "
            "merge them first; nothing was changed."
        )
    op.drop_constraint(NEW_NAME, "movies", type_="unique")
    op.create_unique_constraint(OLD_NAME, "movies", ["tmdb_id"])
