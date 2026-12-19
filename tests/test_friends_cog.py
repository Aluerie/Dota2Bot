# Copyright (C) 2020-present, Irene Adler 💜 (@Aluerie).
# Licensed under MPL-2.0, see the LICENSE file for details.
"""Tests for the friends cog: what happens to matches when friends come and go, and the loops surviving errors."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast, override

import pytest
import steam
from steam.ext import dota2
from steam.ext.dota2.protobufs.watch import SpectateFriendGameResponseEWatchLiveResult as WatchResult

from ext.friends import queries
from ext.friends.cog import FriendsCog
from ext.friends.matches import LiveMatch
from ext.friends.models import Friend, Player
from ext.friends.presence import RichPresence, Status
from shared.apis.dota2bot import MatchState

if TYPE_CHECKING:
    from collections.abc import Callable

SERVER = 90300217985050632
OTHER_SERVER = 90300007912076291


class FakePool:
    def __init__(self, *, broken: bool = False, value: Any = None) -> None:
        self.broken = broken
        self.value = value  # what `fetchval_as` answers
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

    async def fetchval_as(self, _tp: type, query: str, *args: Any) -> Any:
        if self.broken:
            raise ConnectionError
        self.executed.append((query, args))
        return self.value

    def queries(self) -> list[str]:
        return [query for query, _ in self.executed]


@pytest.fixture
def no_polling(monkeypatch: pytest.MonkeyPatch) -> None:
    """New matches don't poll the Steam Web API."""
    monkeypatch.setattr(LiveMatch, "start", lambda _: None)


pytestmark = pytest.mark.usefixtures("no_polling")


def answer(server_steam_id: int = SERVER, result: WatchResult = WatchResult.Success) -> Callable[..., Any]:
    """Make the Game Coordinator answer every spectate request like this."""

    async def spectate_friend_game(_friend_id: int) -> Any:
        return SimpleNamespace(watch_live_result=result, server_steamid=server_steam_id)

    return spectate_friend_game


def make_cog(pool: FakePool, *, spectate: Callable[..., Any] | None = None) -> FriendsCog:
    """Make the cog without starting its loops."""
    cog = object.__new__(FriendsCog)
    cog.bot = SimpleNamespace(  # ty: ignore[invalid-assignment]
        pool=pool,
        friends_index={},
        friend_index_ready=asyncio.Event(),
        is_gc_ready=lambda: True,
        spectate_friend_game=spectate or answer(),
    )
    cog.bot.friend_index_ready.set()
    cog.matches = {}
    cog._next_lookup = {}
    cog._unstorable_history = {}
    cog._triggered_checks = set()
    return cog


def make_friend(
    cog: FriendsCog | None = None,
    friend_id: int = 1,
    *,
    state: steam.PersonaState = steam.PersonaState.Offline,
    in_dota: bool = False,
) -> Friend:
    """Make a friend, by default one who appears offline. With ``cog``, they go into its friend index."""
    friend = object.__new__(Friend)
    friend.steam = SimpleNamespace(  # ty: ignore[invalid-assignment]
        id=friend_id,
        name="friend",
        state=state,
        app=SimpleNamespace(id=570) if in_dota else None,
    )
    friend.rich_presence = RichPresence.from_steam(None)
    friend.live_match = None
    friend.check_lock = asyncio.Lock()
    friend.lookup = None
    if cog is not None:
        cog.bot.friends_index[friend_id] = friend
    return friend


def make_match(
    cog: FriendsCog,
    state: MatchState = MatchState.Live,
    *,
    server: int = SERVER,
    player_ids: tuple[int, ...] = (1, 2),
) -> LiveMatch:
    """Make a match in the cog's index, played by the accounts ``player_ids``."""
    match = LiveMatch(cog.bot, server)
    match.id = 7
    match.lobby_type = dota2.LobbyType.Ranked
    match.state = state
    # saved, if the friend made by `make_friend` plays it
    match.recorded = state in {MatchState.Live, MatchState.Pending} and 1 in player_ids
    match.players = {
        slot: Player(account_id, slot, 100, "Herald", dota2.Hero.Axe) for slot, account_id in enumerate(player_ids)
    }
    cog.matches[server] = match
    return match


