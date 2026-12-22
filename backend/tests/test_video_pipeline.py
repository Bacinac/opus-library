import asyncio
import datetime
import errno
import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from guessit import guessit
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from conftest import library, run, signed_in
from opus import acquire, alarm, db, destination, importing
from opus.acquire import AcquireError, JobStatus, ReleaseUnreachable
from opus.models import (DeadPost, Episode, Movie, ReplacedRelease, Season, Series, Setting, Subtitle,
                         VideoDownload, VideoFile)
from opus.settings_store import RuntimeConfig, current_runtime
from opus.video.metadata import tmdb
from opus.video.pipeline import download, grab, groups, importer, monitor, score, search
from opus.video.channels.base import Candidate
from opus.video.subtitles import fetcher


class Stop(BaseException):
    pass


MINUTE = datetime.timedelta(minutes=1)
HOUR = datetime.timedelta(hours=1)
DAY = datetime.timedelta(days=1)


def ago(delta: datetime.timedelta) -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC) - delta


async def _film(tmdb_id: int = 1) -> int:
    async with db.SessionLocal() as session:
        movie = Movie(tmdb_id=tmdb_id, title="Film", year=2020)
        session.add(movie)
        await session.commit()
        return movie.id


async def _download(movie_id: int, **fields) -> int:
    async with db.SessionLocal() as session:
        row = VideoDownload(kind="movie", movie_id=movie_id,
                            **{"channel": "sabnzbd", "release_title": "Film.2020.1080p",
                               "state": "queued",
                               "job_ref": {"job": "j1"}, **fields})
        session.add(row)
        await session.flush()
        if row.state == "failed":
            await grab.bury(session, row)
        await session.commit()
        return row.id


async def _row(download_id: int) -> VideoDownload:
    async with db.SessionLocal() as session:
        return await session.get(VideoDownload, download_id)


async def _dead_posts() -> list[str]:
    async with db.SessionLocal() as session:
        return list((await session.execute(select(DeadPost.guid))).scalars())


async def _setting(key: str, value: str) -> None:
    async with db.SessionLocal() as session:
        await session.execute(insert(Setting).values(key=key, value=value))
        await session.commit()


@pytest.fixture
def poll(clean, monkeypatch, caplog):
    async def stop(seconds):
        raise Stop

    monkeypatch.setattr(download, "asyncio", SimpleNamespace(sleep=stop, to_thread=asyncio.to_thread))
    monkeypatch.setattr(download, "_channel_poll_counter", 0)

    statuses: dict[str, JobStatus | Exception] = {}
    dropped: list[dict] = []
    replaced: list[int] = []

    async def job_status(config, job_ref):
        answer = statuses[job_ref["job"]]
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def drop(config, job_ref):
        dropped.append(job_ref)

    def replace_soon(download_id):
        replaced.append(download_id)

    monkeypatch.setattr(acquire, "job_status", job_status)
    monkeypatch.setattr(acquire, "drop", drop)
    monkeypatch.setattr(grab, "replace_soon", replace_soon)

    def once():
        with pytest.raises(Stop):
            run(download.poll_downloads_loop())
        assert "download poll loop iteration failed" not in caplog.text

    def drop_with(answer):
        monkeypatch.setattr(acquire, "drop", answer)

    return SimpleNamespace(statuses=statuses, dropped=dropped, replaced=replaced, once=once,
                           drop_with=drop_with)


def test_progress_moves_a_queued_job_and_a_started_one_becomes_downloading(poll):
    film = run(_film())
    waiting = run(_download(film, job_ref={"job": "j1"}))
    started = run(_download(film, job_ref={"job": "j2"}))
    poll.statuses.update(j1=JobStatus("queued", progress=0.0, detail="in line"),
                         j2=JobStatus("downloading", progress=0.42, detail="12 MB/s"))
    poll.once()

    first, second = run(_row(waiting)), run(_row(started))
    assert (first.state, first.progress, first.detail) == ("queued", 0.0, "in line")
    assert (second.state, second.progress, second.detail) == ("downloading", 0.42, "12 MB/s")
    assert poll.replaced == [] and poll.dropped == []


def test_a_job_opus_cannot_account_for_is_kept_waiting_inside_the_grace(poll):
    film = run(_film())
    fresh = run(_download(film, state="downloading", progress=0.3,
                          created_at=ago(acquire.UNACCOUNTED_GRACE - MINUTE)))
    poll.statuses["j1"] = JobStatus("unknown", detail="OPUS has no such job")
    poll.once()

    row = run(_row(fresh))
    assert (row.state, row.detail) == ("downloading", "OPUS has no such job")
    assert poll.replaced == []


def test_a_job_forgotten_past_the_grace_fails_and_the_next_release_is_asked_for(poll):
    film = run(_film())
    lost = run(_download(film, created_at=ago(acquire.UNACCOUNTED_GRACE + MINUTE)))
    poll.statuses["j1"] = JobStatus("unknown", detail="OPUS has no such job")
    poll.once()

    row = run(_row(lost))
    assert (row.state, row.detail) == ("failed", "sabnzbd lost the job: OPUS has no such job")
    assert poll.replaced == [lost] and poll.dropped == [{"job": "j1"}]


def test_a_job_that_has_not_moved_inside_the_stall_grace_is_left_downloading(poll):
    film = run(_film())
    fresh = run(_download(film, state="downloading", progress=0.37,
                          created_at=ago(DAY * 5), progress_at=ago(acquire.STALLED_GRACE - HOUR)))
    poll.statuses["j1"] = JobStatus("downloading", progress=0.37, detail="0 seeds")
    poll.once()

    row = run(_row(fresh))
    assert (row.state, row.detail) == ("downloading", "0 seeds")
    assert poll.dropped == [] and poll.replaced == []


def test_a_job_that_moves_is_kept_however_old_and_its_clock_restarts(poll):
    film = run(_film())
    slow = run(_download(film, state="downloading", progress=0.37,
                         created_at=ago(DAY * 2), progress_at=ago(acquire.STALLED_GRACE + HOUR)))
    poll.statuses["j1"] = JobStatus("downloading", progress=0.38, detail="3 kB/s")
    poll.once()

    row = run(_row(slow))
    assert (row.state, row.progress) == ("downloading", 0.38)
    assert ago(MINUTE) < row.progress_at
    assert poll.dropped == [] and poll.replaced == []


@pytest.mark.parametrize("progress", [0.0, 0.37])
def test_a_job_that_has_not_moved_past_the_grace_is_dropped_buried_and_replaced(poll, progress):
    film = run(_film())
    dead = run(_download(film, state="downloading", release_guid="g-dead", progress=progress,
                         progress_at=ago(acquire.STALLED_GRACE + HOUR)))
    poll.statuses["j1"] = JobStatus("downloading", progress=progress, detail="0 seeds")
    poll.once()

    row = run(_row(dead))
    assert (row.state, row.detail) == (
        "failed", f"no progress in 24 h at {progress:.0%}: 0 seeds")
    assert poll.dropped == [{"job": "j1"}] and poll.replaced == [dead]
    assert run(_dead_posts()) == ["g-dead"]


def test_a_stalled_job_the_client_would_not_drop_waits_for_the_next_poll(poll):
    film = run(_film())
    dead = run(_download(film, state="downloading", progress_at=ago(acquire.STALLED_GRACE + HOUR)))
    poll.statuses["j1"] = JobStatus("downloading", progress=0.0, detail="metaDL — 0 seeds")

    async def refusing(config, job_ref):
        raise AcquireError("OPUS unreachable dropping job j1")
    poll.drop_with(refusing)
    poll.once()

    row = run(_row(dead))
    assert (row.state, row.detail) == ("downloading", "OPUS unreachable dropping job j1")
    assert poll.replaced == []


