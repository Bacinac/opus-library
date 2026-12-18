"""One queue for the whole library.

This is the endpoint the merge earns outright. Once both halves acquire through
OPUS · Downloads, a record and a film in flight are the same fact — something
was asked for, it is this far along, it came from that engine — and there is no
reason to make anyone look in two places for it.

What is deliberately NOT averaged is the state word. Music settles into
`complete` or `rejected`; video can sit in `waiting_subtitles`, which has no
meaning for an album. Each row carries its own half's vocabulary and its own
half's endpoints for acting on it; only the list is shared."""

import datetime

from fastapi import APIRouter, Depends
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from opus.db import get_session
from opus.models import (
    Artist,
    Episode,
    Movie,
    MusicDownload,
    MusicFile,
    Release,
    ReleaseStatus,
    Season,
    Series,
    Track,
    VideoDownload,
    VideoFile,
)
from opus.music.pipeline import state as music_state

router = APIRouter()

LIMIT = 200

_VIDEO_TYPE = {"movie": "movies", "episode": "series", "web_video": "video"}


def _episode_label(episode: Episode) -> str:
    series = episode.season.series.title
    return f"{series} S{episode.season.number:02d}E{episode.number:02d}"


@router.get("/downloads")
async def list_downloads(session: AsyncSession = Depends(get_session)):
    music = await session.execute(
        select(MusicDownload)
        .options(selectinload(MusicDownload.release).selectinload(Release.artist))
        .order_by(MusicDownload.created_at.desc())
        .limit(LIMIT)
    )
    video = await session.execute(
        select(VideoDownload)
        .options(
            selectinload(VideoDownload.movie),
            selectinload(VideoDownload.episode)
            .selectinload(Episode.season)
            .selectinload(Season.series),
            selectinload(VideoDownload.web_video),
        )
        .order_by(VideoDownload.created_at.desc())
        .limit(LIMIT)
    )

    rows = [
        {
            "domain": "music",
            # the badge a row wears is the same word the library's type strip
            # uses, because they name the same thing
            "type": "music",
            "id": d.id,
            "wanted": f"{d.release.artist.name} — {d.release.title}",
            "release": d.release.title,
            "channel": d.channel,
            "state": d.status,
            "progress": (music_state.live.get(d.id) or {}).get("progress"),
            "detail": (music_state.live.get(d.id) or {}).get("detail") or d.error or "",
            "files": (music_state.live.get(d.id) or {}).get("files") or [],
            "created_at": d.created_at.isoformat(),
        }
        for d in music.scalars()
    ]
    rows += [
        {
            "domain": "video",
            "type": _VIDEO_TYPE.get(d.kind, "video"),
            "id": d.id,
            "wanted": (
                d.movie.title if d.movie is not None
                else _episode_label(d.episode) if d.episode is not None
                else d.web_video.title if d.web_video is not None
                else d.release_title
            ),
            "release": d.release_title,
            "channel": d.channel,
            "state": d.state,
            "progress": d.progress,
            "detail": d.detail,
            "files": [],
            "created_at": d.created_at.isoformat(),
        }
        for d in video.scalars()
    ]
    rows.sort(key=lambda r: r["created_at"], reverse=True)
    return rows[:LIMIT]


_ACTIVE = ("queued", "downloading", "downloaded")


@router.get("/downloads/stuck")
async def list_stuck(session: AsyncSession = Depends(get_session)):
    """What is wanted and not arriving: nothing on its way and nothing on the
    shelf, with what the last look for it came to. The queue shows what moves;
    this is what does not, so a title that never comes is seen here before it
    is missed in front of the television."""
    coming_episode = (select(VideoDownload.id)
                      .where(VideoDownload.episode_id == Episode.id,
                             VideoDownload.state.in_(_ACTIVE)).exists())
    held_episode = select(VideoFile.id).where(VideoFile.episode_id == Episode.id).exists()
    episodes = await session.execute(
        select(Episode, Season, Series)
        .join(Season, Season.id == Episode.season_id)
        .join(Series, Series.id == Season.series_id)
        .where(Episode.monitored.is_(True), Season.monitored.is_(True),
               or_(Series.monitored.is_(True), Season.monitored.is_(True)),
               Episode.air_date <= datetime.date.today(),
               ~coming_episode, ~held_episode)
        .order_by(Series.title, Season.number, Episode.number))
    rows = [{"domain": "video", "type": "series", "id": e.id,
             "wanted": f"{series.title} S{season.number:02d}E{e.number:02d}",
             "outcome": e.search_outcome or "",
             "searched_at": e.searched_at.isoformat() if e.searched_at else None}
            for e, season, series in episodes]

    coming_movie = (select(VideoDownload.id)
                    .where(VideoDownload.movie_id == Movie.id,
                           VideoDownload.state.in_(_ACTIVE)).exists())
    held_movie = select(VideoFile.id).where(VideoFile.movie_id == Movie.id).exists()
    movies = await session.scalars(
        select(Movie).where(Movie.monitored.is_(True), ~coming_movie, ~held_movie)
        .order_by(Movie.title))
    rows += [{"domain": "video", "type": "movies", "id": m.id,
              "wanted": f"{m.title} ({m.year})" if m.year else m.title,
              "outcome": m.search_outcome or "",
              "searched_at": m.searched_at.isoformat() if m.searched_at else None}
             for m in movies]

    held_release = (select(MusicFile.id).join(Track, Track.id == MusicFile.track_id)
                    .where(Track.release_id == Release.id).exists())
    last_error = (select(MusicDownload.error).where(MusicDownload.release_id == Release.id)
                  .order_by(MusicDownload.created_at.desc()).limit(1).scalar_subquery())
    last_tried = (select(MusicDownload.created_at).where(MusicDownload.release_id == Release.id)
                  .order_by(MusicDownload.created_at.desc()).limit(1).scalar_subquery())
    records = await session.execute(
        select(Release, Artist.name, last_error, last_tried)
        .join(Artist, Artist.id == Release.artist_id)
        .where(Release.status == ReleaseStatus.FAILED, ~held_release)
        .order_by(Artist.name, Release.release_date))
    rows += [{"domain": "music", "type": "music", "id": r.id,
              "wanted": f"{artist} — {r.title}",
              "outcome": error or "",
              "searched_at": tried.isoformat() if tried else None}
             for r, artist, error, tried in records]
    return rows
