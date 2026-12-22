"""The acceptance test: a finished download becomes a library file only when
it probes sound and its subtitle policy is satisfied."""

import datetime
import logging
from pathlib import Path

from sqlalchemy import delete, select
from sqlalchemy.orm import selectinload

from opus import importing
from opus.acquire import AcquireError
from opus.config import settings
from opus.models import (Episode, Movie, ReplacedRelease, Subtitle, VideoDownload, VideoFile,
                         WebVideo)
from opus.settings_store import RuntimeConfig
from opus.video.subtitles import extract, fetcher, opensubtitles
from opus.video.subtitles.policy import effective_policy, evaluate
from opus.video.subtitles.probe import (VIDEO_EXTENSIONS, find_video_files, own_sidecars,
                                        probe_file, sidecar_subs, tail_ok)
from opus.video.pipeline import items, naming, profiles, score
from opus.video.identity import identify_episode

log = logging.getLogger("opus.video.pipeline")


class ImportFailure(Exception):
    """A completed download that could not be turned into a library file."""


def _episode_file(videos: list[Path], root: Path, episode) -> Path:
    for candidate in videos:
        season, numbers = identify_episode(candidate, root)
        if season == episode.season.number and episode.number in numbers:
            return candidate
    raise ImportFailure(f"download contains no file for S{episode.season.number:02d}E{episode.number:02d}")


def completed_dir(config: RuntimeConfig, directory: str) -> Path:
    """Where the job's files are, as the library sees them.

    One swap and no searching. OPUS reports the exact folder in its own view of
    the landing tree — it reads each engine's real download root from that
    engine and refuses a path outside it — and both apps bind the same host
    directory, so the only thing left is to exchange one mount point for the
    other. Guessing which of two roots and whether a category folder had been
    inserted was a guess only because each client answered in its own terms."""
    root = Path(config.get("opus_landing_root"))
    try:
        relative = Path(directory).relative_to(root)
    except ValueError as exc:
        raise AcquireError(
            f"OPUS reported {directory!r}, which is not inside its landing root "
            f"{root} — the two mounts no longer agree"
        ) from exc
    return Path(config.get("opus_landing_dir")) / relative


def _sidecar_names(dest: Path, sidecars: list[dict]) -> list[Path]:
    """Where each sidecar goes beside its video: `<stem>.<lang>.<format>`, with a
    number before the language for a second one of the same language, so no
    sidecar is moved over another. One already named for this video stays."""
    sources = {Path(sub["path"]) for sub in sidecars}
    placed = {path for path in sources
              if path.parent == dest.parent and path.name.startswith(f"{dest.stem}.")}
    names = []
    for sub in sidecars:
        name = Path(sub["path"])
        if name not in placed:
            n = 1
            name = dest.with_name(f"{dest.stem}.{sub['lang']}.{sub['format']}")
            while name in sources or name in placed:
                n += 1
                name = dest.with_name(f"{dest.stem}.{n}.{sub['lang']}.{sub['format']}")
            placed.add(name)
        names.append(name)
    return names


