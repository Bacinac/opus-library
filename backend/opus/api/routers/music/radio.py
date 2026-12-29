"""Radio stations, as the shelf lists them."""

import asyncio
import re
from collections.abc import Iterable

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from opus.db import get_session
from opus.models import RadioStation
from opus.music.metadata.catalog import CatalogClient
from opus.music.textnorm import norm
from opus.pictures import door

router = APIRouter()

_FM = r"(?:8[7-9]|9\d|10[0-8])[.,]\d"
_PREFIX = re.compile(rf"^({_FM})\s*\|\s*(.+)$")
_SUFFIX = re.compile(rf"^(.+?)\s+({_FM})$")
_SHORT = {"Radio 101 Croatia": "Radio 101", "Zfm - Zarazno Dobar Radio": "Zfm"}


def _station(s: RadioStation) -> dict:
    name = s.name.strip()
    plain = re.sub(r"\s+\([^()]+\)$", "", name)
    frequency = None
    if match := _PREFIX.fullmatch(plain):
        frequency, name = match.groups()
    elif match := _SUFFIX.fullmatch(plain):
        name, frequency = match.groups()
    return {"id": s.id, "name": _SHORT.get(name, name), "genre": s.genre, "country": s.country,
            "frequency": f"{frequency.replace('.', ',')} MHz" if frequency else None,
            "url": s.url, "logo": s.logo}


async def _cards(rows: Iterable[RadioStation]) -> list[dict]:
    cards = await door.ours([_station(row) for row in rows])
    for card in cards:
        if card["logo"] and card["logo"].startswith(door.ADDRESS):
            card["logo"] += "/radio"
    return cards


@router.get("/radio/stations")
async def stations(session: AsyncSession = Depends(get_session)):
    rows = (await session.execute(
        select(RadioStation).order_by(RadioStation.sort_order, RadioStation.id))).scalars()
    return {"stations": await _cards(rows)}


@router.get("/radio/stations/{station_id}")
async def station(station_id: int, session: AsyncSession = Depends(get_session)):
    found = await session.get(RadioStation, station_id)
    if found is None:
        raise HTTPException(404, "no such station")
    return (await _cards([found]))[0]


async def _cover(artist: str, title: str) -> str | None:
    key = norm(artist), norm(title)
    if not all(key):
        return None
    catalog = CatalogClient()
    try:
        for track in await catalog.search_tracks(f"{artist} {title}"):
            performer = (track.get("artist") or {}).get("name") or ""
            if (norm(performer), norm(track.get("title") or "")) != key:
                continue
            album = track.get("album") or {}
            if album.get("cover_medium"):
                return album["cover_medium"]
            if album.get("id"):
                record = await catalog.get_album(album["id"], track["source"])
                if record.get("cover_medium"):
                    return record["cover_medium"]
        return None
    finally:
        await catalog.close()


@router.get("/radio/stations/{station_id}/artwork")
async def artwork(station_id: int, artist: str = Query(min_length=1, max_length=160),
                  title: str = Query(min_length=1, max_length=240), session: AsyncSession = Depends(get_session)):
    if await session.get(RadioStation, station_id) is None:
        raise HTTPException(404, "no such station")
    try:
        async with asyncio.timeout(6):
            return {"cover_url": await _cover(artist.strip(), title.strip())}
    except TimeoutError as exc:
        raise HTTPException(504, "radio artwork lookup timed out") from exc
