# Copyright (C) 2020-present, Irene Adler 💜 (@Aluerie).
# Licensed under MPL-2.0, see the LICENSE file for details.
"""DM commands."""

from __future__ import annotations

import difflib

from steam.ext import commands, dota2
from steam.ext.dota2.protobufs.watch import SpectateFriendGameResponseEWatchLiveResult as WatchResult

from core import Dota2Bot
from shared.concepts import prefixed_logger
from utils import const

from .friends.presence import RichPresence

__all__ = ("DirectMessageCommandsCog", "resolve_name")

log = prefixed_logger("💌")

# Twitch display names of the streamers, from IreBot's table: Dota2Bot keeps only their Twitch ids.
# IreBot writes the name when a streamer authorizes it and keeps it up to date after renames.
SELECT_TWITCH_NAMES = """
    SELECT a.friend_id, t.display_name
    FROM dota_accounts a
    JOIN irenesbot.tokens t ON t.user_id = a.twitch_id
    WHERE t.display_name IS NOT NULL;
"""
SUGGESTIONS = 3
SUGGESTION_CUTOFF = 0.5  # `difflib` similarity, 0 to 1


def resolve_name(query: str, names: dict[str, list[int]]) -> tuple[str | None, list[str]]:
    """Find the name the owner means, ignoring case.

    An exact name wins, then the only name that contains the query, e.g. "saga" for "saga_hntrx".

    Parameters
    ----------
    query
        What the owner typed.
    names
        Twitch and Steam names of the friends, each with the friend ids it stands for.

    Returns
    -------
    tuple[str | None, list[str]]
        The matched name, or ``None`` with up to ``SUGGESTIONS`` names that look alike.
    """
    by_lower = {name.casefold(): name for name in names}
    lowered = query.casefold()
    if lowered in by_lower:
        return by_lower[lowered], []
    containing = [name for lower, name in by_lower.items() if lowered in lower]
    if len(containing) == 1:
        return containing[0], []
    close = [by_lower[lower] for lower in difflib.get_close_matches(lowered, by_lower, SUGGESTIONS, SUGGESTION_CUTOFF)]
    suggestions = list(dict.fromkeys(containing + close))[:SUGGESTIONS]
    return None, suggestions


class DirectMessageCommandsCog(commands.Cog[Dota2Bot]):
    """Commands that work in the bot's direct messages."""

    @commands.command(aliases=["hi", "yo"])
    async def hello(self, ctx: commands.Context[Dota2Bot]) -> None:
        """Say hello. The owner also gets the bot's friend list, nobody else should see it."""
        if ctx.author.id != const.IRENE_STEAM_ID32:
            await ctx.send("Hello!")
            return
        users = await self.bot.user.friends()
        await ctx.send(", ".join(str(user.id) for user in users) or "No friends yet.")

    async def _friend_names(self) -> dict[str, list[int]]:
        """Twitch names of the streamers and Steam names of the friends, each with the friend ids it stands for."""
        names: dict[str, list[int]] = {}
        for friend in self.bot.friends_index.values():
            names.setdefault(friend.steam.name, []).append(friend.steam.id)
        try:
            rows = await self.bot.pool.fetch(SELECT_TWITCH_NAMES)
        except Exception:  # ruff: ignore[blind-except] # e.g. a database without IreBot's schema: Steam names still work
            log.opt(exception=True).warning("Failed to read the streamers' Twitch names")
            rows = []
        for row in rows:
            ids = names.setdefault(row["display_name"], [])
            if row["friend_id"] not in ids:
                ids.append(row["friend_id"])
        return names

    @commands.command()
    async def spectate(self, ctx: commands.Context[Dota2Bot], who: str) -> None:
        """Show how the bot finds a friend's live match, step by step.

        What Steam sees of the friend, the Game Coordinator's answer to "spectate this friend", the lobby in their
        Rich Presence if the Game Coordinator gives no game server, then the players from ``GetRealtimeStats``.

        Parameters
        ----------
        who
            The friend's steam_id32 or steam_id64, their Steam name or the Twitch name of the streamer,
            or a part of a name. A streamer with several accounts gets all of them checked.
        """
        if ctx.author.id != const.IRENE_STEAM_ID32:
            return

        if who.isdecimal():
            friend_ids = [int(who)]
        else:
            names = await self._friend_names()
            name, suggestions = resolve_name(who, names)
            if name is None:
                hint = f" Did you mean {', '.join(suggestions)}?" if suggestions else ""
                await ctx.send(f'No friend or streamer called "{who}".{hint}')
                return
            friend_ids = names[name]
            await ctx.send(f"{name}: {', '.join(map(str, friend_ids))}")

        for friend_id in friend_ids:
            await self._spectate(ctx, friend_id)

    async def _spectate(self, ctx: commands.Context[Dota2Bot], friend_id: int) -> None:
        user = self.bot.get_user(friend_id)
        if user is None:
            seen = "not in the bot's cache"
        else:
            seen = f"state={user.state!r} app={user.app!r} rich_presence={user.rich_presence!r}"
        await ctx.send(f"Steam sees {friend_id}: {seen}")

        # `live=False`: the game without the spectator delay needs Dota Plus, it's always `ErrorNoPlus`
        server_steam_id = 0
        try:
            response = await self.bot.spectate_friend_game(friend_id)
        except TimeoutError:
            await ctx.send("GC: no answer.")
        else:
            try:
                result = WatchResult(response.watch_live_result).name
            except ValueError:
                result = str(response.watch_live_result)
            await ctx.send(f"GC: result={result} server_steamid={response.server_steamid}")
            server_steam_id = response.server_steamid

        if not server_steam_id and user is not None:
            # the same fallback as the friends cog, for friends of the last few hours that the GC ignores
            lobby_id = RichPresence.from_steam(user.rich_presence).lobby_id
            if lobby_id is None:
                await ctx.send("Rich Presence: no lobby.")
            else:
                try:
                    lobby = await self.bot.live_match(lobby_id)
                except dota2.MatchNotFound:
                    await ctx.send(f"Rich Presence: lobby {lobby_id} isn't in the broadcast list.")
                except TimeoutError:
                    await ctx.send(f"Rich Presence: lobby {lobby_id}, the GC didn't answer the broadcast lookup.")
                else:
                    server_steam_id = lobby.server_steam_id
                    await ctx.send(
                        f"Rich Presence: lobby {lobby_id} server_steamid={server_steam_id} "
                        f"average_mmr={lobby.average_mmr}"
                    )
        if not server_steam_id:
            return

        try:
            stats = await self.bot.steam_web.get_real_time_stats(server_steam_id)
        except Exception as exc:  # ruff: ignore[blind-except] # a debug command: show whatever went wrong
            await ctx.send(f"GetRealtimeStats failed: {exc!r}")
            return
        players = ", ".join(f"{player.id} {player.hero.name}" for player in stats.players)
        await ctx.send(
            f"Match {stats.id} {stats.lobby_type.name} {stats.game_mode.name} "
            f"radiant {stats.radiant_score} - dire {stats.dire_score} \N{BULLET} {players or 'no players yet'}"
        )


async def setup(bot: Dota2Bot) -> None:
    """Load the extension (steam.py entry point)."""
    await bot.add_cog(DirectMessageCommandsCog())
