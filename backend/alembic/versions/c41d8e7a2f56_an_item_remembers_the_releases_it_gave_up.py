"""an item remembers the releases it gave up

Revision ID: c41d8e7a2f56
Revises: b7e2f4a90c13
Create Date: 2026-12-22 12:40:00.000000

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "c41d8e7a2f56"
down_revision = "b7e2f4a90c13"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "replaced_releases",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("movie_id", sa.Integer(), nullable=True),
        sa.Column("episode_id", sa.Integer(), nullable=True),
        sa.Column("release_guid", sa.String(), server_default="", nullable=False),
        sa.Column("release_title", sa.String(), server_default="", nullable=False),
        sa.Column("embedded_langs", postgresql.JSONB(), nullable=True),
        sa.Column("replaced_at", sa.DateTime(timezone=True), server_default=sa.text("now()"),
                  nullable=False),
        sa.ForeignKeyConstraint(["episode_id"], ["episodes.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["movie_id"], ["movies.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_replaced_releases_episode_id"), "replaced_releases", ["episode_id"])
    op.create_index(op.f("ix_replaced_releases_movie_id"), "replaced_releases", ["movie_id"])
    # a release a download brought in that is no longer what the item holds
    # gave way to another; what was inside its file is gone with it
    op.execute("""
        INSERT INTO replaced_releases (movie_id, episode_id, release_guid, release_title, replaced_at)
        SELECT DISTINCT ON (d.movie_id, d.episode_id, d.release_title)
               d.movie_id, d.episode_id, d.release_guid, d.release_title, d.updated_at
        FROM video_downloads d
        WHERE d.state IN ('imported', 'waiting_subtitles') AND d.kind IN ('movie', 'episode')
          AND d.release_title <> ''
          AND EXISTS (SELECT 1 FROM video_files f
                      WHERE f.episode_id = d.episode_id OR f.movie_id = d.movie_id)
          AND NOT EXISTS (SELECT 1 FROM video_files f
                          WHERE (f.episode_id = d.episode_id OR f.movie_id = d.movie_id)
                            AND ((d.release_guid <> '' AND f.release_guid = d.release_guid)
                                 OR f.release_title = d.release_title))
        ORDER BY d.movie_id, d.episode_id, d.release_title, d.updated_at DESC
    """)
    # only the newest download of a file still waits for its subtitles
    op.execute("""
        UPDATE video_downloads d
        SET state = 'imported', detail = 'replaced by ' || newest.release_title
        FROM (SELECT DISTINCT ON (job_ref->>'file_id') id, job_ref->>'file_id' AS file_id, release_title
              FROM video_downloads
              WHERE state = 'waiting_subtitles' AND job_ref ? 'file_id'
              ORDER BY job_ref->>'file_id', id DESC) newest
        WHERE d.state = 'waiting_subtitles' AND d.job_ref->>'file_id' = newest.file_id
          AND d.id <> newest.id
    """)


def downgrade():
    op.drop_index(op.f("ix_replaced_releases_movie_id"), table_name="replaced_releases")
    op.drop_index(op.f("ix_replaced_releases_episode_id"), table_name="replaced_releases")
    op.drop_table("replaced_releases")
