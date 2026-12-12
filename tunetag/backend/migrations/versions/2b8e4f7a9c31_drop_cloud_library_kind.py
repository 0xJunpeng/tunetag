"""drop cloud library kind

Revision ID: 2b8e4f7a9c31
Revises: 7c3f9a1d5e02
Create Date: 2026-12-10 19:52:00

"""

from typing import Sequence, Union

from alembic import op

revision: str = "2b8e4f7a9c31"
down_revision: Union[str, Sequence[str], None] = "7c3f9a1d5e02"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("library") as batch_op:
        batch_op.drop_constraint("ck_library_kind", type_="check")
        batch_op.create_check_constraint("ck_library_kind", "kind IN ('local','webdav','alist')")


def downgrade() -> None:
    with op.batch_alter_table("library") as batch_op:
        batch_op.drop_constraint("ck_library_kind", type_="check")
        batch_op.create_check_constraint("ck_library_kind", "kind IN ('local','webdav','alist','cloud')")
