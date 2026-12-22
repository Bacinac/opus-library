"""Real searches replayed: what the indexers and the usenet provider answered
for an episode that once went wrong, recorded on production with the links
replaced, run through the whole search again. A change that would send one of
these back to the wrong release fails here instead of on the shelf. A case with
a shelf holds a copy without subtitles: what it says is the copy a replacement
takes, past the release on the shelf and those the item already gave up."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import run
from opus import acquire
from opus.acquire import AcquireError
from opus.settings_store import RuntimeConfig
from opus.video.pipeline import grab, groups, search

CASES = sorted((Path(__file__).parent / "acquire_cases").glob("*.json"))


def _link(grab_ref: dict) -> str:
    return grab_ref.get("nzb_url") or grab_ref.get("magnet") or grab_ref.get("torrent_url") or ""


@pytest.mark.parametrize("path", CASES, ids=[p.stem for p in CASES])
def test_a_recorded_search_still_takes_the_release_it_should(path, monkeypatch):
    case = json.loads(path.read_text())
    buried = []

    async def answered(config, query, kind, engines, timeout=90):
        assert query == case["query"]
        return case["releases"]

    async def declared(config, grab_ref):
        if _link(grab_ref) not in case["inspected"]:
            raise AcquireError(f"the recording holds no answer for {grab_ref['title']}")
        return case["inspected"][_link(grab_ref)]

    async def nothing_dead(guids):
        return set()

    async def bury(fakes):
        buried.extend(c.guid for c, _ in fakes)

    monkeypatch.setattr(acquire, "search", answered)
    monkeypatch.setattr(acquire, "inspect", declared)
    monkeypatch.setattr(search, "_dead_posts", nothing_dead)
    monkeypatch.setattr(search, "_bury_fakes", bury)
    series = SimpleNamespace(title=case["series"])
    episode = SimpleNamespace(number=case["episode"],
                              season=SimpleNamespace(number=case["season"], series=series))

    async def runtime(session, **item):
        return case["runtime_s"]

    monkeypatch.setattr(search, "_expected_runtime", runtime)

    async def record(session, langs):
        return case.get("groups", {})

    monkeypatch.setattr(groups, "record", record)
    found = run(search.search_candidates(RuntimeConfig(case["config"]), episode=episode,
                                         session=object()))
    assert found, search.outcome(found, None)
    if shelf := case.get("shelf"):
        refused = {*shelf["held"], *shelf["replaced"]}
        found = [c for c in grab.with_subtitles(found) if not grab.is_taken(c, refused)]
        assert found, "no release is left to replace the copy on the shelf"
    assert found[0].title == case["first"]
    assert found[0].protocol == "usenet"
    assert found[0].guid not in buried
