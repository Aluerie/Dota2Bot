# Copyright (C) 2020-present, Irene Adler 💜 (@Aluerie).
# Licensed under MPL-2.0, see the LICENSE file for details.
"""Tests for asking to link a Steam account to a Twitch channel: what the bot does depends on what's there already."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast, override

import steam

from ext.friends import links, queries
from shared.apis.local import LinkStatus

USER = SimpleNamespace(id=1, id64=76561197960265729)


class FakePool:
    def __init__(self, linked_to: str | None = None) -> None:
        self.linked_to = linked_to  # the Twitch channel the account is linked to already
        self.executed: list[str] = []

    async def execute(self, query: str, *_args: Any) -> str:
        self.executed.append(query)
        return "INSERT 0 1"

    async def fetchval_as(self, _tp: type, query: str, *_args: Any) -> Any:
        self.executed.append(query)
        return self.linked_to


class FakeInvite(steam.UserInvite):
    """A friend request that remembers being accepted (without `__slots__`, so it has a `__dict__`)."""

    accepted: bool

    @override
    async def accept(self) -> None:
        self.accepted = True


def make_invite(relationship: steam.FriendRelationship) -> FakeInvite:
    invite = object.__new__(FakeInvite)
    invite.relationship = relationship
    invite.accepted = False
    return invite


def request(pool: FakePool, *, friend: bool = False, invite: FakeInvite | None = None) -> LinkStatus:
    invites = {} if invite is None else {USER.id64: invite}
    bot = SimpleNamespace(
        pool=pool,
        user=SimpleNamespace(get_friend=lambda _id: object() if friend else None),
        _state=SimpleNamespace(invites=invites),
    )
    return asyncio.run(links.request(cast("Any", bot), cast("Any", USER), "42"))


def test_waits_for_a_friend_request() -> None:
    pool = FakePool()
    assert request(pool) == LinkStatus.Waiting
    assert pool.executed == [queries.UPSERT_PENDING_LINK]


def test_accepts_a_friend_request_sent_before() -> None:
    pool = FakePool()
    invite = make_invite(steam.FriendRelationship.RequestRecipient)
    assert request(pool, invite=invite) == LinkStatus.Accepted
    assert invite.accepted
    assert pool.executed == [queries.UPSERT_PENDING_LINK]


def test_own_friend_request_is_not_accepted() -> None:
    invite = make_invite(steam.FriendRelationship.RequestInitiator)
    assert request(FakePool(), invite=invite) == LinkStatus.Waiting
    assert not invite.accepted


def test_friend_is_asked_for_a_message() -> None:
    pool = FakePool(linked_to="7")
    assert request(pool, friend=True) == LinkStatus.MessageMe
    assert pool.executed == [queries.SELECT_ACCOUNT_TWITCH_ID, queries.UPSERT_PENDING_LINK]


def test_friend_linked_to_this_channel_already() -> None:
    pool = FakePool(linked_to="42")
    assert request(pool, friend=True) == LinkStatus.Linked
    assert pool.executed == [queries.SELECT_ACCOUNT_TWITCH_ID]
