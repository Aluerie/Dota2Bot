# Copyright (C) 2020-present, Irene Adler 💜 (@Aluerie).
# Licensed under MPL-2.0, see the LICENSE file for details.
"""Friends.

Finds the bot's Steam friends' live matches through the Dota 2 Game Coordinator and inspects them.

The extension is split into

* ``presence`` - parsing Rich Presence for the status text and the party;
* ``models`` - friends and players;
* ``matches`` - collecting the data of live matches;
* ``links`` - linking Steam accounts to Twitch channels (``!steam-invite``);
* ``queries`` - all the SQL;
* ``cog`` - the component which glues everything together.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .cog import FriendsCog

if TYPE_CHECKING:
    from core import Dota2Bot


async def setup(bot: Dota2Bot) -> None:
    """Load the extension (steam.py entry point)."""
    await bot.add_cog(FriendsCog())
