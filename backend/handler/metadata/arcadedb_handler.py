"""Arcade Database (ArcadeItalia): history, artwork and controls of MAME sets.

Keyless JSON service, keyed on the MAME set name; one set per request.
https://adb.arcadeitalia.net/service_scraper.php
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any, Final, NotRequired, TypedDict
from urllib.parse import urlencode

import httpx2

from adapters.services.provider_http import unavailable
from config import ARCADEDB_API_ENABLED
from logger.logger import log
from utils import get_version
from utils.arcade_platforms import MAME_SHORTNAME_PLATFORMS
from utils.datetime import parse_utc_timestamp
from utils.rate_limiter import RateLimiter

from .base_handler import HTTPX_REQUEST_ERRORS, BaseRom, MetadataHandler

ARCADEDB_SERVICE: Final = "https://adb.arcadeitalia.net/service_scraper.php"
ARCADEDB_PROVIDER: Final = "Arcade Database"
# The service asks for a single connection per client.
_rate_limiter = RateLimiter(1)
_one_at_a_time = asyncio.Lock()

# MAME set names are lowercase letters, digits and underscores.
_SET_NAME = re.compile(r"^[a-z0-9_]{1,32}$")


class ArcadeDBMetadata(TypedDict, total=False):
    arcadedb_url: str
    genres: list[str]
    companies: list[str]
    franchises: list[str]
    first_release_date: int | None
    player_count: str
    nplayers: str
    input_controls: str
    input_buttons: int | None
    status: str
    screen_orientation: str
    screen_resolution: str
    youtube_video_id: str
    history_copyright: str


class ArcadeDBRom(BaseRom):
    arcadedb_id: str | None
    arcadedb_metadata: NotRequired[ArcadeDBMetadata]


def set_name(fs_name: str) -> str | None:
    """The MAME set a file or folder name stands for, if it can be one."""
    name = Path(fs_name).stem.lower() if "." in fs_name else fs_name.lower()
    return name if _SET_NAME.match(name) else None


def _text(machine: dict[str, Any], key: str) -> str:
    value = machine.get(key)
    return str(value).strip() if value not in (None, "") else ""


def _year_unix(year: str) -> int | None:
    return parse_utc_timestamp(year, ("%Y",)) if year.isdigit() else None


def rom_from_machine(machine: dict[str, Any]) -> ArcadeDBRom:
    """Map one `query_mame` result to the fields a scan writes."""
    game_name = _text(machine, "game_name")
    if not game_name:
        return ArcadeDBRom(arcadedb_id=None)

    history = _text(machine, "history")
    copyright_line = _text(machine, "history_copyright_short")
    # The service asks for the copyright to be shown with the history.
    summary = (
        f"{history}\n\n{copyright_line}" if history and copyright_line else history
    )

    screenshots = [
        url
        for url in (
            _text(machine, "url_image_ingame"),
            _text(machine, "url_image_title"),
        )
        if url
    ]
    cover = _text(machine, "url_image_flyer") or (
        screenshots[-1] if screenshots else ""
    )

    players = machine.get("players")
    buttons = machine.get("input_buttons")
    metadata = ArcadeDBMetadata(
        arcadedb_url=_text(machine, "url"),
        genres=[genre] if (genre := _text(machine, "genre")) else [],
        companies=[maker] if (maker := _text(machine, "manufacturer")) else [],
        franchises=[serie] if (serie := _text(machine, "serie")) else [],
        first_release_date=_year_unix(_text(machine, "year")),
        player_count=str(players) if isinstance(players, int) and players > 0 else "",
        nplayers=_text(machine, "nplayers"),
        input_controls=_text(machine, "input_controls"),
        input_buttons=buttons if isinstance(buttons, int) else None,
        status=_text(machine, "status"),
        screen_orientation=_text(machine, "screen_orientation"),
        screen_resolution=_text(machine, "screen_resolution"),
        youtube_video_id=_text(machine, "youtube_video_id"),
        history_copyright=copyright_line,
    )
    return ArcadeDBRom(
        arcadedb_id=game_name,
        name=_text(machine, "title") or game_name,
        summary=summary,
        url_cover=cover,
        url_screenshots=screenshots,
        arcadedb_metadata=metadata,
    )


class ArcadeDBHandler(MetadataHandler):
    @classmethod
    def is_enabled(cls) -> bool:
        return ARCADEDB_API_ENABLED

    async def _query(self, name: str) -> dict[str, Any] | None:
        url = f"{ARCADEDB_SERVICE}?" + urlencode(
            {"ajax": "query_mame", "game_name": name, "lang": "en"}
        )
        headers = {"User-Agent": f"RomM/{get_version()}", "Accept": "application/json"}
        async with _one_at_a_time:
            await _rate_limiter.acquire()
            try:
                raw = await self._fetch_capped(url, headers=headers)
            except HTTPX_REQUEST_ERRORS as exc:
                # The service answers 400 for a set it doesn't know.
                if isinstance(
                    exc, httpx2.HTTPStatusError
                ) and exc.response.status_code in (
                    httpx2.codes.BAD_REQUEST,
                    httpx2.codes.NOT_FOUND,
                ):
                    return None
                log.warning(
                    "Can't connect to %s",
                    ARCADEDB_PROVIDER,
                    extra={"exception": str(exc)},
                )
                raise unavailable(ARCADEDB_PROVIDER) from exc
        try:
            body = json.loads(raw) if raw else {}
        except ValueError as exc:
            log.error("Error decoding JSON from %s: %s", ARCADEDB_PROVIDER, exc)
            return None
        results = body.get("result") if isinstance(body, dict) else None
        if not isinstance(results, list) or not results:
            return None
        first = results[0]
        return first if isinstance(first, dict) else None

    async def heartbeat(self) -> bool:
        async def probe() -> bool:
            machine = await self._query("pacman")
            return bool(machine and machine.get("game_name") == "pacman")

        return await self._heartbeat(ARCADEDB_PROVIDER, probe)

    async def get_rom_by_id(self, arcadedb_id: str) -> ArcadeDBRom:
        name = set_name(arcadedb_id or "")
        if not self.is_enabled() or not name:
            return ArcadeDBRom(arcadedb_id=None)
        machine = await self._query(name)
        return rom_from_machine(machine) if machine else ArcadeDBRom(arcadedb_id=None)

    async def get_rom(self, fs_name: str, platform_slug: str) -> ArcadeDBRom:
        """Look the file's MAME set name up; only arcade platforms name files that way."""
        if not self.is_enabled() or platform_slug not in MAME_SHORTNAME_PLATFORMS:
            return ArcadeDBRom(arcadedb_id=None)
        name = set_name(fs_name)
        if not name:
            return ArcadeDBRom(arcadedb_id=None)
        rom = await self.get_rom_by_id(name)
        if not rom.get("arcadedb_id"):
            log.debug("Arcade Database has no set named %s", name)
        return rom

    async def get_matched_roms_by_name(
        self, search_term: str, platform_slug: str
    ) -> list[ArcadeDBRom]:
        """The service has no title search, so a search finds a set by its name."""
        if platform_slug not in MAME_SHORTNAME_PLATFORMS:
            return []
        rom = await self.get_rom_by_id(search_term.strip())
        return [rom] if rom.get("arcadedb_id") else []
