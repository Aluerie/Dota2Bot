# Copyright (C) 2020-present, Irene Adler 💜 (@Aluerie).
# Licensed under MPL-2.0, see the LICENSE file for details.
"""Friends cog.

Finds the bot's Steam friends' live matches through the Dota 2 Game Coordinator and inspects them.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import inspect
import time
from typing import override

import steam
from steam.ext import commands, dota2
from steam.ext.dota2.protobufs.watch import SpectateFriendGameResponseEWatchLiveResult as WatchResult
from steam.gateway import ConnectionClosed

from core import Dota2Bot
from shared import clock
from shared.apis.dota2bot import MatchState
from shared.concepts import prefixed_logger, tasks

from . import links, queries
from .matches import LiveMatch, forget, get_or_create
from .models import Friend
from .presence import RichPresence

__all__ = ("FriendsCog",)

log = prefixed_logger("👥")


FRIEND_LIST_RETRY_DELAY = 30  # seconds before another attempt to get the bot's friend list
MATCH_CHECK_INTERVAL = 30  # seconds between asking the Game Coordinator about each friend's match
CONCURRENT_MATCH_CHECKS = 10  # friends whose match is checked at the same time
# Lobby lookups per match for the average MMR. The lobby shows up in the broadcast list a bit after the match starts,
# and some matches never have an average MMR, so the bot stops trying after these.
AVERAGE_MMR_LOOKUPS = 10
MAX_FAILED_LOOKUPS = 17  # pending matches that failed this many outcome lookups are ignored
# Seconds between outcome lookups of a pending match: doubles after every failed lookup, up to the max.
# With 17 lookups that's about an hour, long enough for a match a friend has left early to end.
LOOKUP_RETRY_BASE = 20
LOOKUP_RETRY_MAX = 5 * 60
MATCH_HISTORY_MAX_AGE = dt.timedelta(hours=48)
LIVE_MATCH_MAX_AGE = dt.timedelta(hours=8)
MATCHES_KEPT_PER_FRIEND = 20


def match_signal(friend: Friend) -> tuple[bool, int | None, str | None]:
    """What of the friend's Steam presence hints at a match: being in Dota, the lobby, the spectated server.

    It changes when they start or leave a match, but not with their hero level, the draft stage, etc.
    """
    return friend.is_playing_dota(), friend.rich_presence.lobby_id, friend.rich_presence.raw.get("watching_server")


def deleted_count(status: str) -> int:
    """Get the amount of deleted rows from the status of a ``DELETE`` query, e.g. ``"DELETE 3"`` is 3."""
    return int(status.rsplit(" ", 1)[-1])


class FriendsCog(commands.Cog[Dota2Bot]):
    """Component with all 9kmmrbot-like Dota 2 features.

    Every ``MATCH_CHECK_INTERVAL`` seconds the bot asks the Dota 2 Game Coordinator for the game server of each friend,
    the way the client does when you spectate a friend. The Steam Web API then tells what's going on on that server:
    the players, their heroes, the score. The bot also stores some match history in the database for some commands.

    Notes
    -----
    * The friends have to add the bot into their friend list: the Game Coordinator doesn't answer for strangers.
    * It works while they appear offline, so, unlike with Rich Presence, they don't have to be green-online in Dota.
    * Asking for the game without the spectator delay needs Dota Plus, so the bot doesn't.
    * Rich Presence of friends who appear online is a bonus: a change in it makes the bot check them at once,
      and their lobby gives the average MMR of the match, which nothing else does.
    * Valve hides friends of the last few hours from the Game Coordinator. Until then the bot finds their match
      through the lobby in their Rich Presence, so they have to appear online for that time.
    """

    def __init__(self) -> None:
        super().__init__()
        self.matches: dict[int, LiveMatch] = {}  # game server id64 -> match

        # pending match id -> `time.monotonic()` of its next outcome lookup, only for matches that failed one
        self._next_lookup: dict[int, float] = {}
        # (friend id, match id) -> start time of match history entries that can't be saved
        self._unstorable_history: dict[tuple[int, int], dt.datetime] = {}
        # friends whose match history the Game Coordinator doesn't answer for, so it's reported once, not every hour
        self._silent_history: set[int] = set()
        # checks asked for by Rich Presence, kept so the tasks don't get garbage collected while running
        self._triggered_checks: set[asyncio.Task[None]] = set()

        self.fill_friends.start()
        self.check_matches.start()
        self.process_pending_matches.start()
        self.double_check_gc_match_history.start()
        self.remove_way_too_old_matches.start()

    @override
    async def cog_unload(self) -> None:
        """Stop all the loops and the polling of matches that are still collecting their data."""
        for loop in (
            self.fill_friends,
            self.check_matches,
            self.double_check_gc_match_history,
            self.remove_way_too_old_matches,
            self.process_pending_matches,
        ):
            loop.cancel()
        for live in self.matches.values():
            if live.state == MatchState.Starting:
                live.cancel()

    # --- friends ---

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
        """Index bot's friend list."""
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
        self.bot.friend_index_ready.set()
        log.info("Indexed {} friends of the bot.", len(self.bot.friends_index))

    @commands.Cog.listener()
    async def on_user_update(self, _: dota2.User, after: dota2.User) -> None:
        """Keep the friend's Steam user and Rich Presence up to date, and check their match if it looks different.

        The Game Coordinator still decides which match they are in, Rich Presence only makes the bot ask sooner
        than the next regular check. Friends who appear offline have no Rich Presence, they wait for that check.

        Parameters
        ----------
        _
            The user before the update.
        after
            The user after the update.
        """
        # Other users, such as party members and lobby players, also trigger this event.
        friend = self.bot.friends_index.get(after.id)
        if friend is None:
            return
        before = match_signal(friend)
        friend.steam = after
        friend.rich_presence = RichPresence.from_steam(after.rich_presence)
        if match_signal(friend) != before and self.bot.friend_index_ready.is_set():
            task = asyncio.create_task(self._triggered_check(friend))
            self._triggered_checks.add(task)
            task.add_done_callback(self._triggered_checks.discard)

    async def _triggered_check(self, friend: Friend) -> None:
        if not self.bot.is_gc_ready():
            return  # the regular check catches up once it's back
        try:
            await self.check_match(friend)
        except Exception:
            log.exception("Failed to check the match of {!r} after their Rich Presence changed", friend)

    # --- live matches ---

    @tasks.loop(seconds=MATCH_CHECK_INTERVAL)
    async def check_matches(self) -> None:
        """Find out which match each friend is in, if any.

        The friends are checked concurrently: the Game Coordinator takes ``TIMEOUT_DEFAULT`` seconds to give up on
        a friend it ignores, which would hold up everyone after them. At most ``CONCURRENT_MATCH_CHECKS`` at a time,
        to not flood it as the friend list grows.
        An exception would stop the loop for good, so one friend's failure only skips that friend this time.
        """
        if not self.bot.is_gc_ready():
            return  # the requests would only time out
        limit = asyncio.Semaphore(CONCURRENT_MATCH_CHECKS)

        async def check(friend: Friend) -> None:
            async with limit:
                try:
                    await self.check_match(friend)
                except Exception:
                    log.exception("Failed to check the match of {!r}", friend)

        await asyncio.gather(*(check(friend) for friend in list(self.bot.friends_index.values())))

    async def check_match(self, friend: Friend) -> None:
        """Ask the Game Coordinator which game server the friend is on, and attach them to the match there.

        If it doesn't answer, the lobby in the friend's Rich Presence gives the game server instead.
        An unclear answer changes nothing: the friend is checked again in ``MATCH_CHECK_INTERVAL`` seconds.

        Parameters
        ----------
        friend
            The friend to check.
        """
        async with friend.check_lock:
            await self._check_match(friend)

    async def _check_match(self, friend: Friend) -> None:
        if friend.is_visibly_outside_dota():
            server_steam_id, lookup = 0, "not in Dota"
        else:
            server_steam_id, lookup = await self._ask_game_coordinator(friend)
            if server_steam_id is None:
                # The Game Coordinator stays silent about friends of the last few hours, but their Rich Presence
                # names the lobby. A clear "not in a match" is trusted over Rich Presence, which lags behind.
                server_steam_id, presence = await self._ask_rich_presence(friend)
                lookup = f"{presence} ({lookup})"
        self._log_lookup(friend, lookup, in_match=server_steam_id != 0)
        if server_steam_id is None:
            return

        if self.bot.friends_index.get(friend.steam.id) is not friend:
            return  # they were removed from the friends while the request was going

        if not server_steam_id:
            await self.conclude_match(friend)
            return

        live = friend.live_match
        if live is None or live.server_steam_id != server_steam_id:
            live = get_or_create(self.matches, server_steam_id, self.bot)
            await self._attach(friend, live)
            # the account the streamer is seen playing on is the one the commands are about
            await self.bot.pool.execute(queries.UPDATE_ACCOUNT_LAST_SEEN, clock.utcnow(), friend.steam.id)
        if live.state == MatchState.Pending:
            await self._resume_match(live, friend)
        await self._look_up_average_mmr(friend, live)

    def _log_lookup(self, friend: Friend, lookup: str, *, in_match: bool) -> None:
        """Log how the bot finds the friend's match whenever it changes, e.g. the Game Coordinator goes silent.

        Not on the first check of a friend who is clearly not in a match: that would be a line per friend on every
        start. ``in_match`` is true for an unclear answer too.
        """
        previous, friend.lookup = friend.lookup, lookup
        if lookup != previous and (previous is not None or in_match):
            log.info("Match of {!r}: {}", friend, lookup)

    async def _ask_game_coordinator(self, friend: Friend) -> tuple[int | None, str]:
        """Get the game server of the friend's match from the Game Coordinator.

        It works for friends who appear offline too, but it doesn't answer about friends of the last few hours.

        Returns
        -------
        tuple[int | None, str]
            Steam id64 of the game server, ``0`` when the friend isn't in a match, ``None`` when it's unclear;
            and how the Game Coordinator answered, for the log.
        """
        try:
            response = await self.bot.spectate_friend_game(friend.steam.id)
        except TimeoutError, ConnectionClosed:
            # `ConnectionClosed`: Steam dropped the connection while waiting, e.g. on the bot's shutdown
            return None, "the Game Coordinator didn't answer"
        match response.watch_live_result:
            case WatchResult.Success if response.server_steamid:
                return response.server_steamid, "found by the Game Coordinator"
            case WatchResult.Success | WatchResult.ErrorLobbyNotFound:
                return 0, "not in a match, says the Game Coordinator"
            case result:
                return None, f"the Game Coordinator answered {WatchResult(result).name}"

    async def _ask_rich_presence(self, friend: Friend) -> tuple[int | None, str]:
        """Get the game server of the lobby that the friend's Rich Presence names, from the broadcast list.

        Only friends who appear online have Rich Presence.

        Returns
        -------
        tuple[int | None, str]
            Steam id64 of the game server, ``None`` when there is no lobby or it isn't in the broadcast list (yet);
            and what came of it, for the log.
        """
        lobby_id = friend.rich_presence.lobby_id
        if lobby_id is None:
            return None, "unknown, no lobby in Rich Presence"
        try:
            lobby = await self.bot.live_match(lobby_id)
        except dota2.MatchNotFound:
            return None, f"unknown, lobby {lobby_id} from Rich Presence isn't in the broadcast list"
        except TimeoutError, ConnectionClosed:
            # `ConnectionClosed`: Steam dropped the connection while waiting, e.g. on the bot's shutdown
            return None, f"unknown, no answer about lobby {lobby_id} from Rich Presence"
        if not lobby.server_steam_id:
            return None, f"unknown, lobby {lobby_id} from Rich Presence has no game server"
        return lobby.server_steam_id, f"found through lobby {lobby_id} from Rich Presence"

    async def _look_up_average_mmr(self, friend: Friend, live: LiveMatch) -> None:
        """Get the average MMR of the match from its lobby, which the friend's Rich Presence names.

        Parameters
        ----------
        friend
            A friend in the match, who appears online while playing it.
        live
            The match.
        """
        lobby_id = friend.rich_presence.lobby_id
        if lobby_id is None or live.average_mmr is not None or live.average_mmr_lookups >= AVERAGE_MMR_LOOKUPS:
            return
        live.average_mmr_lookups += 1
        try:
            lobby = await self.bot.live_match(lobby_id)
        except dota2.MatchNotFound, TimeoutError, ConnectionClosed:
            return  # e.g. not in the broadcast list yet, or the bot is shutting down; the next check tries again
        if lobby.server_steam_id != live.server_steam_id:
            return  # Rich Presence can lag behind the Game Coordinator, e.g. it still names the previous match
        if lobby.average_mmr:
            live.average_mmr = lobby.average_mmr
        else:
            live.average_mmr_lookups = AVERAGE_MMR_LOOKUPS  # the lobby is there, it just has no average MMR

    async def _attach(self, friend: Friend, live: LiveMatch) -> None:
        if friend.live_match is not live:
            await self.conclude_match(friend)
        friend.live_match = live
        live.add_friend(friend)

    # --- pending matches ---

    async def conclude_match(self, friend: Friend) -> None:
        """Detach the friend from their match, and conclude the match if they were the last one in it.

        A recorded live match becomes pending, meaning that the bot is waiting for its outcome.
        A match that never got its data gets abandoned, and the bot forgets the rest.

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

        if live.state == MatchState.Starting:
            # The friends left before the heroes were known, e.g. the lobby terminated during the draft.
            log.info(
                "{!r}: abandoned, the last friend {!r} left before the match data was complete ({} players, {})",
                live,
                friend,
                len(live.players),
                "no error" if live.last_error is None else f"last error: {live.last_error}",
            )
            live.cancel()
            forget(self.matches, live)
        elif live.state == MatchState.Live and live.recorded:
            log.info("{!r}: pending, the last friend {!r} left", live, friend)
            live.state = MatchState.Pending
            try:
                await self.bot.pool.execute(queries.UPDATE_MATCH_STATE, MatchState.Pending, live.id)
            except Exception:
                # Not raised further: the caller still has to attach the friend to their next match.
                # The row stays live, so the hourly match history sync is what fills its outcome.
                log.exception("{!r}: failed to save the pending state", live)
        elif live.state != MatchState.Pending:
            # spectated matches and the ones the bot gave up on, nothing to wait for
            forget(self.matches, live)

    async def _resume_match(self, live: LiveMatch, friend: Friend) -> None:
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
        for live in [live for live in self.matches.values() if live.id == match_id]:
            live.state = MatchState.Completed
            forget(self.matches, live)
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
        for key in [key for key, live in self.matches.items() if live.started_at < cut_off]:
            del self.matches[key]

        try:
            await links.remove_expired(self.bot.pool)
        except Exception:
            log.exception("Failed to remove expired pending links")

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

    @check_matches.before_loop
    @double_check_gc_match_history.before_loop
    @remove_way_too_old_matches.before_loop
    @process_pending_matches.before_loop
    async def wait_for_friend_index(self) -> None:
        """Wait for ``fill_friends``, which itself waits for all the clients, to fill the friend index."""
        await self.bot.friend_index_ready.wait()

    # --- invites and friends ---

    @commands.Cog.listener()
    async def on_invite(self, invite: steam.Invite) -> None:
        """Accept friend requests from accounts waiting to be linked, decline non-user invites, ignore the rest.

        An ignored friend request stays in Steam: ``links.request`` accepts it if the streamer asks for the link later.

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

        if invite.relationship != steam.FriendRelationship.RequestRecipient:
            return  # the bot's own outgoing request
        if await links.waiting_twitch_id(self.bot.pool, invite.author.id) is not None:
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
        """Link the new friend's account to the Twitch channel waiting for it, index them and sync their match history.

        Parameters
        ----------
        steam_friend
            The user who has just become the bot's friend.
        """
        log.info("Added friend {!r}", steam_friend)
        try:
            twitch_id = await links.complete(self.bot.pool, steam_friend.id)
        except Exception:
            # the friend is still worth tracking
            log.exception("Failed to link the account of friend {!r}", steam_friend)
        else:
            if twitch_id is None:
                # ``twitch_id`` is NOT NULL, so there is no account to save for someone no streamer asked for.
                # The friend is still tracked, but their recorded matches get removed by the next database clean up.
                log.warning("Friend {!r} was added without a pending link, not saving the account.", steam_friend)

        friend = self._index_friend(steam_friend)
        await self.bot.wait_until_gc_ready()
        await self._sync_history(friend)

    @commands.Cog.listener()
    async def on_message(self, message: steam.Message) -> None:
        """Link a friend's account to the Twitch channel waiting for it, once they message the bot.

        That's how friends prove the account is theirs: they can't send the bot another friend request.

        Parameters
        ----------
        message
            Any message the bot sees.
        """
        if not isinstance(message, steam.UserMessage) or message.author == self.bot.user:
            return
        if await links.complete(self.bot.pool, message.author.id) is not None:
            await message.channel.send("Linked your Steam account to your Twitch channel. You're all set!")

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
