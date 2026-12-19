# Copyright (C) 2020-present, Irene Adler 💜 (@Aluerie).
# Licensed under MPL-2.0, see the LICENSE file for details.
"""Bot."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, override

import discord
from steam import PersonaState
from steam.ext import dota2

from config import env
from shared import cache, fmt, runtime
from shared.apis.dota2com import Dota2comClient
from shared.apis.steam_web import SteamWebAPIClient
from shared.concepts import LogNotifier, prefixed_logger
from shared.concepts.base_bot import BotBase

if TYPE_CHECKING:
    from aiohttp import ClientSession

    from ext.friends.models import Friend
    from shared.concepts import db


log = prefixed_logger("🤖")

PROFILE_CARD_TTL = 10 * 60
"""Seconds a profile card is reused: ranks and lifetime games change once per match at most."""


__all__ = ("Dota2Bot",)


class Dota2Bot(BotBase, dota2.Bot):
    """Subclass for SteamIO's Client.

    Used to communicate with Dota 2 Game Coordinator in order to track information about my profile real-time.
    """

    def __init__(
        self,
        session: ClientSession,
        pool: db.Pool,
    ) -> None:
        self.started: bool = False
        self.session: ClientSession = session
        self.pool: db.Pool = pool

        # `BOT_ENV=prod`, not "running on Linux": a container at home is Linux too, and logging in to the prod account
        # from there would kick the VPS bot off Steam
        if runtime.is_prod():
            # self.username is used internally by steamio so shouldn't use it here:
            test = False
            self._username: str = env.STEAM_IRENESBOT_USERNAME
            self._password: str = env.STEAM_IRENESBOT_PASSWORD
            dev_ping = "<@&1116171071528374394>"
        else:
            test = True
            self._username: str = env.STEAM_IRENESTEST_USERNAME
            self._password: str = env.STEAM_IRENESTEST_PASSWORD
            dev_ping = "<@&1337106675433340990>"

        super().__init__(
            self.session,
            test=test,
            dev_ping=dev_ping,
            error_webhook_url=env.WEBHOOK_ERRORS,
            spam_webhook_url=env.WEBHOOK_SPAM,
        )
        super(dota2.Bot, self).__init__(command_prefix="!", state=PersonaState.Online)

        self.steam_web = SteamWebAPIClient(api_key=env.STEAM_API_KEY, session=session)
        self.dota2com = Dota2comClient(session=session)

        # Attributes needed for `ext.friends`
        self.friends_index: dict[int, Friend] = {}  # DO NOT CONFUSE IT WITH steamIO's self.friends
        self.friend_index_ready: asyncio.Event = asyncio.Event()

        self.log_notifier: LogNotifier = LogNotifier(self)
        """Sends warnings and logged errors to #bots, once `_before_login` starts it."""

    async def fetch_profile_card(self, account_id: int) -> dota2.ProfileCard:
        """Fetch the account's Dota 2 profile card, reusing the one fetched in the last `PROFILE_CARD_TTL` seconds.

        Calls for the same account share one Game Coordinator request while it's going, e.g. a live match and
        ``!mmr`` at once. A failed request isn't reused.

        Parameters
        ----------
        account_id
            Steam account id (friend id) of the player.
        """
        # shielded: cancelling one caller (e.g. a live match the bot gives up on) mustn't cancel it for the others
        return await asyncio.shield(self._fetch_profile_card(account_id))

    @cache.cache(PROFILE_CARD_TTL, cache.Strategy.timed)
    async def _fetch_profile_card(self, account_id: int) -> dota2.ProfileCard:
        return await self.create_partial_user(account_id).dota2_profile_card()

    async def before_login(self) -> None:
        """Before login."""
        await self.load_extension("ext.dm")
        await self.load_extension("ext.friends")
        await self.load_extension("ext.health")
        await self.load_extension("ext.dota_news")

    async def _before_login(self) -> None:
        """Start helping services for steam."""
        if not self.started:
            self.log_notifier.start()
            await self.before_login()
            self.started = True

    @override
    async def close(self) -> None:
        await super().close()
        await self.log_notifier.stop()  # last, so warnings from closing get sent too; the session is still open

    @override
    async def login(self, *args: Any, **kwargs: Any) -> None:
        await self._before_login()
        # steam.py reconnects on its own, also through Steam's Tuesday maintenance
        await super().login(self._username, self._password)

    @override
    async def on_ready(self) -> None:
        log.info("Dota 2 Bot: Ready {}, now waiting till Game Coordinator is ready;", self.user.name)
        await self.wait_until_gc_ready()
        log.info("Dota 2 Game Coordinator: Ready")
        runtime.notify_ready()
        await self.announce_ready()

    @override
    async def on_error(self, event: str, error: Exception, *args: Any, **kwargs: Any) -> None:
        """Event error: called when an exception is raised in an event listener.

        Parameters
        ----------
        event
            The name of the event that raised the exception.
        args
            The positional arguments for the event that raised the exception.
        kwargs
            The keyword arguments for the event that raised the exception.
        """
        embed = discord.Embed(
            color=0xA32952,
            title=f"Event Error: `{event}`",
            description=(
                f"Event Args:\n{fmt.pformat_args(*args, limit=2000)}\n"
                f"Event Kwargs:\n{fmt.pformat_mapping(kwargs, limit=1900)}"
            ),
        ).set_footer(text=f"{self.__class__.__name__}.on_error: {event}")
        await self.error_notification_manager.register(error, embed)
