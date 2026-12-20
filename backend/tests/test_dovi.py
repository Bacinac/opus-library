from types import SimpleNamespace

from opus.api.routers.video import shared


def test_profile_follows_file_replacement(tmp_path, monkeypatch):
    path = tmp_path / "film.mkv"
    path.write_bytes(b"first")
    answers = iter(["5\n", ""])

    def probe(command, **kwargs):
        assert command[-1] == str(path)
        assert "stream_side_data=dv_profile" in command
        return SimpleNamespace(stdout=next(answers))

    monkeypatch.setattr(shared.subprocess, "run", probe)
    assert shared._dovi_profile(str(path)) == 5
    assert shared._dovi_profile(str(path)) == 5
    path.write_bytes(b"replacement")
    assert shared._dovi_profile(str(path)) is None
