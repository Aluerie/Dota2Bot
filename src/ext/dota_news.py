# Copyright (C) 2020-present, Irene Adler 💜 (@Aluerie).
# Licensed under MPL-2.0, see the LICENSE file for details.
"""Dota 2 News: pass Steam's push of new Dota 2 announcements on to AluBot.

Steam pushes a group's new announcements to the logged-in clients of its members, so this needs the bot account
to be in the Dota 2 group. Each one is forwarded with Postgres `NOTIFY` on the `dota_news` channel: AluBot listens
there and owns everything else (posting to Discord unless one of its other sources was faster, timing them).
"""

from __future__ import annotations

import asyncio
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
GROUP_CHECK_SECONDS = 30
"""How long after `ready` to wait for steam.py to load the account's groups."""


class DotaNewsCog(commands.Cog[Dota2Bot]):
    """Forward Steam's pushes of new Dota 2 announcements to AluBot."""

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """Log whether the account is in the Dota 2 group: without it Steam doesn't push its announcements.

        `ready` comes before steam.py has loaded the account's groups, so the group is looked for for a while.
        (Not `user.clans()`: its Web API endpoint wants an API key, and steam.py sends its login token instead.)
        """
        for _ in range(GROUP_CHECK_SECONDS):
            if self.bot.get_clan(DOTA2_CLAN_ID) is not None:
                log.info("Dota 2 News: the account is in the Dota 2 group, waiting for announcements")
                return
            await asyncio.sleep(1)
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