def test_a_failed_job_fails_its_row_with_the_reason(poll):
    film = run(_film())
    failing = run(_download(film, state="downloading"))
    poll.statuses["j1"] = JobStatus("failed", progress=0.7, detail="missing articles")
    poll.once()

    row = run(_row(failing))
    assert (row.state, row.progress, row.detail) == ("failed", 0.7, "missing articles")
    assert poll.replaced == [failing] and poll.dropped == [{"job": "j1"}]


def test_opus_unreachable_leaves_the_row_as_it_was_and_says_why(poll):
    film = run(_film())
    polled = run(_download(film, state="downloading", progress=0.5))
    poll.statuses["j1"] = AcquireError("OPUS status failed: connection refused")
    poll.once()

    row = run(_row(polled))
    assert (row.state, row.progress, row.detail) == (
        "downloading", 0.5, "OPUS status failed: connection refused")
    assert poll.replaced == []


def test_a_complete_job_records_its_folder_before_the_import_and_drops_the_job(poll, monkeypatch):
    seen = []

    async def import_download(session, config, dl, directory):
        async with db.SessionLocal() as other:
            stored = await other.get(VideoDownload, dl.id)
            seen.append((stored.state, stored.job_ref["landing"], directory))
        dl.state = "imported"

    monkeypatch.setattr(importer, "import_download", import_download)
    film = run(_film())
    done = run(_download(film, state="downloading"))
    poll.statuses["j1"] = JobStatus("complete", progress=1.0, directory="/landing/movies/Film")
    poll.once()

    assert seen == [("downloaded", "/landing/movies/Film", "/landing/movies/Film")]
    assert run(_row(done)).state == "imported"
    assert poll.dropped == [{"job": "j1", "landing": "/landing/movies/Film"}]
    assert poll.replaced == []


def test_the_job_is_kept_when_cleanup_after_import_is_off(poll, monkeypatch):
    async def import_download(session, config, dl, directory):
        dl.state = "imported"

    monkeypatch.setattr(importer, "import_download", import_download)
    run(_setting("cleanup_after_import", "false"))
    film = run(_film())
    run(_download(film))
    poll.statuses["j1"] = JobStatus("complete", directory="/landing/movies/Film")
    poll.once()

    assert poll.dropped == []


def test_a_failed_import_fails_the_row_drops_its_landing_and_asks_for_the_next_release(
        poll, monkeypatch):
    async def import_download(session, config, dl, directory):
        dl.state = "imported"
        raise importer.ImportFailure(f"completed download not found at {directory}")

    monkeypatch.setattr(importer, "import_download", import_download)
    film = run(_film())
    broken = run(_download(film))
    poll.statuses["j1"] = JobStatus("complete", directory="/landing/movies/Film")
    poll.once()

    row = run(_row(broken))
    assert (row.state, row.detail) == ("failed", "completed download not found at /landing/movies/Film")
    assert row.job_ref["landing"] == "/landing/movies/Film"
    assert poll.replaced == [broken]
    assert poll.dropped == [{"job": "j1", "landing": "/landing/movies/Film"}]


def test_an_import_stranded_by_a_restart_is_resumed_from_the_recorded_folder(poll, monkeypatch):
    seen = []

    async def import_download(session, config, dl, directory):
        seen.append(directory)
        dl.state = "imported"

    monkeypatch.setattr(importer, "import_download", import_download)
    film = run(_film())
    stranded = run(_download(film, state="downloaded",
                             job_ref={"job": "j1", "landing": "/landing/movies/Film"}))
    poll.once()

    assert seen == ["/landing/movies/Film"]
    assert run(_row(stranded)).state == "imported"


async def _waiting(film: int, **fields) -> int:
    async with db.SessionLocal() as session:
        media = VideoFile(path="/movies/Film (2020)/Film (2020).mkv", movie_id=film)
        session.add(media)
        await session.flush()
        row = VideoDownload(kind="movie", movie_id=film, channel="sabnzbd",
                            release_title="Film.2020.1080p", state="waiting_subtitles",
                            progress=1.0, detail="en,hr", updated_at=ago(HOUR),
                            job_ref={"job": "j1", "file_id": media.id}, **fields)
        session.add(row)
        await session.commit()
        return row.id


def test_a_file_waiting_for_subtitles_is_asked_again_only_after_the_retry_interval(poll, monkeypatch):
    asked = []

    async def acquire_missing(session, config, media, langs, *, query_hint=""):
        asked.append(tuple(langs))
        return []

    monkeypatch.setattr(fetcher, "acquire_missing", acquire_missing)
    waiting = run(_waiting(run(_film())))
    poll.once()
    poll.once()

    row = run(_row(waiting))
    assert asked == [("en", "hr")]
    assert (row.state, row.detail) == ("waiting_subtitles", "en,hr")
    assert row.updated_at > ago(MINUTE)


def test_subtitles_that_arrive_on_a_retry_complete_the_import(poll, monkeypatch):
    async def acquire_missing(session, config, media, langs, *, query_hint=""):
        session.add(Subtitle(file_id=media.id, lang="hr", source="opensubtitles",
                             format="srt", path="/movies/Film (2020)/Film (2020).hr.srt"))
        await session.flush()
        return [{"lang": "hr"}]

    monkeypatch.setattr(fetcher, "acquire_missing", acquire_missing)
    waiting = run(_waiting(run(_film())))
    poll.once()

    row = run(_row(waiting))
    assert (row.state, row.progress, row.detail) == ("imported", 1.0, "")


def test_a_wait_whose_file_row_is_gone_fails(poll):
    film = run(_film())

    async def orphan():
        async with db.SessionLocal() as session:
            row = VideoDownload(kind="movie", movie_id=film, channel="sabnzbd",
                                state="waiting_subtitles", updated_at=ago(HOUR),
                                job_ref={"job": "j1", "file_id": 999})
            session.add(row)
            await session.commit()
            return row.id

    gone = run(orphan())
    poll.once()

    row = run(_row(gone))
    assert (row.state, row.detail) == ("failed", "imported file row is gone")


@pytest.fixture
def releases(clean, monkeypatch):
    offered: list[Candidate] = []
    grabbed: list[tuple[dict, str]] = []

    async def search_candidates(config, **item):
        return offered

    async def acquired(config, grab_ref, namespace):
        grabbed.append((grab_ref, namespace))
        return f"job-{len(grabbed) + 1}"

    monkeypatch.setattr(search, "search_candidates", search_candidates)
    monkeypatch.setattr(acquire, "grab", acquired)
    return SimpleNamespace(offered=offered, grabbed=grabbed)


def release(title: str, guid: str = "") -> Candidate:
    return Candidate(channel="sabnzbd", title=title, size=1, protocol="usenet",
                     guid=guid or f"guid-{title}", ref={"grab_ref": {"title": title}})


def replace(download_id: int):
    async def go():
        async with db.SessionLocal() as session:
            config = await current_runtime()
            dl = await session.get(VideoDownload, download_id)
            await grab.try_next_release(session, config, dl)
        async with db.SessionLocal() as session:
            return (await session.execute(
                select(VideoDownload.release_title, VideoDownload.state, VideoDownload.job_ref)
                .where(VideoDownload.id != download_id).order_by(VideoDownload.id))).all()

    return run(go())


