# Copyright (C) 2020-present, Irene Adler 💜 (@Aluerie).
# Licensed under MPL-2.0, see the LICENSE file for details.
"""Tests for the friends cog: what happens to matches when friends come and go, and the loops surviving errors."""

from __future__ import annotations

import asyncio
import datetime as dt
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import steam
from steam.ext import dota2

from core import PendingInvite
from ext.friends import queries
from ext.friends.cog import FriendsCog
from ext.friends.matches import PlayingMatch, UnsupportedMatch
from ext.friends.models import Friend
from ext.friends.presence import RichPresence
from shared import clock
from shared.apis.local import MatchState

if TYPE_CHECKING:
    import pytest

GAME_ID = "12345"


class FakePool:
    def __init__(self, *, broken: bool = False) -> None:
        self.broken = broken
        self.executed: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(self, query: str, *args: Any) -> str:
        if self.broken:
            raise ConnectionError
        self.executed.append((query, args))
        return "UPDATE 1"

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        if self.broken:
            raise ConnectionError
        return []


def make_cog(pool: FakePool) -> FriendsCog:
    """Make the cog without starting its loops."""
    cog = object.__new__(FriendsCog)
    cog.bot = SimpleNamespace(  # ty: ignore[invalid-assignment]
        pool=pool,
        friends_index={},
        pending_invites={},
        friend_index_ready=asyncio.Event(),
        is_gc_ready=lambda: True,
    )
    cog.bot.friend_index_ready.set()
    cog.play_matches = {}
    cog.spectate_matches = {}
    cog._reported_statuses = set()
    cog._localization = None
    cog._localization_lock = asyncio.Lock()
    cog._next_localization_fetch = 0.0
    cog._next_lookup = {}
    cog._unstorable_history = {}
    return cog


def make_friend(friend_id: int = 1, *, playing: bool = True) -> Friend:
    friend = object.__new__(Friend)
    friend.steam = SimpleNamespace(  # ty: ignore[invalid-assignment]
        id=friend_id,
        name="friend",
        app=SimpleNamespace(id=570) if playing else None,
    )
    friend.rich_presence = RichPresence.from_steam({"status": "#DOTA_RP_PLAYING_AS", "WatchableGameID": GAME_ID})
    friend.playing_dota = playing
    friend.live_match = None
    return friend


def make_pending_match(cog: FriendsCog) -> PlayingMatch:
    match = object.__new__(PlayingMatch)
    match.friends = set()
    match.id = 7
    match.state = MatchState.Pending
    cog.play_matches[GAME_ID] = match
    return match


class TestReconnect:
    def test_friend_coming_back_makes_a_pending_match_live(self) -> None:
        pool = FakePool()
        cog = make_cog(pool)
        match = make_pending_match(cog)
        friend = make_friend()

        asyncio.run(cog.analyze_rich_presence(friend))

        assert friend.live_match is match
        assert match.state == MatchState.Live
        assert (queries.RESUME_MATCH, (MatchState.Live, 7)) in pool.executed

    def test_leaving_again_makes_it_pending_again(self) -> None:
        pool = FakePool()
        cog = make_cog(pool)
        match = make_pending_match(cog)
        friend = make_friend()

        asyncio.run(cog.analyze_rich_presence(friend))
        asyncio.run(cog.conclude_match(friend))

        assert match.state == MatchState.Pending
        assert pool.executed[-1] == (queries.UPDATE_MATCH_STATE, (MatchState.Pending, 7))

    def test_failing_to_save_the_pending_state_does_not_raise(self, caplog: pytest.LogCaptureFixture) -> None:
        cog = make_cog(FakePool(broken=True))
        match = make_pending_match(cog)
        match.state = MatchState.Live
        friend = make_friend()
        friend.live_match = match
        match.friends.add(friend)

        asyncio.run(cog.conclude_match(friend))

        assert match.state == MatchState.Pending
        assert "failed to save the pending state" in caplog.text


def pending_rows(pool: FakePool, *, failed: int = 0) -> None:
    async def fetch(_query: str, *_args: Any) -> list[dict[str, Any]]:
        return [{"match_id": 7, "failed": failed}]

    pool.fetch = fetch  # ty: ignore[invalid-assignment]


