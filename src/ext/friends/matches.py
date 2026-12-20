# Copyright (C) 2020-present, Irene Adler 💜 (@Aluerie).
# Licensed under MPL-2.0, see the LICENSE file for details.
"""Matches.

What the friends are doing in Dota 2 matches and the code that collects the data about those matches.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, override

from steam.ext import dota2

from shared import clock
from shared.apis.dota2bot import MatchState
from shared.apis.steam_web import GameState
from shared.concepts import prefixed_logger

from . import queries
from .models import Player

if TYPE_CHECKING:
    import datetime as dt

    from steam.ext.dota2 import Hero

    from core import Dota2Bot
    from shared.apis.dota2bot import TagLiteral

    from .models import Friend

__all__ = (
    "LiveMatch",
    "MatchSnapshot",
    "forget",
    "get_or_create",
)


log = prefixed_logger("🎮")


POLL_INTERVAL = 10  # seconds between attempts to get live match data
# Attempts before giving up on a live match. The Game Coordinator shows the match from the moment it's accepted,
# but the heroes are final only after the draft, the strategy time and the 2 minutes of broadcast delay,
# so this is about 10 minutes.
POLL_ATTEMPTS = 60
# Steam gives these ids to players with hidden profiles, they can't identify a player in the database.
ANONYMOUS_ACCOUNT_IDS = frozenset({0, 4294967295})


@dataclass(slots=True)
class MatchSnapshot:
    """Match data at one moment in time.

    Attributes
    ----------
    id
        Match id, ``None`` while the game server hasn't got one yet.
    lobby_type
        Lobby type.
    game_mode
        Game mode.
    started_at
        When the match has started.
    players
        ``(account id, hero)`` pairs in player slot order. The hero is not truthy until it's picked.
    game_state
        Phase of the match: the players can swap or repick heroes until the strategy time is over.
    """

    id: int | None
    lobby_type: dota2.LobbyType
    game_mode: dota2.GameMode
    started_at: dt.datetime
    players: list[tuple[int, Hero]]
    game_state: GameState | int = GameState.Init


class LiveMatch:
    """A match on a game server that one or more friends are in, playing or spectating.

    The Game Coordinator tells the game server of a friend's match, and the Steam Web API tells what's going on there.
    The data is polled until the players and their final heroes are known. The players and the heroes picked so far
    are shown as soon as they're known, so chat commands about them work during the draft already.
    The heroes are final once the strategy time is over: players can swap or repick until then.

    Attributes
    ----------
    server_steam_id
        Steam id64 of the game server.
    state
        Where the match is in its life cycle:

        * ``Starting`` - the match data is being collected, i.e. players and heroes are not all known yet.
        * ``Live`` - the data is complete (and saved, for matches played by friends). The match is still going.
        * ``Pending`` - the last friend has left a saved match, so the bot is waiting for its outcome.
        * ``Completed`` - the outcome is known. Set by the cog after it has looked the outcome up.
        * ``GaveUp`` - the bot failed to get the match data or the friends left before heroes were picked.
    recorded
        Whether the match goes into the database, decided once its data is complete.
        Only recorded matches wait for their outcome after the friends leave.
    average_mmr
        Average MMR of the match, if known. Only the lobby lookup knows it, which needs a friend's Rich Presence.
    average_mmr_lookups
        How many lobby lookups for the average MMR were made, they stop at some point.
    game_state
        Phase of the match, as of the last poll.
    last_error
        Why the last poll failed, ``None`` if it didn't. Logged when the bot gives up on the match.
    """

    def __init__(self, bot: Dota2Bot, server_steam_id: int) -> None:
        self.bot: Dota2Bot = bot
        self.server_steam_id: int = server_steam_id

        self.id: int | None = None
        self.lobby_type: dota2.LobbyType | None = None
        self.game_mode: dota2.GameMode | None = None
        self.started_at: dt.datetime = clock.utcnow()

        # by player slot: players with hidden profiles all share the same account id, so it can't be the key
        self.players: dict[int, Player] = {}
        self.friends: set[Friend] = set()
        self.state: MatchState = MatchState.Starting
        self.recorded: bool = False
        self.average_mmr: int | None = None
        self.average_mmr_lookups: int = 0
        self.game_state: GameState | int = GameState.Init
        self.last_error: str | None = None
        self._progress: tuple[int, int, GameState | int] | None = None
        self._task: asyncio.Task[None] | None = None

    @override
    def __repr__(self) -> str:
        return f"<{self.__class__.__name__} id={self.id} server={self.server_steam_id} state={self.state.name}>"

    def start(self) -> None:
        """Start polling for the match data."""
        self._task = asyncio.create_task(self._poll())

    def cancel(self) -> None:
        """Stop polling and mark the match as abandoned by the bot."""
        if self._task is not None:
            self._task.cancel()
        self.state = MatchState.GaveUp

    def add_friend(self, friend: Friend) -> None:
        """Register a friend as a participant of this match, playing or spectating.

        Parameters
        ----------
        friend
            The friend who takes part in the match.
        """
        self.friends.add(friend)

    def tag_for(self, friend: Friend) -> TagLiteral:
        """Whether the friend is playing this match or spectating it.

        Until the players are known, the friend counts as playing: that's what friends usually do.
        """
        if self.players and all(player.id != friend.steam.id for player in self.players.values()):
            return "spectating"
        return "playing"

    @property
    def has_match_history(self) -> bool:
        """Whether Dota keeps a trace of this match.

        Practice lobbies leave none: there is no match to inspect in match history, opendota, etc.,
        and ``.minimal()`` raises ``dota2.MatchNotFound`` for them.
        """
        return self.lobby_type != dota2.LobbyType.Practice

    @property
    def is_worth_recording(self) -> bool:
        """Whether the match should go into the database: a friend plays it and Dota keeps a trace of it.

        Matches the friends only spectate are not recorded, nor is their outcome looked up.
        """
        friend_ids = self.bot.friends_index.keys()
        return self.has_match_history and any(player.id in friend_ids for player in self.players.values())

    async def fetch_snapshot(self) -> MatchSnapshot:
        """Fetch the current match data.

        Any exception means that the data is not available (yet), the attempt is repeated later.
        E.g. the Steam Web API has no teams for the first minute or two of the match.
        """
        stats = await self.bot.steam_web.get_real_time_stats(self.server_steam_id)
        return MatchSnapshot(
            id=stats.id or None,
            lobby_type=stats.lobby_type,
            game_mode=stats.game_mode,
            started_at=stats.started_at,
            players=[(player.id, player.hero) for player in stats.players],
            game_state=stats.game_state,
        )

    def _heroes_known(self) -> bool:
        """Whether the match id, the players and a hero for each of them are known, final or not."""
        return (
            self.id is not None
            and bool(self.game_mode)
            and bool(self.players)
            and all(bool(p.hero) for p in self.players.values())
        )

    def _is_complete(self) -> bool:
        return self._heroes_known() and isinstance(self.game_state, GameState) and self.game_state.heroes_are_final

    def _log_progress(self) -> None:
        """Log the steps of the data collection: the players are known, the heroes get picked, the phase changes."""
        picked = sum(bool(p.hero) for p in self.players.values())
        # the number of heroes only counts once all are picked: a line per pick would be too much
        progress = (len(self.players), picked if picked == len(self.players) else 0, self.game_state)
        if progress == self._progress:
            return
        self._progress = progress
        state = self.game_state.name if isinstance(self.game_state, GameState) else self.game_state
        log.info("{!r}: {} players, {} heroes picked, game state {}", self, len(self.players), picked, state)

    async def _go_live(self) -> None:
        self.state = MatchState.Live
        try:
            await self.on_live()
        except Exception:
            log.exception("{!r}: on_live failed", self)
        log.info("{!r} is live with {} players", self, len(self.players))

    async def _poll(self) -> None:
        for attempt in range(POLL_ATTEMPTS):
            if attempt:
                await asyncio.sleep(POLL_INTERVAL)
            try:
                await self._apply(await self.fetch_snapshot())
            except Exception as error:  # ruff: ignore[catch-exception-or-base-exception] # logged, ruff doesn't recognize loguru's `opt`
                self.last_error = f"{type(error).__name__}: {error}"
                log.opt(exception=True).debug("{!r}: attempt {}/{} failed", self, attempt + 1, POLL_ATTEMPTS)
                continue
            self.last_error = None
            self._log_progress()
            if self._is_complete():
                await self._go_live()
                return

        if self._heroes_known():
            # e.g. a game mode that doesn't report its phase: the heroes are likely final by now
            log.warning("{!r}: the heroes are known, but not final after {} attempts", self, POLL_ATTEMPTS)
            await self._go_live()
            return
        log.warning("{!r}: gave up on the match data after {} attempts: {}", self, POLL_ATTEMPTS, self.last_error)
        self.state = MatchState.GaveUp

    async def _apply(self, snapshot: MatchSnapshot) -> None:
        self.id = snapshot.id
        self.lobby_type = snapshot.lobby_type
        self.game_mode = snapshot.game_mode
        self.started_at = snapshot.started_at
        self.game_state = snapshot.game_state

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

    async def on_live(self) -> None:
        """Save a match played by friends together with all of its players, not only the friends.

        Called once, when the match data is complete. The match is already marked as live at this point,
        so it can't get cancelled meanwhile.
        A coach is not among the players, so such a friend gets no row: the match is not in their match history.
        """
        if not self.is_worth_recording:
            return
        # before the transaction: a friend leaving meanwhile makes the match pending, see below
        self.recorded = True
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


def get_or_create(index: dict[int, LiveMatch], server_steam_id: int, bot: Dota2Bot) -> LiveMatch:
    """Get the match on the game server from the index, or create it and start polling its data.

    Matches the bot gave up on or that are completed don't get reused: the server must host a new match by now.

    Parameters
    ----------
    index
        Matches by their game server.
    server_steam_id
        Steam id64 of the game server.
    bot
        The bot, for the new match.
    """
    live = index.get(server_steam_id)
    if live is None or live.state in {MatchState.GaveUp, MatchState.Completed}:
        live = index[server_steam_id] = LiveMatch(bot, server_steam_id)
        live.start()
    return live


def forget(index: dict[int, LiveMatch], live: LiveMatch) -> None:
    """Remove the match from the index, unless a newer match on the same game server has replaced it already."""
    if index.get(live.server_steam_id) is live:
        del index[live.server_steam_id]
