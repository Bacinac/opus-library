"""Telling an outside alarm how the acquisition chain is doing. Each half
used to fail quietly — a search answering nothing, a provider that could not
be asked — and the first to notice was whoever missed an episode."""

import logging

import httpx

from opus.config import settings

log = logging.getLogger("opus.alarm")


async def report(problems: list[str]) -> None:
    """Up when nothing is wrong, down with what is; an address left unset is
    said every time, since a chain with no alarm is the quiet failure this is for."""
    if not settings.alarm_url:
        log.warning("no alarm is told how acquisition is doing: OPUS_ALARM_URL is not set")
        return
    params = ({"status": "down", "msg": "; ".join(problems)[:240]} if problems
              else {"status": "up", "msg": "ok"})
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            (await client.get(settings.alarm_url, params=params)).raise_for_status()
    except httpx.HTTPError as exc:
        log.warning("the alarm could not be told how acquisition is doing: %r", exc)