def test_a_failed_post_is_never_taken_again_but_a_re_post_of_its_title_is(releases):
    film = run(_film())
    run(_download(film, release_title="Film.B", release_guid="post-b", state="failed",
                  created_at=ago(30 * DAY)))
    failed = run(_download(film, release_title="Film.A", release_guid="post-a1", state="failed"))
    releases.offered.extend([release("Film.A", "post-a1"), release("Film.B", "post-b"),
                             release("Film.A", "post-a2")])

    rows = replace(failed)
    assert releases.grabbed == [({"title": "Film.A"}, "movies")]
    assert [tuple(r) for r in rows] == [
        ("Film.B", "failed", {"job": "j1"}),
        ("Film.A", "queued", {"job": "job-2", "category": "movies", "title": "Film.A"})]


def test_a_release_already_on_its_way_is_not_doubled(releases):
    film = run(_film())
    run(_download(film, release_title="Film.B", state="downloading"))
    failed = run(_download(film, release_title="Film.A", state="failed"))
    releases.offered.append(release("Film.C"))

    replace(failed)
    assert releases.grabbed == []


def test_the_walk_goes_on_past_any_number_of_dead_posts(releases):
    film = run(_film())
    for n in range(9):
        run(_download(film, release_title=f"Film.{n}", release_guid=f"guid-Film.{n}", state="failed"))
    failed = run(_download(film, release_title="Film.last", release_guid="guid-Film.last",
                           state="failed"))
    releases.offered.extend([release(f"Film.{n}") for n in range(9)] + [release("Film.fresh")])

    replace(failed)
    assert [ref["title"] for ref, _ in releases.grabbed] == ["Film.fresh"]


def test_nothing_is_grabbed_once_every_release_has_been_tried(releases):
    film = run(_film())
    failed = run(_download(film, release_title="Film.A", release_guid="guid-Film.A", state="failed"))
    releases.offered.append(release("Film.A"))

    assert replace(failed) == []
    assert releases.grabbed == []
    assert run(_movie(film)).search_outcome == "all 1 releases have already failed"


def test_a_failed_download_that_takes_the_next_release_says_so_on_the_film(releases):
    film = run(_film())
    failed = run(_download(film, release_title="Film.A", release_guid="guid-Film.A", state="failed"))
    releases.offered.extend([release("Film.A"), release("Film.B")])

    replace(failed)
    assert run(_movie(film)).search_outcome == "grabbed Film.B"


def test_releases_that_were_all_refused_are_not_reported_as_none_found(monkeypatch):
    async def offered(config, query, category):
        return [Candidate(channel="qbittorrent", title=t, size=1, protocol="torrent", guid=t)
                for t in ("Other.Show.S01E01.1080p", "Third.Show.S01E01.1080p")]

    monkeypatch.setattr(search.prowlarr, "search", offered)
    series = SimpleNamespace(title="Daisy Jones & the Six")
    episode = SimpleNamespace(number=1, season=SimpleNamespace(number=1, series=series))
    found = run(search.search_candidates(RuntimeConfig({}), episode=episode))
    assert search.outcome(found, None) == "2 releases offered, none usable: 2 of something else"
    assert search.outcome(search.Found(), None) == "no release found"



def test_a_channel_that_refuses_is_passed_over_for_the_next_one(releases, monkeypatch):
    film = run(_film())
    failed = run(_download(film, release_title="Film.old", release_guid="guid-Film.old",
                           state="failed"))
    asked = []

    async def acquired(config, grab_ref, namespace):
        asked.append(grab_ref["title"])
        if grab_ref["title"].startswith("Film.T"):
            raise AcquireError("OPUS refused the grab: 502 no infohash")
        return "job-u"

    monkeypatch.setattr(acquire, "grab", acquired)
    torrent = [Candidate(channel="qbittorrent", title=t, size=1, protocol="torrent",
                         guid=f"guid-{t}", ref={"grab_ref": {"title": t}})
               for t in ("Film.T1", "Film.T2")]
    releases.offered.extend([torrent[0], torrent[1], release("Film.U")])

    rows = replace(failed)
    assert asked == ["Film.T1", "Film.U"]
    assert [(title, state) for title, state, _ in rows] == [("Film.U", "queued")]


def test_a_release_that_cannot_be_fetched_keeps_its_channel_in_the_walk(releases, monkeypatch):
    film = run(_film())
    failed = run(_download(film, release_title="Film.old", release_guid="guid-Film.old",
                           state="failed"))
    asked = []

    async def acquired(config, grab_ref, namespace):
        asked.append(grab_ref["title"])
        if grab_ref["title"] == "Film.U1":
            raise ReleaseUnreachable("OPUS could not fetch the release: SSL: WRONG_VERSION_NUMBER")
        return "job-u"

    monkeypatch.setattr(acquire, "grab", acquired)
    torrent = Candidate(channel="qbittorrent", title="Film.T", size=1, protocol="torrent",
                        guid="guid-Film.T", ref={"grab_ref": {"title": "Film.T"}})
    releases.offered.extend([release("Film.U1"), release("Film.U2"), torrent])

    rows = replace(failed)
    assert asked == ["Film.U1", "Film.U2"]
    assert [(title, state) for title, state, _ in rows] == [("Film.U2", "queued")]


def test_every_channel_refusing_is_said_not_swallowed(releases, monkeypatch):
    film = run(_film())

    async def refused(config, grab_ref, namespace):
        raise AcquireError("OPUS refused the grab: 502 down")

    monkeypatch.setattr(acquire, "grab", refused)
    releases.offered.append(release("Film.A"))

    async def go():
        async with db.SessionLocal() as session:
            movie = await session.get(Movie, film)
            with pytest.raises(AcquireError, match="502 down"):
                await grab.take(session, await current_runtime(), releases.offered, set(),
                                movie=movie)

    run(go())

def test_sidecars_that_would_share_a_name_are_all_kept(clean, tmp_path, monkeypatch):
    release = tmp_path / "landing" / "Film.2020.1080p"
    (release / "Subs").mkdir(parents=True)
    source = release / "Film.2020.1080p.mkv"
    source.write_bytes(b"picture")
    sidecars = {
        "Subs/2_English.srt": b"first by its own name",
        "Subs/3_English.srt": b"second by its own name",
        "Film.2020.1080p.en.srt": b"english",
        "Film.2020.1080p.eng.srt": b"english again",
    }
    for name, content in sidecars.items():
        (release / name).write_bytes(content)
    dest = tmp_path / "movies" / "Film (2020)" / "Film (2020).mkv"

    async def probe(path):
        return {"container": "matroska", "video_codec": "h264", "width": 1920, "height": 1080,
                "audio_langs": ["en"], "duration_s": 6000.0, "subtitle_streams": []}

    monkeypatch.setattr(importer, "probe_file", probe)

    async def intact(path):
        return True

    monkeypatch.setattr(importer, "tail_ok", intact)

    async def scenario():
        movie_id = await _film()
        download_id = await _download(movie_id)
        async with db.SessionLocal() as session:
            config = await current_runtime()
            config = RuntimeConfig({**config.values, "movies_dir": str(tmp_path / "movies")})
            dl = await session.get(VideoDownload, download_id)
            media = await importer._persist_file(session, dl, config, source.parent, source, dest)
            await importing.commit(session)
            return (await session.execute(
                select(Subtitle.lang, Subtitle.path).where(Subtitle.file_id == media.id))).all()

    rows = run(scenario())
    paths = [path for _, path in rows]
    assert len(set(paths)) == 4
    assert sorted(Path(path).read_bytes() for path in paths) == sorted(sidecars.values())
    assert sorted(lang for lang, _ in rows) == ["en", "en", "en", "en"]
    assert all(path.startswith(str(dest.parent / "Film (2020).")) for path in paths)


