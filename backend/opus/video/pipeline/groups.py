"""Which release groups put subtitles inside their files, learned from the files
on the shelf.

A release name says nothing of its tracks, and an NZB lists files, not what is
in them. The group that made it does: of 61 files from one HDTV capture group
3 carried an English track, of 42 from one WEB group 41 did. So what the
library already took from a group is the forecast for its next release, and a
group whose files came without subtitles goes down the list as soon as one of
them has been read. A file that gave way to another still counts: forgetting
it with the file made its group a stranger again, judged by its source, and
taken back the next day."""

import re
from collections import defaultdict

from sqlalchemy import exists, select

from opus.models import ReplacedRelease, Subtitle, VideoFile
from opus.video.channels.base import Candidate

_GROUP = re.compile(r"-([A-Za-z0-9]+)\W*$")

# What decides for a group the library has taken nothing from: copies of a
# stream or a disc keep its tracks (95–100 % of ours), captures of a broadcast
# have none (10 %).
_CARRYING_SOURCES = {"web", "blu-ray", "ultra hd blu-ray"}
_BARE_SOURCES = {"hdtv", "tv", "digital tv", "satellite", "analog hdtv", "ultra hdtv"}

CARRIES = 0.75
LACKS = 0.25


def of(title: str) -> str:
    match = _GROUP.search(title or "")
    return match.group(1).lower() if match else ""


async def record(session, langs: list[str]) -> dict[str, bool]:
    """Group → whether its files carry a subtitle in one of `langs` inside.
    A group whose files went both ways is left out, and so judged by source."""
    inside = exists().where(Subtitle.file_id == VideoFile.id, Subtitle.source == "embedded",
                            Subtitle.lang.in_(langs))
    rows = list(await session.execute(
        select(VideoFile.release_title, inside).where(VideoFile.release_title != "")))
    gone = await session.execute(
        select(ReplacedRelease.release_title, ReplacedRelease.embedded_langs).where(
            ReplacedRelease.release_title != "", ReplacedRelease.embedded_langs.is_not(None)))
    rows += [(title, bool(set(held) & set(langs))) for title, held in gone]
    tally: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for title, carried in rows:
        if group := of(title):
            tally[group][0] += 1
            tally[group][1] += bool(carried)
    verdict = {}
    for group, (files, carried) in tally.items():
        if carried / files >= CARRIES:
            verdict[group] = True
        elif carried / files <= LACKS:
            verdict[group] = False
    return verdict


def expects(c: Candidate, known: dict[str, bool]) -> bool | None:
    group = of(c.title)
    if group in known:
        return known[group]
    source = c.parsed.get("source") or ""
    sources = {str(s).strip().lower() for s in (source if isinstance(source, list) else [source])}
    if sources & _CARRYING_SOURCES:
        return True
    if sources & _BARE_SOURCES:
        return False
    return None
