"""store event object type as text

Revision ID: c4a9e1f7b352
Revises: b7e2d94c60a1
Create Date: 2026-12-30 12:00:00.000000

"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "c4a9e1f7b352"
down_revision: str | Sequence[str] | None = "b7e2d94c60a1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # The enum held the member names (USER); the column holds the values (user).
    op.alter_column(
        "event_logs",
        "object_type",
        type_=sa.String(length=64),
        existing_nullable=True,
        postgresql_using="lower(object_type::text)",
    )
    op.execute("DROP TYPE objecttype")


def downgrade() -> None:
    # Fails on a row of any other type: delete those rows first, or add their types here.
    op.execute("CREATE TYPE objecttype AS ENUM ('USER', 'NOTE')")
    op.alter_column(
        "event_logs",
        "object_type",
        type_=postgresql.ENUM("USER", "NOTE", name="objecttype", create_type=False),
        existing_nullable=True,
        postgresql_using="upper(object_type)::objecttype",
    )