@pytest.mark.parametrize("failure", ["probe", "tail", "commit"])
def test_a_rejected_video_replacement_preserves_old_bytes_and_catalogue(clean, tmp_path, monkeypatch, failure):
    from sqlalchemy.ext.asyncio import AsyncSession
    from opus.video.subtitles.probe import ProbeError

    source = tmp_path / "landing" / "grab" / "Film.mkv"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"new video")
    dest = tmp_path / "movies" / "Film (2020)" / "Film (2020).mkv"
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"old video")

    async def probe(path):
        if failure == "probe":
            raise ProbeError("invalid container")
        return {"container": "matroska", "video_codec": "h264", "width": 1920,
                "height": 1080, "audio_langs": [], "duration_s": 6000,
                "subtitle_streams": []}

    async def intact(path):
        return failure != "tail"

    def next_release(*args):
        pass

    monkeypatch.setattr(importer, "probe_file", probe)
    monkeypatch.setattr(importer, "tail_ok", intact)
    monkeypatch.setattr(grab, "replace_soon", next_release)
    original = AsyncSession.commit

    async def commit(session):
        if failure == "commit" and "file_import" in session.info:
            raise OSError("catalogue commit failed")
        await original(session)

    monkeypatch.setattr(AsyncSession, "commit", commit)

    async def scenario():
        movie_id = await _film()
        async with db.SessionLocal() as session:
            old = VideoFile(path=str(dest), movie_id=movie_id, release_guid="old", size=9)
            session.add(old)
            await session.commit()
        download_id = await _download(movie_id, job_ref={"landing": "/landing/grab"})
        config = RuntimeConfig({"opus_landing_root": "/landing", "opus_landing_dir": str(source.parent.parent),
                                "movies_dir": str(tmp_path / "movies"), "subtitle_mode": "none"})
        async with db.SessionLocal() as session:
            dl = await session.get(VideoDownload, download_id)
            await download._run_import(session, config, dl)
            media = (await session.execute(select(VideoFile))).scalar_one()
            return media.release_guid, media.size, (await session.get(VideoDownload, download_id)).state

    assert run(scenario()) == ("old", 9, "failed")
    assert dest.read_bytes() == b"old video"
    assert source.read_bytes() == b"new video"


def test_a_real_video_is_validated_and_committed_without_consuming_its_source(clean, tmp_path):
    source = tmp_path / "landing" / "grab" / "Film.mkv"
    source.parent.mkdir(parents=True)
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                    "color=c=blue:s=32x32:r=10:d=3", "-c:v", "libx264", str(source)], check=True)
    content = source.read_bytes()
    dest = tmp_path / "movies" / "Film (2020)" / "Film (2020).mkv"
    config = RuntimeConfig({"movies_dir": str(tmp_path / "movies")})

    async def scenario():
        movie_id = await _film()
        download_id = await _download(movie_id)
        async with db.SessionLocal() as session:
            dl = await session.get(VideoDownload, download_id)
            media = await importer._persist_file(session, dl, config, source.parent, source, dest)
            await importing.commit(session)
            return media.video_codec, media.width, media.size

    assert run(scenario()) == ("h264", 32, len(content))
    assert dest.read_bytes() == content
    assert source.read_bytes() == content


def test_sidecars_already_named_for_their_video_stay_where_they_are(tmp_path):
    dest = tmp_path / "Film (2020).mkv"
    kept = [{"path": str(tmp_path / "Film (2020).en.srt"), "lang": "en", "format": "srt"},
            {"path": str(tmp_path / "Film (2020).2.en.srt"), "lang": "en", "format": "srt"},
            {"path": str(tmp_path / "Other.en.srt"), "lang": "en", "format": "srt"}]
    assert importer._sidecar_names(dest, kept) == [
        tmp_path / "Film (2020).en.srt", tmp_path / "Film (2020).2.en.srt",
        tmp_path / "Film (2020).3.en.srt"]


def test_a_replacement_retires_the_old_file_and_keeps_its_own_subtitles(clean, tmp_path, monkeypatch):
    shelf = tmp_path / "movies" / "Film (2020)"
    shelf.mkdir(parents=True)
    old_video = shelf / "Film (2020).mp4"
    old_video.write_bytes(b"bad sound")
    old_sub = shelf / "Film (2020).en.srt"
    old_sub.write_bytes(b"old english")

    release = tmp_path / "landing" / "Film.2020.2160p"
    release.mkdir(parents=True)
    source = release / "Film.2020.2160p.mkv"
    source.write_bytes(b"good sound")
    (release / "Film.2020.2160p.en.srt").write_bytes(b"new english")
    dest = shelf / "Film (2020).mkv"

    async def probe(path):
        return {"container": "matroska", "video_codec": "hevc", "width": 3840, "height": 2160,
                "audio_langs": ["en"], "duration_s": 6000.0, "subtitle_streams": []}

    monkeypatch.setattr(importer, "probe_file", probe)

    async def intact(path):
        return True

    monkeypatch.setattr(importer, "tail_ok", intact)

    async def scenario():
        movie_id = await _film()
        async with db.SessionLocal() as session:
            (await session.get(Movie, movie_id)).upgrade_to = "2160p"
            old = VideoFile(path=str(old_video), movie_id=movie_id, release_guid="guid-old")
            session.add(old)
            await session.flush()
            session.add(Subtitle(file_id=old.id, lang="en", source="external", format="srt",
                                 path=str(old_sub)))
            await session.commit()
        download_id = await _download(movie_id, release_guid="guid-new",
                                      release_title="Film.2020.2160p")
        async with db.SessionLocal() as session:
            config = await current_runtime()
            config = RuntimeConfig({**config.values, "movies_dir": str(tmp_path / "movies")})
            dl = await session.get(VideoDownload, download_id)
            media = await importer._persist_file(session, dl, config, source.parent, source, dest)
            await importer._retire_replaced(session, media)
            await importing.commit(session)
            files = (await session.execute(
                select(VideoFile.path).where(VideoFile.movie_id == movie_id))).scalars().all()
            upgrade_to = (await session.get(Movie, movie_id)).upgrade_to
            return files, await grab.held_posts(session, movie_id=movie_id), upgrade_to

    files, held, upgrade_to = run(scenario())
    assert files == [str(dest)]
    assert held == {"guid-new"}
    assert upgrade_to is None
    assert not old_video.exists()
    assert dest.read_bytes() == b"good sound"
    assert old_sub.read_bytes() == b"new english"


def test_a_copy_fetched_again_under_the_same_name_leaves_no_old_subtitles(clean, tmp_path, monkeypatch):
    shelf = tmp_path / "movies" / "Film (2020)"
    shelf.mkdir(parents=True)
    dest = shelf / "Film (2020).mkv"
    dest.write_bytes(b"bad sound")
    old_vtt = shelf / "Film (2020).en.3.opus.vtt"
    old_vtt.write_bytes(b"old")
    source = tmp_path / "landing" / "Film.2020.1080p.mkv"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"good sound")

    async def probe(path):
        return {"container": "matroska", "video_codec": "h264", "width": 1920, "height": 1080,
                "audio_langs": ["en"], "duration_s": 6000.0, "subtitle_streams": []}

    monkeypatch.setattr(importer, "probe_file", probe)

    async def intact(path):
        return True

    monkeypatch.setattr(importer, "tail_ok", intact)

    async def scenario():
        movie_id = await _film()
        async with db.SessionLocal() as session:
            old = VideoFile(path=str(dest), movie_id=movie_id)
            session.add(old)
            await session.flush()
            session.add(Subtitle(file_id=old.id, lang="en", source="embedded", format="subrip",
                                 stream_index=3, vtt_path=str(old_vtt)))
            await session.commit()
        download_id = await _download(movie_id)
        async with db.SessionLocal() as session:
            config = await current_runtime()
            config = RuntimeConfig({**config.values, "movies_dir": str(tmp_path / "movies")})
            dl = await session.get(VideoDownload, download_id)
            await importer._persist_file(session, dl, config, source.parent, source, dest)
            await importing.commit(session)

    run(scenario())
    assert dest.read_bytes() == b"good sound"
    assert not old_vtt.exists()


