# Copyright (C) 2020-present, Irene Adler 💜 (@Aluerie).
# Licensed under MPL-2.0, see the LICENSE file for details.
"""Tests for the name matching of the DM commands."""

from __future__ import annotations

from ext.dm import resolve_name

NAMES = {"saga_hntrx": [131511926, 387964908], "slayer": [387964908], "maezzinho": [123800646], "nyorion": [236004403]}


class TestResolveName:
    def test_exact_ignores_case(self) -> None:
        assert resolve_name("SAGA_HNTRX", NAMES) == ("saga_hntrx", [])

    def test_only_name_containing_the_query(self) -> None:
        assert resolve_name("saga", NAMES) == ("saga_hntrx", [])

    def test_several_containing_names_are_suggested(self) -> None:
        name, suggestions = resolve_name("r", NAMES)
        assert name is None
        assert len(suggestions) == 3

    def test_typo_is_suggested(self) -> None:
        assert resolve_name("maezinho", NAMES) == (None, ["maezzinho"])

    def test_nothing_alike(self) -> None:
        assert resolve_name("qwerty", NAMES) == (None, [])
