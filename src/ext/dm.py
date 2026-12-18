# Copyright (C) 2020-present, Irene Adler 💜 (@Aluerie).
# Licensed under MPL-2.0, see the LICENSE file for details.
"""DM commands."""

from __future__ import annotations

from steam.ext import commands

from core import Dota2Bot
from utils import const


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

    @commands.command()
    async def spectate(self, ctx: commands.Context[Dota2Bot], friend_id: int) -> None:
        """Experiment: find a friend's live match through the Game Coordinator, without their Rich Presence.

        Shows what the bot sees of the friend through Steam, the Game Coordinator's answer to "spectate this friend"
        and, if it gives a game server, the players from ``GetRealtimeStats``.
        The point is to learn whether it works for friends who appear offline.

        Parameters
        ----------
        friend_id
            The friend's steam_id32 or steam_id64.
        """
        if ctx.author.id != const.IRENE_STEAM_ID32:
            return

        user = self.bot.get_user(friend_id)
        if user is None:
            seen = "not in the bot's cache"
        else:
            seen = f"state={user.state!r} app={user.app!r} rich_presence={user.rich_presence!r}"
        await ctx.send(f"Steam sees {friend_id}: {seen}")

        try:
            response = await self.bot.spectate_friend_game(friend_id)
        except TimeoutError:
            await ctx.send("The Game Coordinator didn't answer.")
            return
        await ctx.send(f"GC: result={response.watch_live_result!r} server_steamid={response.server_steamid}")
        if not response.server_steamid:
            return

        try:
            stats = await self.bot.steam_web.get_real_time_stats(response.server_steamid)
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