def test_a_copy_landing_on_the_old_name_remembers_the_release_it_replaced(clean, tmp_path, monkeypatch):
    shelf = tmp_path / "movies" / "Film (2020)"
    shelf.mkdir(parents=True)
    dest = shelf / "Film (2020).mkv"
    dest.write_bytes(b"web copy")
    source = tmp_path / "landing" / "Film.2020.1080p.BluRay.x264-NEWGRP.mkv"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"disc copy")

    async def probe(path):
        return {"container": "matroska", "video_codec": "h264", "width": 1920, "height": 1080,
                "audio_langs": ["en"], "duration_s": 6000.0, "subtitle_streams": []}

    async def intact(path):
        return True

    monkeypatch.setattr(importer, "probe_file", probe)
    monkeypatch.setattr(importer, "tail_ok", intact)

    async def scenario():
        movie_id = await _film()
        async with db.SessionLocal() as session:
            old = VideoFile(path=str(dest), movie_id=movie_id, release_guid="post-web",
                            release_title="Film.2020.1080p.WEB.H264-OLDGRP")
            session.add(old)
            await session.flush()
            session.add(Subtitle(file_id=old.id, lang="fi", source="embedded", format="subrip",
                                 stream_index=2))
            await session.commit()
            old_id = old.id
        waiting = [await _download(movie_id, release_title="Film.2020.1080p.WEB.H264-OLDGRP",
                                   release_guid="post-web", state="waiting_subtitles",
                                   job_ref={"job": f"j{n}", "file_id": old_id}) for n in range(2)]
        download_id = await _download(movie_id, release_guid="post-disc",
                                      release_title="Film.2020.1080p.BluRay.x264-NEWGRP")
        async with db.SessionLocal() as session:
            config = await current_runtime()
            config = RuntimeConfig({**config.values, "movies_dir": str(tmp_path / "movies")})
            dl = await session.get(VideoDownload, download_id)
            await importer._persist_file(session, dl, config, source, source, dest)
            await importing.commit(session)
        async with db.SessionLocal() as session:
            gone = (await session.execute(select(
                ReplacedRelease.release_guid, ReplacedRelease.release_title,
                ReplacedRelease.embedded_langs))).all()
            settled = (await session.execute(
                select(VideoDownload.state, VideoDownload.detail)
                .where(VideoDownload.id.in_(waiting)))).all()
            return (gone, settled, await grab.rejected_posts(session, movie_id=movie_id),
                    await groups.record(session, ["en"]))

    gone, settled, rejected, record = run(scenario())
    assert gone == [("post-web", "Film.2020.1080p.WEB.H264-OLDGRP", ["fi"])]
    assert settled == [("imported", "replaced by Film.2020.1080p.BluRay.x264-NEWGRP")] * 2
    assert {"post-web", "Film.2020.1080p.WEB.H264-OLDGRP", "post-disc"} <= rejected
    assert record == {"oldgrp": False, "newgrp": False}


def test_the_release_list_says_what_became_of_each_post_already_taken(quick, monkeypatch):
    dead, going, fresh = (release("Film.2020.1080p-DEAD"), release("Film.2020.1080p-GOING"),
                          release("Film.2020.1080p-FRESH"))

    async def search_candidates(config, *, movie=None, episode=None, session=None):
        return [dead, going, fresh]

    monkeypatch.setattr(search, "search_candidates", search_candidates)

    async def scenario():
        movie_id = await _film()
        await _download(movie_id, release_title=dead.title, release_guid=dead.guid, state="failed")
        await _download(movie_id, release_title=going.title, release_guid=going.guid,
                        state="downloading")
        cookie = await signed_in("filip")
        async with library(cookie) as client:
            return await client.get(f"/api/video/movies/{movie_id}/releases")

    listed = run(scenario())
    assert listed.status_code == 200
    assert [(r["title"], r["standing"]) for r in listed.json()] == [
        (dead.title, "failed"), (going.title, "coming"), (fresh.title, "")]


def test_the_monitor_takes_an_episode_whose_air_date_just_arrived(releases, monkeypatch):
    aired = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
    releases.offered.append(release("Show.S01E01.1080p"))

    async def said(config, path, **params):
        if path.endswith("/season/1"):
            return {"episodes": [{"id": 11, "episode_number": 1, "name": "Pilot",
                                  "air_date": aired, "overview": "It begins."}]}
        return {"id": 1, "name": "Show", "seasons": [{"season_number": 1}]}

    monkeypatch.setattr(tmdb, "_get", said)

    async def scenario():
        async with db.SessionLocal() as session:
            series = Series(tmdb_id=1, title="Show", monitored=True)
            session.add(series)
            await session.flush()
            season = Season(series_id=series.id, number=1, monitored=True)
            session.add(season)
            await session.flush()
            session.add(Episode(season_id=season.id, number=1, title="Episode 1", monitored=True))
            await session.commit()
        async with db.SessionLocal() as session:
            await monitor._monitor_pass(session, await current_runtime())
        async with db.SessionLocal() as session:
            return (await session.execute(select(VideoDownload.release_title))).scalars().all()

    assert run(scenario()) == ["Show.S01E01.1080p"]



def ranked_offer(*offers: tuple[str, str, int | None]) -> list[Candidate]:
    config = RuntimeConfig({"protocol_preference": "usenet_first"})
    out = []
    for title, protocol, seeders in offers:
        c = Candidate(channel="sabnzbd" if protocol == "usenet" else "qbittorrent", title=title,
                      size=1, protocol=protocol, seeders=seeders, guid=f"guid-{title}",
                      ref={"grab_ref": {"title": title}})
        score.score_candidate(config, c, profile="2160p")
        out.append(c)
    return score.ranked(config, out)


async def _monitored_film(*, held: str | None = None, upgrade_to: str | None = None) -> int:
    async with db.SessionLocal() as session:
        movie = Movie(tmdb_id=7, title="Film", year=2020, monitored=True, upgrade_to=upgrade_to)
        session.add(movie)
        await session.flush()
        if held:
            session.add(VideoFile(path=f"/movies/{held}.mkv", movie_id=movie.id,
                                  release_title=held, release_guid=f"guid-{held}"))
        await session.commit()
        return movie.id


def _pass_over(movie_id: int):
    async def go():
        async with db.SessionLocal() as session:
            await monitor._monitor_pass(session, await current_runtime())
        async with db.SessionLocal() as session:
            return (await session.get(Movie, movie_id)).upgrade_to
    return run(go())


def test_usenet_1080p_comes_first_and_the_film_remembers_the_2160p_on_offer(releases):
    releases.offered.extend(ranked_offer(("Film 2020 2160p WEB-DL", "torrent", 30),
                                         ("Film.2020.1080p.WEB-DL", "usenet", None)))
    film = run(_monitored_film())

    assert _pass_over(film) == "2160p"
    assert [ref["title"] for ref, _ in releases.grabbed] == ["Film.2020.1080p.WEB-DL"]


def test_a_film_held_below_what_was_on_offer_is_fetched_again_sharper(releases):
    releases.offered.extend(ranked_offer(("Film 2020 2160p WEB-DL", "torrent", 30),
                                         ("Film.2020.1080p.WEB-DL", "usenet", None),
                                         ("Film.2020.1080p.BluRay", "usenet", None)))
    film = run(_monitored_film(held="Film.2020.1080p.WEB-DL", upgrade_to="2160p"))

    assert _pass_over(film) == "2160p"
    assert [ref["title"] for ref, _ in releases.grabbed] == ["Film 2020 2160p WEB-DL"]


