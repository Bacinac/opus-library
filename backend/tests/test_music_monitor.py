import datetime
import logging

import pytest

from conftest import run
from opus import db
from opus.models import (Artist, ChannelName, MusicDownload, MusicDownloadStatus, Release,
                         ReleaseStatus)
from opus.music.pipeline import grab, monitor

DAY = datetime.timedelta(days=1)


def _day(delta: datetime.timedelta) -> str:
    return (datetime.datetime.now(datetime.UTC) + delta).strftime("%Y-%m-%d")


async def _releases(*releases: Release) -> None:
    async with db.SessionLocal() as session:
        session.add(Artist(id=1, name="Followed", monitored=True))
        await session.flush()
        session.add_all(releases)
        await session.commit()


async def _wanted(started: datetime.datetime) -> list[int]:
    fresh, unfound = await monitor._want_new_releases(started)
    return sorted(fresh + unfound)


def test_a_record_not_yet_out_is_never_wanted(clean):
    started = datetime.datetime.now(datetime.UTC)
    run(_releases(
        Release(id=1, artist_id=1, title="Out last week", release_date=_day(-7 * DAY)),
        Release(id=2, artist_id=1, title="Out next month", release_date=_day(30 * DAY)),
        Release(id=3, artist_id=1, title="Failed, out next month", release_date=_day(30 * DAY),
                status=ReleaseStatus.FAILED, created_at=started - 30 * DAY),
        Release(id=4, artist_id=1, title="Only a year", release_date=_day(400 * DAY)[:4]),
    ))

    assert run(_wanted(started)) == [1]


def test_an_announced_record_is_wanted_once_it_is_out(clean):
    started = datetime.datetime.now(datetime.UTC)
    run(_releases(
        Release(id=1, artist_id=1, title="Announced, out today", release_date=_day(0 * DAY),
                created_at=started - 40 * DAY),
        Release(id=2, artist_id=1, title="Known since it came out", release_date=_day(-20 * DAY),
                created_at=started - 10 * DAY),
        Release(id=3, artist_id=1, title="Announced, cancelled by hand", release_date=_day(-2 * DAY),
                created_at=started - 40 * DAY),
    ))

    async def cancelled():
        async with db.SessionLocal() as session:
            session.add(MusicDownload(release_id=3, channel=ChannelName.TIDAL,
                                      status=MusicDownloadStatus.CANCELLED))
            await session.commit()

    run(cancelled())

    assert run(_wanted(started)) == [1]
    assert run(_wanted(started)) == []


def test_a_failed_discography_sync_names_what_went_wrong(clean, monkeypatch, caplog):
    run(_releases())

    async def times_out(artist_id):
        raise TimeoutError()

    monkeypatch.setattr(monitor.discography, "sync_artist", times_out)
    monkeypatch.setattr(monitor.grab, "spawn_grab_bulk",
                        lambda ids, **kw: pytest.fail("nothing is new"))
    with caplog.at_level(logging.WARNING, logger="opus.music.pipeline"):
        run(monitor._monitor_pass())

    assert "discography sync failed for artist 1: TimeoutError()" in caplog.text


def test_a_record_asked_again_skips_its_dead_source_and_stops_at_the_cap(clean, monkeypatch):
    started = datetime.datetime.now(datetime.UTC)
    before = started - 10 * DAY
    run(_releases(
        Release(id=2, artist_id=1, title="Tidal had two of twelve", release_date=_day(-5 * DAY),
                status=ReleaseStatus.FAILED, created_at=before),
        Release(id=3, artist_id=1, title="Spent", release_date=_day(-5 * DAY),
                status=ReleaseStatus.FAILED, created_at=before),
    ))

    async def downloads():
        async with db.SessionLocal() as session:
            session.add(MusicDownload(release_id=2, channel=ChannelName.TIDAL,
                                      status=MusicDownloadStatus.FAILED))
            session.add_all(MusicDownload(release_id=3, channel=ChannelName.TIDAL,
                                          status=MusicDownloadStatus.FAILED)
                            for _ in range(grab.MAX_RECOVERY_DOWNLOADS))
            await session.commit()

    async def nothing_new(artist_id):
        pass

    asked: list[tuple[list[int], bool]] = []
    run(downloads())
    monkeypatch.setattr(monitor.discography, "sync_artist", nothing_new)
    monkeypatch.setattr(monitor.grab, "spawn_grab_bulk",
                        lambda ids, recovery=False: asked.append((ids, recovery)))
    run(monitor._monitor_pass())

    assert asked == [([2], True)]
