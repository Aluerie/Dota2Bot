# Copyright (C) 2020-present, Irene Adler 💜 (@Aluerie).
# Licensed under MPL-2.0, see the LICENSE file for details.
"""Friends cog.

Follows the bot's Steam friends through Dota 2 Rich Presence and inspects their live matches.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import inspect
import pprint
import time
from typing import TYPE_CHECKING, override

import steam
from steam.ext import commands, dota2

from core import Dota2Bot
from shared import clock
from shared.apis.local import MatchState
from shared.concepts import prefixed_logger, tasks

from . import queries
from .matches import LiveMatchBatcher, PlayingMatch, SpectatingMatch, TrackedMatch, UnsupportedMatch, get_or_create
from .models import DOTA_APP_ID, Friend
from .presence import (
    Dashboard,
    PlayingPartialMatch,
    RichPresence,
    SpectatingPartialMatch,
    Unrecognized,
    UnsupportedPartialMatch,
    classify,
)

if TYPE_CHECKING:
    from .matches import LiveMatch

__all__ = ("FriendsCog",)

log = prefixed_logger("👥")


FRIEND_LIST_RETRY_DELAY = 30  # seconds before another attempt to get the bot's friend list
# Seconds before a friend who isn't playing Dota anymore leaves their match: whenever the bot reconnects,
# Steam says that everyone is offline and corrects itself right after.
QUIT_GRACE_PERIOD = 5
MAX_FAILED_LOOKUPS = 17  # pending matches that failed this many outcome lookups are ignored
# Seconds between outcome lookups of a pending match: doubles after every failed lookup, up to the max.
# With 17 lookups that's about an hour, long enough for a match a friend has left early to end.
LOOKUP_RETRY_BASE = 20
LOOKUP_RETRY_MAX = 5 * 60
MATCH_HISTORY_MAX_AGE = dt.timedelta(hours=48)
LIVE_MATCH_MAX_AGE = dt.timedelta(hours=8)
MATCHES_KEPT_PER_FRIEND = 20
PENDING_INVITE_TTL = dt.timedelta(minutes=10)
LOCALIZATION_TIMEOUT = 15  # seconds Steam gets to send the texts it displays for Rich Presence
LOCALIZATION_COOLDOWN = 10 * 60  # seconds before the texts can be requested again to look for a missing one


def deleted_count(status: str) -> int:
    """Get the amount of deleted rows from the status of a ``DELETE`` query, e.g. ``"DELETE 3"`` is 3."""
    return int(status.rsplit(" ", 1)[-1])


class FriendsCog(commands.Cog[Dota2Bot]):
    """Component with all 9kmmrbot-like Dota 2 features.

    This component uses Dota 2 Rich Presence (RP), Dota 2 web API and Dota 2 Game Coordinator (GC) API calls
    to figure out current state of each friend in the bot's steam friend list.
    If they are currently playing - the bot activates special chat commands inspecting their live match.
    The bot also stores some match history information in the database for some features/commands to use.

    Notes
    -----
    * The restrictions of such approach are
        1. people have to add the bot into their friend list;
        2. people have to play Dota 2 while being green-online in steam.

      The other solution that would solve these problems would be using Dota 2 Game State Integration (GSI),
      which I'm going to implement one day.
    """

    def __init__(self) -> None:
        super().__init__()
        self.play_matches: dict[str, PlayingMatch] = {}  # watchable game id -> match
        self.spectate_matches: dict[str, SpectatingMatch] = {}  # watching server -> match
        # playing matches look their data up together, one Game Coordinator request per polling round
        self.live_match_batcher = LiveMatchBatcher(lambda lobby_ids: self.bot.live_matches(lobby_ids=lobby_ids))

        self._reported_statuses: set[str] = set()
        # the texts Steam displays for Rich Presence, requested when the first unrecognized status comes
        self._localization: steam.RichPresenceLocalization | None = None
        self._localization_lock = asyncio.Lock()
        self._next_localization_fetch: float = 0.0  # `time.monotonic()`
        # pending match id -> `time.monotonic()` of its next outcome lookup, only for matches that failed one
        self._next_lookup: dict[int, float] = {}
        # (friend id, match id) -> start time of match history entries that can't be saved
        self._unstorable_history: dict[tuple[int, int], dt.datetime] = {}
        # friends whose match history the Game Coordinator doesn't answer for, so it's reported once, not every hour
        self._silent_history: set[int] = set()

        self.fill_friends.start()
        self.process_pending_matches.start()
        self.double_check_gc_match_history.start()
        self.remove_way_too_old_matches.start()

    @override
    async def cog_unload(self) -> None:
        """Stop all the loops and the polling of matches that are still collecting their data."""
        for loop in (
            self.fill_friends,
            self.double_check_gc_match_history,
            self.remove_way_too_old_matches,
            self.process_pending_matches,
        ):
            loop.cancel()
        for index in (self.play_matches, self.spectate_matches):
            for live in index.values():
                if live.state == MatchState.Starting:
                    live.cancel()

    # --- rich presence ---

    def _index_friend(self, steam_friend: steam.Friend) -> Friend:
        """Add a friend of the bot into the index, unless they are there already, and get the indexed friend.

        Parameters
        ----------
        steam_friend
            Friend from the bot's Steam friend list.
        """
        friend = self.bot.friends_index.get(steam_friend.id)
        if friend is None:
            # we need `friend._user` because `Friend` class doesn't have Dota 2 features which User class have.
            friend = self.bot.friends_index[steam_friend.id] = Friend(steam_friend._user)  # ruff: ignore[private-member-access]  # ty: ignore[invalid-argument-type]
        return friend

    @tasks.loop(count=1, wait_for_ready=True)
    async def fill_friends(self) -> None:
        """Index bot's friend list and analyze their rich presences."""
        log.debug("Indexing bot's friend list.")
        while True:
            try:
                steam_friends = await self.bot.user.friends()
            except Exception:
                log.exception("Failed to get the bot's friend list, retrying in {}s.", FRIEND_LIST_RETRY_DELAY)
                await asyncio.sleep(FRIEND_LIST_RETRY_DELAY)
            else:
                break

        for steam_friend in steam_friends:
            self._index_friend(steam_friend)

        # From now on `on_user_update` handles changes, so none get lost while the initial analysis is running.
        self.bot.friend_index_ready.set()
        log.info("Indexed {} friends of the bot.", len(self.bot.friends_index))

        for friend in list(self.bot.friends_index.values()):
            try:
                await self.analyze_rich_presence(friend)
            except Exception:
                log.exception("Failed to analyze rich presence of {!r}", friend)

    @commands.Cog.listener()
    async def on_user_update(self, _: dota2.User, after: dota2.User) -> None:
        """Handle a Steam user getting updated, due to one or more of their attributes changing.

        Parameters
        ----------
        _
            The user before the update.
        after
            The user after the update.
        """
        # Only the bot's friends are tracked: they get indexed on startup and in ``on_friend_add``.
        # Other users, such as party members and lobby players, also trigger this event.
        friend = self.bot.friends_index.get(after.id)
        if friend is None:
            return

        friend.steam = after
        rich_presence = RichPresence.from_steam(after.rich_presence)
        playing_dota = friend.is_playing_dota()
        # the game and its rich presence can come in separate updates
        if friend.rich_presence == rich_presence and friend.playing_dota == playing_dota:
            return

        friend.rich_presence = rich_presence
        friend.playing_dota = playing_dota
        log.debug("Recognized rich presence update for {!r}: {!r}", friend, rich_presence)
        if not playing_dota:
            await asyncio.sleep(QUIT_GRACE_PERIOD)
            if friend.is_playing_dota():
                return  # the update that brought them back has been handled on its own
        if self.bot.friend_index_ready.is_set():
            await self.analyze_rich_presence(friend)
        # otherwise ``fill_friends`` is going to analyze everyone once it's done

    async def analyze_rich_presence(self, friend: Friend) -> None:
        """Analyze Rich Presence.

        Central function for this component.
        The bot tracks friends' game-flow via inspecting their rich presence.
        If the bot detects a new game being played or watched - it will do necessary actions to
        prepare those matches for further inspection.

        Parameters
        ----------
        friend
            The friend whose Rich Presence has changed.

        Warnings
        --------
        The code in this function is also quite volatile. Valve are quite inconsistent in their Rich Presence data,
        so the logic might break any day.
        """
        if not friend.is_playing_dota():
            await self.conclude_match(friend)
            return

        await self.bot.pool.execute(queries.UPDATE_ACCOUNT_LAST_SEEN, clock.utcnow(), friend.steam.id)

        match classify(friend.rich_presence):
            case Dashboard():
                await self.conclude_match(friend)
            case PlayingPartialMatch(watchable_game_id=game_id):
                live = get_or_create(
                    self.play_matches, game_id, lambda: PlayingMatch(self.bot, game_id, self.live_match_batcher)
                )
                await self._attach(friend, live)
                if live.state == MatchState.Pending:
                    await self._resume_match(live, friend)
            case SpectatingPartialMatch(watching_server=server):
                live = get_or_create(self.spectate_matches, server, lambda: SpectatingMatch(self.bot, server))
                await self._attach(friend, live)
            case UnsupportedPartialMatch(msg=msg):
                await self._attach_unsupported(friend, msg)
            case Unrecognized(status=status):
                await self._handle_unrecognized(friend, status)
            case _:
                # Incomplete activities - wait for confirmed activities.
                pass

    async def _attach(self, friend: Friend, live: LiveMatch) -> None:
        if friend.live_match is not live:
            await self.conclude_match(friend)
        friend.live_match = live
        live.add_friend(friend)

    async def _attach_unsupported(self, friend: Friend, msg: str) -> None:
        current = friend.live_match
        if not (isinstance(current, UnsupportedMatch) and current.message == msg):
            await self._attach(friend, UnsupportedMatch(self.bot, msg))

    async def _get_localization(self, status: str) -> steam.RichPresenceLocalization | None:
        """Get the texts Steam displays for Dota 2's Rich Presence.

        They are requested again when the status is missing, because Dota 2 updates add new ones.

        Parameters
        ----------
        status
            Raw status that is going to be looked up.
        """
        async with self._localization_lock:
            missing = self._localization is None or status not in self._localization
            if missing and time.monotonic() >= self._next_localization_fetch:
                self._next_localization_fetch = time.monotonic() + LOCALIZATION_COOLDOWN
                try:
                    async with asyncio.timeout(LOCALIZATION_TIMEOUT):
                        self._localization = await self.bot.get_app(DOTA_APP_ID).rich_presence_localization()
                except Exception:
                    log.exception("Failed to get the Rich Presence localization")
            return self._localization

    async def _handle_unrecognized(self, friend: Friend, status: str) -> None:
        """Treat a status without a category as an unsupported activity, named the way Steam displays it.

        The developers only get notified when Steam has no text for the status either.

        Parameters
        ----------
        friend
            The friend with the status.
        status
            Raw status.
        """
        rich_presence = friend.rich_presence
        localization = await self._get_localization(status)
        if friend.rich_presence is not rich_presence or not friend.is_playing_dota():
            return  # they have moved on in the meantime, that update is handled on its own

        text = None
        if localization is not None:
            text = localization.format(rich_presence.raw | {"steam_display": status})
        if text is None:
            await self._report_unrecognized(friend, status)
            return

        if status not in self._reported_statuses:
            self._reported_statuses.add(status)
            log.info("Rich Presence status `{}` has no category, treating it as unsupported: {}", status, text)
        rich_presence.localized = text
        await self._attach_unsupported(friend, f"{text} is not supported")

    async def _report_unrecognized(self, friend: Friend, status: str) -> None:
        if status in self._reported_statuses:
            return
        self._reported_statuses.add(status)
        rich_presence = friend.rich_presence
        text = (
            "Uncategorized Rich Presence Status\n"
            f"friend=`{friend!r}`\n"
            f"status=`{rich_presence.status.value}`\n"
            # Discord messages are limited to 2000 characters
            f"rich_presence.raw=```json\n{pprint.pformat(rich_presence.raw)[:1200]}```"
        )
        log.warning(text)
        await self.bot.notify_developers(text)

    # --- pending matches ---

    async def conclude_match(self, friend: Friend) -> None:
        """Detach the friend from their match, and conclude the match if they were the last one in it.

        A live match becomes pending, meaning that the bot is waiting for its outcome.
        A match that never got its data gets abandoned.

        Parameters
        ----------
        friend
            The friend who has left the match.
        """
        live = friend.live_match
        friend.live_match = None
        if live is None:
            return
        live.friends.discard(friend)
        if live.friends:
            return

        if isinstance(live, TrackedMatch) and live.state == MatchState.Starting:
            # The lobby terminated before heroes were picked.
            log.info("{!r}: abandoned, the last friend {!r} left before the match data was complete", live, friend)
            live.cancel()
        elif isinstance(live, PlayingMatch) and live.state == MatchState.Live:
            log.info("{!r}: pending, the last friend {!r} left", live, friend)
            live.state = MatchState.Pending
            try:
                await self.bot.pool.execute(queries.UPDATE_MATCH_STATE, MatchState.Pending, live.id)
            except Exception:
                # Not raised further: the caller still has to attach the friend to their next match.
                # The row stays live, so the hourly match history sync is what fills its outcome.
                log.exception("{!r}: failed to save the pending state", live)

    async def _resume_match(self, live: PlayingMatch, friend: Friend) -> None:
        """Make a pending match live again, because a friend has come back into it, e.g. after a disconnect.

        Otherwise the bot would keep looking up the outcome of a match that is still going,
        and would run out of attempts before it ends.
        """
        log.info("{!r}: live again, the friend {!r} came back", live, friend)
        live.state = MatchState.Live
        if live.id is not None:
            self._next_lookup.pop(live.id, None)
        try:
            await self.bot.pool.execute(queries.RESUME_MATCH, MatchState.Live, live.id)
        except Exception:
            # the outcome lookups would only fail until the friend leaves again, which saves the state anyway
            log.exception("{!r}: failed to save the live state", live)

    @tasks.loop(seconds=20)
    async def process_pending_matches(self) -> None:
        """Find out the outcome of pending matches.

        Runs all the time: with no pending matches it's one cheap query every 20 seconds.
        That also picks up matches left pending by the previous run.
        A match whose lookup has failed waits longer and longer before the next one, up to ``LOOKUP_RETRY_MAX``,
        so a friend who has left a match early doesn't make the bot give up before the match ends.
        An exception would stop the loop for good, so it survives all of them, database errors included.

        Notes
        -----
        * We use match history endpoint specifically because it has ``.abandon`` attribute.
          So if we remove that quirk - we can probably be fine with just "minimal_match" data.
        * Another option is to use opendota api (stratz is too slow -
          they don't allow access to data until full parse is done)
        """
        if not self.bot.is_gc_ready():
            return  # the lookups would only fail and use up the attempts

        try:
            rows = await self.bot.pool.fetch(queries.SELECT_PENDING_MATCH_IDS, MatchState.Pending, MAX_FAILED_LOOKUPS)
        except Exception:
            log.exception("Failed to get the pending matches")
            return

        pending_ids = {row["match_id"] for row in rows}
        for match_id in self._next_lookup.keys() - pending_ids:
            del self._next_lookup[match_id]

        now = time.monotonic()
        for row in rows:
            match_id = row["match_id"]
            if self._next_lookup.get(match_id, now) > now:
                continue
            try:
                await self._look_up_outcome(match_id, row["failed"])
            except Exception:
                # e.g. a database hiccup
                log.exception("Failed to get the outcome of the match {}", match_id)

    async def _look_up_outcome(self, match_id: int, failed: int) -> None:
        """Save the outcome of a pending match, or count a failed attempt if it's not known yet.

        Parameters
        ----------
        match_id
            The pending match.
        failed
            How many lookups of this match have failed so far.
        """
        try:
            # If friend disconnects before ancient falls (e.g., preemptive disconnects or
            # when game is "Safe to leave") then ``.minimal`` won't give any results as the game
            # is still live but friend's RP is different.
            minimal = await self.bot.create_partial_match(match_id).minimal()
        except (dota2.MatchNotFound, TimeoutError) as exc:
            # Timeouts count too, otherwise a match the Game Coordinator never answers about is looked up forever.
            # Matches that failed too many times get ignored by `SELECT_PENDING_MATCH_IDS`.
            delay = min(LOOKUP_RETRY_BASE * 2**failed, LOOKUP_RETRY_MAX)
            self._next_lookup[match_id] = time.monotonic() + delay
            await self.bot.pool.execute(queries.UPDATE_MATCH_FAILED, match_id)
            log.debug("Outcome of the match {} is unknown ({!r}), next lookup in {}s", match_id, exc, delay)
            return

        await self.bot.pool.execute(queries.UPDATE_MATCH_OUTCOME, minimal.outcome, match_id, MatchState.Completed)
        self._next_lookup.pop(match_id, None)
        # Otherwise the match in memory stays pending, and a friend coming back to it would make it live again.
        for live in self.play_matches.values():
            if live.id == match_id:
                live.state = MatchState.Completed
        log.info("Match {} is completed with the outcome {!r}", match_id, minimal.outcome)

    # --- match history and database care ---

    @tasks.loop(hours=1)
    async def double_check_gc_match_history(self) -> None:
        """Double check match history in case missed some games.

        Useful to keep W-L as precise as possible. Also the only source of the ``abandon`` flag.
        """
        await self.bot.wait_until_gc_ready()
        log.debug("Syncing match history of {} friends.", len(self.bot.friends_index))
        for friend in list(self.bot.friends_index.values()):
            await self._sync_history(friend)

    async def _sync_history(self, friend: Friend) -> None:
        """Add recent matches from the friend's match history into the database."""
        try:
            history = await friend.steam.match_history()
        except TimeoutError:
            # Valve hides match history from new friends for a few hours (~5 seen): the Game Coordinator stays silent.
            if friend.steam.id not in self._silent_history:
                self._silent_history.add(friend.steam.id)
                log.warning(
                    "Game Coordinator doesn't answer for the match history of {!r} (friends for only a few hours?)",
                    friend,
                )
            return
        except Exception:
            log.exception("Failed to get match history of {!r}", friend)
            return
        if friend.steam.id in self._silent_history:
            self._silent_history.discard(friend.steam.id)
            log.info("Game Coordinator answers for the match history of {!r} again", friend)
        for entry in history:
            try:
                await self._store_history_match(entry, friend.steam.id)
            except Exception:
                log.exception("Failed to store match {} of {!r}", entry.id, friend)

    async def _store_history_match(self, entry: dota2.MatchHistoryMatch, friend_id: int) -> None:
        """Save a match history entry of a friend, unless it is too old."""
        if entry.start_time < clock.utcnow() - MATCH_HISTORY_MAX_AGE:
            return
        if (friend_id, entry.id) in self._unstorable_history:
            return

        # Fast path: a match we already know as completed only needs its ``abandon`` flag refreshed,
        # which comes from the match history entry. No need to ask for ``.minimal()`` again.
        status = await self.bot.pool.execute(
            queries.UPDATE_HISTORY_ABANDON, friend_id, entry.id, entry.abandon, MatchState.Completed
        )
        if status == "UPDATE 1":
            return

        # match history entities on their own do not give proper outcome (Radiant/Dire)
        minimal = await self.bot.create_partial_match(entry.id).minimal()
        player_slot = next((slot for slot, player in enumerate(minimal.players) if player.hero == entry.hero), None)
        if player_slot is None:
            # remembered, otherwise every hourly sync would ask for `.minimal()` and warn again
            self._unstorable_history[friend_id, entry.id] = entry.start_time
            log.warning(
                "Hero of match {} from the match history of friend {} is not among the match players, skipping it.",
                entry.id,
                friend_id,
            )
            return

        await self.bot.pool.execute(
            queries.INSERT_HISTORY_MATCH,
            entry.id,
            entry.start_time,
            entry.lobby_type,
            entry.game_mode,
            minimal.outcome,
            MatchState.Completed,
        )
        await self.bot.pool.execute(
            queries.INSERT_HISTORY_PLAYER, friend_id, entry.id, entry.hero.id, player_slot, entry.abandon
        )

    @tasks.loop(hours=6)
    async def remove_way_too_old_matches(self) -> None:
        """Clean up old matches from the database and from the bot's memory.

        Only the latest matches of each friend are kept in the database (together with all their players).
        Matches that are still live or pending are not removed, unless the bot has given up on their outcome long ago.
        Matches that started more than 8 hours ago are forgotten by the in-memory indexes.

        An exception would stop the loop for good, so a database error only skips the database part this time.
        """
        try:
            await self._remove_old_database_matches()
        except Exception:
            log.exception("Failed to remove old matches from the database")

        history_cut_off = clock.utcnow() - MATCH_HISTORY_MAX_AGE
        for key in [key for key, start_time in self._unstorable_history.items() if start_time < history_cut_off]:
            del self._unstorable_history[key]

        cut_off = clock.utcnow() - LIVE_MATCH_MAX_AGE
        for index in (self.play_matches, self.spectate_matches):
            for key in [key for key, live in index.items() if live.started_at < cut_off]:
                del index[key]

        # invites that were never used would stay in memory forever otherwise
        invite_cut_off = clock.utcnow() - PENDING_INVITE_TTL
        for friend_id in [fid for fid, invite in self.bot.pending_invites.items() if invite.sent_at < invite_cut_off]:
            del self.bot.pending_invites[friend_id]

    async def _remove_old_database_matches(self) -> None:
        """Delete the matches that are not worth keeping in the database anymore."""
        old = await self.bot.pool.execute(
            queries.DELETE_MATCHES_BEYOND_KEPT_LIMIT, MatchState.Completed, MATCHES_KEPT_PER_FRIEND
        )
        stale = await self.bot.pool.execute(
            queries.DELETE_STALE_LIVE_MATCHES, MatchState.Live, clock.utcnow() - LIVE_MATCH_MAX_AGE
        )
        abandoned = await self.bot.pool.execute(
            queries.DELETE_ABANDONED_PENDING_MATCHES,
            MatchState.Pending,
            MAX_FAILED_LOOKUPS,
            clock.utcnow() - MATCH_HISTORY_MAX_AGE,
        )
        counts = [deleted_count(status) for status in (old, stale, abandoned)]
        if any(counts):
            log.info("Removed {} old, {} stale live and {} abandoned pending matches.", *counts)

    # --- task care ---

    @fill_friends.before_loop
    async def wait_for_clients(self) -> None:
        """Wait for the Dota 2 Game Coordinator (the bot itself is awaited by ``wait_for_ready``).

        Otherwise, such things as Dota 2 Coordinator requests are going to error out.
        Unfortunately, specifically, Dota 2 Coordinator usually takes ~30 seconds to get ready.
        """
        await self.bot.wait_until_gc_ready()

    @double_check_gc_match_history.before_loop
    @remove_way_too_old_matches.before_loop
    @process_pending_matches.before_loop
    async def wait_for_friend_index(self) -> None:
        """Wait for ``fill_friends``, which itself waits for all the clients, to fill the friend index."""
        await self.bot.friend_index_ready.wait()

    # --- invites and friends ---

    @commands.Cog.listener()
    async def on_invite(self, invite: steam.Invite) -> None:
        """Accept user invites that the bot has asked for recently, decline non-user invites, ignore the rest.

        Parameters
        ----------
        invite
            The invite the bot has received.
        """
        log.info("Received invite: {!r}", invite)
        if not isinstance(invite, steam.UserInvite):
            method = getattr(invite, "decline", None)
            if inspect.iscoroutinefunction(method):
                await method()
            return

        pending = self.bot.pending_invites.get(invite.author.id)
        if pending is not None and clock.utcnow() - pending.sent_at < PENDING_INVITE_TTL:
            await invite.accept()

    @commands.Cog.listener()
    async def on_invite_accept(self, invite: steam.Invite) -> None:
        """Log accepted invites."""
        log.info("Accepted invite: {!r}", invite)

    @commands.Cog.listener()
    async def on_invite_decline(self, invite: steam.Invite) -> None:
        """Log declined invites."""
        log.info("Declined invite: {!r}", invite)

    @commands.Cog.listener()
    async def on_friend_add(self, steam_friend: steam.Friend) -> None:
        """Save the new friend's account, index them and sync their match history.

        Parameters
        ----------
        steam_friend
            The user who has just become the bot's friend.
        """
        log.info("Added friend {!r}", steam_friend)
        pending = self.bot.pending_invites.pop(steam_friend.id, None)
        if pending is None:
            # ``twitch_id`` is NOT NULL, so there is no account to save for someone the website doesn't know.
            # The friend is still tracked, but their recorded matches get removed by the next database clean up.
            log.warning("Friend {!r} was added without a pending invite, not saving the account.", steam_friend)
        else:
            try:
                await self.bot.pool.execute(queries.INSERT_ACCOUNT, steam_friend.id, pending.twitch_id)
            except Exception:
                # the friend is still worth tracking
                log.exception("Failed to save the account of friend {!r}", steam_friend)

        friend = self._index_friend(steam_friend)
        await self.analyze_rich_presence(friend)
        await self.bot.wait_until_gc_ready()
        await self._sync_history(friend)

    @commands.Cog.listener()
    async def on_friend_remove(self, steam_friend: steam.Friend) -> None:
        """Stop tracking someone who is not the bot's friend anymore.

        Their account stays in the database: it's the website that links Twitch and Steam accounts.

        Parameters
        ----------
        steam_friend
            The user who has just stopped being the bot's friend.
        """
        log.info("Removed friend {!r}", steam_friend)
        friend = self.bot.friends_index.pop(steam_friend.id, None)
        if friend is not None:
            await self.conclude_match(friend)