def test_with_no_sharper_copy_left_the_film_stops_asking(releases):
    releases.offered.extend(ranked_offer(("Film.2020.1080p.BluRay", "usenet", None)))
    film = run(_monitored_film(held="Film.2020.1080p.WEB-DL", upgrade_to="2160p"))

    assert _pass_over(film) is None
    assert releases.grabbed == []

def test_clearing_a_failed_row_from_the_queue_leaves_its_post_dead(quick, monkeypatch):
    dead = release("Film.2020.1080p-DEAD")

    async def search_candidates(config, *, movie=None, episode=None, session=None):
        return [dead]

    monkeypatch.setattr(search, "search_candidates", search_candidates)

    async def scenario():
        movie_id = await _film()
        row = await _download(movie_id, release_title=dead.title, release_guid=dead.guid,
                              state="failed")
        cookie = await signed_in("filip")
        async with library(cookie) as client:
            cleared = await client.delete(f"/api/video/downloads/{row}")
            listed = await client.get(f"/api/video/movies/{movie_id}/releases")
        return cleared, listed

    cleared, listed = run(scenario())
    assert cleared.status_code == 204
    assert [r["standing"] for r in listed.json()] == ["failed"]


@pytest.fixture
def read_only(monkeypatch):
    monkeypatch.setattr(destination, "_refused", {})
    monkeypatch.setattr(destination, "_takes", lambda refusal: False)

    def shelf(path: Path) -> None:
        destination.refuse(destination.Refused(path, path, errno.EROFS, 0))
    return shelf


def test_a_shelf_that_refuses_the_film_holds_it_in_the_landing_and_buries_nothing(
        poll, read_only, monkeypatch, tmp_path):
    movies = tmp_path / "movies"
    run(_setting("movies_dir", str(movies)))
    tried = []

    async def refused(session, config, dl, directory):
        tried.append(dl.id)
        raise OSError(errno.EROFS, "Read-only file system", str(movies / "Film (2020).mkv"))

    monkeypatch.setattr(importer, "import_download", refused)
    film = run(_film())
    held = run(_download(film, release_guid="g-film"))
    poll.statuses["j1"] = JobStatus("complete", directory="/landing/movies/Film")
    poll.once()
    poll.once()

    row = run(_row(held))
    assert row.state == "downloaded"
    assert f"the shelf {movies} is read-only" in row.detail
    assert tried == [held]
    assert poll.replaced == [] and poll.dropped == [] and run(_dead_posts()) == []

    async def imported(session, config, dl, directory):
        dl.state = "imported"

    monkeypatch.setattr(importer, "import_download", imported)
    monkeypatch.setattr(destination, "_takes", lambda refusal: True)
    poll.once()

    assert run(_row(held)).state == "imported"
    assert poll.dropped == [{"job": "j1", "landing": "/landing/movies/Film"}]


def test_nothing_is_taken_while_the_shelf_refuses_files(releases, read_only):
    read_only(Path("/movies"))
    film = run(_film())
    failed = run(_download(film, release_title="Film.A", release_guid="guid-Film.A",
                           state="failed"))
    releases.offered.append(release("Film.B"))

    assert replace(failed) == []
    assert releases.grabbed == []


def test_the_monitor_does_not_search_for_a_shelf_that_refuses_files(
        releases, read_only, monkeypatch):
    read_only(Path("/movies"))
    asked = []

    async def search_candidates(config, **item):
        asked.append(item)
        return [release("Film.A")]

    monkeypatch.setattr(search, "search_candidates", search_candidates)
    _pass_over(run(_monitored_film()))

    assert asked == [] and releases.grabbed == []


@pytest.mark.parametrize(("files", "protocol", "fake"), [
    ([{"name": "Abbott.Elementary.S06E06.1080p.exe", "size": 9}], "torrent", True),
    ([{"name": "Abbott.Elementary.S06E06.1080p.zip", "size": 9}], "torrent", True),
    ([{"name": "Show/Show.S01E01.mkv", "size": 9}, {"name": "Show/setup.msi"}], "usenet", True),
    ([{"name": "Show/Show.S01E01.mkv", "size": 9}, {"name": "Show/info.nfo"}], "torrent", False),
    ([{"name": "Show.S01E01.part01.rar", "size": 9}], "usenet", False),
    ([{"name": "a8f7e6d5c4b3", "size": 9}, {"name": "a8f7e6d5c4b3.par2"}], "usenet", False),
])
def test_a_release_is_a_fake_when_it_holds_a_program_or_a_torrent_holds_no_video(
        files, protocol, fake):
    assert bool(search.counterfeit(files, protocol)) is fake


def test_fakes_leave_the_list_for_good_and_do_not_use_up_the_inspections(clean, monkeypatch):
    held = {"fake-1": [{"name": "Show.S06E06.exe", "size": 9}],
            "fake-2": [{"name": "Show.S06E06.zip", "size": 9}],
            "real": [{"name": "Show.S06E06.mkv", "size": 9}]}
    asked = []

    async def inspect(config, grab_ref):
        asked.append(grab_ref["guid"])
        return {"available": True, "files": held[grab_ref["guid"]]}

    monkeypatch.setattr(acquire, "inspect", inspect)
    offered = [Candidate(channel="qbittorrent", title=f"Show.S06E06.{guid}", size=1,
                         protocol="torrent", seeders=500, guid=guid, ref={"grab_ref": {"guid": guid}})
               for guid in ("fake-1", "fake-2", "real")]
    config = RuntimeConfig({})
    kept = run(search.refine_candidates(config, offered, profile="1080p", runtime_s=None, depth=1))

    assert [c.guid for c in kept] == ["real"]
    assert asked == ["fake-1", "fake-2", "real"]
    assert sorted(run(_dead_posts())) == ["fake-1", "fake-2"]


def test_a_post_the_provider_no_longer_holds_is_buried_and_known_dead_posts_are_not_asked(
        clean, monkeypatch):
    absent = {"dead": 40, "patchy": 4, "whole": 0, "buried": 40}
    asked = []

    async def inspect(config, grab_ref):
        guid = grab_ref["title"].rsplit(".", 1)[1]
        asked.append(guid)
        return {"available": True, "files": [{"name": "Show.S06E06.part01.rar", "size": 9}],
                "articles_sampled": 40, "articles_absent": absent[guid]}

    async def bury_first():
        async with db.SessionLocal() as session:
            session.add(DeadPost(guid="buried", release_title="Show.S06E06.buried", detail="x"))
            await session.commit()

    run(bury_first())
    monkeypatch.setattr(acquire, "inspect", inspect)
    offered = [release(f"Show.S06E06.{guid}", guid) for guid in ("buried", "dead", "patchy", "whole")]
    kept = run(search.refine_candidates(RuntimeConfig({}), offered, profile="1080p",
                                        runtime_s=None, depth=2))

    assert asked == ["dead", "patchy", "whole"]
    assert "dead" not in [c.guid for c in kept]
    assert {"patchy", "whole"} <= {c.guid for c in kept}
    assert sorted(run(_dead_posts())) == ["buried", "dead"]


def test_a_magnet_whose_files_give_it_away_is_dropped_before_it_downloads(poll):
    film = run(_film())
    fake = run(_download(film, channel="qbittorrent", release_guid="g-fake",
                         release_title="Film.2020.1080p"))
    poll.statuses["j1"] = JobStatus("downloading", progress=0.0,
                                    files=[{"name": "Film.2020.1080p.exe", "size": 9}])
    poll.once()

    row = run(_row(fake))
    assert (row.state, row.detail) == (
        "failed", "fake release, it holds a program: Film.2020.1080p.exe")
    assert poll.dropped == [{"job": "j1"}] and poll.replaced == [fake]
    assert run(_dead_posts()) == ["g-fake"]


