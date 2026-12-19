# Copyright (C) 2020-present, Irene Adler 💜 (@Aluerie).
# Licensed under MPL-2.0, see the LICENSE file for details.
"""Tests for the GC watchdog's decisions."""

from __future__ import annotations

from ext.health import GC_DEAD_SECONDS, STEAM_DEAD_SECONDS, GCWatchdog


class Clock:
    def __init__(self) -> None:
        self.now: float = 0.0

    def __call__(self) -> float:
        return self.now


class TestGCWatchdog:
    def test_healthy_never_restarts(self) -> None:
        clock = Clock()
        watchdog = GCWatchdog(clock)
        clock.now = STEAM_DEAD_SECONDS * 10
        assert watchdog.check(steam_ready=True, gc_ready=True) is None

    def test_gc_gone_too_long_while_steam_is_up(self) -> None:
        clock = Clock()
        watchdog = GCWatchdog(clock)
        assert watchdog.check(steam_ready=True, gc_ready=False) is None
        clock.now = GC_DEAD_SECONDS - 1
        assert watchdog.check(steam_ready=True, gc_ready=False) is None
        clock.now = GC_DEAD_SECONDS
        reason = watchdog.check(steam_ready=True, gc_ready=False)
        assert reason is not None
        assert "Game Coordinator" in reason

    def test_gc_coming_back_resets_the_clock(self) -> None:
        clock = Clock()
        watchdog = GCWatchdog(clock)
        watchdog.check(steam_ready=True, gc_ready=False)
        clock.now = GC_DEAD_SECONDS - 1
        assert watchdog.check(steam_ready=True, gc_ready=True) is None
        clock.now = GC_DEAD_SECONDS + 1
        assert watchdog.check(steam_ready=True, gc_ready=False) is None  # gone again only just now

    def test_steam_outage_does_not_count_for_the_gc(self) -> None:
        clock = Clock()
        watchdog = GCWatchdog(clock)
        watchdog.check(steam_ready=True, gc_ready=False)
        clock.now = GC_DEAD_SECONDS / 2
        assert watchdog.check(steam_ready=False, gc_ready=False) is None  # e.g. Tuesday maintenance
        clock.now = GC_DEAD_SECONDS * 2
        assert watchdog.check(steam_ready=True, gc_ready=False) is None  # Steam is back, the GC gets its time
        clock.now = GC_DEAD_SECONDS * 3
        assert watchdog.check(steam_ready=True, gc_ready=False) is not None

    def test_steam_gone_too_long(self) -> None:
        clock = Clock()
        watchdog = GCWatchdog(clock)  # starts disconnected: logging in
        clock.now = STEAM_DEAD_SECONDS - 1
        assert watchdog.check(steam_ready=False, gc_ready=False) is None
        clock.now = STEAM_DEAD_SECONDS
        reason = watchdog.check(steam_ready=False, gc_ready=False)
        assert reason is not None
        assert "Steam" in reason
