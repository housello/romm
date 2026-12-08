"""Tests for the Arcade Database handler (lookups by MAME set name)."""

from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock

import httpx2
import pytest
import pytest_asyncio
from fastapi import HTTPException, status

from handler.metadata import arcadedb_handler
from handler.metadata.arcadedb_handler import (
    ArcadeDBHandler,
    rom_from_machine,
    set_name,
)
from utils import get_version
from utils.context import ctx_httpx_client

SF2CE: dict[str, Any] = {
    "index": 1,
    "url": "https://adb.arcadeitalia.net/?mame=sf2ce",
    "game_name": "sf2ce",
    "title": "Street Fighter II': Champion Edition (World 920513)",
    "cloneof": "",
    "manufacturer": "Capcom",
    "url_image_ingame": "https://adb.arcadeitalia.net/media/mame/machines/sf2ce/ingame",
    "url_image_title": "https://adb.arcadeitalia.net/media/mame/machines/sf2ce/title",
    "url_image_flyer": "https://adb.arcadeitalia.net/media/mame/machines/sf2ce/flyer",
    "genre": "Fighter / Versus",
    "players": 2,
    "year": "1992",
    "status": "GOOD",
    "history": "Street Fighter II' - Champion Edition (c) 1992 Capcom.",
    "history_copyright_short": "(C) arcade-history.com",
    "youtube_video_id": "N2XZLqRfZ6c",
    "nplayers": "2P sim",
    "input_controls": "joystick (8-way)",
    "input_buttons": 6,
    "serie": "Street Fighter",
    "screen_orientation": "Horizontal",
    "screen_resolution": "384x224px @59.637405Hz",
}


class TestSetName:
    @pytest.mark.parametrize(
        "fs_name,expected",
        [
            ("sf2ce.zip", "sf2ce"),
            ("SF2CE.7z", "sf2ce"),
            ("sfiii3", "sfiii3"),
            ("Street Fighter II.zip", None),
            ("sf2ce (World).zip", None),
        ],
    )
    def test_reads_the_set_name_off_a_file_or_folder(
        self, fs_name: str, expected: str | None
    ):
        assert set_name(fs_name) == expected


class TestRomFromMachine:
    def test_maps_a_set(self):
        rom = rom_from_machine(SF2CE)

        assert rom["arcadedb_id"] == "sf2ce"
        assert rom["name"] == SF2CE["title"]
        assert rom["url_cover"].endswith("/flyer")
        assert rom["url_screenshots"] == [
            SF2CE["url_image_ingame"],
            SF2CE["url_image_title"],
        ]
        metadata = rom["arcadedb_metadata"]
        assert metadata["genres"] == ["Fighter / Versus"]
        assert metadata["companies"] == ["Capcom"]
        assert metadata["franchises"] == ["Street Fighter"]
        assert metadata["player_count"] == "2"
        assert metadata["input_buttons"] == 6
        assert metadata["first_release_date"] == 694224000

    def test_the_history_carries_its_copyright(self):
        summary = rom_from_machine(SF2CE)["summary"]

        assert summary.startswith(SF2CE["history"])
        assert summary.endswith("(C) arcade-history.com")

    def test_a_set_without_a_flyer_takes_its_title_screen(self):
        rom = rom_from_machine({**SF2CE, "url_image_flyer": ""})

        assert rom["url_cover"] == SF2CE["url_image_title"]

    def test_a_result_without_a_set_name_is_no_match(self):
        assert rom_from_machine({"title": "Nothing"}) == {"arcadedb_id": None}


class ArcadeDBStub:
    """Answers Arcade Database requests through a real httpx2 client."""

    def __init__(self) -> None:
        self.replies: list[httpx2.Response | Exception] = []
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest_asyncio.fixture
async def arcadedb(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[ArcadeDBHandler, ArcadeDBStub]]:
    monkeypatch.setattr(arcadedb_handler, "ARCADEDB_API_ENABLED", True)
    monkeypatch.setattr(arcadedb_handler._rate_limiter, "acquire", AsyncMock())
    stub = ArcadeDBStub()
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(stub))
    token = ctx_httpx_client.set(client)
    try:
        yield ArcadeDBHandler(), stub
    finally:
        ctx_httpx_client.reset(token)
        await client.aclose()


