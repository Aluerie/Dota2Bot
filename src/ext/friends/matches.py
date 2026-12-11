# Copyright (C) 2020-present, Irene Adler 💜 (@Aluerie).
# Licensed under MPL-2.0, see the LICENSE file for details.
"""Matches.

What the friends are doing in Dota 2 matches and the code that collects the data about those matches.
"""

from __future__ import annotations

import asyncio
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING, override

import steam
from steam.ext import dota2

from shared import clock
from shared.apis.local import MatchState
from shared.concepts import prefixed_logger

from . import queries
from .models import Player

if TYPE_CHECKING:
    import datetime as dt
    from collections.abc import Awaitable, Callable

    from steam.ext.dota2 import Hero

    from core import Dota2Bot
    from shared.apis.local import TagLiteral

    from .models import Friend

__all__ = (
    "LiveMatch",
    "LiveMatchBatcher",
    "PlayingMatch",
    "SpectatingMatch",
    "TrackedMatch",
    "UnsupportedMatch",
    "UnsupportedMatchError",
    "get_or_create",
)


log = prefixed_logger("🎮")


POLL_INTERVAL = 10.1  # seconds between attempts to get live match data
POLL_ATTEMPTS = 30  # attempts before giving up on a live match
BATCH_WINDOW = 0.5  # seconds a live match lookup waits for others to share one Game Coordinator request
# Steam gives these ids to players with hidden profiles, they can't identify a player in the database.
ANONYMOUS_ACCOUNT_IDS = frozenset({0, 4294967295})


class UnsupportedMatchError(Exception):
    """Raised by ``fetch_snapshot`` when the match turns out to be one the bot can't inspect, e.g. an event game.

    Unlike other errors, it stops the polling right away. Its message is shown to the users.
    """


def seconds_until_next_poll() -> float:
    """Get how long to wait before the next polling attempt.

    Attempts happen on a shared clock, every ``POLL_INTERVAL`` seconds, so that the lookups of all live matches
    come in together and can share one Game Coordinator request. The wait is at least half an interval.
    """
    delay = POLL_INTERVAL - time.monotonic() % POLL_INTERVAL
    return delay if delay >= POLL_INTERVAL / 2 else delay + POLL_INTERVAL


class LiveMatchBatcher:
    """Look up live matches by lobby id, with one Game Coordinator request for lookups that come in together.

    A lookup waits ``BATCH_WINDOW`` seconds for others, then all of them are sent as one ``live_matches`` request.
    """

    def __init__(self, fetch: Callable[[list[int]], Awaitable[list[dota2.LiveMatch]]]) -> None:
        self._fetch = fetch
        self._pending: dict[int, list[asyncio.Future[dota2.LiveMatch | None]]] = {}
        self._flush_task: asyncio.Task[None] | None = None

    async def get(self, lobby_id: int) -> dota2.LiveMatch | None:
        """Get the live match with this lobby id, ``None`` if the Game Coordinator doesn't know it (yet)."""
        future: asyncio.Future[dota2.LiveMatch | None] = asyncio.get_running_loop().create_future()
        self._pending.setdefault(lobby_id, []).append(future)
        if self._flush_task is None:
            self._flush_task = asyncio.create_task(self._flush())
        return await future

    async def _flush(self) -> None:
        await asyncio.sleep(BATCH_WINDOW)
        # lookups made from here on go into the next request
        pending, self._pending = self._pending, {}
        self._flush_task = None
        futures = [future for waiting in pending.values() for future in waiting]
        try:
            matches = await self._fetch(list(pending))
        except Exception as exc:  # ruff: ignore[blind-except] # handed to every lookup in the request
            for future in futures:
                if not future.done():
                    future.set_exception(exc)
            return
        by_lobby_id = {match.lobby_id: match for match in matches}
        for lobby_id, waiting in pending.items():
            for future in waiting:
                if not future.done():  # its match could have been cancelled meanwhile
                    future.set_result(by_lobby_id.get(lobby_id))


