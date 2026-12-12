"""library kinds: alist + cloud

Revision ID: 7c3f9a1d5e02
Revises: d51a6ca6df8f
Create Date: 2026-12-09 18:25:00

"""

from typing import Sequence, Union

from alembic import op

revision: str = "7c3f9a1d5e02"
down_revision: Union[str, Sequence[str], None] = "d51a6ca6df8f"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("library") as batch_op:
        batch_op.drop_constraint("ck_library_kind", type_="check")
        batch_op.create_check_constraint(
            "ck_library_kind", "kind IN ('local','webdav','alist','cloud')"
        )


def downgrade() -> None:
    with op.batch_alter_table("library") as batch_op:
        batch_op.drop_constraint("ck_library_kind", type_="check")
        batch_op.create_check_constraint("ck_library_kind", "kind IN ('local','webdav')")