class TestOutcomeLookup:
    def test_completed_match_is_not_resumed(self) -> None:
        pool = FakePool()
        pending_rows(pool)
        cog = make_cog(pool)
        match = make_pending_match(cog)

        async def minimal() -> Any:
            return SimpleNamespace(outcome=dota2.MatchOutcome.RadiantVictory)

        cog.bot.create_partial_match = lambda _: SimpleNamespace(minimal=minimal)  # ty: ignore[invalid-assignment]
        asyncio.run(cog.process_pending_matches.coro(cog))
        assert match.state == MatchState.Completed

        # the friend's Rich Presence shows the finished match once more, then they leave it
        friend = make_friend()
        asyncio.run(cog.analyze_rich_presence(friend))
        asyncio.run(cog.conclude_match(friend))

        assert match.state == MatchState.Completed
        assert not any(query in {queries.RESUME_MATCH, queries.UPDATE_MATCH_STATE} for query, _ in pool.executed)

    def test_timeout_counts_as_a_failed_lookup_and_backs_off(self) -> None:
        pool = FakePool()
        pending_rows(pool, failed=3)
        cog = make_cog(pool)
        lookups = 0

        async def minimal() -> Any:
            nonlocal lookups
            lookups += 1
            raise TimeoutError

        cog.bot.create_partial_match = lambda _: SimpleNamespace(minimal=minimal)  # ty: ignore[invalid-assignment]
        asyncio.run(cog.process_pending_matches.coro(cog))
        asyncio.run(cog.process_pending_matches.coro(cog))

        assert lookups == 1
        assert pool.executed == [(queries.UPDATE_MATCH_FAILED, (7,))]

    def test_matches_no_longer_pending_are_forgotten(self) -> None:
        cog = make_cog(FakePool())
        cog._next_lookup[7] = 0.0
        asyncio.run(cog.process_pending_matches.coro(cog))
        assert cog._next_lookup == {}


class TestFriendRemove:
    def test_removed_friend_is_forgotten_and_leaves_their_match(self) -> None:
        cog = make_cog(FakePool())
        match = make_pending_match(cog)
        match.state = MatchState.Live
        friend = make_friend()
        friend.live_match = match
        match.friends.add(friend)
        cog.bot.friends_index[1] = friend

        asyncio.run(cog.on_friend_remove(cast("Any", friend.steam)))

        assert cog.bot.friends_index == {}
        assert friend.live_match is None
        assert match.state == MatchState.Pending

    def test_unknown_friend(self) -> None:
        cog = make_cog(FakePool())
        asyncio.run(cog.on_friend_remove(cast("Any", make_friend().steam)))


class TestLoopsSurviveDatabaseErrors:
    def test_pending_matches(self, caplog: pytest.LogCaptureFixture) -> None:
        cog = make_cog(FakePool(broken=True))
        asyncio.run(cog.process_pending_matches.coro(cog))
        assert "Failed to get the pending matches" in caplog.text

    def test_outcome_lookup(self, caplog: pytest.LogCaptureFixture) -> None:
        pool = FakePool(broken=True)

        async def fetch(_query: str, *_args: Any) -> list[dict[str, Any]]:
            return [{"match_id": 7, "failed": 0}]

        pool.fetch = fetch  # ty: ignore[invalid-assignment]
        cog = make_cog(pool)

        async def minimal() -> Any:
            raise dota2.MatchNotFound(None, match_id=7)

        cog.bot.create_partial_match = lambda _: SimpleNamespace(minimal=minimal)  # ty: ignore[invalid-assignment]
        asyncio.run(cog.process_pending_matches.coro(cog))
        assert "Failed to get the outcome of the match 7" in caplog.text

    def test_clean_up_still_forgets_old_invites(self, caplog: pytest.LogCaptureFixture) -> None:
        cog = make_cog(FakePool(broken=True))
        cog.bot.pending_invites[1] = PendingInvite(clock.utcnow() - dt.timedelta(hours=1), "42")
        asyncio.run(cog.remove_way_too_old_matches.coro(cog))
        assert "Failed to remove old matches from the database" in caplog.text
        assert cog.bot.pending_invites == {}


class TestUserUpdates:
    """Rich presence and the game of a friend changing, the way Steam reports it."""

    def prepare(self, monkeypatch: pytest.MonkeyPatch) -> tuple[FriendsCog, Friend, PlayingMatch]:
        monkeypatch.setattr("ext.friends.cog.QUIT_GRACE_PERIOD", 0.05)
        cog = make_cog(FakePool())
        match = make_pending_match(cog)
        match.state = MatchState.Live
        friend = make_friend()
        friend.live_match = match
        match.friends.add(friend)
        cog.bot.friends_index[friend.steam.id] = friend
        return cog, friend, match

    @staticmethod
    def user(*, playing: bool) -> Any:
        return SimpleNamespace(
            id=1,
            name="friend",
            app=SimpleNamespace(id=570) if playing else None,
            rich_presence={"status": "#DOTA_RP_PLAYING_AS", "WatchableGameID": GAME_ID} if playing else None,
        )

    def test_quitting_dota_concludes_the_match(self, monkeypatch: pytest.MonkeyPatch) -> None:
        cog, friend, match = self.prepare(monkeypatch)

        asyncio.run(cog.on_user_update(friend.steam, self.user(playing=False)))

        assert friend.live_match is None
        assert match.state == MatchState.Pending

    def test_looking_offline_for_a_moment_keeps_the_match(self, monkeypatch: pytest.MonkeyPatch) -> None:
        cog, friend, match = self.prepare(monkeypatch)

        async def reconnect() -> None:
            offline = asyncio.create_task(cog.on_user_update(friend.steam, self.user(playing=False)))
            await asyncio.sleep(0.01)
            await cog.on_user_update(friend.steam, self.user(playing=True))
            await offline

        asyncio.run(reconnect())

        assert friend.live_match is match
        assert match.state == MatchState.Live

    def test_game_coming_after_its_rich_presence(self, monkeypatch: pytest.MonkeyPatch) -> None:
        cog, friend, match = self.prepare(monkeypatch)
        friend.live_match = None
        friend.playing_dota = False
        match.friends.clear()

        asyncio.run(cog.on_user_update(friend.steam, self.user(playing=True)))

        assert friend.live_match is match