def _found(machine: dict[str, Any]) -> httpx2.Response:
    return httpx2.Response(200, json={"release": 6, "result": [machine]})


class TestGetRom:
    async def test_looks_the_set_up_by_name(
        self, arcadedb: tuple[ArcadeDBHandler, ArcadeDBStub]
    ):
        handler, stub = arcadedb
        stub.replies = [_found(SF2CE)]

        rom = await handler.get_rom("sf2ce.zip", "arcade")

        assert rom["arcadedb_id"] == "sf2ce"
        [request] = stub.requests
        assert request.url.params["ajax"] == "query_mame"
        assert request.url.params["game_name"] == "sf2ce"
        assert request.headers["User-Agent"] == f"RomM/{get_version()}"

    async def test_other_platforms_ask_nothing(
        self, arcadedb: tuple[ArcadeDBHandler, ArcadeDBStub]
    ):
        handler, stub = arcadedb

        assert await handler.get_rom("sf2ce.zip", "snes") == {"arcadedb_id": None}
        assert stub.requests == []

    async def test_disabled_asks_nothing(
        self,
        arcadedb: tuple[ArcadeDBHandler, ArcadeDBStub],
        monkeypatch: pytest.MonkeyPatch,
    ):
        handler, stub = arcadedb
        monkeypatch.setattr(arcadedb_handler, "ARCADEDB_API_ENABLED", False)

        assert await handler.get_rom("sf2ce.zip", "arcade") == {"arcadedb_id": None}
        assert stub.requests == []

    @pytest.mark.parametrize(
        "reply",
        [
            httpx2.Response(400),
            httpx2.Response(404),
            httpx2.Response(200, json={"release": 6, "result": []}),
            httpx2.Response(200, content=b"<html>"),
        ],
        ids=["bad_request", "not_found", "no_result", "not_json"],
    )
    async def test_an_unknown_set_is_no_match(
        self,
        arcadedb: tuple[ArcadeDBHandler, ArcadeDBStub],
        reply: httpx2.Response,
    ):
        handler, stub = arcadedb
        stub.replies = [reply]

        assert await handler.get_rom("zzzz.zip", "arcade") == {"arcadedb_id": None}

    @pytest.mark.parametrize(
        "reply",
        [httpx2.Response(503), httpx2.ConnectError("refused")],
        ids=["down", "unreachable"],
    )
    async def test_a_failed_request_is_unavailable(
        self,
        arcadedb: tuple[ArcadeDBHandler, ArcadeDBStub],
        reply: httpx2.Response | Exception,
    ):
        handler, stub = arcadedb
        stub.replies = [reply]

        with pytest.raises(HTTPException) as exc:
            await handler.get_rom("sf2ce.zip", "arcade")

        assert exc.value.status_code == status.HTTP_503_SERVICE_UNAVAILABLE


class TestSearch:
    async def test_a_search_finds_the_set_of_that_name(
        self, arcadedb: tuple[ArcadeDBHandler, ArcadeDBStub]
    ):
        handler, stub = arcadedb
        stub.replies = [_found(SF2CE)]

        [rom] = await handler.get_matched_roms_by_name(" sf2ce ", "arcade")

        assert rom["arcadedb_id"] == "sf2ce"

    async def test_a_title_asks_nothing(
        self, arcadedb: tuple[ArcadeDBHandler, ArcadeDBStub]
    ):
        handler, stub = arcadedb

        assert await handler.get_matched_roms_by_name("Street Fighter", "arcade") == []
        assert stub.requests == []


class TestHeartbeat:
    @pytest.mark.parametrize(
        "reply,expected",
        [
            (_found({**SF2CE, "game_name": "pacman"}), True),
            (httpx2.Response(400), False),
            (httpx2.ConnectError("refused"), False),
        ],
        ids=["answers", "no_result", "unreachable"],
    )
    async def test_reports_whether_the_service_answers(
        self,
        arcadedb: tuple[ArcadeDBHandler, ArcadeDBStub],
        reply: httpx2.Response | Exception,
        expected: bool,
    ):
        handler, stub = arcadedb
        stub.replies = [reply]

        assert await handler.heartbeat() is expected