def join(friend: Friend, match: LiveMatch) -> None:
    friend.live_match = match
    match.friends.add(friend)


class TestCheckMatch:
    def test_finds_the_match_of_a_friend_who_appears_offline(self) -> None:
        pool = FakePool()
        cog = make_cog(pool)
        friend = make_friend(cog)

        asyncio.run(cog.check_match(friend))

        live = friend.live_match
        assert live is not None
        assert live.server_steam_id == SERVER
        assert cog.matches == {SERVER: live}
        assert live.friends == {friend}
        assert pool.queries() == [queries.UPDATE_ACCOUNT_LAST_SEEN]

    def test_same_match_again_changes_nothing(self) -> None:
        pool = FakePool()
        cog = make_cog(pool)
        friend = make_friend(cog)

        asyncio.run(cog.check_match(friend))
        first = friend.live_match
        asyncio.run(cog.check_match(friend))

        assert friend.live_match is first
        assert pool.queries() == [queries.UPDATE_ACCOUNT_LAST_SEEN]

    def test_friends_in_the_same_match_share_it(self) -> None:
        cog = make_cog(FakePool())
        one, two = make_friend(cog, 1), make_friend(cog, 2)

        asyncio.run(cog.check_match(one))
        asyncio.run(cog.check_match(two))

        assert one.live_match is two.live_match

    def test_no_server_means_the_match_is_over(self) -> None:
        pool = FakePool()
        cog = make_cog(pool, spectate=answer(0))
        friend = make_friend(cog)
        match = make_match(cog)
        join(friend, match)

        asyncio.run(cog.check_match(friend))

        assert friend.live_match is None
        assert match.state == MatchState.Pending
        assert pool.executed[-1] == (queries.UPDATE_MATCH_STATE, (MatchState.Pending, 7))

    def test_lobby_not_found_means_the_match_is_over(self) -> None:
        cog = make_cog(FakePool(), spectate=answer(0, WatchResult.ErrorLobbyNotFound))
        friend = make_friend(cog)
        join(friend, make_match(cog))

        asyncio.run(cog.check_match(friend))

        assert friend.live_match is None

    def test_friend_online_outside_dota_is_not_asked_about(self) -> None:
        asked: list[int] = []

        async def spectate_friend_game(friend_id: int) -> Any:
            asked.append(friend_id)
            raise AssertionError

        cog = make_cog(FakePool(), spectate=spectate_friend_game)
        friend = make_friend(cog, state=steam.PersonaState.Online)
        match = make_match(cog)
        join(friend, match)

        asyncio.run(cog.check_match(friend))

        assert not asked
        assert friend.live_match is None
        assert match.state == MatchState.Pending

    def test_friend_online_in_dota_is_asked_about(self) -> None:
        cog = make_cog(FakePool())
        friend = make_friend(cog, state=steam.PersonaState.Online, in_dota=True)

        asyncio.run(cog.check_match(friend))

        assert friend.live_match is not None

    @pytest.mark.parametrize(
        "spectate",
        [answer(0, WatchResult.ErrorGeneric), answer(0, WatchResult.ErrorFriendsOnBothSides)],
    )
    def test_unclear_answer_keeps_the_match(self, spectate: Callable[..., Any]) -> None:
        cog = make_cog(FakePool(), spectate=spectate)
        friend = make_friend(cog)
        match = make_match(cog)
        join(friend, match)

        asyncio.run(cog.check_match(friend))

        assert friend.live_match is match
        assert match.state == MatchState.Live

    def test_no_answer_keeps_the_match(self) -> None:
        async def spectate_friend_game(_friend_id: int) -> Any:
            raise TimeoutError

        cog = make_cog(FakePool(), spectate=spectate_friend_game)
        friend = make_friend(cog)
        match = make_match(cog)
        join(friend, match)

        asyncio.run(cog.check_match(friend))

        assert friend.live_match is match

    def test_moving_to_another_server_leaves_the_old_match(self) -> None:
        cog = make_cog(FakePool(), spectate=answer(OTHER_SERVER))
        friend = make_friend(cog)
        old = make_match(cog)
        join(friend, old)

        asyncio.run(cog.check_match(friend))

        assert friend.live_match is not None
        assert friend.live_match.server_steam_id == OTHER_SERVER
        assert old.state == MatchState.Pending

    def test_spectated_match_is_forgotten_when_the_friend_leaves(self) -> None:
        pool = FakePool()
        cog = make_cog(pool, spectate=answer(0))
        friend = make_friend(cog)
        match = make_match(cog, player_ids=(50, 51))
        join(friend, match)

        asyncio.run(cog.check_match(friend))

        assert match.state == MatchState.Live
        assert cog.matches == {}
        assert pool.executed == []

    def test_match_without_data_is_abandoned(self) -> None:
        cog = make_cog(FakePool(), spectate=answer(0))
        friend = make_friend(cog)
        match = make_match(cog, MatchState.Starting)
        join(friend, match)

        asyncio.run(cog.check_match(friend))

        assert match.state == MatchState.GaveUp
        assert cog.matches == {}

    def test_friend_removed_during_the_request_is_not_attached(self) -> None:
        cog = make_cog(FakePool())
        friend = make_friend(cog)

        async def spectate_friend_game(_friend_id: int) -> Any:
            del cog.bot.friends_index[1]
            return SimpleNamespace(watch_live_result=WatchResult.Success, server_steamid=SERVER)

        cog.bot.spectate_friend_game = spectate_friend_game  # ty: ignore[invalid-assignment]
        asyncio.run(cog.check_match(friend))

        assert friend.live_match is None
        assert cog.matches == {}


