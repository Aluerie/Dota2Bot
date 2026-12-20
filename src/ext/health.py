# Copyright (C) 2020-present, Irene Adler 💜 (@Aluerie).
# Licensed under MPL-2.0, see the LICENSE file for details.
"""Healthcheck.

Pings a healthchecks.io check while the bot is healthy, so healthchecks.io alerts me when the pings stop coming.
Restarts the bot when the Game Coordinator (or Steam) doesn't come back for too long, see `GCWatchdog`.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, override

import aiohttp
from steam.ext import commands

from config import env
from core import Dota2Bot
from shared import runtime
from shared.concepts import loop, prefixed_logger

if TYPE_CHECKING:
    from collections.abc import Callable

log = prefixed_logger("🩺")

GC_DEAD_SECONDS = 10 * 60
"""How long Steam may be connected while the Game Coordinator doesn't welcome the bot, before a restart.
steam.py keeps knocking on the GC by itself, so this only catches a GC session that is stuck for good."""
STEAM_DEAD_SECONDS = 60 * 60
"""How long the bot may be disconnected from Steam before a restart. Generous: steam.py reconnects by itself,
and Steam's Tuesday maintenance takes a while, a restart can't make it faster."""


class GCWatchdog:
    """Decides when the bot has been cut off from the Game Coordinator for too long and should restart.

    A fresh process is the most reliable way out of a stuck connection: systemd or Docker start it again.
    Only the time when Steam itself is connected counts for the GC: right after a long Steam outage,
    the GC gets its usual half a minute to welcome the bot back.

    Parameters
    ----------
    now
        Clock in seconds, for the tests.
    """

    def __init__(self, now: Callable[[], float] = time.monotonic) -> None:
        self._now: Callable[[], float] = now
        # the bot starts disconnected: it's logging in
        self._steam_down_since: float | None = now()
        self._gc_down_since: float | None = None

    def check(self, *, steam_ready: bool, gc_ready: bool) -> str | None:
        """Take in the connection state, and say why the bot should restart, if it should.

        Parameters
        ----------
        steam_ready
            Whether the bot is connected to Steam.
        gc_ready
            Whether the Game Coordinator has welcomed the bot.
        """
        now = self._now()
        if steam_ready and gc_ready:
            self._steam_down_since = self._gc_down_since = None
            return None
        if not steam_ready:
            self._gc_down_since = None
            if self._steam_down_since is None:
                self._steam_down_since = now
            down_for = now - self._steam_down_since
            if down_for >= STEAM_DEAD_SECONDS:
                return f"Steam has been disconnected for {down_for / 60:.0f} minutes"
            return None
        self._steam_down_since = None
        if self._gc_down_since is None:
            self._gc_down_since = now
        down_for = now - self._gc_down_since
        if down_for >= GC_DEAD_SECONDS:
            return f"Steam is connected, but the Game Coordinator has been gone for {down_for / 60:.0f} minutes"
        return None


class HealthCog(commands.Cog[Dota2Bot]):
    """Pings healthchecks.io while the bot is connected to Steam and the Game Coordinator and its database answers."""

    def __init__(self) -> None:
        super().__init__()
        # only prod (`BOT_ENV=prod`) pings, so a bot running in dev doesn't keep the check green
        if env.HEALTHCHECK_URL and runtime.is_prod():
            self.healthcheck.add_exception_type(aiohttp.ClientError, TimeoutError)
            self.healthcheck.start()
        # only prod restarts itself: in dev I'd rather see the stuck state than have the bot quit on me
        self.gc_watchdog_state: GCWatchdog = GCWatchdog()
        if runtime.is_prod():
            self.gc_watchdog.start()

    @override
    async def cog_unload(self) -> None:
        """Stop pinging and watching."""
        self.healthcheck.cancel()
        self.gc_watchdog.cancel()

    @loop(seconds=30)
    async def gc_watchdog(self) -> None:
        """Restart the bot when the Game Coordinator or Steam hasn't come back for too long."""
        reason = self.gc_watchdog_state.check(steam_ready=self.bot.is_ready(), gc_ready=self.bot.is_gc_ready())
        if reason is not None:
            log.error("GC watchdog: {}, restarting the bot.", reason)
            runtime.request_restart(reason)

    @loop(minutes=5, wait_for_ready=True)
    async def healthcheck(self) -> None:
        """Ping the healthchecks.io check, unless Steam, the Game Coordinator or the database is down."""
        # both are False while steam.py reconnects
        if not (self.bot.is_ready() and self.bot.is_gc_ready()):
            log.warning("Healthcheck: skipping the ping, Steam or the Game Coordinator isn't connected")
            return
        try:
            await self.bot.pool.fetchval("SELECT 1")
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] any database failure just means "not healthy"
            log.warning("Healthcheck: skipping the ping, the database doesn't answer: {!r}", exc)
            return
        async with self.bot.session.get(env.HEALTHCHECK_URL, timeout=aiohttp.ClientTimeout(total=10)) as response:
            response.raise_for_status()
        log.debug("Healthcheck: pinged")

    @healthcheck.before_loop
    async def wait_for_game_coordinator(self) -> None:
        """Start checking once the Game Coordinator is ready, not ~30 seconds earlier when Steam is.

        Otherwise the first check after every restart is skipped and the first ping comes 5 minutes later.
        """
        await self.bot.wait_until_gc_ready()


async def setup(bot: Dota2Bot) -> None:
    """Load the extension (steam.py entry point)."""
    await bot.add_cog(HealthCog())
