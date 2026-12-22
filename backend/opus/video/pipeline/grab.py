"""Starting a download, and taking the next release down the list when one
fails."""

import asyncio
import logging

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from opus import destination
from opus.acquire import AcquireError, ReleaseUnreachable
from opus.db import SessionLocal
from opus.video.channels.base import Candidate, Channel
from opus.video.channels.qbittorrent import QbittorrentChannel
from opus.video.channels.sabnzbd import SabnzbdChannel
from opus.video.channels.ytdlp import YtdlpChannel
from opus.models import (DeadPost, Episode, Movie, ReplacedRelease, VideoDownload, VideoFile,
                         WebVideo)
from opus.settings_store import RuntimeConfig, current_runtime
from opus.video.pipeline import items, naming, score, search

log = logging.getLogger("opus.video.pipeline")


WEB_VIDEO_NAMESPACE = "video"


def make_channel(name: str, config: RuntimeConfig) -> Channel:
    return {"sabnzbd": SabnzbdChannel, "qbittorrent": QbittorrentChannel,
            "ytdlp": YtdlpChannel}[name](config)


async def rejected_posts(session, *, episode_id: int | None = None,
                         movie_id: int | None = None) -> set[str]:
    """The posts not to take for this item, by the indexer's own name for each:
    those that failed, the one on its way, and the one the file on the shelf
    came down in. A post missing articles does not fill itself back in; a
    re-post is a different upload under the same title, and a title is no
    reason to refuse it. A release the item already held and gave up for
    another is refused by its title as well: a re-post of it is the same
    files, and taking it back is how two releases of one episode once took
    turns on the shelf every day for a week."""
    said = await standings(session, episode_id=episode_id, movie_id=movie_id)
    return set(said) | await replaced_posts(session, episode_id=episode_id, movie_id=movie_id)


async def replaced_posts(session, *, episode_id: int | None = None,
                         movie_id: int | None = None) -> set[str]:
    item = episode_id if episode_id is not None else movie_id
    result = await session.execute(
        select(ReplacedRelease.release_guid, ReplacedRelease.release_title).where(
            (ReplacedRelease.episode_id if episode_id is not None else ReplacedRelease.movie_id)
            == item))
    return {name for row in result for name in row if name}


async def standings(session, *, episode_id: int | None = None,
                    movie_id: int | None = None) -> dict[str, str]:
    """What became of each post already taken for this item: "held", "coming"
    or "failed"."""
    item = episode_id if episode_id is not None else movie_id
    dead = await session.scalars(select(DeadPost.guid))
    coming = await session.scalars(
        select(VideoDownload.release_guid).where(
            (VideoDownload.episode_id if episode_id is not None else VideoDownload.movie_id) == item,
            VideoDownload.state.in_(items.ACTIVE_STATES),
            VideoDownload.release_guid != ""))
    held = await held_posts(session, episode_id=episode_id, movie_id=movie_id)
    return dict.fromkeys(dead, "failed") | dict.fromkeys(coming, "coming") | dict.fromkeys(held, "held")


async def bury(session, dl: VideoDownload) -> None:
    if dl.release_guid:
        await session.execute(
            insert(DeadPost).values(guid=dl.release_guid, release_title=dl.release_title,
                                    detail=dl.detail)
            .on_conflict_do_nothing(index_elements=[DeadPost.guid]))


def standing(candidate: Candidate, said: dict[str, str]) -> str:
    return said.get(candidate.guid) or said.get(candidate.title) or ""


async def held_posts(session, *, episode_id: int | None = None,
                     movie_id: int | None = None) -> set[str]:
    """The posts the files already on the shelf for this item came down in: by
    guid, or by release title for a file fetched before guids were kept."""
    item = episode_id if episode_id is not None else movie_id
    result = await session.execute(
        select(VideoFile.release_guid, VideoFile.release_title).where(
            (VideoFile.episode_id if episode_id is not None else VideoFile.movie_id) == item))
    return {guid or title for guid, title in result if guid or title}


async def _on_shelf(session, *, episode_id: int | None = None,
                    movie_id: int | None = None) -> bool:
    column = VideoFile.episode_id if episode_id is not None else VideoFile.movie_id
    item = episode_id if episode_id is not None else movie_id
    return (await session.execute(select(VideoFile.id).where(column == item).limit(1))).first() is not None


def toward(candidates: list[Candidate], target: str) -> list[Candidate]:
    """What an upgrade may take: nothing with less picture than it is for."""
    return [c for c in candidates if not score.sharper(target, score.resolution_of(c))]


def with_subtitles(candidates: list[Candidate]) -> list[Candidate]:
    """What may replace a file that lacks subtitles: a sound release expected to carry them."""
    return [c for c in candidates if score.subtitled(c)]


def is_taken(candidate: Candidate, rejected: set[str]) -> bool:
    return bool(candidate.guid and candidate.guid in rejected) or candidate.title in rejected