def test_a_completed_release_without_video_says_what_it_held(clean, tmp_path):
    landing = tmp_path / "landing" / "grab"
    landing.mkdir(parents=True)
    (landing / "Film.2020.1080p.exe").write_bytes(b"MZ")
    config = RuntimeConfig({"opus_landing_root": "/landing",
                            "opus_landing_dir": str(tmp_path / "landing"),
                            "movies_dir": str(tmp_path / "movies")})

    async def scenario():
        download_id = await _download(await _film())
        async with db.SessionLocal() as session:
            dl = await session.get(VideoDownload, download_id)
            await importer.import_download(session, config, dl, "/landing/grab")

    with pytest.raises(importer.ImportFailure,
                       match="the release holds no video file: Film.2020.1080p.exe"):
        run(scenario())


def test_a_wanted_episode_with_no_release_says_so_on_the_episode_and_in_the_log(
        releases, monkeypatch, caplog):
    aired = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()

    async def said(config, path, **params):
        if path.endswith("/season/2"):
            return {"episodes": [{"id": 21, "episode_number": 10, "name": "Finale",
                                  "air_date": aired, "overview": ""}]}
        return {"id": 1, "name": "Average Joe", "seasons": [{"season_number": 2}]}

    monkeypatch.setattr(tmdb, "_get", said)

    async def scenario():
        async with db.SessionLocal() as session:
            series = Series(tmdb_id=1, title="Average Joe", monitored=True)
            session.add(series)
            await session.flush()
            season = Season(series_id=series.id, number=2, monitored=True)
            session.add(season)
            await session.flush()
            session.add(Episode(season_id=season.id, number=10, title="Finale", monitored=True))
            await session.commit()
        async with db.SessionLocal() as session:
            await monitor._monitor_pass(session, await current_runtime())
        async with db.SessionLocal() as session:
            return (await session.execute(select(Episode))).scalar_one()

    with caplog.at_level("INFO", logger="opus.video.pipeline"):
        episode = run(scenario())
    assert episode.search_outcome == "no release found"
    assert ago(MINUTE) < episode.searched_at
    assert "monitor: no release found for Average Joe S02E10" in caplog.text


def test_a_film_taken_by_the_monitor_records_what_it_took(releases):
    releases.offered.append(release("Film.2020.1080p.WEB-DL"))
    film = run(_monitored_film())
    _pass_over(film)

    movie = run(_movie(film))
    assert movie.search_outcome == "grabbed Film.2020.1080p.WEB-DL"


async def _movie(movie_id: int) -> Movie:
    async with db.SessionLocal() as session:
        return await session.get(Movie, movie_id)


def test_a_pass_tmdb_cannot_answer_is_skipped_out_loud(clean, monkeypatch, caplog):
    async def down(config):
        return False, "TMDB unreachable: timed out"

    async def never(session, config):
        raise AssertionError("the pass ran without TMDB")

    told = []

    async def report(problems):
        told.append(problems)

    monkeypatch.setattr(tmdb, "health", down)
    monkeypatch.setattr(monitor, "_monitor_pass", never)
    monkeypatch.setattr(monitor.alarm, "report", report)
    run(monitor._monitor_round())

    assert "monitor: pass skipped, TMDB does not answer: TMDB unreachable: timed out" in caplog.text
    assert told == [["video monitor skipped: TMDB does not answer: TMDB unreachable: timed out"]]


@pytest.mark.parametrize("tally, problems", [
    ({"searched": 3, "search_failed": 3}, ["every search failed (3)"]),
    ({"searched": 3, "search_failed": 1}, []),
    ({"unchecked": 4}, ["the usenet provider could not be asked about any post (4)"]),
    ({"unchecked": 4, "checked": 1}, []),
])
def test_a_pass_tells_the_alarm_only_what_says_the_chain_is_broken(tally, problems):
    from collections import Counter
    assert monitor._problems(Counter(tally)) == problems


def test_the_alarm_hears_up_or_down_in_kumas_push_form(monkeypatch):
    asked = []

    def answer(request):
        asked.append(dict(request.url.params))
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(answer)
    real = httpx.AsyncClient
    monkeypatch.setattr(alarm.httpx, "AsyncClient", lambda **kw: real(transport=transport, **kw))
    monkeypatch.setattr(alarm.settings, "alarm_url", "https://alarms.example/api/heard/s")
    run(alarm.report([]))
    run(alarm.report(["every search failed (3)"]))
    assert asked == [{"status": "up", "msg": "ok"},
                     {"status": "down", "msg": "every search failed (3)"}]


@pytest.mark.parametrize("released", [
    "Daisy.Jones.and.The.Six.S01E01.1080p.WEB.H264",
    "Daisy Jones & the Six S01E01 1080p",
    "Daisy.Jones.The.Six.S01E01.1080p.WEB.H264",
])
def test_an_ampersand_in_a_series_title_matches_however_a_release_spells_it(released):
    series = SimpleNamespace(title="Daisy Jones & the Six")
    episode = SimpleNamespace(number=1, season=SimpleNamespace(number=1, series=series))
    c = Candidate(channel="sabnzbd", title=released, size=1, protocol="usenet", guid=released)
    score.score_candidate(RuntimeConfig({}), c, profile="1080p", runtime_s=None)
    assert search._release_is_of(c, episode=episode)


def test_the_query_spells_an_ampersand_out(monkeypatch):
    asked = []

    async def prowlarr_search(config, query, category):
        asked.append(query)
        return []

    monkeypatch.setattr(search.prowlarr, "search", prowlarr_search)
    series = SimpleNamespace(title="Daisy Jones & the Six")
    episode = SimpleNamespace(number=3, season=SimpleNamespace(number=1, series=series))
    run(search.search_candidates(RuntimeConfig({}), episode=episode))
    assert asked == ["Daisy Jones and the Six S01E03"]


def test_a_release_without_the_accent_is_of_the_accented_film():
    movie = SimpleNamespace(title="TÁR", year=2022)
    c = Candidate(channel="sabnzbd", title="TAR.2022.1080p.WEB-DL.DDP5.1.H.264", size=1,
                  protocol="usenet", guid="tar")
    score.score_candidate(RuntimeConfig({}), c, profile="1080p", runtime_s=None)
    assert search._release_is_of(c, movie=movie)


def test_a_failed_download_is_replaced_beside_the_poll_one_at_a_time(clean, monkeypatch):
    running, most = [], []

    async def try_next_release(session, config, dl):
        running.append(dl)
        most.append(len(running))
        await asyncio.sleep(0.01)
        running.pop()

    monkeypatch.setattr(grab, "try_next_release", try_next_release)
    monkeypatch.setattr(grab, "_one_replacement", asyncio.Lock())

    async def scenario():
        grab.replace_soon(1)
        grab.replace_soon(2)
        await asyncio.gather(*grab._replacing)

    run(scenario())
    assert most == [1, 1]



@pytest.mark.parametrize("released, wanted, of", [
    ("Game.of.Succession.S01E03.1080p.NF.WEB-DL", "Succession", False),
    ("Succession.2018.S01E03.1080p.WEB-DL", "Succession", True),
    ("The.Office.S02E01.1080p.WEB-DL", "The Office US", True),
    ("Paris.The.Great.Saga.S01E01.1080p.WEB-DL", "Paris: The Great Saga", True),
])
def test_a_release_is_of_a_series_only_when_one_name_begins_the_other(released, wanted, of):
    series = SimpleNamespace(title=wanted)
    numbers = guessit(released)
    episode = SimpleNamespace(number=numbers["episode"],
                              season=SimpleNamespace(number=numbers["season"], series=series))
    c = Candidate(channel="sabnzbd", title=released, size=1, protocol="usenet", guid=released)
    score.score_candidate(RuntimeConfig({}), c, profile="1080p", runtime_s=None)
    assert search._release_is_of(c, episode=episode) is of


