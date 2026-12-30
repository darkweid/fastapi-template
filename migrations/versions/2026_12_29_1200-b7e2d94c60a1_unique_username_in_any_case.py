"""unique username in any case

Revision ID: b7e2d94c60a1
Revises: 8f3b62c4d917
Create Date: 2026-12-29 12:00:00.000000

"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "b7e2d94c60a1"
down_revision: str | Sequence[str] | None = "8f3b62c4d917"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_index("uq_users_username_not_deleted", table_name="users")
    op.create_index(
        "uq_users_username_not_deleted",
        "users",
        [sa.text("lower(username)")],
        unique=True,
        postgresql_where=sa.text("is_deleted = false"),
    )


def downgrade() -> None:
    op.drop_index("uq_users_username_not_deleted", table_name="users")
    op.create_index(
        "uq_users_username_not_deleted",
        "users",
        ["username"],
        unique=True,
        postgresql_where=sa.text("is_deleted = false"),
    )
