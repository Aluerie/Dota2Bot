# Copyright (C) 2020-present, Irene Adler 💜 (@Aluerie).
# Licensed under MPL-2.0, see the LICENSE file for details.
"""Config."""

from __future__ import annotations

from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

__all__ = ("env",)


class EnvConfig(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_ignore_empty=True,
        extra="ignore",
    )


class Env(EnvConfig):
    PROJECT_NAME: str
    DATABASE_URL: str  # on the VPS, the systemd unit sets it, overriding .env
    STEAM_IRENESTEST_USERNAME: str
    STEAM_IRENESTEST_PASSWORD: str
    STEAM_IRENESBOT_USERNAME: str
    STEAM_IRENESBOT_PASSWORD: str
    STEAM_API_KEY: str
    WEBHOOK_ERRORS: str
    WEBHOOK_NOTIFICATIONS: str
    WEBHOOK_SPAM: str
    LOCAL_API_KEY: str
    HEALTHCHECK_URL: str = ""
    # loguru level names
    LOG_LEVEL: Literal["TRACE", "DEBUG", "INFO", "SUCCESS", "WARNING", "ERROR", "CRITICAL"] = "INFO"


env = Env()
