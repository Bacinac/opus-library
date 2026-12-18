import asyncio

from opus.settings_store import RuntimeConfig
from opus.video.subtitles import opensubtitles, timing

CONFIG = RuntimeConfig({"opensubtitles_api_key": "k", "opensubtitles_username": "u",
                        "opensubtitles_password": "p"})


class Answer:
    status_code = 200

    def __init__(self, data):
        self.data = data

    def json(self):
        return {"data": self.data}


def offered(file_id, release):
    return {"attributes": {"language": "en", "release": release, "download_count": 1,
                           "files": [{"file_id": file_id}]}}


def test_a_subtitle_that_fitted_another_cut_is_not_paid_for_again(tmp_path, monkeypatch):
    video = tmp_path / "Show.S02E06.mkv"
    video.write_bytes(b"")
    paid = []

    async def get(client, path, **kwargs):
        return Answer([offered(7, "Show.S02E06.DivX-MVGroup")])

    async def login(client, config):
        return "token"

    async def download(client, auth, candidate):
        paid.append(candidate["attributes"]["files"][0]["file_id"])
        return b"1\n00:00:01,000 --> 00:00:02,000\nhi\n"

    monkeypatch.setattr(opensubtitles.http, "get", get)
    monkeypatch.setattr(opensubtitles, "_login", login)
    monkeypatch.setattr(opensubtitles, "_download", download)
    monkeypatch.setattr(opensubtitles, "_moviehash", lambda path: None)
    monkeypatch.setattr(timing, "check", lambda path, duration: timing.Fit("mismatch", 1.05, 2957.0))

    def fetch(refused):
        return asyncio.run(opensubtitles.fetch(
            CONFIG, video_path=str(video), langs=["en", "hr"], duration_s=2818.0,
            parent_tmdb_id=9311, season=2, episode=6, refused=refused))

    assert fetch(frozenset()) == ([], [7])
    assert fetch(frozenset({7})) == ([], [])
    assert paid == [7]
    assert not list(tmp_path.glob("*.srt*"))
