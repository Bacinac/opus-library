"""Followed series and films: new episodes are wanted as they air."""

import datetime
import logging

from sqlalchemy import or_, select
from sqlalchemy.orm import selectinload

from opus import alarm, destination, schedule
from opus.acquire import AcquireError
from opus.config import settings
from opus.db import SessionLocal
from opus.video.metadata import tmdb
from opus.models import VideoDownload, Episode, Movie, Season, Series, VideoFile
from opus.settings_store import RuntimeConfig, current_runtime
from opus.video.pipeline import grab, items, naming, search
from opus.video.subtitles.policy import policy_met

log = logging.getLogger("opus.video.pipeline")


async def _refresh_series_episodes(session, config: RuntimeConfig, series: Series) -> None:
    """Pull newly-announced seasons/episodes for a monitored series from TMDB so
    they can be grabbed once they air."""
    try:
        details = await tmdb.series_details(config, series.tmdb_id)
    except tmdb.TmdbError as exc:
        log.warning("monitor: TMDB refresh failed for %s: %s", series.title, exc)
        return
    for field in ("genres", "studios", "directors", "cast", "overview_hr"):
        if details.get(field):
            setattr(series, field, details[field])
    seasons_by_num = {s.number: s for s in series.seasons}
    for s in details.get("seasons", []):
        season = seasons_by_num.get(s["number"])
        existing: dict[int, Episode] = {}
        if season is None:
            season = Season(series_id=series.id, number=s["number"], monitored=True)
            session.add(season)
            await session.flush()
        else:
            existing = {e.number: e for e in season.episodes}
        # a season's poster and overview come after it is announced, like a still
        for field in ("overview", "overview_hr", "poster_url"):
            if s[field]:
                setattr(season, field, s[field])
        for e in s["episodes"]:
            if e["number"] in existing:
                # An episode is announced as "Episode 7" with no story and no
                # still; its name, overview, air date, still and length arrive
                # around the time it airs, so each is taken whenever TMDB has one
                known = existing[e["number"]]
                known.title = e["title"] or known.title
                known.overview = e["overview"] or known.overview
                known.overview_hr = e.get("overview_hr") or known.overview_hr
                known.air_date = e["air_date"] or known.air_date
                known.still_url = e["still_url"] or known.still_url
                known.runtime_min = e["runtime_min"] or known.runtime_min
                continue
            session.add(Episode(season_id=season.id, tmdb_id=e["tmdb_id"],
                                number=e["number"], title=e["title"],
                                air_date=e["air_date"], overview=e["overview"],
                                overview_hr=e.get("overview_hr", ""),
                                still_url=e.get("still_url"), runtime_min=e.get("runtime_min"),
                                monitored=True))
    await session.flush()


# Every series the pass has any business in: the ones being followed, and the
# ones not followed that hold a season somebody asked for anyway.
SUBTITLED_COPY_EVERY = datetime.timedelta(days=1)

_FOLLOWED = or_(Series.monitored.is_(True),
                Series.id.in_(select(Season.series_id).where(Season.monitored.is_(True))))


async def _monitor_pass(session, config: RuntimeConfig) -> None:
    today = datetime.date.today()

    result = await session.execute(
        select(Series).where(_FOLLOWED).options(
            selectinload(Series.seasons).selectinload(Season.episodes)))
    for series in result.scalars():
        await _refresh_series_episodes(session, config, series)
    await session.commit()

    result = await session.execute(
        select(Series).where(_FOLLOWED).options(
            selectinload(Series.seasons).selectinload(Season.episodes)
            .selectinload(Episode.files).selectinload(VideoFile.subtitles)))
    active_ep = await items.active_ids(session, VideoDownload.episode_id)
    for series in result.scalars() if _shelf_takes(config, "episode") else ():
        for season in series.seasons:
            # a series being followed does not make every episode of it wanted.
            # The library holds whole runs nobody asked for — the season and the
            # episode each say so, and chasing what they exclude would fetch a
            # thousand old episodes the first time the loop ran.
            if not season.monitored:
                continue
            for e in season.episodes:
                if not items.wanted(e) or e.id in active_ep:
                    continue
                bare = bool(e.files) and _bare(config, series.subtitle_override, e)
                if e.files and not e.upgrade_to and not bare:
                    continue
                if not e.air_date or e.air_date > today:
                    continue
                name = f"{series.title} S{season.number:02d}E{e.number:02d}"
                search.tally["searched"] += 1
                try:
                    candidates = await search.search_candidates(
                        config, episode=await items.episode_with_series(session, e.id),
                        session=session)
                    if e.files and e.upgrade_to:
                        await _upgrade(session, config, candidates, episode=e)
                        continue
                    if e.files:
                        await _subtitled_copy(session, config, candidates, episode=e)
                        continue
                    taken = await grab.take(
                        session, config, candidates,
                        await grab.rejected_posts(session, episode_id=e.id), episode=e)
                except AcquireError as exc:
                    search.tally["search_failed"] += 1
                    log.warning("monitor: episode %s grab failed: %s", e.id, exc)
                    await items.searched(session, e, f"search failed: {exc}")
                    continue
                await items.searched(session, e, _said(name, candidates, taken))

    # released monitored movies with no file: search keeps returning nothing
    # until a release exists, then it grabs
    result = await session.execute(
        select(Movie).where(Movie.monitored.is_(True)).options(
            selectinload(Movie.files).selectinload(VideoFile.subtitles)))
    active_m = await items.active_ids(session, VideoDownload.movie_id)
    for movie in result.scalars() if _shelf_takes(config, "movie") else ():
        if movie.id in active_m:
            continue
        bare = bool(movie.files) and _bare(config, movie.subtitle_override, movie)
        if movie.files and not movie.upgrade_to and not bare:
            continue
        search.tally["searched"] += 1
        try:
            candidates = await search.search_candidates(config, movie=movie, session=session)
            if movie.files and movie.upgrade_to:
                await _upgrade(session, config, candidates, movie=movie)
                continue
            if movie.files:
                await _subtitled_copy(session, config, candidates, movie=movie)
                continue
            taken = await grab.take(
                session, config, candidates,
                await grab.rejected_posts(session, movie_id=movie.id), movie=movie)
        except AcquireError as exc:
            search.tally["search_failed"] += 1
            log.warning("monitor: movie %s grab failed: %s", movie.id, exc)
            await items.searched(session, movie, f"search failed: {exc}")
            continue
        await items.searched(session, movie, _said(f"movie {movie.title}", candidates, taken))


