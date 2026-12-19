# Copyright (C) 2020-present, Irene Adler 💜 (@Aluerie).
# Licensed under MPL-2.0, see the LICENSE file for details.
"""Linking Steam accounts to Twitch channels.

A streamer asks for it with ``!steam-invite`` in their Twitch chat, which proves the Twitch side. The Steam side
needs something only the account owner can do: a friend request to the bot (the bot's account is limited, so it can't
send one itself), or a Steam chat message if they're friends already. The asked-for link waits for that in
``dota_pending_links`` for ``PENDING_LINK_TTL``.
"""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING

import steam

from shared import clock
from shared.apis.local import LinkStatus
from shared.concepts import prefixed_logger

from . import queries

if TYPE_CHECKING:
    from steam.ext.dota2.models import User

    from core import Dota2Bot
    from shared.concepts import db

__all__ = (
    "PENDING_LINK_TTL",
    "complete",
    "remove_expired",
    "request",
    "waiting_twitch_id",
)

log = prefixed_logger("🔗")

PENDING_LINK_TTL = dt.timedelta(hours=1)


def _valid_since() -> dt.datetime:
    """Pending links asked for before this have expired."""
    return clock.utcnow() - PENDING_LINK_TTL


async def request(bot: Dota2Bot, user: User, twitch_id: str) -> LinkStatus:
    """Start linking the Steam account to the Twitch channel, or finish it at once if the owner has already acted.

    Parameters
    ----------
    bot
        The bot.
    user
        The Steam account.
    twitch_id
        The Twitch channel, whose broadcaster has asked for the link.
    """
    pool = bot.pool
    if bot.user.get_friend(user.id) is not None:
        if await pool.fetchval_as(str, queries.SELECT_ACCOUNT_TWITCH_ID, user.id) == twitch_id:
            return LinkStatus.Linked
        await pool.execute(queries.UPSERT_PENDING_LINK, user.id, twitch_id, clock.utcnow())
        return LinkStatus.MessageMe

    await pool.execute(queries.UPSERT_PENDING_LINK, user.id, twitch_id, clock.utcnow())
    # A friend request sent before `!steam-invite` is still waiting in Steam, and `on_invite` doesn't fire for it
    # again. steam.py has no public way to the incoming requests, so this reads its state.
    invite = bot._state.invites.get(user.id64)  # ruff: ignore[private-member-access]
    if isinstance(invite, steam.UserInvite) and invite.relationship == steam.FriendRelationship.RequestRecipient:
        await invite.accept()  # `on_friend_add` completes the link
        return LinkStatus.Accepted
    return LinkStatus.Waiting


async def waiting_twitch_id(pool: db.Pool, friend_id: int) -> str | None:
    """Get the Twitch channel the Steam account is waiting to be linked to, if it is."""
    return await pool.fetchval_as(str, queries.SELECT_PENDING_LINK, friend_id, _valid_since())


async def complete(pool: db.Pool, friend_id: int) -> str | None:
    """Link the Steam account to the Twitch channel that waits for it, if there is one; return that channel."""
    twitch_id = await pool.fetchval_as(str, queries.COMPLETE_PENDING_LINK, friend_id, _valid_since(), clock.utcnow())
    if twitch_id is not None:
        log.info("Linked the Steam account {} to the Twitch channel {}", friend_id, twitch_id)
    return twitch_id


async def remove_expired(pool: db.Pool) -> None:
    """Forget the pending links that were never completed."""
    await pool.execute(queries.DELETE_EXPIRED_PENDING_LINKS, _valid_since())
