import datetime

import pytest

from conftest import run
from opus import acquire, db
from opus.acquire import AcquireError, JobStatus
from opus.models import (Artist, MusicDownload, MusicDownloadStatus, Release, ReleaseStatus)
from opus.music.pipeline import download, grab, state

HOUR = datetime.timedelta(hours=1)


def ago(delta: datetime.timedelta) -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC) - delta


class Channel:
    name = "slskd"

    def __init__(self):
        self.statuses: dict[str, JobStatus] = {}
        self.dropped: list[str] = []
        self.refuse_drop = False

    async def job_status(self, job_ref):
        return self.statuses[job_ref["job"]]

    async def drop_job(self, job_ref):
        if self.refuse_drop:
            raise AcquireError("OPUS unreachable dropping job")
        self.dropped.append(job_ref["job"])


@pytest.fixture
def poll(clean, monkeypatch):
    channel = Channel()
    asked: list[tuple[int, str, bool]] = []

    async def nobody(config):
        pass

    async def kept(*args):
        pass

    monkeypatch.setattr(download.adopt, "adopt_hand_grabs", nobody)
    monkeypatch.setattr(download, "enabled_channels", lambda config: [channel])
    monkeypatch.setattr(grab, "drop_landing", kept)
    monkeypatch.setattr(grab, "spawn_grab", lambda release_id, mode="full", *, recovery=False:
                        asked.append((release_id, mode, recovery)))
    state.live.clear()
    channel.asked = asked
    return channel


async def _download(**fields) -> tuple[int, int]:
    async with db.SessionLocal() as session:
        artist = Artist(name="Somebody", begin_year=1990)
        session.add(artist)
        await session.flush()
        release = Release(artist_id=artist.id, title="Record", track_count=2,
                          status=ReleaseStatus.DOWNLOADING)
        session.add(release)
        await session.flush()
        row = MusicDownload(release_id=release.id, channel="slskd",
                            status=MusicDownloadStatus.DOWNLOADING,
                            **{"job_ref": {"job": "j1"}, **fields})
        session.add(row)
        await session.commit()
        return release.id, row.id


async def _row(download_id: int) -> MusicDownload:
    async with db.SessionLocal() as session:
        return await session.get(MusicDownload, download_id)


def test_a_peer_who_queued_us_and_left_is_given_up_and_the_next_channel_asked(poll):
    release_id, download_id = run(_download(
        created_at=ago(HOUR * 72), progress_at=ago(acquire.STALLED_GRACE + HOUR)))
    poll.statuses["j1"] = JobStatus("queued", detail="Queued, Remotely")
    run(download._poll_once())

    row = run(_row(download_id))
    assert row.status == MusicDownloadStatus.FAILED
    assert row.error == "no progress in 24 h at 0%: Queued, Remotely"
    assert poll.dropped == ["j1"]
    assert poll.asked == [(release_id, "full", True)]


def test_a_slow_album_that_keeps_moving_is_waited_for_however_long(poll):
    _, download_id = run(_download(
        created_at=ago(HOUR * 48), progress=0.37, progress_at=ago(acquire.STALLED_GRACE + HOUR)))
    poll.statuses["j1"] = JobStatus("downloading", progress=0.4,
                                    files=[{"name": "01 Morning.flac", "size": 30}])
    run(download._poll_once())

    row = run(_row(download_id))
    assert (row.status, row.progress) == (MusicDownloadStatus.DOWNLOADING, 0.4)
    assert ago(HOUR) < row.progress_at
    assert poll.dropped == [] and poll.asked == []
    assert state.live[download_id]["files"] == [
        {"name": "01 Morning.flac", "size": 30, "state": "downloading"}]


def test_a_stall_the_client_will_not_drop_waits_for_the_next_poll(poll):
    _, download_id = run(_download(progress_at=ago(acquire.STALLED_GRACE + HOUR)))
    poll.statuses["j1"] = JobStatus("queued")
    poll.refuse_drop = True
    run(download._poll_once())

    assert run(_row(download_id)).status == MusicDownloadStatus.DOWNLOADING
    assert poll.asked == []


def test_a_download_deleted_mid_poll_leaves_the_others_polled(poll, monkeypatch):
    _, gone_id = run(_download())
    _, kept_id = run(_download(job_ref={"job": "j2"}))
    imported: list[int] = []

    async def deleted_meanwhile(job_ref):
        if job_ref["job"] == "j1":
            async with db.SessionLocal() as session:
                await session.delete(await session.get(MusicDownload, gone_id))
                await session.commit()
        return JobStatus("complete", directory=f"/landing/{job_ref['job']}")

    async def importing(download_id):
        imported.append(download_id)

    poll.job_status = deleted_meanwhile
    monkeypatch.setattr(download.destination, "refused", lambda music_dir: None)
    monkeypatch.setattr(download.importer, "import_download", importing)
    run(download._poll_once())

    assert imported == [kept_id]
    assert run(_row(kept_id)).job_ref == {"job": "j2", "directory": "/landing/j2"}
