"""a post buried over a stranger's folder returns

Revision ID: d7a3c19e5b40
Revises: c41d8e7a2f56
Create Date: 2026-12-22 14:20:00.000000

"""
import re

from alembic import op
import sqlalchemy as sa

revision = "d7a3c19e5b40"
down_revision = "c41d8e7a2f56"
branch_labels = None
depends_on = None

_MISSING = re.compile(r"^import failed: \[Errno 2\] No such file or directory: '([^']+)'")


def _name(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower()).removeprefix("unpack")


def strayed(release_title: str, detail: str) -> bool:
    """A release that landed as a bare file was imported by reading the whole
    category folder, and fell over when another job's folder vanished under it:
    the path that went missing names no part of this release. A path that does
    is this release's own and stays buried. A short folder name (`tv`) says
    nothing either way and is never taken for the release's."""
    match = _MISSING.match(detail or "")
    title = _name(release_title or "")
    if not match or not title:
        return False
    return not any(len(part) >= 10 and (part.startswith(title) or title.startswith(part))
                   for part in map(_name, match.group(1).split("/")))


def upgrade():
    bind = op.get_bind()
    posts = sa.table("dead_posts", sa.column("guid"), sa.column("release_title"),
                     sa.column("detail"))
    rows = bind.execute(sa.select(posts.c.guid, posts.c.release_title, posts.c.detail)
                        .where(posts.c.detail.like("import failed: [Errno 2]%"))).all()
    guids = [guid for guid, title, detail in rows if strayed(title, detail)]
    if guids:
        bind.execute(posts.delete().where(posts.c.guid.in_(guids)))


def downgrade():
    pass