class TestLookupLog:
    def test_logs_when_the_source_changes(self, caplog: pytest.LogCaptureFixture) -> None:
        async def silent(_: int) -> Any:
            raise TimeoutError

        cog = make_cog(FakePool(), spectate=silent)
        friend = make_friend(cog)

        asyncio.run(cog.check_match(friend))
        asyncio.run(cog.check_match(friend))

        lines = [r.getMessage() for r in caplog.records if "Match of" in r.getMessage()]
        # appearing offline, so no Rich Presence: logged once, not on every check
        lookup = "unknown, no lobby in Rich Presence (the Game Coordinator didn't answer)"
        assert len(lines) == 1
        assert lines[0].endswith(f"Match of {friend!r}: {lookup}")

    def test_first_check_outside_a_match_is_quiet(self, caplog: pytest.LogCaptureFixture) -> None:
        cog = make_cog(FakePool(), spectate=answer(0))
        friend = make_friend(cog)

        asyncio.run(cog.check_match(friend))

        assert "Match of" not in caplog.text
        assert friend.lookup == "not in a match, says the Game Coordinator"


class TestCheckMatchesLoop:
    def test_one_friend_failing_does_not_stop_the_others(self, caplog: pytest.LogCaptureFixture) -> None:
        async def spectate_friend_game(friend_id: int) -> Any:
            if friend_id == 1:
                raise RuntimeError
            return SimpleNamespace(watch_live_result=WatchResult.Success, server_steamid=SERVER)

        cog = make_cog(FakePool(), spectate=spectate_friend_game)
        make_friend(cog, 1)
        second = make_friend(cog, 2)

        asyncio.run(cog.check_matches.coro(cog))

        assert "Failed to check the match of" in caplog.text
        assert second.live_match is not None

    def test_a_silent_friend_does_not_hold_up_the_others(self) -> None:
        checked: list[int] = []

        async def spectate_friend_game(friend_id: int) -> Any:
            if friend_id == 1:
                # the Game Coordinator ignores this friend, the others are checked meanwhile
                await asyncio.sleep(0.05)
                checked.append(friend_id)
                raise TimeoutError
            checked.append(friend_id)
            return SimpleNamespace(watch_live_result=WatchResult.Success, server_steamid=SERVER)

        cog = make_cog(FakePool(), spectate=spectate_friend_game)
        make_friend(cog, 1)
        make_friend(cog, 2)

        asyncio.run(cog.check_matches.coro(cog))

        assert checked == [2, 1]

    def test_waits_for_the_game_coordinator(self) -> None:
        cog = make_cog(FakePool())
        cog.bot.is_gc_ready = lambda: False  # ty: ignore[invalid-assignment]
        friend = make_friend(cog)

        asyncio.run(cog.check_matches.coro(cog))

        assert friend.live_match is None


