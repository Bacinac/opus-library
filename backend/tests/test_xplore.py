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


def test_first_request_retries_then_shares_the_channel_list(monkeypatch):
    attempts = 0

    async def read(resource, **params):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ReadTimeout("timeout")
        return [{"id": 2, "title": "News"}]

    monkeypatch.setattr(xplore, "_read", read)

    async def check():
        guide = xplore.Guide()
        first, second = await asyncio.gather(guide.channels(), guide.channels())
        assert first["channels"] == second["channels"] == [{"id": 2, "name": "News"}]
        assert attempts == 2

    asyncio.run(check())


def test_failed_lineup_refresh_preserves_tuning_and_the_guide(monkeypatch, caplog):
    clock = 0
    calls = []

    async def read(resource, **params):
        calls.append(resource)
        if resource == "entries":
            return [{"id": 73, "channel_id": 2, "title": "Show",
                     "start": "2026-10-25T02:00:00+01:00", "end": "2026-10-25T03:00:00+01:00"}]
        if clock == 1801:
            raise httpx.ConnectError("unavailable")
        return [{"id": 2, "title": "News" if not clock else "Renamed"}]

    monkeypatch.setattr(xplore, "_read", read)
    monkeypatch.setattr(xplore, "monotonic", lambda: clock)

    async def check():
        nonlocal clock
        guide = xplore.Guide()
        assert (await guide.channels())["channels"][0]["name"] == "News"
        clock = 1801
        assert (await guide.channels())["channels"] == [{"id": 2, "name": "News"}]
        assert "ConnectError" in caplog.text
        assert (await guide.now(0, AT))["now"] == {"2": "Show"}
        assert (await guide.schedule(2, AT.date(), AT.date()))["schedule"][0]["id"] == 73
        assert calls == ["channels", "channels", "entries"]
        clock += 61
        assert (await guide.channels())["channels"][0]["name"] == "Renamed"

    asyncio.run(check())


def test_repeated_bad_lineups_do_not_extend_the_age_of_the_last_good_one(monkeypatch):
    clock = 0

    async def read(resource, **params):
        return [] if clock else [{"id": 3, "title": "Music"}]

    monkeypatch.setattr(xplore, "_read", read)
    monkeypatch.setattr(xplore, "monotonic", lambda: clock)

    async def check():
        nonlocal clock
        guide = xplore.Guide()
        assert (await guide.channels())["channels"][0]["id"] == 3
        clock = 7 * 86400 - 10
        assert (await guide.channels())["channels"][0]["id"] == 3
        clock += 12
        with pytest.raises(xplore.GuideError):
            await guide.channels()

    asyncio.run(check())


def test_rate_limit_does_not_trigger_an_early_retry(monkeypatch):
    calls = []

    async def limited(resource, **params):
        calls.append(resource)
        request = httpx.Request("GET", "https://example.test/channels")
        httpx.Response(429, request=request, headers={"Retry-After": "30"}).raise_for_status()

    monkeypatch.setattr(xplore, "_read", limited)
    with pytest.raises(xplore.GuideError):
        asyncio.run(xplore.Guide().channels())
    assert calls == ["channels"]


def test_today_preview_keeps_the_next_two_titles_per_channel(monkeypatch):
    async def read(resource, **params):
        if resource == "channels":
            return [{"id": 2, "title": "News"}, {"id": 3, "title": "Music"}]
        return [{"id": i + channel * 10, "channel_id": channel, "title": f"Show {i}",
                 "start": f"2026-10-25T0{i}:00:00+01:00", "end": f"2026-10-25T0{i + 1}:00:00+01:00"}
                for channel in (2, 3) for i in (4, 2, 3, 5)]

    monkeypatch.setattr(xplore, "_read", read)
    data = asyncio.run(xplore.Guide().now(0, AT))
    assert data["now"] == {"2": "Show 2", "3": "Show 2"}
    for channel in ("2", "3"):
        assert [item["name"] for item in data["upcoming"][channel]] == ["Show 3", "Show 4"]


def test_late_evening_preview_takes_the_next_titles_from_tomorrow(monkeypatch):
    days = []

    async def read(resource, **params):
        if resource == "channels":
            return [{"id": 2, "title": "News"}]
        day = params["date"]
        days.append(day)
        if day == "2026-12-29":
            slots = [(1, "2026-12-29T22:00", "2026-12-29T23:30", "Film"),
                     (2, "2026-12-29T23:30", "2026-12-30T00:30", "Late")]
        else:
            slots = [(2, "2026-12-29T23:30", "2026-12-30T00:30", "Late"),
                     (3, "2026-12-30T00:30", "2026-12-30T02:00", "Night"),
                     (4, "2026-12-30T02:00", "2026-12-30T03:00", "Dawn")]
        return [{"id": key, "channel_id": 2, "title": title,
                 "start": f"{start}:00+01:00", "end": f"{end}:00+01:00"}
                for key, start, end, title in slots]

    monkeypatch.setattr(xplore, "_read", read)
    guide = xplore.Guide()
    at = datetime(2026, 12, 29, 23, 40, tzinfo=xplore.ZONE)
    data = asyncio.run(guide.now(0, at))
    assert data["now"] == {"2": "Late"}
    assert [item["name"] for item in data["upcoming"]["2"]] == ["Night", "Dawn"]
    assert days == ["2026-12-29", "2026-12-30"]

    days.clear()
    asyncio.run(xplore.Guide().now(0, at.replace(hour=17)))
    assert days == ["2026-12-29"]