class LiveMatch:
    """Base class for whatever a friend is currently doing in a match.

    Attributes
    ----------
    state
        Where the match is in its life cycle:

        * ``Starting`` - the match data is being collected, i.e. players and heroes are not all known yet.
        * ``Live`` - the data is complete (and saved, for playing matches). The match is still going.
        * ``Pending`` - the last friend has left a live match, so the bot is waiting for its outcome.
        * ``Completed`` - the outcome is known. Set by the cog after it has looked the outcome up.
        * ``GaveUp`` - the bot failed to get the match data or the lobby ended before heroes were picked.
          Also for a tracked match that turned out to be unsupported, its tag is then ``unsupported``.
    ready
        Set once the players and their heroes are known (and the match data is saved).
    """

    def __init__(self, bot: Dota2Bot, tag: TagLiteral, message: str = "") -> None:
        self.bot: Dota2Bot = bot
        self.tag: TagLiteral = tag
        self.message: str = message

        self.id: int | None = None
        self.lobby_type: dota2.LobbyType | None = None
        self.game_mode: dota2.GameMode | None = None
        self.server_steam_id: int | None = None
        self.average_mmr: int | None = None
        self.started_at: dt.datetime = clock.utcnow()

        # by player slot: players with hidden profiles all share the same account id, so it can't be the key
        self.players: dict[int, Player] = {}
        self.friends: set[Friend] = set()
        self.state: MatchState = MatchState.Starting

        # set once players and heroes are known
        self.ready: asyncio.Event = asyncio.Event()

    @override
    def __repr__(self) -> str:
        return f"<{self.__class__.__name__} id={self.id} state={self.state.name}>"

    def add_friend(self, friend: Friend) -> None:
        """Register a friend as a participant of this match.

        Parameters
        ----------
        friend
            The friend who takes part in the match.
        """
        self.friends.add(friend)


class UnsupportedMatch(LiveMatch):
    """A match the bot can't inspect.

    All chat commands for objects of this type should respond with the message.
    For example, if a friend is playing Demo Mode, then the bot should only respond with "Demo Mode is not supported",
    because, well, there is no data in Demo Mode to inspect.

    Parameters
    ----------
    bot
        The bot.
    message
        Explanation of why the match is not supported.
    """

    def __init__(self, bot: Dota2Bot, message: str) -> None:
        super().__init__(bot, "unsupported", message)


@dataclass(slots=True)
class MatchSnapshot:
    """Match data at one moment in time, regardless of where it came from.

    Attributes
    ----------
    id
        Match id.
    lobby_type
        Lobby type.
    game_mode
        Game mode.
    started_at
        When the match has started.
    players
        ``(account id, hero)`` pairs in player slot order.
    server_steam_id
        Steam id64 of the game server, if known.
    average_mmr
        Average MMR of the match, if known.
    """

    id: int
    lobby_type: dota2.LobbyType
    game_mode: dota2.GameMode
    started_at: dt.datetime
    players: list[tuple[int, Hero]]
    server_steam_id: int | None = None
    average_mmr: int | None = None


