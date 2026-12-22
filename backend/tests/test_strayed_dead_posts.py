import importlib.util
from pathlib import Path

import pytest

_PATH = next((Path(__file__).parents[1] / "alembic" / "versions").glob("d7a3c19e5b40_*.py"))
_SPEC = importlib.util.spec_from_file_location("strayed_migration", _PATH)
migration = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(migration)

GAME_CHANGER = "Game Changer S08E07 Earwigs 1080p DRPO WEB-DL AAC2 0 H 264-NTb"


@pytest.mark.parametrize(("title", "detail", "returns"), [
    ("Game Changer S08E07 Earwigs 1080p DRPO WEB-DL H 264-SUNSTONE",
     "import failed: [Errno 2] No such file or directory: '/downloads/tv/_UNPACK_Hustle.S08E06."
     "iNTERNAL.1080p.WEB.H264-DUMBRULES/0942c519dd714d18a336cd6e14a705af.mkv'", True),
    (GAME_CHANGER,
     "import failed: [Errno 2] No such file or directory: '/downloads/tv/_UNPACK_The.Graham.Norton"
     ".Show.S32E04.1080p.HDTV.H264-FTP/The.Graham.Norton.Show.S32E04.1080p.HDTV.H264-FTP.mkv'", True),
    (GAME_CHANGER,
     "import failed: [Errno 2] No such file or directory: '/downloads/tv/Game Changer S08E07 Earwigs "
     "1080p DRPO WEB-DL AAC2 0 H 264-NTb[EZTVx.to].mkv'", False),
    ("Show.S01E01.1080p.WEB.H264-GRP",
     "import failed: [Errno 2] No such file or directory: '/downloads/tv/_UNPACK_Show.S01E01.1080p"
     ".WEB.H264-GRP/abc.mkv'", False),
    (GAME_CHANGER, "import failed: video does not decode to its declared end", False),
    (GAME_CHANGER, "8 files declared; 40 of 40 sampled articles gone from the provider", False),
])
def test_only_a_post_buried_over_another_jobs_folder_returns(title, detail, returns):
    assert migration.strayed(title, detail) is returns
