"""a download remembers when its progress last moved, and a wanted film or
episode when it was last looked for and what was found

Revision ID: a3d9e6b4c1f2
Revises: e5b8c2d17f40
Create Date: 2026-12-10 23:55:00.000000

"""
from alembic import op
import sqlalchemy as sa

revision = "a3d9e6b4c1f2"
down_revision = "e5b8c2d17f40"
branch_labels = None
depends_on = None


def upgrade():
    # a row in flight starts its clock at the upgrade: its first poll records
    # where it stands, and only a day without a move after that gives it up
    for table in ("video_downloads", "music_downloads"):
        op.add_column(table, sa.Column(
            "progress_at", sa.DateTime(timezone=True), server_default=sa.func.now(),
            nullable=False))
    op.add_column("music_downloads", sa.Column(
        "progress", sa.Float(), server_default="0", nullable=False))
    for table in ("movies", "episodes"):
        op.add_column(table, sa.Column("searched_at", sa.DateTime(timezone=True), nullable=True))
        op.add_column(table, sa.Column(
            "search_outcome", sa.Text(), server_default="", nullable=False))


def downgrade():
    for table in ("movies", "episodes"):
        op.drop_column(table, "search_outcome")
        op.drop_column(table, "searched_at")
    op.drop_column("music_downloads", "progress")
    for table in ("video_downloads", "music_downloads"):
        op.drop_column(table, "progress_at")