class TrackedMatch(LiveMatch, ABC):
    """A match whose data is polled until the players and their heroes are known.

    Subclasses implement ``fetch_snapshot`` and call ``start`` at the end of their ``__init__``.
    """

    def __init__(self, bot: Dota2Bot, tag: TagLiteral) -> None:
        super().__init__(bot, tag)
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        """Start polling for the match data."""
        self._task = asyncio.create_task(self._poll())

    def cancel(self) -> None:
        """Stop polling and mark the match as abandoned by the bot."""
        if self._task is not None:
            self._task.cancel()
        self.state = MatchState.GaveUp

    @abstractmethod
    async def fetch_snapshot(self) -> MatchSnapshot:
        """Fetch the current match data.

        Any exception means that the data is not available (yet), the attempt is repeated later.
        Except for ``UnsupportedMatchError``, which makes the bot give up on the match right away.
        """

    async def on_live(self) -> None:
        """Hook called once, when the match data is complete.

        The match is already marked as live at this point, so it can't get cancelled while the hook is working.
        An exception raised here is logged and doesn't stop the match from being ready.
        """

    def _is_ready(self) -> bool:
        return bool(self.game_mode) and bool(self.players) and all(bool(p.hero) for p in self.players.values())

    async def _poll(self) -> None:
        for attempt in range(POLL_ATTEMPTS):
            if attempt:
                await asyncio.sleep(seconds_until_next_poll())
            try:
                await self._apply(await self.fetch_snapshot())
            except UnsupportedMatchError as exc:
                # the chat commands respond with the message, the same way as for `UnsupportedMatch`
                self.tag = "unsupported"
                self.message = str(exc)
                self.state = MatchState.GaveUp
                log.info("{!r}: unsupported, {}", self, exc)
                return
            except Exception:  # ruff: ignore[blind-except] # logged, ruff doesn't recognize loguru's `opt`
                log.opt(exception=True).debug("{!r}: attempt {}/{} failed", self, attempt + 1, POLL_ATTEMPTS)
                continue
            if self._is_ready():
                self.state = MatchState.Live
                try:
                    await self.on_live()
                except Exception:
                    log.exception("{!r}: on_live failed", self)
                self.ready.set()
                log.info("{!r} is live with {} players", self, len(self.players))
                return

        log.warning("{!r}: gave up getting the match data after {} attempts", self, POLL_ATTEMPTS)
        self.state = MatchState.GaveUp

    async def _apply(self, snapshot: MatchSnapshot) -> None:
        self.id = snapshot.id
        self.lobby_type = snapshot.lobby_type
        self.game_mode = snapshot.game_mode
        self.started_at = snapshot.started_at
        self.server_steam_id = snapshot.server_steam_id
        self.average_mmr = snapshot.average_mmr

        # Heroes get picked over time, so known players only get their hero refreshed.
        # Only the new players need their profile cards fetched, and hidden profiles have none to fetch.
        # Players whose profile card didn't come last time get another try.
        players: dict[int, Player] = {}
        new_players: dict[int, asyncio.Task[Player]] = {}
        async with asyncio.TaskGroup() as group:
            for slot, (account_id, hero) in enumerate(snapshot.players):
                player = self.players.get(slot)
                if player is not None and player.id == account_id and not player.profile_unknown:
                    player.hero = hero
                    players[slot] = player
                elif account_id in ANONYMOUS_ACCOUNT_IDS:
                    players[slot] = Player.hidden(account_id, slot, hero)
                else:
                    new_players[slot] = group.create_task(self._create_player(account_id, slot, hero))
        players.update({slot: task.result() for slot, task in new_players.items()})
        self.players = dict(sorted(players.items()))

    async def _create_player(self, account_id: int, player_slot: int, hero: Hero) -> Player:
        # one player's silent profile card shouldn't fail the whole match
        try:
            return await Player.create(self.bot, account_id, player_slot, hero)
        except TimeoutError:
            log.warning("{!r}: no profile card for account {}, showing it as unknown", self, account_id)
            return Player.unknown(account_id, player_slot, hero)


