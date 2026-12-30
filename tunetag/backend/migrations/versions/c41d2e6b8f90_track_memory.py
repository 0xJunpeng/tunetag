"""track memory and memory hit

Revision ID: c41d2e6b8f90
Revises: 2b8e4f7a9c31
Create Date: 2026-12-30 20:20:00

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "c41d2e6b8f90"
down_revision: Union[str, Sequence[str], None] = "2b8e4f7a9c31"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "track_memory",
        sa.Column("key", sa.String(96), primary_key=True),
        sa.Column("audio_hash", sa.String(64), nullable=True),
        sa.Column("library_key", sa.String(64), nullable=False),
        sa.Column("library_name", sa.String(200), nullable=False),
        sa.Column("library_kind", sa.String(16), nullable=False),
        sa.Column("rel_path", sa.Text, nullable=False),
        sa.Column("filename", sa.Text, nullable=False),
        sa.Column("size", sa.Integer, nullable=True),
        sa.Column("status", sa.String(12), nullable=False, server_default="new"),
        sa.Column("confidence", sa.Float, nullable=True),
        sa.Column("tags_json", sa.Text, nullable=False, server_default="{}"),
        sa.Column("candidates_json", sa.Text, nullable=False, server_default="[]"),
        sa.Column("scraped_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("applied_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("hits", sa.Integer, nullable=False, server_default="0"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("idx_memory_library", "track_memory", ["library_key"])
    op.create_index("idx_memory_hash", "track_memory", ["audio_hash"])

    op.create_table(
        "memory_hit",
        sa.Column("track_id", sa.Integer, sa.ForeignKey("track.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("memory_key", sa.String(96), nullable=False),
        sa.Column("library_key", sa.String(64), nullable=False),
        sa.Column("applied_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("restored_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("idx_memory_hit_library", "memory_hit", ["library_key"])


def downgrade() -> None:
    op.drop_index("idx_memory_hit_library", table_name="memory_hit")
    op.drop_table("memory_hit")
    op.drop_index("idx_memory_hash", table_name="track_memory")
    op.drop_index("idx_memory_library", table_name="track_memory")
    op.drop_table("track_memory")
