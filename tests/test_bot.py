# Copyright (C) 2020-present, Irene Adler 💜 (@Aluerie).
# Licensed under MPL-2.0, see the LICENSE file for details.
"""Tests for the bot's own helpers."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from core.bot import Dota2Bot


class FakeUser:
    def __init__(self, bot: FakeBot, account_id: int) -> None:
        self.bot: FakeBot = bot
        self.account_id: int = account_id

    async def dota2_profile_card(self) -> Any:
        self.bot.requests.append(self.account_id)
        await asyncio.sleep(0.01)
        if self.bot.fail:
            raise TimeoutError
        return f"card {self.account_id}"


class FakeBot:
    """Just what `Dota2Bot.fetch_profile_card` uses."""

    def __init__(self) -> None:
        self.requests: list[int] = []
        self.fail: bool = False

    def create_partial_user(self, account_id: int) -> FakeUser:
        return FakeUser(self, account_id)

    async def fetch_profile_card(self, account_id: int) -> Any:
        return await Dota2Bot.fetch_profile_card(self, account_id)  # ty: ignore[invalid-argument-type]

    def _fetch_profile_card(self, account_id: int) -> Any:
        return Dota2Bot._fetch_profile_card(self, account_id)


def fresh_bot() -> FakeBot:
    """A fake bot, with the profile cards cached by the previous tests forgotten."""
    Dota2Bot._fetch_profile_card.cache.clear()
    return FakeBot()


async def profile_cards_are_shared_and_reused() -> None:
    bot = fresh_bot()
    cards = await asyncio.gather(bot.fetch_profile_card(1), bot.fetch_profile_card(1), bot.fetch_profile_card(2))
    assert cards == ["card 1", "card 1", "card 2"]
    assert await bot.fetch_profile_card(1) == "card 1"
    assert bot.requests == [1, 2]


async def failed_profile_cards_are_not_reused() -> None:
    bot = fresh_bot()
    bot.fail = True
    with pytest.raises(TimeoutError):
        await bot.fetch_profile_card(1)
    await asyncio.sleep(0)  # the failed request leaves the cache in its done callback
    bot.fail = False
    assert await bot.fetch_profile_card(1) == "card 1"
    assert bot.requests == [1, 1]


async def a_cancelled_caller_does_not_cancel_the_request_for_others() -> None:
    bot = fresh_bot()
    impatient = asyncio.create_task(bot.fetch_profile_card(1))
    patient = asyncio.create_task(bot.fetch_profile_card(1))
    await asyncio.sleep(0)
    impatient.cancel()
    assert await patient == "card 1"


def test_profile_cards_are_shared_and_reused() -> None:
    asyncio.run(profile_cards_are_shared_and_reused())


def test_failed_profile_cards_are_not_reused() -> None:
    asyncio.run(failed_profile_cards_are_not_reused())


def test_a_cancelled_caller_does_not_cancel_the_request_for_others() -> None:
    asyncio.run(a_cancelled_caller_does_not_cancel_the_request_for_others())
