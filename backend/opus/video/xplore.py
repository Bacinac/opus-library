"""Public Croatian Xplore programme guide. Entitlements stay with A1."""

import asyncio
import json
import time
from collections import OrderedDict
from datetime import date, datetime, time as wall_time, timedelta
from zoneinfo import ZoneInfo

import httpx

ZONE = ZoneInfo("Europe/Zagreb")
GROUP = 17
_LIMIT = 4_000_000


class GuideError(Exception):
    """The operator did not return a usable guide."""


async def _read(resource: str, **params: str) -> list:
    async with httpx.AsyncClient(base_url="https://www.a1.hr/epg/api/", timeout=10) as client:
        async with client.stream("GET", resource, params=params) as response:
            response.raise_for_status()
            body = bytearray()
            async for chunk in response.aiter_bytes(65536):
                if len(body) + len(chunk) > _LIMIT:
                    raise GuideError
                body.extend(chunk)
    data = json.loads(body)
    if not isinstance(data, dict) or data.get("status") != "OK" or not isinstance(data.get(resource), list):
        raise GuideError
    return data[resource]


def _id(value) -> bool:
    return type(value) is int and 0 < value < 2**53


def _title(row) -> str:
    if isinstance(row, dict) and isinstance(row.get("title"), str):
        return row["title"].strip()[:256]
    return ""


def _channels(rows: list) -> list[dict]:
    channels = {}
    for row in rows:
        if (title := _title(row)) and _id(row.get("id")):
            key = row["id"]
            channels.setdefault(key, {"id": key, "name": title})
    if not channels or len(channels) > 1024:
        raise GuideError
    return list(channels.values())


def _stamp(value: str) -> int:
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError
    return int(stamp.timestamp())


def _entries(rows: list, ids: tuple[int, ...], day: date) -> list[dict]:
    first = datetime.combine(day, wall_time.min, ZONE)
    start, end = int(first.timestamp()), int((first + timedelta(days=1)).timestamp())
    shows = {}
    for row in rows:
        title = _title(row)
        if not title or not _id(row.get("id")) or not _id(row.get("channel_id")) or row["channel_id"] not in ids:
            continue
        try:
            a, b = _stamp(row["start"]), _stamp(row["end"])
        except (KeyError, ValueError, TypeError, OverflowError):
            continue
        if b <= a or b <= start or a >= end:
            continue
        description = row.get("desc")
        shows[row["channel_id"], row["id"]] = {
            "id": row["id"], "channel": row["channel_id"], "name": title, "start": a, "end": b,
            "description": description.strip()[:620] if isinstance(description, str) else "",
        }
    return sorted(shows.values(), key=lambda show: show["start"])


class Guide:
    def __init__(self):
        self._cache = OrderedDict()
        self._locks = [asyncio.Lock() for _ in range(4)]

    async def _load(self, day: date | None = None, ids: tuple[int, ...] = ()) -> list[dict]:
        key = (day, ids)
        async with self._locks[hash(key) % len(self._locks)]:
            expires, saved = self._cache.get(key, (0, []))
            if expires > time.monotonic():
                self._cache.move_to_end(key)
                return saved
            try:
                if day is None:
                    items = _channels(await _read("channels"))
                else:
                    rows = await _read("entries", channels=",".join(map(str, ids)), date=day.isoformat())
                    items = _entries(rows, ids, day)
            except (httpx.HTTPError, ValueError) as exc:
                raise GuideError from exc
            self._cache[key] = (time.monotonic() + (300 if day else 1800), items)
            self._cache.move_to_end(key)
            if len(self._cache) > 40:
                self._cache.popitem(last=False)
            return items

    async def channels(self) -> dict:
        return {"channels": await self._load(), "group": GROUP}

    async def now(self, page: int, at: datetime) -> dict:
        channels = await self._load()
        ids = tuple(ch["id"] for ch in channels[page * GROUP:(page + 1) * GROUP])
        if not ids:
            raise LookupError
        shows = await self._load(at.date(), ids)
        return {"now": {str(e["channel"]): e["name"] for e in shows
                        if e["start"] <= at.timestamp() < e["end"]}}

    async def schedule(self, channel: int, day: date, today: date) -> dict:
        if abs((day - today).days) > 7 or not any(ch["id"] == channel for ch in await self._load()):
            raise LookupError
        return {"schedule": await self._load(day, (channel,))}