class SpectatingMatch(TrackedMatch):
    """A match the friend is spectating. The data comes from the Steam Web API."""

    def __init__(self, bot: Dota2Bot, watching_server: str) -> None:
        super().__init__(bot, "spectating")
        self.watching_server: str = watching_server
        # Steam Web API uses Steam IDs for servers in id64 format, but Rich Presence provides them in id3.
        # Example: id3: [A:1:3513917470:30261] -> id64: 90201966066671646.
        steam_id = steam.ID.from_id3(watching_server)
        if steam_id is None:
            msg = f"Failed to get Steam ID from id3 {watching_server!r}."
            raise ValueError(msg)
        self._server_id64: int = steam_id.id64
        self.server_steam_id = self._server_id64
        self.start()

    @override
    async def fetch_snapshot(self) -> MatchSnapshot:
        stats = await self.bot.steam_web.get_real_time_stats(self._server_id64)
        # Rich Presence doesn't tell event games apart from other spectated matches, so only the match data can.
        # They are e.g. one team of 4 players.
        if stats.lobby_type == dota2.LobbyType.EventGameMode or stats.game_mode == dota2.GameMode.Event:
            msg = "Event games are not supported"
            raise UnsupportedMatchError(msg)
        return MatchSnapshot(
            id=stats.id,
            lobby_type=stats.lobby_type,
            game_mode=stats.game_mode,
            started_at=stats.started_at,
            players=[(player.id, player.hero) for player in stats.players],
            server_steam_id=self._server_id64,
        )


class PlayingMatch(TrackedMatch):
    """A match the friend is playing. The data comes from the Game Coordinator and gets saved to the database."""

    def __init__(self, bot: Dota2Bot, watchable_game_id: str, batcher: LiveMatchBatcher) -> None:
        super().__init__(bot, "playing")
        self._batcher: LiveMatchBatcher = batcher
        self.watchable_game_id: str = watchable_game_id
        self.lobby_id: int = int(watchable_game_id)
        self.start()

    @property
    def has_match_history(self) -> bool:
        """Whether Dota keeps a trace of this match.

        Practice lobbies leave none: there is no match to inspect in match history, opendota, etc.,
        and ``.minimal()`` raises ``dota2.MatchNotFound`` for them.
        """
        return self.lobby_type != dota2.LobbyType.Practice

    @override
    async def fetch_snapshot(self) -> MatchSnapshot:
        live = await self._batcher.get(self.lobby_id)
        if live is None:
            msg = f'FindTopSourceTVGames did not find watchable_game_id "{self.watchable_game_id}".'
            raise LookupError(msg)
        return MatchSnapshot(
            id=live.id,
            lobby_type=live.lobby_type,
            game_mode=live.game_mode,
            started_at=live.start_time,
            players=[(player.id, player.hero) for player in live.players],
            server_steam_id=live.server_steam_id,
            average_mmr=live.average_mmr,
        )

    @override
    async def on_live(self) -> None:
        """Save the match together with all of its players, not only the friends.

        A coach is not among the players, so such a friend gets no row: the match is not in their match history.
        """
        if not self.has_match_history:
            return
        player_rows = [
            (player.id, self.id, player.hero.id, player.player_slot)
            for player in self.players.values()
            if player.id not in ANONYMOUS_ACCOUNT_IDS
        ]
        async with self.bot.pool.acquire() as connection, connection.transaction():
            # `self.state` instead of `MatchState.Live`: the last friend might have left already, i.e. it's pending
            saved_state = self.state
            await connection.execute(
                queries.INSERT_MATCH, self.id, self.started_at, self.lobby_type, self.game_mode, saved_state
            )
            await connection.executemany(queries.INSERT_MATCH_PLAYER, player_rows)
        if self.state != saved_state:
            # The last friend left while the row wasn't committed yet, so the cog's state update didn't find it.
            await self.bot.pool.execute(queries.UPDATE_MATCH_STATE, self.state, self.id)


def get_or_create[T: LiveMatch](index: dict[str, T], key: str, factory: Callable[[], T]) -> T:
    """Get a match from the index, or create it.

    Matches the bot gave up on don't get reused, unless they are unsupported: those would only be given up on again.

    Parameters
    ----------
    index
        Matches by their key.
    key
        Key of the wanted match.
    factory
        Creates the match when the index has no usable one. The new match is saved into the index.
    """
    live = index.get(key)
    if live is None or (live.state == MatchState.GaveUp and live.tag != "unsupported"):
        live = index[key] = factory()
    return live