class TestReconnect:
    def test_friend_coming_back_makes_a_pending_match_live(self) -> None:
        pool = FakePool()
        cog = make_cog(pool)
        match = make_match(cog, MatchState.Pending)
        friend = make_friend(cog)

        asyncio.run(cog.check_match(friend))

        assert friend.live_match is match
        assert match.state == MatchState.Live
        assert (queries.RESUME_MATCH, (MatchState.Live, 7)) in pool.executed

    def test_leaving_again_makes_it_pending_again(self) -> None:
        pool = FakePool()
        cog = make_cog(pool)
        match = make_match(cog, MatchState.Pending)
        friend = make_friend(cog)

        asyncio.run(cog.check_match(friend))
        asyncio.run(cog.conclude_match(friend))

        assert match.state == MatchState.Pending
        assert pool.executed[-1] == (queries.UPDATE_MATCH_STATE, (MatchState.Pending, 7))

    def test_failing_to_save_the_pending_state_does_not_raise(self, caplog: pytest.LogCaptureFixture) -> None:
        cog = make_cog(FakePool(broken=True))
        friend = make_friend(cog)
        match = make_match(cog)
        join(friend, match)

        asyncio.run(cog.conclude_match(friend))

        assert match.state == MatchState.Pending
        assert "failed to save the pending state" in caplog.text


def pending_rows(pool: FakePool, *, failed: int = 0) -> None:
    async def fetch(_query: str, *_args: Any) -> list[dict[str, Any]]:
        return [{"match_id": 7, "failed": failed}]

    pool.fetch = fetch  # ty: ignore[invalid-assignment]


class TestOutcomeLookup:
    def test_completed_match_is_forgotten_and_not_resumed(self) -> None:
        pool = FakePool()
        pending_rows(pool)
        cog = make_cog(pool)
        match = make_match(cog, MatchState.Pending)

        async def minimal() -> Any:
            return SimpleNamespace(outcome=dota2.MatchOutcome.RadiantVictory)

        cog.bot.create_partial_match = lambda _: SimpleNamespace(minimal=minimal)  # ty: ignore[invalid-assignment]
        asyncio.run(cog.process_pending_matches.coro(cog))
        assert match.state == MatchState.Completed
        assert cog.matches == {}

        # the game server is still up for a moment, then the friend leaves it
        friend = make_friend(cog)
        asyncio.run(cog.check_match(friend))

        assert friend.live_match is not match
        assert match.state == MatchState.Completed
        assert queries.RESUME_MATCH not in pool.queries()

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
        friend = make_friend(cog)
        match = make_match(cog)
        join(friend, match)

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

    def test_clean_up(self, caplog: pytest.LogCaptureFixture) -> None:
        cog = make_cog(FakePool(broken=True))
        asyncio.run(cog.remove_way_too_old_matches.coro(cog))
        assert "Failed to remove old matches from the database" in caplog.text
        assert "Failed to remove expired pending links" in caplog.text


class FakeInvite(steam.UserInvite):
    """A friend request that remembers being accepted (without `__slots__`, so it has a `__dict__`)."""

    accepted: bool

    @override
    async def accept(self) -> None:
        self.accepted = True


