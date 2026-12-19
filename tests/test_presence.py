# Copyright (C) 2020-present, Irene Adler 💜 (@Aluerie).
# Licensed under MPL-2.0, see the LICENSE file for details.
"""Tests for Rich Presence parsing."""

from __future__ import annotations

from ext.friends.presence import RichPresence, Status


class TestRichPresence:
    def test_offline(self) -> None:
        assert RichPresence.from_steam(None).status == Status.RichPresenceNone

    def test_missing_status(self) -> None:
        assert RichPresence.from_steam({"something": "else"}).status == Status.NoStatus

    def test_known_status(self) -> None:
        assert RichPresence.from_steam({"status": "#DOTA_RP_INIT"}).status == Status.MainMenu

    def test_display_name(self) -> None:
        assert Status.Playing.display_name == "Playing"

    def test_unknown_status_is_shown_as_is(self) -> None:
        assert RichPresence.from_steam({"status": "#DOTA_RP_SOMETHING_NEW"}).display_name == "#DOTA_RP_SOMETHING_NEW"

    def test_party_ids(self) -> None:
        # account id 123456 and 654321 as Steam ID64
        id64_one = 76561197960265728 + 123456
        id64_two = 76561197960265728 + 654321
        raw = {
            "party": f"members {{ steam_id: {id64_one} }} ",
            "party2": f"members {{ steam_id: {id64_two} }}",
        }
        assert RichPresence.from_steam(raw).party_ids == [123456, 654321]

    def test_lobby_id(self) -> None:
        assert RichPresence.from_steam({"WatchableGameID": "30157856343565042"}).lobby_id == 30157856343565042

    def test_no_lobby_id(self) -> None:
        for raw in (None, {"status": "#DOTA_RP_INIT"}, {"WatchableGameID": "0"}, {"WatchableGameID": "garbage"}):
            assert RichPresence.from_steam(raw).lobby_id is None

    def test_no_party(self) -> None:
        assert RichPresence.from_steam({"status": "#DOTA_RP_INIT"}).party_ids == []
