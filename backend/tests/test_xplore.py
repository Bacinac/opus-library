import asyncio
from datetime import datetime, timedelta

import httpx
import pytest

from opus.video import xplore

AT = datetime(2026, 10, 25, 2, 15, tzinfo=xplore.ZONE, fold=1)


def test_zagreb_guide_clocks_do_not_merge_the_two_hours():
    event = {"channel_id": 2, "id": 20, "start": "2026-10-25T02:00:00+02:00",
             "end": "2026-10-25T02:00:00+01:00", "title": "First"}
    later = {**event, "id": 21, "title": "Second", "start": event["end"],
             "end": "2026-10-25T03:00:00+01:00"}
    rows = [later, event, event, None, {**event, "start": "broken"}, {**event, "id": -4},
            {**event, "id": 22, "end": event["start"]}, {**event, "id": 23, "channel_id": 3},
            {**event, "id": 24, "start": "2026-10-25T01:00:00"}]
    shows = xplore._entries(rows, (2,), AT.date())
    assert [s["name"] for s in shows] == ["First", "Second"]
    assert shows[1]["start"] - shows[0]["start"] == 3600


def test_public_guide_bounds_and_cache(monkeypatch):
    calls = []

    async def read(resource, **params):
        calls.append((resource, params))
        if resource == "channels":
            return [{"id": n, "title": str(n)} for n in range(19)] + [{"id": 1, "title": "Twice"}]
        return [{"channel_id": 2, "id": 42, "title": "News", "end": "2026-10-25T03:00:00+01:00",
                 "start": "2026-10-24T23:00:00+02:00"}]

    monkeypatch.setattr(xplore, "_read", read)

    async def check():
        guide = xplore.Guide()
        assert len((await guide.channels())["channels"]) == 18
        assert (await guide.now(0, AT))["now"] == {"2": "News"}
        assert (await guide.now(0, AT.replace(hour=3)))["now"] == {}
        assert len(calls) == 2 and len(calls[-1][1]["channels"].split(",")) == 17
        assert (await guide.now(1, AT))["now"] == {}
        assert calls[-1][1]["channels"] == "18"
        with pytest.raises(LookupError):
            await guide.now(2, AT)
        for channel, offset in ((19, 0), (1, 8), (2, -8)):
            with pytest.raises(LookupError):
                await guide.schedule(channel, AT.date() + timedelta(days=offset), AT.date())
        assert len(calls) == 3
        assert (await guide.schedule(2, AT.date(), AT.date()))["schedule"][0]["id"] == 42

    asyncio.run(check())


def test_unavailable_guide_is_distinct_from_an_empty_schedule(monkeypatch):
    async def failed(resource, **params):
        raise httpx.ReadTimeout("timeout")

    monkeypatch.setattr(xplore, "_read", failed)
    with pytest.raises(xplore.GuideError):
        asyncio.run(xplore.Guide().channels())
    assert xplore._entries([], (2,), AT.date()) == []