def _said(name: str, found, taken) -> str:
    said = search.outcome(found, taken)
    log.log(logging.INFO if taken is not None or not getattr(found, "offered", 0) else logging.WARNING,
            "monitor: %s for %s", said, name)
    return said


def _shelf_takes(config: RuntimeConfig, kind: str) -> bool:
    if (refusal := destination.refused(naming.shelf(config, kind))) is None:
        return True
    log.warning("monitor: no %s is searched while its shelf refuses files: %s", kind, refusal)
    return False


async def _upgrade(session, config: RuntimeConfig, candidates, *,
                   movie: Movie | None = None, episode: Episode | None = None) -> None:
    """Fetch the sharper copy that was passed over for a quicker one. Once
    none is left to take, the item keeps what it holds and stops asking."""
    item = movie or episode
    rejected = await grab.rejected_posts(
        session, movie_id=movie.id if movie else None, episode_id=episode.id if episode else None)
    taken = await grab.take(session, config, grab.toward(candidates, item.upgrade_to), rejected,
                            movie=movie, episode=episode)
    kind = "movie" if movie else "episode"
    if taken is not None:
        log.info("monitor: upgrading %s %s to %s — %s", kind, item.id, item.upgrade_to,
                 taken[0].title)
        return
    log.info("monitor: no %s copy of %s %s left to take; keeping what is held",
             item.upgrade_to, kind, item.id)
    item.upgrade_to = None
    await session.commit()


def _bare(config: RuntimeConfig, override: str, item: Movie | Episode) -> bool:
    """Its files lack the subtitles the install asks for, after the import and
    the half-hourly retry have asked OpenSubtitles, and it was last looked for
    a day ago or more: a release with them inside is searched once a day."""
    if item.searched_at and item.searched_at > datetime.datetime.now(datetime.UTC) - SUBTITLED_COPY_EVERY:
        return False
    accept_auto = config.bool("accept_auto_subs")
    langs = {sub.lang for f in item.files for sub in f.subtitles
             if accept_auto or not sub.auto_generated}
    return not policy_met(config, override, langs)


async def _subtitled_copy(session, config: RuntimeConfig, candidates, *,
                          movie: Movie | None = None, episode: Episode | None = None) -> None:
    """Fetch a copy with subtitles inside for a file that has none and none
    found to fit it. Only a release expected to carry them is taken, and the
    file on the shelf stays until the new one is in."""
    item = movie or episode
    rejected = await grab.rejected_posts(
        session, movie_id=movie.id if movie else None, episode_id=episode.id if episode else None)
    taken = await grab.take(session, config, grab.with_subtitles(candidates), rejected,
                            movie=movie, episode=episode)
    said = (f"replacing a copy without subtitles with {taken[0].title}" if taken
            else "no release on offer is expected to carry subtitles")
    log.info("monitor: %s for %s %s", said, "movie" if movie else "episode", item.id)
    await items.searched(session, item, said)


async def monitor_loop():
    await schedule.every("video.monitor", datetime.timedelta(seconds=settings.monitor_interval_seconds),
                         _monitor_round)


async def _monitor_round():
    search.tally.clear()
    async with SessionLocal() as session:
        config = await current_runtime()
        ok, detail = await tmdb.health(config)
        if not ok:
            log.warning("monitor: pass skipped, TMDB does not answer: %s", detail)
            await alarm.report([f"video monitor skipped: TMDB does not answer: {detail}"])
            return
        await _monitor_pass(session, config)
    await alarm.report(_problems(search.tally))


def _problems(tally) -> list[str]:
    """What in one pass says the chain is broken rather than a title missing."""
    problems = []
    if tally["searched"] and tally["search_failed"] == tally["searched"]:
        problems.append(f"every search failed ({tally['search_failed']})")
    if tally["unchecked"] and not tally["checked"]:
        problems.append(f"the usenet provider could not be asked about any post ({tally['unchecked']})")
    return problems
