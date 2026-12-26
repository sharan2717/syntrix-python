"""Enable journals in each active workspace without changing historical entries."""

from alembic import op
import sqlalchemy as sa
from db import JournalImage

revision = "v2"
down_revision = "v1"


def upgrade():
    conn = op.get_bind()
    checks = sa.inspect(conn).get_check_constraints("trade_journal")
    for check in checks:
        if not all(part in check["sqltext"].lower() for part in ("workspace", "owner")):
            continue
        # SQLite batch reflection leaves out unnamed checks. Recreate the
        # positive amount check explicitly while copying all original rows.
        with op.batch_alter_table("trade_journal") as batch:
            if check["name"]:
                batch.drop_constraint(check["name"], type_="check")
            batch.create_check_constraint("ck_journal_positive", "volume>0 AND price>0")
    JournalImage.__table__.create(conn, checkfirst=True)


def downgrade():
    raise RuntimeError(
        "Restoring owner-only journals would exclude saved entries. Restore a pre-v2 backup instead."
    )
