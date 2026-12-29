"""Public Croatian Xplore programme guide. Entitlements stay with A1."""

import asyncio
import json
import logging
from collections import OrderedDict
from datetime import date, datetime, time as wall_time, timedelta
from time import monotonic
from zoneinfo import ZoneInfo

import httpx

from opus import http

log = logging.getLogger(__name__)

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
        self._channel_lock = asyncio.Lock()
        self._lineup: list[dict] = []
        self._fetched = self._refresh = 0.0

    async def _stations(self) -> list[dict]:
        # A failed catalogue refresh must not make live playback depend on the guide.
        async with self._channel_lock:
            if self._lineup and monotonic() < self._refresh:
                return self._lineup
            attempt = 0
            while True:
                try:
                    async with asyncio.timeout(5):
                        lineup = _channels(await _read("channels"))
                except (GuideError, httpx.HTTPError, ValueError, TimeoutError) as exc:
                    now = monotonic()
                    status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
                    age = now - self._fetched
                    if self._lineup and age < 7 * 86400:
                        self._refresh = min(now + 60, self._fetched + 7 * 86400)
                        log.warning("A1 channels: %s, using last successful list (age %.0fs)",
                                    status or type(exc).__name__, age)
                        return self._lineup
                    delay = 0.4
                    if isinstance(exc, httpx.HTTPStatusError):
                        if not http.overloaded(exc.response):
                            delay = None
                        else:
                            delay = http.retry_after(exc.response) or delay
                    log.warning("A1 channels: %s on attempt %d", status or type(exc).__name__, attempt + 1)
                    if attempt or delay is None or delay > 2:
                        raise GuideError from exc
                    attempt += 1
                    await asyncio.sleep(delay)
                else:
                    self._lineup = lineup
                    self._fetched = monotonic()
                    self._refresh = self._fetched + 1800
                    return lineup

    async def _load(self, day: date, ids: tuple[int, ...]) -> list[dict]:
        key = (day, ids)
        async with self._locks[hash(key) % len(self._locks)]:
            expires, saved = self._cache.get(key, (0, []))
            if expires > monotonic():
                self._cache.move_to_end(key)
                return saved
            try:
                rows = await _read("entries", channels=",".join(map(str, ids)), date=day.isoformat())
                items = _entries(rows, ids, day)
            except (httpx.HTTPError, ValueError) as exc:
                raise GuideError from exc
            self._cache[key] = (monotonic() + 300, items)
            self._cache.move_to_end(key)
            if len(self._cache) > 40:
                self._cache.popitem(last=False)
            return items

    async def channels(self) -> dict:
        return {"channels": await self._stations(), "group": GROUP}

    async def now(self, page: int, at: datetime) -> dict:
        channels = await self._stations()
        ids = tuple(ch["id"] for ch in channels[page * GROUP:(page + 1) * GROUP])
        if not ids:
            raise LookupError
        moment = at.timestamp()
        shows = await self._load(at.date(), ids)
        ahead = {}
        for show in shows:
            if show["start"] > moment:
                ahead[show["channel"]] = ahead.get(show["channel"], 0) + 1
        tomorrow = at.date() + timedelta(days=1)
        midnight = datetime.combine(tomorrow, wall_time.min, ZONE).timestamp()
        if midnight - moment < 6 * 3600 and any(ahead.get(key, 0) < 2 for key in ids):
            # A1 cuts a day at midnight, so late in the evening the next titles are tomorrow's
            try:
                later = await self._load(tomorrow, ids)
            except GuideError:
                log.warning("A1 guide for the day after %s is unavailable", at.date())
            else:
                known = {(show["channel"], show["id"]) for show in shows}
                shows = shows + [show for show in later if (show["channel"], show["id"]) not in known]
        current, upcoming = {}, {}
        for show in shows:
            channel = str(show["channel"])
            if show["start"] <= moment < show["end"]:
                current[channel] = show["name"]
            elif show["start"] > moment and len(upcoming.get(channel, ())) < 2:
                upcoming.setdefault(channel, []).append({"start": show["start"], "name": show["name"]})
        return {"now": current, "upcoming": upcoming}

    async def schedule(self, channel: int, day: date, today: date) -> dict:
        if abs((day - today).days) > 7 or not any(ch["id"] == channel for ch in await self._stations()):
            raise LookupError
        return {"schedule": await self._load(day, (channel,))}