class TestLinking:
    @staticmethod
    def invite(relationship: steam.FriendRelationship = steam.FriendRelationship.RequestRecipient) -> FakeInvite:
        invite = object.__new__(FakeInvite)
        invite.author = SimpleNamespace(id=1)  # ty: ignore[invalid-assignment]
        invite.relationship = relationship
        invite.accepted = False
        return invite

    def test_awaited_friend_request(self) -> None:
        pool = FakePool(value="42")
        invite = self.invite()
        asyncio.run(make_cog(pool).on_invite(invite))
        assert invite.accepted
        assert pool.queries() == [queries.SELECT_PENDING_LINK]

    def test_unexpected_friend_request(self) -> None:
        invite = self.invite()
        asyncio.run(make_cog(FakePool()).on_invite(invite))
        assert not invite.accepted

    def test_own_friend_request_is_ignored(self) -> None:
        pool = FakePool(value="42")
        invite = self.invite(steam.FriendRelationship.RequestInitiator)
        asyncio.run(make_cog(pool).on_invite(invite))
        assert not invite.accepted
        assert pool.queries() == []

    @staticmethod
    def message(author_id: int = 1) -> tuple[Any, list[str]]:
        sent: list[str] = []

        async def send(content: str) -> None:
            sent.append(content)

        message = object.__new__(steam.UserMessage)
        message.author = SimpleNamespace(id=author_id)  # ty: ignore[invalid-assignment]
        message.channel = SimpleNamespace(send=send)  # ty: ignore[invalid-assignment]
        return message, sent

    @pytest.mark.parametrize(("linked", "replies"), [("42", 1), (None, 0)])
    def test_message_from_a_friend(self, linked: str | None, replies: int) -> None:
        pool = FakePool(value=linked)
        cog = make_cog(pool)
        cog.bot.user = SimpleNamespace(id=999)  # ty: ignore[invalid-assignment]
        message, sent = self.message()
        asyncio.run(cog.on_message(message))
        assert pool.queries() == [queries.COMPLETE_PENDING_LINK]
        assert len(sent) == replies

    def test_own_message_is_ignored(self) -> None:
        pool = FakePool(value="42")
        cog = make_cog(pool)
        message, sent = self.message()
        cog.bot.user = message.author
        asyncio.run(cog.on_message(message))
        assert pool.queries() == []
        assert sent == []


class TestUserUpdates:
    @staticmethod
    def user(rich_presence: dict[str, str] | None, *, in_dota: bool = True) -> Any:
        return SimpleNamespace(
            id=1,
            name="friend",
            state=steam.PersonaState.Online,
            app=SimpleNamespace(id=570) if in_dota else None,
            rich_presence=rich_presence,
        )

    @staticmethod
    def update(cog: FriendsCog, friend: Friend, after: Any) -> None:
        """Handle the update, together with the match check it may ask for."""

        async def main() -> None:
            await cog.on_user_update(friend.steam, after)
            await asyncio.gather(*cog._triggered_checks)

        asyncio.run(main())

    def test_friend_gets_the_new_user_and_rich_presence(self) -> None:
        cog = make_cog(FakePool())
        friend = make_friend(cog)
        after = self.user({"status": "#DOTA_RP_INIT"})

        self.update(cog, friend, after)

        assert friend.steam is after
        assert friend.rich_presence.status == Status.MainMenu

    def test_starting_a_match_makes_the_bot_check_at_once(self) -> None:
        cog = make_cog(FakePool())
        friend = make_friend(cog, state=steam.PersonaState.Online, in_dota=True)

        self.update(cog, friend, self.user({"status": "#DOTA_RP_HERO_SELECTION", "WatchableGameID": "123"}))

        assert friend.live_match is not None
        assert friend.live_match.server_steam_id == SERVER

    def test_leaving_dota_makes_the_bot_check_at_once(self) -> None:
        cog = make_cog(FakePool(), spectate=answer(0))
        friend = make_friend(cog, state=steam.PersonaState.Online, in_dota=True)
        match = make_match(cog)
        join(friend, match)

        self.update(cog, friend, self.user(None, in_dota=False))

        assert friend.live_match is None
        assert match.state == MatchState.Pending

    def test_hero_level_changes_do_not_make_the_bot_check(self) -> None:
        asked: list[int] = []

        async def spectate_friend_game(friend_id: int) -> Any:
            asked.append(friend_id)
            return SimpleNamespace(watch_live_result=WatchResult.Success, server_steamid=SERVER)

        cog = make_cog(FakePool(), spectate=spectate_friend_game)
        friend = make_friend(cog, state=steam.PersonaState.Online, in_dota=True)
        friend.rich_presence = RichPresence.from_steam({"status": "#DOTA_RP_PLAYING_AS", "WatchableGameID": "123"})

        self.update(cog, friend, self.user({"status": "#DOTA_RP_PLAYING_AS", "WatchableGameID": "123", "param1": "7"}))

        assert asked == []

    def test_no_check_without_the_game_coordinator(self) -> None:
        cog = make_cog(FakePool())
        cog.bot.is_gc_ready = lambda: False  # ty: ignore[invalid-assignment]
        friend = make_friend(cog, state=steam.PersonaState.Online, in_dota=True)

        self.update(cog, friend, self.user({"status": "#DOTA_RP_HERO_SELECTION", "WatchableGameID": "123"}))

        assert friend.live_match is None