def test_a_wanted_title_with_nothing_coming_is_listed_as_stuck_with_its_last_outcome(clean):
    async def scenario():
        async with db.SessionLocal() as session:
            stuck = Movie(tmdb_id=1, title="Stuck", year=2020, monitored=True,
                          search_outcome="3 releases offered, none usable: 3 of something else")
            coming = Movie(tmdb_id=2, title="Coming", year=2021, monitored=True)
            held = Movie(tmdb_id=3, title="Held", year=2022, monitored=True)
            unwanted = Movie(tmdb_id=4, title="Unwanted", year=2023, monitored=False)
            session.add_all([stuck, coming, held, unwanted])
            await session.flush()
            session.add(VideoFile(path="/movies/Held.mkv", movie_id=held.id))
            await session.commit()
            coming_id = coming.id
        await _download(coming_id, state="downloading")
        async with library(await signed_in("filip")) as client:
            return await client.get("/api/downloads/stuck")

    listed = run(scenario())
    assert listed.status_code == 200
    assert [(r["wanted"], r["outcome"]) for r in listed.json()] == [
        ("Stuck (2020)", "3 releases offered, none usable: 3 of something else")]


def _subbed_offer(*titles: str) -> list[Candidate]:
    config = RuntimeConfig({"protocol_preference": "usenet_first"})
    out = []
    for title in titles:
        c = release(title)
        score.score_candidate(config, c, profile="1080p")
        c.subs = groups.expects(c, {"cbfm": False, "ntb": True})
        out.append(c)
    return score.ranked(config, out)


def test_a_group_is_judged_by_the_subtitles_inside_the_files_it_made(clean):
    async def go():
        async with db.SessionLocal() as session:
            for n, (title, inside) in enumerate([
                    ("Show.S01E01.1080p.HDTV.H264-CBFM", None),
                    ("Show.S01E02.1080p.HDTV.H264-CBFM", "fr"),
                    ("Show.S01E03.1080p.WEB.H264-NTb", "en"),
                    ("Show.S01E04.720p.WEB.H264-Mixed", "en"),
                    ("Show.S01E05.720p.WEB.H264-Mixed", None)]):
                f = VideoFile(path=f"/tv/{n}.mkv", release_title=title)
                session.add(f)
                await session.flush()
                if inside:
                    session.add(Subtitle(file_id=f.id, lang=inside, source="embedded", format="srt"))
            session.add(VideoFile(path="/tv/found.mkv"))
            await session.commit()
            return await groups.record(session, ["en", "hr"])

    assert run(go()) == {"cbfm": False, "ntb": True}


def test_a_group_is_still_judged_by_a_file_that_gave_way_to_another(clean):
    async def go():
        async with db.SessionLocal() as session:
            session.add_all([
                ReplacedRelease(release_title="Show.S08E01.1080p.WEB.H264-DUMBRULES",
                                embedded_langs=["fi", "sv"]),
                ReplacedRelease(release_title="Show.S08E02.1080p.WEB.H264-NTb", embedded_langs=["en"]),
                ReplacedRelease(release_title="Show.S08E03.1080p.BluRay.x264-CiNEFiLE")])
            await session.commit()
            return await groups.record(session, ["en", "hr"])

    assert run(go()) == {"dumbrules": False, "ntb": True}


def test_a_release_the_film_already_gave_up_is_not_taken_back_for_its_subtitles(releases):
    releases.offered.extend(_subbed_offer("Film.2020.1080p.WEB.H264-NTb",
                                          "Film.2020.720p.WEB.H264-NTb"))
    film = run(_monitored_film(held="Film.2020.720p.WEB.H264-NTb"))

    async def gave_up():
        async with db.SessionLocal() as session:
            session.add(ReplacedRelease(movie_id=film, release_guid="post-repost",
                                        release_title="Film.2020.1080p.WEB.H264-NTb"))
            await session.commit()

    run(gave_up())
    _pass_over(film)

    assert releases.grabbed == []
    assert run(_movie(film)).search_outcome == "no release on offer is expected to carry subtitles"


def test_a_release_unknown_to_the_record_is_judged_by_its_source():
    offer = _subbed_offer("Show.S01E01.1080p.HDTV.H264-NEW",
                                       "Show.S01E01.720p.WEB.H264-NEW",
                                       "Show.S01E01.1080p.H264-NEW")
    by_title = {c.title: c.subs for c in offer}
    assert by_title == {"Show.S01E01.1080p.HDTV.H264-NEW": False,
                        "Show.S01E01.720p.WEB.H264-NEW": True,
                        "Show.S01E01.1080p.H264-NEW": None}


def test_a_copy_expected_to_carry_subtitles_goes_before_a_sharper_one_without():
    first = _subbed_offer("Show.S01E01.2160p.HDTV.H265-CBFM", "Show.S01E01.720p.WEB.H264-NTb")[0]
    assert first.title == "Show.S01E01.720p.WEB.H264-NTb"


def test_no_upgrade_is_remembered_toward_a_copy_without_subtitles():
    offer = _subbed_offer("Show.S01E01.2160p.HDTV.H265-CBFM", "Show.S01E01.720p.WEB.H264-NTb")
    assert score.upgrade_target(offer, offer[0]) is None


def test_a_film_held_without_subtitles_is_fetched_again_with_them_once_a_day(releases):
    releases.offered.extend(_subbed_offer("Film.2020.1080p.HDTV.H264-CBFM",
                                          "Film.2020.720p.WEB.H264-NTb"))
    film = run(_monitored_film(held="Film.2020.1080p.HDTV.H264-CBFM"))

    _pass_over(film)
    _pass_over(film)

    assert [ref["title"] for ref, _ in releases.grabbed] == ["Film.2020.720p.WEB.H264-NTb"]
    movie = run(_movie(film))
    assert movie.search_outcome.startswith("replacing a copy without subtitles")


def test_with_no_copy_expected_to_carry_subtitles_the_film_keeps_what_it_holds(releases):
    releases.offered.extend(_subbed_offer("Film.2020.1080p.HDTV.H264-CBFM"))
    film = run(_monitored_film(held="Film.2020.720p.HDTV.H264-CBFM"))

    _pass_over(film)

    assert releases.grabbed == []
    assert run(_movie(film)).search_outcome == "no release on offer is expected to carry subtitles"


def test_a_film_whose_file_carries_its_subtitles_is_not_searched(releases):
    releases.offered.extend(_subbed_offer("Film.2020.720p.WEB.H264-NTb"))
    film = run(_monitored_film(held="Film.2020.1080p.HDTV.H264-CBFM"))

    async def subtitle():
        async with db.SessionLocal() as session:
            f = (await session.execute(select(VideoFile).where(VideoFile.movie_id == film))).scalar_one()
            session.add(Subtitle(file_id=f.id, lang="hr", source="opensubtitles", format="srt"))
            await session.commit()

    run(subtitle())
    _pass_over(film)

    assert releases.grabbed == []


def test_a_release_nothing_is_known_of_does_not_pass_a_sharper_one():
    first = _subbed_offer("Show.S01E01.1080p.HDTV.H264-CBFM", "Show.S01E01.480p.x264-mSD")[0]
    assert first.title == "Show.S01E01.1080p.HDTV.H264-CBFM"