async def take(session, config: RuntimeConfig, candidates: list[Candidate], rejected: set[str], *,
               movie: Movie | None = None,
               episode: Episode | None = None) -> tuple[Candidate, VideoDownload] | None:
    """Hand the best release not yet taken to its channel.

    A channel that refuses is passed over for the rest of the list: the same
    release is usually indexed for usenet and torrent at once, and a refusal on
    one is no reason to wait a whole pass before asking the other. Nothing is
    remembered — the next pass asks the refusing channel again. A release whose
    file could not be fetched is no refusal by its channel: only that release
    is passed over, or one indexer's hiccup sends the whole item to torrent.

    A release taken while a sharper one was on offer leaves the item asking for
    that resolution: the monitor comes back for it once the first copy is in."""
    refused, barred = None, set()
    for candidate in candidates:
        if candidate.channel in barred or is_taken(candidate, rejected):
            continue
        try:
            dl = await grab(session, config, candidate, movie=movie, episode=episode)
        except ReleaseUnreachable as exc:
            log.warning("%s could not fetch %r, taking the next release: %s",
                        candidate.channel, candidate.title, exc)
            refused = exc
            continue
        except AcquireError as exc:
            log.warning("%s refused %r: %s", candidate.channel, candidate.title, exc)
            barred.add(candidate.channel)
            refused = exc
            continue
        target = score.upgrade_target(candidates, candidate)
        if target:
            (movie or episode).upgrade_to = target
            await session.commit()
        return candidate, dl
    if refused is not None:
        raise refused
    return None


_replacing: set[asyncio.Task] = set()
_one_replacement = asyncio.Lock()


def replace_soon(download_id: int) -> None:
    """Reach for the next release beside the download poll, not inside it. A
    search that meets a title taken down across the backbone asks the provider
    about every dead re-post, minutes of work during which no other download
    was watched or imported. One replacement at a time: a second failure for
    the same item then finds the first one's grab already on its way."""
    task = asyncio.create_task(_replace(download_id))
    _replacing.add(task)
    task.add_done_callback(_replacing.discard)


async def _replace(download_id: int) -> None:
    async with _one_replacement:
        try:
            async with SessionLocal() as session:
                dl = await session.get(VideoDownload, download_id)
                await try_next_release(session, await current_runtime(), dl)
        except Exception:
            log.exception("could not replace failed download %s", download_id)


async def try_next_release(session, config: RuntimeConfig, dl: VideoDownload) -> None:
    """Take the next release down the list, now rather than at the next sweep.

    Only one chain at a time: another download already on its way for this item
    means some other failure is being answered already, and answering both walks
    the list twice — which is how a single episode once spent an afternoon
    taking thirty-two releases in matched pairs.

    The walk is not capped. A post is barred by its own guid, so a title taken
    down across the backbone costs only its dead posts, and a re-post of it is
    a new guid, free to be taken the moment it is indexed.
    """
    if dl.kind == "episode":
        item = {"episode_id": dl.episode_id}
    elif dl.kind == "movie":
        item = {"movie_id": dl.movie_id}
    else:
        return
    if await items.coming(session, **item):
        return

    movie = episode = None
    try:
        if dl.kind == "episode":
            episode = await items.episode_with_series(session, dl.episode_id)
            candidates = await search.search_candidates(config, episode=episode, session=session)
            rejected = await rejected_posts(session, episode_id=dl.episode_id)
        else:
            movie = await session.get(Movie, dl.movie_id)
            candidates = await search.search_candidates(config, movie=movie, session=session)
            rejected = await rejected_posts(session, movie_id=dl.movie_id)
        upgrade_to = (movie or episode).upgrade_to
        if await _on_shelf(session, **item):
            # what replaces a file on the shelf is either sharper or has the
            # subtitles it lacks; the failed download was one of the two
            candidates = (toward(candidates, upgrade_to) if upgrade_to
                          else with_subtitles(candidates))
        taken = await take(session, config, candidates, rejected, movie=movie, episode=episode)
    except AcquireError as exc:
        log.warning("could not replace failed download %s: %s", dl.id, exc)
        if movie or episode:
            await items.searched(session, movie or episode, f"search failed: {exc}")
        return
    await items.searched(session, movie or episode, search.outcome(candidates, taken))
    if taken is None:
        log.warning("download %s failed on %r and no release is left to take: %s",
                    dl.id, dl.release_title, (movie or episode).search_outcome)
        return
    log.info("download %s failed on %r; grabbed %r instead",
             dl.id, dl.release_title, taken[0].title)


async def grab(session, config: RuntimeConfig, candidate: Candidate, *,
               movie: Movie | None = None, episode: Episode | None = None) -> VideoDownload:
    _shelf_takes(config, "movie" if movie is not None else "episode")
    category = config.get("category_movies") if movie is not None else config.get("category_tv")
    channel = make_channel(candidate.channel, config)
    job_ref = await channel.download(candidate, category)
    dl = VideoDownload(
        kind="movie" if movie is not None else "episode",
        movie_id=movie.id if movie is not None else None,
        episode_id=episode.id if episode is not None else None,
        channel=candidate.channel, release_title=candidate.title, release_guid=candidate.guid,
        job_ref=job_ref, state="queued",
    )
    session.add(dl)
    await session.commit()
    return dl


async def grab_web_video(session, config: RuntimeConfig, video: WebVideo) -> VideoDownload:
    _shelf_takes(config, "web_video")
    channel = YtdlpChannel(config)
    candidate = Candidate(
        channel="ytdlp", title=video.title or video.url, size=0, protocol="web",
        ref={"url": video.url},
    )
    job_ref = await channel.download(candidate, WEB_VIDEO_NAMESPACE)
    dl = VideoDownload(kind="web_video", web_video_id=video.id, channel="ytdlp",
                  release_title=video.title or video.url, job_ref=job_ref,
                  state="downloading")
    session.add(dl)
    await session.commit()
    return dl


def _shelf_takes(config: RuntimeConfig, kind: str) -> None:
    if (refusal := destination.refused(naming.shelf(config, kind))) is not None:
        raise AcquireError(str(refusal))
