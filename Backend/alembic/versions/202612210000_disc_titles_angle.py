"""Every angle of a multi-angle playlist is its own title (#904, mkv-auto-release#16).

MakeMKV lists each angle of a playlist as a separate title with the same
playlist file. One row per (disc_id, source_file) could hold only one of them,
so a Star Trek disc's "Original Effects" angles had nowhere to live.

Expand-only on upgrade:
  * ``disc_titles.angle`` — 1 for every existing row. That is right for the
    rows that exist: the file an all-mode copy wrote for a multi-angle playlist
    is angle 1. A rescan corrects each row's MakeMKV index and adds the rest.
  * the unique key widens from (disc_id, source_file) to
    (disc_id, source_file, angle). Every pair that was unique stays unique
    with a constant third column, so the swap cannot fail on existing rows.

NOT NULL with a server default rather than nullable: Postgres treats NULLs as
distinct in a unique key, which would silently stop enforcing one row per
single-angle title.

Downgrade is lossy by design: the old key cannot hold two angles of one
playlist, so the alternate-angle rows (and their stream rows) are deleted
before it is restored. Angle 1 rows, and every label on them, survive.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "202612210000"
# Its parent is dated later on purpose: 202612230000 keeps the revision id of a
# migration a reporter's fork already ran, so it has to come first (#959).
down_revision: str | None = "202612230000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "disc_titles",
        sa.Column("angle", sa.SmallInteger(), nullable=False, server_default="1"),
    )
    op.drop_constraint("uq_disc_titles_disc_sourcefile", "disc_titles", type_="unique")
    op.create_unique_constraint(
        "uq_disc_titles_disc_sourcefile_angle",
        "disc_titles",
        ["disc_id", "source_file", "angle"],
    )


def downgrade() -> None:
    # Lossy: alternate-angle rows cannot exist under (disc_id, source_file).
    bind = op.get_bind()
    bind.execute(
        sa.text(
            "UPDATE disc_titles SET subsumed_by_title_id = NULL WHERE subsumed_by_title_id IN "
            "(SELECT id FROM disc_titles WHERE angle > 1)"
        )
    )
    bind.execute(
        sa.text(
            "DELETE FROM title_streams WHERE title_id IN "
            "(SELECT id FROM disc_titles WHERE angle > 1)"
        )
    )
    bind.execute(sa.text("DELETE FROM disc_titles WHERE angle > 1"))
    op.drop_constraint("uq_disc_titles_disc_sourcefile_angle", "disc_titles", type_="unique")
    op.create_unique_constraint(
        "uq_disc_titles_disc_sourcefile",
        "disc_titles",
        ["disc_id", "source_file"],
    )
    op.drop_column("disc_titles", "angle")
