# Copyright (C) 2020-present, Irene Adler 💜 (@Aluerie).
# Licensed under MPL-2.0, see the LICENSE file for details.
"""Models.

Things the bot tracks: the friends from its Steam friend list and the players of their matches.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Self, override

import steam

from .presence import RichPresence

if TYPE_CHECKING:
    from steam.ext import dota2
    from steam.ext.dota2 import Hero

    from core import Dota2Bot

    from .matches import LiveMatch

__all__ = (
    "Friend",
    "Player",
    "rank_display_name",
)

DOTA_APP_ID = 570
HIDDEN_PROFILE_RANK = "Hidden profile"
UNKNOWN_PROFILE_RANK = "Unknown"


def rank_display_name(profile_card: dota2.ProfileCard) -> str:
    """Get a human-readable rank medal string out of a player's Dota 2 Profile Card.

    Parameters
    ----------
    profile_card
        Dota 2 Profile Card of the player.
    """
    display_name = profile_card.rank_tier.division
    if stars := profile_card.rank_tier.stars:
        display_name += f" \N{BLACK STAR}{stars}"
    if number_rank := profile_card.leaderboard_rank:
        display_name += f" #{number_rank}"
    return display_name


class Friend:
    """A friend from the bot's Steam friend list.

    Attributes
    ----------
    steam
        The Steam user, refreshed on every ``on_user_update`` event.
    rich_presence
        The last parsed Dota 2 Rich Presence of the friend. Empty while they appear offline.
    live_match
        The match the friend is playing or spectating, if any.
    check_lock
        Held while the bot checks the friend's match, so the regular check and the one Rich Presence asks for
        don't run at the same time.
    lookup
        How the last check went, e.g. which source found the match. Logged when it changes.
    """

    def __init__(self, user: dota2.User) -> None:
        self.steam: dota2.User = user
        # updated with `on_user_update` steamio event
        self.rich_presence: RichPresence = RichPresence.from_steam(user.rich_presence)
        self.live_match: LiveMatch | None = None
        self.check_lock: asyncio.Lock = asyncio.Lock()
        self.lookup: str | None = None

    @override
    def __repr__(self) -> str:
        return f'<{self.__class__.__name__} name="{self.steam.name}" id={self.steam.id}>'

    def is_playing_dota(self) -> bool:
        """Whether Steam shows this friend in Dota 2. It doesn't for friends who appear offline."""
        return bool(app := self.steam.app) and app.id == DOTA_APP_ID

    def is_visibly_outside_dota(self) -> bool:
        """Whether Steam shows this friend online but not in Dota 2, so they can't be in a match.

        Friends who appear offline (Invisible or Offline status) may still be playing.
        """
        return self.steam.state != steam.PersonaState.Offline and not self.is_playing_dota()


@dataclass
class Player:
    """A player of an active Dota 2 match.

    Attributes
    ----------
    id
        Steam account id. Players with hidden profiles all get the same placeholder id.
    player_slot
        Position of the player in the match's player order.
    lifetime_games
        Amount of games the player has played in total.
    rank_display_name
        Human-readable rank medal.
    hero
        Selected hero. Not truthy until the hero is picked.
    profile_unknown
        Whether the profile card couldn't be fetched, so the player is shown without one for now.
    """

    id: int
    player_slot: int
    lifetime_games: int
    rank_display_name: str
    hero: Hero
    profile_unknown: bool = False

    @override
    def __repr__(self) -> str:
        return f"<Player id={self.id} slot={self.player_slot}>"

    @classmethod
    def hidden(cls, account_id: int, player_slot: int, hero: Hero) -> Self:
        """Create a player with a hidden profile: Steam doesn't tell who they are, so there is no profile card.

        Parameters
        ----------
        account_id
            The placeholder account id Steam gives to hidden profiles.
        player_slot
            Position of the player in the match's player order.
        hero
            Hero the player has selected so far.
        """
        return cls(
            id=account_id,
            player_slot=player_slot,
            lifetime_games=0,
            rank_display_name=HIDDEN_PROFILE_RANK,
            hero=hero,
        )

    @classmethod
    def unknown(cls, account_id: int, player_slot: int, hero: Hero) -> Self:
        """Create a player whose profile card couldn't be fetched, e.g. the Game Coordinator didn't answer.

        Parameters
        ----------
        account_id
            Steam account id of the player.
        player_slot
            Position of the player in the match's player order.
        hero
            Hero the player has selected so far.
        """
        return cls(
            id=account_id,
            player_slot=player_slot,
            lifetime_games=0,
            rank_display_name=UNKNOWN_PROFILE_RANK,
            hero=hero,
            profile_unknown=True,
        )

    @classmethod
    async def create(cls, bot: Dota2Bot, account_id: int, player_slot: int, hero: Hero) -> Self:
        """Create a player, fetching their profile card.

        Parameters
        ----------
        bot
            The bot to make requests with.
        account_id
            Steam account id of the player.
        player_slot
            Position of the player in the match's player order.
        hero
            Hero the player has selected so far.
        """
        profile_card = await bot.create_partial_user(account_id).dota2_profile_card()
        return cls(
            id=account_id,
            player_slot=player_slot,
            lifetime_games=profile_card.lifetime_games,
            rank_display_name=rank_display_name(profile_card),
            hero=hero,
        )