async def _persist_file(session, dl: VideoDownload, config: RuntimeConfig,
                        release: Path, source: Path, dest: Path) -> VideoFile:
    """Prepare validated video and subtitles before changing library files."""
    root = config.get({"movie": "movies_dir", "episode": "tv_dir", "web_video": "video_dir"}[dl.kind])
    files = importing.transaction(session, Path(root))
    await files.hold(f"opus:video-import:{dl.kind}:{dl.movie_id or dl.episode_id or dl.web_video_id}")
    await files.hold(str(dest.absolute()))
    if source == dest:
        sidecars = own_sidecars(dest)
    else:
        sidecars = sidecar_subs(source, release)
    staged = await importing.run(files.copy, source, dest)
    info = await probe_file(staged)
    if not await tail_ok(staged):
        raise ImportFailure(f"video does not decode to its declared end: {source}")

    existing = await session.execute(select(VideoFile).where(VideoFile.path == str(dest)))
    media = existing.scalar_one_or_none()
    superseded: set[str] = set()
    if media is None:
        media = VideoFile(path=str(dest))
        session.add(media)
    else:
        # the new copy took the old one's name, and so its row: the release
        # it replaces is remembered here or nowhere
        previous = await _subtitles_for_file(session, media.id)
        superseded = {p for sub in previous for p in (sub.path, sub.vtt_path) if p}
        if (media.release_guid, media.release_title) != (dl.release_guid, dl.release_title):
            _remember(session, media, previous)
        await _settle_waiting(session, media.id, dl.release_title or str(dest), keep=dl.id)
        await session.execute(delete(Subtitle).where(Subtitle.file_id == media.id))
    media.size = staged.stat().st_size
    media.container = info["container"]
    media.video_codec = info["video_codec"]
    media.width = info["width"]
    media.height = info["height"]
    media.audio_langs = info["audio_langs"]
    media.duration_s = info.get("duration_s")
    media.release_guid = dl.release_guid
    media.release_title = dl.release_title
    media.movie_id = dl.movie_id
    media.episode_id = dl.episode_id
    media.web_video_id = dl.web_video_id
    await session.flush()

    await profiles.persist_streams(session, media, info)

    # read the wanted embedded tracks out now, while the file is being imported
    # anyway — asking for one at the moment somebody presses a button means a
    # three-minute read of the container, and nothing waits that long
    wanted = [
        {"position": i, "lang": s["lang"]}
        for i, s in enumerate(info["subtitle_streams"])
        if (s["codec"] or "").lower() in extract.TEXT_CODECS
        and (not config.langs() or s["lang"] in config.langs())
    ]
    written = await extract.extract(staged, wanted) if wanted else {}
    for position, path in list(written.items()):
        if path:
            sub_dest = extract.vtt_for(dest, info["subtitle_streams"][position]["lang"], position)
            await importing.run(files.adopt, Path(path), sub_dest)
            written[position] = str(sub_dest)
    for i, stream in enumerate(info["subtitle_streams"]):
        session.add(Subtitle(file_id=media.id, lang=stream["lang"], source="embedded",
                             format=stream["codec"], forced=stream["forced"],
                             stream_index=i, vtt_path=written.get(i),
                             hollow=i in written and written[i] is None))
    for sub, sub_dest in zip(sidecars, _sidecar_names(dest, sidecars)):
        sub_source = Path(sub["path"])
        await importing.run(files.copy, sub_source, sub_dest)
        auto = ".auto." in sub_source.name.lower()
        session.add(Subtitle(file_id=media.id, lang=sub["lang"], source="external",
                             format=sub["format"], forced=sub["forced"], auto_generated=auto,
                             path=str(sub_dest)))
    await session.flush()
    # the previous copy's subtitles were read out of a different container
    # under numbered names, and nothing refers to them once their rows are gone
    for stale in superseded - {p for sub in await _subtitles_for_file(session, media.id)
                               for p in (sub.path, sub.vtt_path) if p}:
        files.retire(Path(stale))
    return media


async def _subtitles_for_file(session, file_id: int) -> list[Subtitle]:
    result = await session.execute(select(Subtitle).where(Subtitle.file_id == file_id))
    return list(result.scalars())


async def _adopted_file(session, config: RuntimeConfig, dl: VideoDownload) -> Path | None:
    """The library file a half-finished import already left behind, if it holds.

    Between the rename and the commit the file is in the library and nothing
    says so; a run that ends there has done all the expensive work and only
    owes the row. What it left is read to the end before it is believed,
    because a copy from before the rename was atomic can be torn — and a torn
    one is removed rather than catalogued, which puts the item back in front of
    the monitor instead of into the shelf."""
    if dl.kind == "episode":
        column, item_id = VideoFile.episode_id, dl.episode_id
        base = naming.render_episode_path(config, await items.episode_with_series(session, dl.episode_id), "")
    elif dl.kind == "movie":
        column, item_id = VideoFile.movie_id, dl.movie_id
        base = naming.render_movie_path(config, await session.get(Movie, dl.movie_id), "")
    else:
        return None

    # only an item the library cannot account for is one this import owes a row
    # for. If a file is already on record, the empty landing folder means this
    # particular grab produced nothing, and answering with the copy that is
    # already shelved would report a fetch that never happened.
    known = await session.execute(select(VideoFile.id).where(column == item_id).limit(1))
    if known.scalar_one_or_none() is not None:
        return None
    for suffix in sorted(VIDEO_EXTENSIONS):
        candidate = base.with_name(base.name + suffix)
        if not candidate.exists():
            continue
        if await tail_ok(candidate):
            log.info("download %s: adopting the file an earlier import left at %s",
                     dl.id, candidate)
            return candidate
        log.warning("download %s: %s was left half-copied; removing it", dl.id, candidate)
        candidate.unlink()
    return None


