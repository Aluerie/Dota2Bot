# Copyright (C) 2020-present, Irene Adler 💜 (@Aluerie).
# Licensed under MPL-2.0, see the LICENSE file for details.
"""Tests for the live matches: the match index and the collected match data."""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from steam.ext import dota2

from ext.friends import matches, queries
from ext.friends.matches import LiveMatch, MatchSnapshot, forget, get_or_create
from ext.friends.models import Player
from shared import clock
from shared.apis.dota2bot import MatchState
from shared.apis.steam_web import GameState

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

SERVER = 90300217985050632
FRIEND_ID = 10


def friend(account_id: int = FRIEND_ID) -> Any:
    return SimpleNamespace(steam=SimpleNamespace(id=account_id))


# --- the match index --------------------------------------------------------------------------------------------------


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[LiveMatch]:
    """Replace the polling of new matches, the matches that would start polling get collected."""
    matches_started: list[LiveMatch] = []

    def start(self: LiveMatch) -> None:
        matches_started.append(self)

    monkeypatch.setattr(LiveMatch, "start", start)
    return matches_started


class TestIndex:
    def test_creates_and_starts_when_missing(self, started: list[LiveMatch]) -> None:
        index: dict[int, LiveMatch] = {}
        live = get_or_create(index, SERVER, NO_BOT)
        assert index[SERVER] is live
        assert live.server_steam_id == SERVER
        assert started == [live]

    def test_reuses_existing(self, started: list[LiveMatch]) -> None:
        index: dict[int, LiveMatch] = {}
        first = get_or_create(index, SERVER, NO_BOT)
        assert get_or_create(index, SERVER, NO_BOT) is first
        assert started == [first]

    @pytest.mark.parametrize("state", [MatchState.GaveUp, MatchState.Completed])
    def test_replaces_finished_matches(self, started: list[LiveMatch], state: MatchState) -> None:
        index: dict[int, LiveMatch] = {}
        first = get_or_create(index, SERVER, NO_BOT)
        first.state = state
        second = get_or_create(index, SERVER, NO_BOT)
        assert second is not first
        assert index[SERVER] is second

    @pytest.mark.parametrize("state", [MatchState.Starting, MatchState.Live, MatchState.Pending])
    def test_keeps_unfinished_matches(self, started: list[LiveMatch], state: MatchState) -> None:
        index: dict[int, LiveMatch] = {}
        first = get_or_create(index, SERVER, NO_BOT)
        first.state = state
        assert get_or_create(index, SERVER, NO_BOT) is first

    def test_forget(self, started: list[LiveMatch]) -> None:
        index: dict[int, LiveMatch] = {}
        live = get_or_create(index, SERVER, NO_BOT)
        forget(index, live)
        assert index == {}

    def test_forget_keeps_a_newer_match_on_the_same_server(self, started: list[LiveMatch]) -> None:
        index: dict[int, LiveMatch] = {}
        old = get_or_create(index, SERVER, NO_BOT)
        old.state = MatchState.GaveUp
        new = get_or_create(index, SERVER, NO_BOT)
        forget(index, old)
        assert index == {SERVER: new}


# --- live match data -------------------------------------------------------------------------------------------------


class FakePool:
    """Records the queries, and lets a test run code in the middle of a transaction."""

    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple[Any, ...]]] = []
        self.during_transaction: Callable[[], None] = lambda: None

    async def execute(self, query: str, *args: Any) -> str:
        self.executed.append((query, args))
        return "UPDATE 1"

    async def executemany(self, query: str, rows: list[Any]) -> None:
        self.executed.append((query, (rows,)))
        # the last statement of `on_live`'s transaction, i.e. the commit is next
        self.during_transaction()

    @contextlib.asynccontextmanager
    async def acquire(self) -> AsyncGenerator[Any]:
        yield SimpleNamespace(execute=self.execute, executemany=self.executemany, transaction=contextlib.nullcontext)


NO_BOT: Any = None


def make_bot(pool: FakePool | None = None) -> Any:
    return SimpleNamespace(pool=pool or FakePool(), friends_index={FRIEND_ID: friend()})


def make_snapshot(
    players: list[tuple[int, Any]], *, match_id: int | None = 7, game_state: GameState = GameState.GameInProgress
) -> MatchSnapshot:
    return MatchSnapshot(
        id=match_id,
        lobby_type=dota2.LobbyType.Ranked,
        game_mode=dota2.GameMode.AllPick,
        started_at=clock.utcnow(),
        players=players,
        game_state=game_state,
    )