class TestUnrecognizedStatus:
    """Statuses the bot has no category for."""

    STATUS = "#DOTA_RP_PLAYING_DARK_CARNIVAL_MATCH_STAGE"
    # Steam's casing is different from the one in Rich Presence
    TOKENS = (
        (STATUS.lower(), "Midway of Madness: {%param0%} - {%param1%}"),
        ("#dota_rp_darkcarnival_difficulty_0", "Clown"),
        ("#darkcarnival_roundname_stage1_1", "Stage 1-1"),
    )

    def prepare(self, *responses: tuple[tuple[str, str], ...] | Exception) -> tuple[FriendsCog, Friend, list[str]]:
        """Make the cog, a friend in Dark Carnival and the list notifications go to.

        Steam answers localization requests with the responses, one after another.
        """
        cog = make_cog(FakePool())
        notifications: list[str] = []
        remaining = iter(responses)

        async def rich_presence_localization() -> steam.RichPresenceLocalization:
            response = next(remaining)
            if isinstance(response, Exception):
                raise response
            return steam.RichPresenceLocalization(steam.DOTA2, response)

        async def notify_developers(text: str) -> None:
            notifications.append(text)

        app = SimpleNamespace(rich_presence_localization=rich_presence_localization)
        cog.bot.get_app = lambda _: app  # ty: ignore[invalid-assignment]
        cog.bot.notify_developers = notify_developers  # ty: ignore[invalid-assignment]

        friend = make_friend()
        friend.rich_presence = RichPresence.from_steam({
            "status": self.STATUS,
            "param0": "#DOTA_RP_DarkCarnival_Difficulty_0",
            "param1": "#DarkCarnival_RoundName_Stage1_1",
            "WatchableGameID": GAME_ID,
        })
        return cog, friend, notifications

    def test_steam_knows_its_text(self) -> None:
        cog, friend, notifications = self.prepare(self.TOKENS)
        previous = make_pending_match(cog)
        previous.state = MatchState.Live
        friend.live_match = previous
        previous.friends.add(friend)

        asyncio.run(cog.analyze_rich_presence(friend))

        assert isinstance(friend.live_match, UnsupportedMatch)
        assert friend.live_match.message == "Midway of Madness: Clown - Stage 1-1 is not supported"
        assert friend.rich_presence.display_name == "Midway of Madness: Clown - Stage 1-1"
        assert previous.state == MatchState.Pending
        assert not notifications

    def test_steam_does_not_know_it_either(self) -> None:
        # the second analysis is within the cooldown, so there is only one request
        cog, friend, notifications = self.prepare(())

        async def analyze_twice() -> None:
            await cog.analyze_rich_presence(friend)
            await cog.analyze_rich_presence(friend)

        asyncio.run(analyze_twice())

        assert friend.live_match is None
        assert len(notifications) == 1
        assert self.STATUS in notifications[0]

    def test_text_added_by_a_dota_update(self) -> None:
        cog, friend, notifications = self.prepare(self.TOKENS)
        cog._localization = steam.RichPresenceLocalization(steam.DOTA2, [("#DOTA_RP_INIT", "Main Menu")])

        asyncio.run(cog.analyze_rich_presence(friend))

        assert isinstance(friend.live_match, UnsupportedMatch)
        assert not notifications

    def test_failed_request(self, caplog: pytest.LogCaptureFixture) -> None:
        cog, friend, notifications = self.prepare(TimeoutError())

        asyncio.run(cog.analyze_rich_presence(friend))

        assert "Failed to get the Rich Presence localization" in caplog.text
        assert len(notifications) == 1

    def test_friend_moves_on_during_the_request(self) -> None:
        cog, friend, notifications = self.prepare(self.TOKENS)

        async def move_on() -> None:
            async with cog._localization_lock:
                analysis = asyncio.create_task(cog.analyze_rich_presence(friend))
                await asyncio.sleep(0.01)
                friend.rich_presence = RichPresence.from_steam({"status": "#DOTA_RP_INIT"})
            await analysis

        asyncio.run(move_on())

        assert friend.live_match is None
        assert not notifications


def test_outcomes_are_not_looked_up_without_the_game_coordinator() -> None:
    pool = FakePool()
    cog = make_cog(pool)
    cog.bot.is_gc_ready = lambda: False  # ty: ignore[invalid-assignment]
    fetched: list[Any] = []
    pool.fetch = lambda *args: fetched.append(args)  # ty: ignore[invalid-assignment]

    asyncio.run(cog.process_pending_matches.coro(cog))

    assert not fetched
