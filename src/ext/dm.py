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


class SpectateReport:
    """What ``!spectate`` found out about one friend, grouped by where it comes from.

    Steam chat shows plain text, so the section titles are marked with a symbol rather than Markdown.
    """

    def __init__(self, friend_id: int) -> None:
        self.friend_id = friend_id
        self.sections: list[tuple[str, list[str]]] = []
        self.footer: str | None = None

    def section(self, title: str) -> list[str]:
        """Start a section and return its list of lines to fill."""
        lines: list[str] = []
        self.sections.append((title, lines))
        return lines

    def text(self) -> str:
        """The whole report as one chat message."""
        blocks = [f"\N{LEFT-POINTING MAGNIFYING GLASS} Friend {self.friend_id}"]
        blocks += ["\n".join([f"\N{BLACK SQUARE} {title}", *lines]) for title, lines in self.sections]
        if self.footer is not None:
            blocks.append(self.footer)
        return "\n\n".join(blocks)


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
        except Exception:  # ruff: ignore[catch-exception-or-base-exception] # e.g. a database without IreBot's schema: Steam names still work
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
        """Send one message for the friend, with a section for every source the bot asks."""
        report = SpectateReport(friend_id)
        try:
            await self._fill_spectate_report(report, friend_id)
        finally:
            await ctx.send(report.text())

    async def _fill_spectate_report(self, report: SpectateReport, friend_id: int) -> None:
        user = self.bot.get_user(friend_id)
        steam = report.section("Steam \N{EM DASH} the bot's friend cache")
        rich_presence = report.section("Rich Presence")
        if user is None:
            steam.append("not in the bot's cache")
            rich_presence.append("unknown, the friend isn't in the cache")
        else:
            steam += [f"state: {user.state!r}", f"app: {user.app!r}"]
            if user.rich_presence is not None:
                rich_presence += [f"{key}: {value}" for key, value in user.rich_presence.items()]
            else:
                rich_presence.append("none")

        # `live=False`: the game without the spectator delay needs Dota Plus, it's always `ErrorNoPlus`
        gc = report.section("Game Coordinator \N{EM DASH} SpectateFriendGame")
        server_steam_id = 0
        try:
            response = await self.bot.spectate_friend_game(friend_id)
        except TimeoutError:
            gc.append("no answer")
        else:
            try:
                result = WatchResult(response.watch_live_result).name
            except ValueError:
                result = str(response.watch_live_result)
            gc += [f"result: {result}", f"server_steamid: {response.server_steamid}"]
            server_steam_id = response.server_steamid

        if not server_steam_id and user is not None:
            # the same fallback as the friends cog, for friends of the last few hours that the GC ignores
            lobby_gc = report.section("Game Coordinator \N{EM DASH} FindTopSourceTVGames, the lobby from Rich Presence")
            lobby_id = RichPresence.from_steam(user.rich_presence).lobby_id
            if lobby_id is None:
                lobby_gc.append("no lobby in Rich Presence")
            else:
                lobby_gc.append(f"lobby_id: {lobby_id}")
                try:
                    lobby = await self.bot.live_match(lobby_id)
                except dota2.MatchNotFound:
                    lobby_gc.append("not in the broadcast list")
                except TimeoutError:
                    lobby_gc.append("no answer")
                else:
                    server_steam_id = lobby.server_steam_id
                    lobby_gc += [f"server_steamid: {server_steam_id}", f"average_mmr: {lobby.average_mmr}"]

        if not server_steam_id:
            report.footer = "No game server, so nothing to ask the Steam Web API."
            return

        stats_section = report.section(f"Steam Web API \N{EM DASH} GetRealtimeStats({server_steam_id})")
        try:
            stats = await self.bot.steam_web.get_real_time_stats(server_steam_id)
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] # a debug command: show whatever went wrong
            stats_section.append(f"failed: {exc!r}")
            return
        stats_section += [
            f"match_id: {stats.id}",
            f"lobby_type: {stats.lobby_type.name}, game_mode: {stats.game_mode.name}",
            f"score: radiant {stats.radiant_score} - dire {stats.dire_score}",
        ]
        if stats.players:
            stats_section += [f"\N{BULLET} {player.id} {player.hero.name}" for player in stats.players]
        else:
            stats_section.append("no players yet")


async def setup(bot: Dota2Bot) -> None:
    """Load the extension (steam.py entry point)."""
    await bot.add_cog(DirectMessageCommandsCog())