@pytest.fixture
def profile_cards(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Replace the profile card requests, the account ids that would be requested get collected."""
    requested: list[int] = []

    async def create(_: Any, account_id: int, player_slot: int, hero: Any) -> Player:
        requested.append(account_id)
        return Player(account_id, player_slot, 100, "Herald", hero)

    monkeypatch.setattr(Player, "create", create)
    return requested


class TestApplySnapshot:
    def test_hidden_profiles_are_separate_players(self, profile_cards: list[int]) -> None:
        match = LiveMatch(NO_BOT, SERVER)
        asyncio.run(match._apply(make_snapshot([(10, "a"), (0, "b"), (0, "c"), (4294967295, "d")])))

        assert [(p.player_slot, p.id, p.hero) for p in match.players.values()] == [
            (0, 10, "a"),
            (1, 0, "b"),
            (2, 0, "c"),
            (3, 4294967295, "d"),
        ]
        # hidden profiles have no profile card to fetch
        assert profile_cards == [10]

    def test_known_players_only_get_their_hero_refreshed(self, profile_cards: list[int]) -> None:
        match = LiveMatch(NO_BOT, SERVER)
        asyncio.run(match._apply(make_snapshot([(10, ""), (0, "")])))
        first = match.players[0]
        asyncio.run(match._apply(make_snapshot([(10, "a"), (0, "b")])))

        assert match.players[0] is first
        assert [p.hero for p in match.players.values()] == ["a", "b"]
        assert profile_cards == [10]

    def test_silent_profile_card_shows_unknown_and_is_retried(self, monkeypatch: pytest.MonkeyPatch) -> None:
        requested: list[int] = []

        async def create(_: Any, account_id: int, player_slot: int, hero: Any) -> Player:
            requested.append(account_id)
            if account_id == 11 and requested.count(11) == 1:
                raise TimeoutError
            return Player(account_id, player_slot, 100, "Herald", hero)

        monkeypatch.setattr(Player, "create", create)
        match = LiveMatch(NO_BOT, SERVER)
        asyncio.run(match._apply(make_snapshot([(10, ""), (11, "")])))

        assert [(p.id, p.rank_display_name, p.profile_unknown) for p in match.players.values()] == [
            (10, "Herald", False),
            (11, "Unknown", True),
        ]

        asyncio.run(match._apply(make_snapshot([(10, "a"), (11, "b")])))

        assert [(p.id, p.rank_display_name, p.hero) for p in match.players.values()] == [
            (10, "Herald", "a"),
            (11, "Herald", "b"),
        ]
        assert requested == [10, 11, 11]


@pytest.mark.usefixtures("profile_cards")
class TestPoll:
    def test_players_are_shown_before_their_heroes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The way a match looked from the start: no teams, players without heroes, the picks, a swap, the game."""
        monkeypatch.setattr(matches, "POLL_INTERVAL", 0)
        match = LiveMatch(make_bot(), SERVER)
        seen: list[tuple[MatchState, list[tuple[int, Any]]]] = []
        none, axe, lina = dota2.Hero.NONE, dota2.Hero.Axe, dota2.Hero.Lina
        draft = GameState.HeroSelection
        snapshots = iter([
            KeyError("teams"),
            make_snapshot([(10, none), (20, none)], match_id=None, game_state=draft),
            make_snapshot([(10, axe), (20, none)], game_state=draft),
            make_snapshot([(10, axe), (20, lina)], game_state=GameState.StrategyTime),
            # the players swapped their heroes during the strategy time
            make_snapshot([(10, lina), (20, axe)], game_state=GameState.PreGame),
        ])

        async def fetch_snapshot() -> MatchSnapshot:
            seen.append((match.state, [(p.id, p.hero) for p in match.players.values()]))
            snapshot = next(snapshots)
            if isinstance(snapshot, Exception):
                raise snapshot
            return snapshot

        match.fetch_snapshot = fetch_snapshot  # ty: ignore[invalid-assignment]
        asyncio.run(match._poll())

        assert seen == [
            (MatchState.Starting, []),
            (MatchState.Starting, []),
            (MatchState.Starting, [(10, none), (20, none)]),
            (MatchState.Starting, [(10, axe), (20, none)]),
            (MatchState.Starting, [(10, axe), (20, lina)]),
        ]
        assert match.state == MatchState.Live
        assert [(p.id, p.hero) for p in match.players.values()] == [(10, lina), (20, axe)]
        assert match.recorded

    def test_known_heroes_go_live_without_the_game_state(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(matches, "POLL_INTERVAL", 0)
        monkeypatch.setattr(matches, "POLL_ATTEMPTS", 3)
        match = LiveMatch(make_bot(), SERVER)

        async def fetch_snapshot() -> MatchSnapshot:
            return make_snapshot([(10, dota2.Hero.Axe)], game_state=GameState.Init)

        match.fetch_snapshot = fetch_snapshot  # ty: ignore[invalid-assignment]
        asyncio.run(match._poll())

        assert match.state == MatchState.Live

    def test_gives_up(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(matches, "POLL_INTERVAL", 0)
        monkeypatch.setattr(matches, "POLL_ATTEMPTS", 3)
        match = LiveMatch(make_bot(), SERVER)

        async def fetch_snapshot() -> MatchSnapshot:
            return make_snapshot([(10, dota2.Hero.NONE)])

        match.fetch_snapshot = fetch_snapshot  # ty: ignore[invalid-assignment]
        asyncio.run(match._poll())

        assert match.state == MatchState.GaveUp


def test_fetch_snapshot_has_no_match_id_until_the_server_has_one() -> None:
    async def get_real_time_stats(_server_steam_id: int) -> Any:
        return SimpleNamespace(
            id=0,
            lobby_type=dota2.LobbyType.Unranked,
            game_mode=dota2.GameMode.Turbo,
            started_at=clock.utcnow(),
            players=[SimpleNamespace(id=10, hero=dota2.Hero.NONE)],
            game_state=GameState.HeroSelection,
        )

    bot: Any = SimpleNamespace(steam_web=SimpleNamespace(get_real_time_stats=get_real_time_stats))
    snapshot = asyncio.run(LiveMatch(bot, SERVER).fetch_snapshot())
    assert snapshot.id is None
    assert snapshot.players == [(10, dota2.Hero.NONE)]


class TestTag:
    def test_playing_until_the_players_are_known(self) -> None:
        assert LiveMatch(NO_BOT, SERVER).tag_for(friend()) == "playing"

    def test_playing_or_spectating(self) -> None:
        match = LiveMatch(NO_BOT, SERVER)
        match.players = {0: Player(FRIEND_ID, 0, 100, "Herald", dota2.Hero.Axe)}
        assert match.tag_for(friend()) == "playing"
        assert match.tag_for(friend(99)) == "spectating"


class TestOnLive:
    def make_match(self, pool: FakePool, *, player_id: int = FRIEND_ID) -> LiveMatch:
        match = LiveMatch(make_bot(pool), SERVER)
        match.id = 7
        match.lobby_type = dota2.LobbyType.Ranked
        match.state = MatchState.Live
        match.players = {0: Player(player_id, 0, 100, "Herald", dota2.Hero.Axe)}
        return match

    def test_saves_the_match_played_by_a_friend(self) -> None:
        pool = FakePool()
        match = self.make_match(pool)
        asyncio.run(match.on_live())
        assert [query for query, _ in pool.executed] == [queries.INSERT_MATCH, queries.INSERT_MATCH_PLAYER]
        assert match.recorded

    def test_spectated_match_is_not_saved(self) -> None:
        pool = FakePool()
        match = self.make_match(pool, player_id=99)
        asyncio.run(match.on_live())
        assert pool.executed == []
        assert not match.recorded

    def test_practice_lobby_is_not_saved(self) -> None:
        pool = FakePool()
        match = self.make_match(pool)
        match.lobby_type = dota2.LobbyType.Practice
        asyncio.run(match.on_live())
        assert pool.executed == []

    def test_friend_leaving_before_the_commit_is_not_lost(self) -> None:
        pool = FakePool()
        match = self.make_match(pool)

        def last_friend_leaves() -> None:
            match.state = MatchState.Pending

        pool.during_transaction = last_friend_leaves
        asyncio.run(match.on_live())

        assert pool.executed[-1] == (queries.UPDATE_MATCH_STATE, (MatchState.Pending, 7))
