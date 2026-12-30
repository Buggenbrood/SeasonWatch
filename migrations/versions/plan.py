"""Preserve insertion order independently of air dates and wall-clock precision."""

from alembic import op

revision = "002"
down_revision = "001"


def upgrade():
    op.execute("""CREATE TABLE watchlist (
        id INTEGER PRIMARY KEY,
        s INTEGER NOT NULL UNIQUE REFERENCES series(id) ON DELETE CASCADE
    )""")
    op.execute("""CREATE TABLE plan_priority (
        id INTEGER PRIMARY KEY,
        k INTEGER NOT NULL UNIQUE REFERENCES seasons(id) ON DELETE CASCADE
    )""")
    op.execute("""INSERT INTO watchlist(s)
        SELECT id FROM series WHERE status='Merkliste' ORDER BY id""")


def downgrade():
    op.drop_table("plan_priority")
    op.drop_table("watchlist")
