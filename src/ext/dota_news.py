# Copyright (C) 2020-present, Irene Adler 💜 (@Aluerie).
# Licensed under MPL-2.0, see the LICENSE file for details.
"""Dota 2 News: pass Steam's push of new Dota 2 announcements on to AluBot.

Steam pushes a group's new announcements to the logged-in clients of its members, so this needs the bot account
to be in the Dota 2 group. Each one is forwarded with Postgres `NOTIFY` on the `dota_news` channel: AluBot listens
there and owns everything else (posting to Discord unless one of its other sources was faster, timing them).
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from steam.ext import commands

from core import Dota2Bot
from shared.concepts import prefixed_logger

if TYPE_CHECKING:
    import steam

log = prefixed_logger("📰")

DOTA2_CLAN_ID = 3703047
"""The Dota 2 group's 32-bit id: `clanid` in the events API, `clan_accountid` in its URL."""
NOTIFY_CHANNEL = "dota_news"


class DotaNewsCog(commands.Cog[Dota2Bot]):
    """Forward Steam's pushes of new Dota 2 announcements to AluBot."""

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """Log whether the account is in the Dota 2 group: without it Steam doesn't push its announcements.

        Not `bot.get_clan`: steam.py only caches the groups that have a chat room, and the Dota 2 group has none,
        so it's never there. `user.clans()` asks the Steam Web API as the logged-in account, so it sees all of them.
        """
        try:
            clans = await self.bot.user.clans()
        except Exception as error:  # ruff: ignore[blind-except]  # only a startup diagnostic
            log.warning("Dota 2 News: couldn't check if the account is in the Dota 2 group: {!r}", error)
            return
        if any(clan.id == DOTA2_CLAN_ID for clan in clans):
            log.info("Dota 2 News: the account is in the Dota 2 group, waiting for announcements")
        else:
            log.warning("Dota 2 News: the account isn't in the Dota 2 group, so no announcements will come")

    @commands.Cog.listener()
    async def on_event_create(self, event: steam.Event) -> None:
        """Log new events: Valve's posts are events with an announcement, this shows if they come this way instead."""
        log.info("Dota 2 News: Steam pushed an event of clan {}: {!r}", event.clan.id, event.name)

    @commands.Cog.listener()
    async def on_announcement_create(self, announcement: steam.Announcement) -> None:
        """Forward a new Dota 2 announcement to AluBot."""
        log.info("Dota 2 News: Steam pushed an announcement of clan {}: {!r}", announcement.clan.id, announcement.name)
        if announcement.clan.id != DOTA2_CLAN_ID:
            return
        payload = json.dumps({
            "announcement_gid": str(announcement.id),
            "title": announcement.name,
            "posted_at": announcement.created_at.isoformat(),
        })
        await self.bot.pool.execute("SELECT pg_notify($1, $2)", NOTIFY_CHANNEL, payload)


async def setup(bot: Dota2Bot) -> None:
    """Load the extension (steam.py entry point)."""
    await bot.add_cog(DotaNewsCog())
