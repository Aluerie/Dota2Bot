# Copyright (C) 2020-present, Irene Adler 💜 (@Aluerie).
# Licensed under MPL-2.0, see the LICENSE file for details.
"""Tests for the local API server: the API key check and the streamer endpoints.

The client (``shared.apis.local.LocalAPI``) is tested in the ``shared`` repo.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from config import env
from ext.friends import queries
from shared.apis.local import MatchState
from web.router import GAMING_SESSION_GAP, router

KEY_HEADER = "X-API-Key"


class FakePool:
    """Stand-in for the database pool: answers every query with the given rows and records the calls."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows: list[dict[str, Any]] = rows
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        self.calls.append((query, args))
        return self.rows

    async def fetchrow(self, query: str, *args: Any) -> dict[str, Any] | None:
        self.calls.append((query, args))
        return self.rows[0] if self.rows else None


class GCNotReadyBot:
    """Stand-in for the bot: the routes that need the Game Coordinator answer 503 for it."""

    def __init__(self) -> None:
        self.pool: FakePool = FakePool([])

    def is_gc_ready(self) -> bool:
        return False


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.bot = GCNotReadyBot()  # ty: ignore[unresolved-attribute]
    return TestClient(app)


def answer_with(client: TestClient, rows: list[dict[str, Any]]) -> FakePool:
    pool = FakePool(rows)
    client.app.bot.pool = pool  # ty: ignore[unresolved-attribute]
    return pool


class TestServerSide:
    def test_missing_key(self, client: TestClient) -> None:
        assert client.get("/profile_card/1").status_code == 401

    def test_wrong_key(self, client: TestClient) -> None:
        assert client.get("/profile_card/1", headers={KEY_HEADER: "nope"}).status_code == 401

    def test_right_key_gets_through(self, client: TestClient) -> None:
        # 503 comes from the route itself, so the key check let the request through
        response = client.get("/profile_card/1", headers={KEY_HEADER: env.LOCAL_API_KEY})
        assert response.status_code == 503

    def test_accept_invite_is_post_only(self, client: TestClient) -> None:
        headers = {KEY_HEADER: env.LOCAL_API_KEY}
        params = {"friend_id": 1, "twitch_id": "2"}
        assert client.get("/accept_invite/", params=params, headers=headers).status_code == 405

    def test_accept_invite_needs_the_key(self, client: TestClient) -> None:
        assert client.post("/accept_invite/", params={"friend_id": 1, "twitch_id": "2"}).status_code == 401


class TestStreamerEndpoints:
    @pytest.fixture
    def client(self, client: TestClient) -> TestClient:
        """The module's client, with the right API key in every request."""
        client.headers[KEY_HEADER] = env.LOCAL_API_KEY
        return client

    def test_unknown_streamer(self, client: TestClient) -> None:
        response = client.get("/streamer/42")
        assert response.status_code == 404
        assert "no steam accounts" in response.json()["detail"]

    def test_streamer(self, client: TestClient) -> None:
        pool = answer_with(client, [{"friend_id": 7, "last_seen": dt.datetime(2026, 12, 9, tzinfo=dt.UTC)}])
        response = client.get("/streamer/42")
        assert response.json() == {"friend_id": 7, "last_seen": "2026-12-09T00:00:00Z"}
        assert pool.calls == [(queries.SELECT_STREAMER_ACCOUNT, ("42",))]

    def test_delete_streamer(self, client: TestClient) -> None:
        pool = answer_with(client, [{"friend_id": 7}, {"friend_id": 8}])
        assert client.delete("/streamer/42").json() == [7, 8]
        assert pool.calls == [(queries.DELETE_STREAMER_ACCOUNTS, ("42",))]

    def test_session_matches_use_wire_names(self, client: TestClient) -> None:
        row = {
            "friend_id": 7,
            "start_time": dt.datetime(2026, 12, 9, tzinfo=dt.UTC),
            "lobby_type": 7,
            "game_mode": 22,
            "outcome": None,
            "player_slot": 128,
            "abandon": None,
        }
        pool = answer_with(client, [row])
        response = client.get("/streamer/42/session_matches", params={"since": "2026-12-08T20:00:00+00:00"})
        assert response.json() == [{**row, "start_time": "2026-12-09T00:00:00Z"}]
        since = dt.datetime(2026, 12, 8, 20, tzinfo=dt.UTC)
        assert pool.calls == [(queries.SELECT_SESSION_MATCHES, ("42", MatchState.Live, since, GAMING_SESSION_GAP))]

    def test_played_with(self, client: TestClient) -> None:
        pool = answer_with(client, [{"friend_id": 9, "hero_id": 1, "matches_ago": 2}])
        response = client.get("/streamer/42/played_with/100")
        assert response.json() == [{"friend_id": 9, "hero_id": 1, "matches_ago": 2}]
        assert pool.calls == [(queries.SELECT_PLAYED_WITH, (100, "42", GAMING_SESSION_GAP))]

    def test_last_game_without_games(self, client: TestClient) -> None:
        assert client.get("/streamer/42/last_game").status_code == 404

    def test_last_game_needs_the_game_coordinator(self, client: TestClient) -> None:
        answer_with(client, [{"match_id": 100, "friend_id": 7}])
        assert client.get("/streamer/42/last_game").status_code == 503