class TestAverageMmr:
    """The average MMR comes from the lobby that a playing friend's Rich Presence names."""

    @staticmethod
    def prepare(lobby: Any) -> tuple[FriendsCog, Friend, list[int]]:
        """Make the cog and a friend in lobby 123. The lobby lookups answer with ``lobby``, or raise it."""
        cog = make_cog(FakePool())
        looked_up: list[int] = []

        async def live_match(lobby_id: int) -> Any:
            looked_up.append(lobby_id)
            if isinstance(lobby, Exception):
                raise lobby
            return lobby

        cog.bot.live_match = live_match  # ty: ignore[invalid-assignment]
        friend = make_friend(cog, state=steam.PersonaState.Online, in_dota=True)
        friend.rich_presence = RichPresence.from_steam({"status": "#DOTA_RP_PLAYING_AS", "WatchableGameID": "123"})
        return cog, friend, looked_up

    def test_found(self) -> None:
        cog, friend, looked_up = self.prepare(SimpleNamespace(server_steam_id=SERVER, average_mmr=4200))

        asyncio.run(cog.check_match(friend))
        asyncio.run(cog.check_match(friend))

        assert friend.live_match is not None
        assert friend.live_match.average_mmr == 4200
        assert looked_up == [123]

    def test_lobby_of_another_match_is_ignored(self) -> None:
        cog, friend, _ = self.prepare(SimpleNamespace(server_steam_id=OTHER_SERVER, average_mmr=4200))

        asyncio.run(cog.check_match(friend))

        assert friend.live_match is not None
        assert friend.live_match.average_mmr is None

    def test_lobby_without_average_mmr_is_not_looked_up_again(self) -> None:
        cog, friend, looked_up = self.prepare(SimpleNamespace(server_steam_id=SERVER, average_mmr=0))

        asyncio.run(cog.check_match(friend))
        asyncio.run(cog.check_match(friend))

        assert friend.live_match is not None
        assert friend.live_match.average_mmr is None
        assert looked_up == [123]

    def test_lookups_stop_at_some_point(self) -> None:
        cog, friend, looked_up = self.prepare(dota2.MatchNotFound(None, lobby_id=123))

        for _ in range(15):
            asyncio.run(cog.check_match(friend))

        assert len(looked_up) == 10

    def test_friend_who_appears_offline_has_no_lobby(self) -> None:
        cog, friend, looked_up = self.prepare(SimpleNamespace(server_steam_id=SERVER, average_mmr=4200))
        friend.steam.state = steam.PersonaState.Offline
        friend.steam.app = None
        friend.rich_presence = RichPresence.from_steam(None)

        asyncio.run(cog.check_match(friend))

        assert friend.live_match is not None
        assert looked_up == []

    def test_other_users_are_ignored(self) -> None:
        cog = make_cog(FakePool())
        asyncio.run(cog.on_user_update(cast("Any", None), cast("Any", SimpleNamespace(id=99, rich_presence=None))))
        assert cog.bot.friends_index == {}


def test_outcomes_are_not_looked_up_without_the_game_coordinator() -> None:
    pool = FakePool()
    cog = make_cog(pool)
    cog.bot.is_gc_ready = lambda: False  # ty: ignore[invalid-assignment]
    fetched: list[Any] = []
    pool.fetch = lambda *args: fetched.append(args)  # ty: ignore[invalid-assignment]

    asyncio.run(cog.process_pending_matches.coro(cog))

    assert not fetched
