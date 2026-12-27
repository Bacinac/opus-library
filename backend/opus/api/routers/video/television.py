"""Provider schedules for the television surface."""

from datetime import date, datetime

from fastapi import APIRouter, HTTPException, Query

from opus.video.xplore import ZONE, Guide, GuideError

router = APIRouter(prefix="/television/a1")
_guide = Guide()


async def _answer(query):
    try:
        return await query
    except GuideError as exc:
        raise HTTPException(502, "The A1 programme guide is unavailable") from exc
    except LookupError as exc:
        raise HTTPException(404, "Unknown channel or date") from exc


@router.get("/channels")
async def channels():
    return await _answer(_guide.channels())


@router.get("/now")
async def now(page: int = Query(ge=0, le=60)):
    return await _answer(_guide.now(page, datetime.now(ZONE)))


@router.get("/schedule")
async def schedule(channel: int, day: date):
    return await _answer(_guide.schedule(channel, day, datetime.now(ZONE).date()))