def _contents(source: Path, shown: int = 5) -> str:
    if source.is_file():
        return source.name
    names = sorted(str(p.relative_to(source)) for p in source.rglob("*") if p.is_file())
    if not names:
        return "nothing"
    more = f" and {len(names) - shown} more" if len(names) > shown else ""
    return ", ".join(names[:shown]) + more


async def import_download(session, config: RuntimeConfig, dl: VideoDownload,
                           directory: str) -> None:
    source_dir = completed_dir(config, directory) if directory else None
    videos = find_video_files(source_dir) if source_dir and source_dir.exists() else []

    if not videos:
        # the files are not where the client left them. Either they never
        # arrived, or an earlier run moved them into the library and did not
        # live to say so — from here the two look the same, and only one of
        # them is recoverable.
        adopted = await _adopted_file(session, config, dl)
        if adopted is None:
            if source_dir is None:
                raise ImportFailure("the completed download folder was never recorded")
            if source_dir.exists():
                raise ImportFailure(f"the release holds no video file: {_contents(source_dir)}")
            raise ImportFailure(f"completed download not found at {source_dir}")
        source = dest = release = adopted
    else:
        source, release = videos[0], source_dir
        if dl.kind == "episode":
            episode = await items.episode_with_series(session, dl.episode_id)
            source = _episode_file(videos, source_dir, episode)
            dest = naming.render_episode_path(config, episode, source.suffix)
        elif dl.kind == "movie":
            movie = await session.get(Movie, dl.movie_id)
            dest = naming.render_movie_path(config, movie, source.suffix)
        else:
            video = await session.get(WebVideo, dl.web_video_id)
            dest = naming.render_web_path(config, video, naming.safe(source.name))

    media = await _persist_file(session, dl, config, release, source, dest)
    if dl.kind in ("episode", "movie"):
        await _retire_replaced(session, media)
    files = importing.transaction(session)
    staged = Path(files.entries[str(dest.absolute())]["new"])
    media.path = str(staged)
    try:
        await _finalize_policy(session, config, dl, media)
        for sub in await _subtitles_for_file(session, media.id):
            if sub.path and Path(sub.path).parent == staged.parent:
                final = dest.with_name(Path(sub.path).name)
                await importing.run(files.adopt, Path(sub.path), final)
                sub.path = str(final)
    finally:
        media.path = str(dest)
    await files.publish()


async def _retire_replaced(session, media: VideoFile) -> None:
    """A download that lands on an item already on the shelf is its replacement:
    the monitor fetches what is held only for the sharper copy passed over for a
    quicker one and a copy with subtitles inside for one that has none, so
    otherwise only somebody asking for a better copy brings one. The old file goes once the new one is in place, sidecars and extracted
    subtitles with it — two copies of one episode are a shelf that answers with
    whichever it lists first."""
    column = VideoFile.episode_id if media.episode_id else VideoFile.movie_id
    item = media.episode_id or media.movie_id
    old = (await session.execute(
        select(VideoFile).where(column == item, VideoFile.id != media.id)
        .options(selectinload(VideoFile.subtitles)))).scalars().all()
    # a sidecar keeps the video's stem, so an .mkv replaced by an .mp4 has put
    # its own subtitles exactly where the old ones were named
    kept = {media.path} | {p for sub in await _subtitles_for_file(session, media.id)
                           for p in (sub.path, sub.vtt_path) if p}
    for file in old:
        paths = [file.path] + [p for sub in file.subtitles for p in (sub.path, sub.vtt_path) if p]
        for path in paths:
            if path not in kept:
                importing.transaction(session).retire(Path(path))
        log.info("replaced %s with %s", file.path, media.path)
        _remember(session, file, file.subtitles)
        await _settle_waiting(session, file.id, media.release_title or media.path)
        await session.delete(file)
    held = await session.get(Episode if media.episode_id else Movie, item)
    if held.upgrade_to and not score.sharper(held.upgrade_to, score.resolution(media.release_title)):
        held.upgrade_to = None
    await session.flush()


