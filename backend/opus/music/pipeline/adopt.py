"""Albums the administrator grabbed by hand on OPUS's own search page.

Such a job belongs to no module, so nothing ever imported it: it sat in the
landing zone while the monitor went looking for the same album elsewhere. Here
the album's own tags name the artist and the record, the catalogue must already
know both, and the job is then taken over from OPUS and handed to the download
poller as if this app had grabbed it — the importer judges and files it exactly
as it would its own, and a download of the same album still in flight gives way.
A folder that is not one catalogued album stays where it is, said once in the
log, until the catalogue can place it."""

import asyncio
import logging
from pathlib import Path

from sqlalchemy import select

from opus import acquire
from opus.acquire import AcquireError
from opus.db import SessionLocal
from opus.models import MusicDownload, MusicDownloadStatus, Release, ReleaseStatus
from opus.music.channels import enabled_channels
from opus.music.library import artists, foldermatch
from opus.music.metadata import tracklists
from opus.music.tagging import tagger
from opus.music.pipeline.arrival import landing_folder

log = logging.getLogger("opus.music.pipeline")

# why each hand grab was left where it is, so the log says it once per change
# instead of on every poll
_left: dict[str, str] = {}


def _audio(folder: Path) -> list[Path]:
    return [f for f in sorted(folder.rglob("*"))
            if f.is_file() and f.suffix.lower() in tagger.AUDIO_EXTENSIONS]


def _record_of(files: list[Path]) -> tuple[str, str] | str:
    """The one artist and album the files say they are, or why there is not one."""
    said: dict[tuple[str, str], tuple[str, str]] = {}
    for f in files:
        probe = tagger.probe_file(f)
        artist, album = probe.get("tag_artist"), probe.get("tag_album")
        if not artist or not album:
            return f"{f.name} carries no artist or album tag"
        said.setdefault((artist.casefold(), album.casefold()), (artist, album))
    if len(said) > 1:
        return "it holds more than one record"
    return next(iter(said.values()))


async def adopt_hand_grabs(config) -> None:
    jobs = await acquire.unclaimed(config)
    channels = {c.name: c for c in enabled_channels(config)}
    for job in jobs:
        reason = await _adopt(config, channels, job)
        if reason is None:
            _left.pop(job["id"], None)
        elif _left.get(job["id"]) != reason:
            _left[job["id"]] = reason
            log.warning("hand grab %r left in the landing zone: %s", job["title"], reason)


def _gone(reported: str, config) -> bool:
    """Whether the job's folder is really gone, and not merely out of sight: the
    landing zone itself is mounted and holds other folders."""
    landing = Path(config.get("opus_landing_dir"))
    try:
        local = landing / Path(reported).relative_to(Path(config.get("opus_landing_root")))
    except ValueError:
        return False
    return not local.exists() and landing.is_dir() and any(landing.iterdir())


async def _forget(config, job: dict) -> None:
    """A hand grab with no files left has nothing to adopt, and OPUS would list
    it for ever: it is taken over and dropped."""
    await acquire.claim(config, job["id"])
    await acquire.drop(config, {"job": job["id"]})
    log.info("hand grab %r dropped: its folder is gone from the landing zone", job["title"])


async def _adopt(config, channels: dict, job: dict) -> str | None:
    try:
        folder = landing_folder(job["landing_path"], config)
    except tagger.ImportError_ as exc:
        if not await asyncio.to_thread(_gone, job["landing_path"], config):
            return str(exc)
        try:
            await _forget(config, job)
        except AcquireError as forgot:
            return str(forgot)
        return None
    files = await asyncio.to_thread(_audio, folder)
    if not files:
        return None  # not music: the video half's business, not ours
    if job["engine"] not in channels:
        return f"{job['engine']} is not a music channel here"
    record = await asyncio.to_thread(_record_of, files)
    if isinstance(record, str):
        return record
    tag_artist, tag_album = record

    async with SessionLocal() as session:
        artist = await artists.find_artist_db(session, tag_artist, tag_album)
        if artist is None:
            return f"{tag_artist} is not in the catalogue"
        releases = (await session.execute(
            select(Release).where(Release.artist_id == artist.id))).scalars().all()
        ranked = foldermatch.rank_candidates(releases, tag_album, len(files))
        if not ranked:
            return f"no album of {artist.name} is called {tag_album}"
        release = ranked[0][1]
        if release.status == ReleaseStatus.COMPLETE:
            return f"{artist.name} — {release.title} is already complete on the shelf"
        running = (await session.execute(select(MusicDownload).where(
            MusicDownload.release_id == release.id,
            MusicDownload.status.in_((MusicDownloadStatus.QUEUED,
                                      MusicDownloadStatus.DOWNLOADING,
                                      MusicDownloadStatus.IMPORTING))))).scalars().all()
        if any(d.status == MusicDownloadStatus.IMPORTING for d in running):
            return f"{artist.name} — {release.title} is being imported from another download"
        # the importer files songs against the catalogue's tracklist, and an
        # import that finds none fails and discards the folder with it
        try:
            await tracklists.ensure_tracks(session, release)
        except tracklists.DiscographyError as exc:
            return f"{artist.name} — {release.title} has no tracklist: {exc}"
        await session.commit()
        release_id, title = release.id, f"{artist.name} — {release.title}"

    try:
        await acquire.claim(config, job["id"])
    except AcquireError as exc:
        return str(exc)

    async with SessionLocal() as session:
        release = await session.get(Release, release_id, with_for_update=True)
        if release is None:
            return f"{title} was deleted from the catalogue"
        superseded = (await session.execute(select(MusicDownload).where(
            MusicDownload.release_id == release_id,
            MusicDownload.status.in_((MusicDownloadStatus.QUEUED,
                                      MusicDownloadStatus.DOWNLOADING))))).scalars().all()
        dropped = [(d.id, d.channel, d.job_ref) for d in superseded]
        for download in superseded:
            download.status = MusicDownloadStatus.CANCELLED
            download.error = f"a hand grab from {job['engine']} took its place"
        release.status = ReleaseStatus.DOWNLOADING
        session.add(MusicDownload(
            release_id=release_id, channel=job["engine"],
            status=MusicDownloadStatus.DOWNLOADING,
            job_ref={"job": job["id"], "title": job["title"],
                     "directory": job["landing_path"], "mode": "full",
                     "multi_album": False, "hand": True}))
        await session.commit()
    log.info("hand grab %r adopted as release %s (%s)", job["title"], release_id, title)

    for download_id, channel_name, job_ref in dropped:
        channel = channels.get(channel_name)
        try:
            if channel is None:
                raise AcquireError(f"channel {channel_name} is not enabled")
            await channel.drop_job(job_ref)
        except Exception:
            log.exception("download %s gave way to a hand grab, but its job was not dropped",
                          download_id)
    return None
