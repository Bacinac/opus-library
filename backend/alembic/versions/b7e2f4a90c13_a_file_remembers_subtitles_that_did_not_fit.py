"""a video file remembers the subtitles that were downloaded for it and fitted another cut

Revision ID: b7e2f4a90c13
Revises: a3d9e6b4c1f2
Create Date: 2026-12-18 09:55:00.000000

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "b7e2f4a90c13"
down_revision = "a3d9e6b4c1f2"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("video_files", sa.Column("subtitles_refused", postgresql.JSONB(),
                                           server_default="[]", nullable=False))


def downgrade():
    op.drop_column("video_files", "subtitles_refused")