def _remember(session, file: VideoFile, subtitles: list[Subtitle]) -> None:
    """The release a file came down in, as it gives way to another: what its
    item no longer takes back, and what its group put inside its files."""
    if not (file.release_guid or file.release_title) or not (file.movie_id or file.episode_id):
        return
    session.add(ReplacedRelease(
        movie_id=file.movie_id, episode_id=file.episode_id, release_guid=file.release_guid,
        release_title=file.release_title,
        embedded_langs=sorted({sub.lang for sub in subtitles if sub.source == "embedded"})))


async def _settle_waiting(session, file_id: int, by: str, keep: int | None = None) -> None:
    """A download still asking for subtitles for a copy that is no longer on the shelf."""
    waiting = await session.execute(select(VideoDownload).where(
        VideoDownload.state == "waiting_subtitles",
        VideoDownload.job_ref["file_id"].as_integer() == file_id,
        VideoDownload.id != keep))
    for dl in waiting.scalars():
        dl.state, dl.detail = "imported", f"replaced by {by}"


async def _finalize_policy(session, config: RuntimeConfig, dl: VideoDownload,
                           media: VideoFile) -> None:
    override = ""
    if dl.movie_id:
        override = (await session.get(Movie, dl.movie_id)).subtitle_override
    elif dl.episode_id:
        episode = await items.episode_with_series(session, dl.episode_id)
        override = episode.season.series.subtitle_override
    policy = effective_policy(config, override)
    accept_auto = config.bool("accept_auto_subs")

    subs = await _subtitles_for_file(session, media.id)
    result = evaluate(policy, subs, accept_auto=accept_auto)
    if not result.satisfied:
        try:
            await fetcher.acquire_missing(session, config, media, result.missing,
                                          query_hint=dl.release_title)
        except opensubtitles.QuotaExhausted as exc:
            log.warning("subtitles for %s must wait: %s", media.path, exc)
        subs = await _subtitles_for_file(session, media.id)
        result = evaluate(policy, subs, accept_auto=accept_auto)

    dl.job_ref = {**dl.job_ref, "file_id": media.id}
    if result.satisfied:
        dl.state = "imported"
        dl.progress = 1.0
        dl.detail = ""
    else:
        dl.state = "waiting_subtitles"
        dl.progress = 1.0
        dl.detail = ",".join(result.missing)
        # the retry clock: an unchanged row emits no UPDATE, so onupdate never moves it
        dl.updated_at = datetime.datetime.now(datetime.UTC)
        log.info("download %s imported but waiting for subtitles: %s", dl.id, dl.detail)


async def retry_waiting_subtitles(session, config: RuntimeConfig) -> None:
    cutoff = (datetime.datetime.now(datetime.UTC)
              - datetime.timedelta(minutes=settings.subtitle_retry_minutes))
    result = await session.execute(
        select(VideoDownload).where(VideoDownload.state == "waiting_subtitles",
                               VideoDownload.updated_at < cutoff))
    for dl in result.scalars():
        file_id = dl.job_ref.get("file_id")
        media = await session.get(VideoFile, file_id) if file_id else None
        if media is None:
            dl.state = "failed"
            dl.detail = "imported file row is gone"
            continue
        await _finalize_policy(session, config, dl, media)
    await session.commit()
