import logging
from pathlib import Path

import mutagen
import pytest
from sqlalchemy import select

from conftest import run
from opus import acquire, db
from opus.models import (Artist, MusicDownload, MusicDownloadStatus, Release, ReleaseStatus,
                         Track)
from opus.music.metadata import tracklists
from opus.music.pipeline import adopt
from opus.settings_store import RuntimeConfig
from test_music_import import flac


class Channel:
    def __init__(self, name: str, dropped: list):
        self.name, self.dropped = name, dropped

    async def drop_job(self, job_ref):
        self.dropped.append((self.name, job_ref["job"]))


@pytest.fixture
def hand(clean, tmp_path, monkeypatch):
    landing = tmp_path / "landing"
    config = RuntimeConfig({"opus_landing_root": "/landing", "opus_landing_dir": str(landing)})
    state = {"jobs": [], "claimed": [], "dropped": []}

    async def unclaimed(_config):
        return [j for j in state["jobs"] if j["id"] not in state["claimed"]]

    async def claim(_config, job_id):
        state["claimed"].append(job_id)

    monkeypatch.setattr(acquire, "unclaimed", unclaimed)
    monkeypatch.setattr(acquire, "claim", claim)
    monkeypatch.setattr(adopt, "enabled_channels", lambda config: [
        Channel("tidal", state["dropped"]), Channel("slskd", state["dropped"])])
    monkeypatch.setattr(adopt, "_left", {})

    def job(job_id: str, folder: str, artist="Somebody", album="Record", engine="tidal"):
        for n, title in enumerate(["Morning", "Noon"], 1):
            path = flac(landing / "stream" / "manual" / folder / f"0{n} {title}.flac", title, n)
            audio = mutagen.File(path, easy=True)
            audio["artist"], audio["album"] = artist, album
            audio.save()
        state["jobs"].append({"id": job_id, "engine": engine, "title": folder,
                              "landing_path": f"/landing/stream/manual/{folder}"})

    state["job"], state["config"] = job, config
    return state


async def _catalogue(status=ReleaseStatus.WANTED, tracks=True) -> int:
    async with db.SessionLocal() as session:
        artist = Artist(name="Somebody", begin_year=1990)
        session.add(artist)
        await session.flush()
        release = Release(artist_id=artist.id, title="Record", track_count=2, status=status)
        session.add(release)
        await session.flush()
        if tracks:
            session.add_all([Track(release_id=release.id, position=1, title="Morning"),
                             Track(release_id=release.id, position=2, title="Noon")])
        await session.commit()
        return release.id


async def _downloads() -> list[MusicDownload]:
    async with db.SessionLocal() as session:
        return list((await session.execute(
            select(MusicDownload).order_by(MusicDownload.id))).scalars())


def test_a_hand_grab_becomes_our_download_and_the_one_in_flight_gives_way(hand):
    async def scenario():
        release_id = await _catalogue(ReleaseStatus.DOWNLOADING)
        async with db.SessionLocal() as session:
            session.add(MusicDownload(release_id=release_id, channel="slskd",
                                      status=MusicDownloadStatus.DOWNLOADING,
                                      job_ref={"job": "peer"}))
            await session.commit()
        hand["job"]("j1", "Somebody - Record")
        await adopt.adopt_hand_grabs(hand["config"])
        return release_id, await _downloads()

    release_id, (old, new) = run(scenario())
    assert hand["claimed"] == ["j1"]
    assert old.status == MusicDownloadStatus.CANCELLED and "hand grab" in old.error
    assert hand["dropped"] == [("slskd", "peer")]
    assert (new.release_id, new.channel, new.status) == (release_id, "tidal",
                                                        MusicDownloadStatus.DOWNLOADING)
    assert new.job_ref["job"] == "j1"
    assert new.job_ref["directory"] == "/landing/stream/manual/Somebody - Record"


def test_a_hand_grab_the_catalogue_cannot_place_stays_and_is_said_once(hand, caplog):
    hand["job"]("j2", "Stranger - Thing", artist="Stranger", album="Thing")

    async def scenario():
        await _catalogue()
        await adopt.adopt_hand_grabs(hand["config"])
        await adopt.adopt_hand_grabs(hand["config"])
        return await _downloads()

    with caplog.at_level(logging.WARNING, logger="opus.music.pipeline"):
        assert run(scenario()) == []
    assert hand["claimed"] == []
    said = [r.getMessage() for r in caplog.records if "Stranger - Thing" in r.getMessage()]
    assert len(said) == 1 and "not in the catalogue" in said[0]


def test_a_hand_grab_of_a_complete_album_is_left_alone(hand):
    hand["job"]("j3", "Somebody - Record")

    async def scenario():
        await _catalogue(ReleaseStatus.COMPLETE)
        await adopt.adopt_hand_grabs(hand["config"])
        return await _downloads()

    assert run(scenario()) == [] and hand["claimed"] == []


def test_a_hand_grab_without_audio_is_not_ours(hand):
    folder = hand["config"].get("opus_landing_dir")
    (Path(folder) / "torrent" / "manual" / "A Film").mkdir(parents=True)
    (Path(folder) / "torrent" / "manual" / "A Film" / "film.mkv").write_bytes(b"x")
    hand["jobs"].append({"id": "j4", "engine": "qbittorrent", "title": "A Film",
                         "landing_path": "/landing/torrent/manual/A Film"})
    run(adopt.adopt_hand_grabs(hand["config"]))
    assert hand["claimed"] == [] and adopt._left == {}


def test_a_hand_grab_waits_for_a_tracklist_rather_than_fail_and_lose_its_files(hand, monkeypatch):
    async def none(session, release):
        raise tracklists.DiscographyError("no configured source provides a tracklist")

    monkeypatch.setattr(tracklists, "ensure_tracks", none)
    hand["job"]("j5", "Somebody - Record")

    async def scenario():
        await _catalogue(tracks=False)
        await adopt.adopt_hand_grabs(hand["config"])
        return await _downloads()

    assert run(scenario()) == [] and hand["claimed"] == []
    assert "has no tracklist" in adopt._left["j5"]


def test_a_hand_grab_whose_folder_is_gone_is_dropped(hand, monkeypatch):
    dropped = []

    async def drop(_config, job_ref):
        dropped.append(job_ref["job"])

    monkeypatch.setattr(acquire, "drop", drop)
    hand["job"]("j1", "Somebody - Record")
    hand["jobs"].append({"id": "j5", "engine": "tidal", "title": "Gone - Album",
                         "landing_path": "/landing/stream/manual/Gone - Album"})
    run(adopt.adopt_hand_grabs(hand["config"]))
    assert "j5" in hand["claimed"] and dropped == ["j5"] and "j5" not in adopt._left


def test_a_hand_grab_is_kept_when_the_landing_zone_is_not_mounted(hand, monkeypatch):
    dropped = []

    async def drop(_config, job_ref):
        dropped.append(job_ref["job"])

    monkeypatch.setattr(acquire, "drop", drop)
    hand["jobs"].append({"id": "j6", "engine": "tidal", "title": "Gone - Album",
                         "landing_path": "/landing/stream/manual/Gone - Album"})
    run(adopt.adopt_hand_grabs(hand["config"]))
    assert hand["claimed"] == [] and dropped == [] and "j6" in adopt._left
