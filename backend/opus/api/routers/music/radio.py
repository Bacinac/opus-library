"""Radio stations, as the shelf lists them."""

import re
from collections.abc import Iterable

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from opus.db import get_session
from opus.models import RadioStation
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
