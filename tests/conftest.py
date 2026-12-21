"""Shared test fixtures."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime

import httpx
import pytest

from ha_spark.config import Settings
from ha_spark.ha.notices import NoticeKind, set_observer
from tests.authority_helpers import cleanup_authority


@pytest.fixture
def observed_notices() -> Iterator[list[NoticeKind]]:
    kinds: list[NoticeKind] = []

    def observe(kind: NoticeKind) -> None:
        kinds.append(kind)
        raise RuntimeError("capture_canary")  # A broken observer cannot interrupt a send.

    set_observer(observe)
    try:
        yield kinds
    finally:
        set_observer(None)


@pytest.fixture(autouse=True)
def _heartbeat_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    from ha_spark.api import server

    monkeypatch.setattr(server, "_heartbeat_now", lambda: datetime(2026, 10, 24, 12, tzinfo=UTC))


@pytest.fixture(autouse=True)
def _api_client_clocks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ha_spark.agent.api_clients.time_ns", lambda: 1_800_000_000_000_000_000)
    monkeypatch.setattr("ha_spark.agent.api_gate.monotonic", lambda: 1000.0)


@pytest.fixture(autouse=True)
def _unbind_authority():
    yield
    cleanup_authority()


@pytest.fixture(autouse=True)
def _forget_kraken_tokens():
    """The Kraken token is shared process-wide (#688); no test inherits another's."""
    from ha_spark.energy.octopus import forget_kraken_tokens

    forget_kraken_tokens()
    yield
    forget_kraken_tokens()


@pytest.fixture(autouse=True)
def _restore_logging_levels(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """``setup_logging()`` (directly or via ``cli.main``) sets process-wide logger levels;
    no test inherits another's (#1001)."""
    from ha_spark import logging as spark_logging

    monkeypatch.setattr(spark_logging, "_CONFIGURED", spark_logging._CONFIGURED)
    loggers = [logging.getLogger(name)
               for name in ("", "httpcore", "httpx", "websockets", "aiosqlite")]
    levels = [logger.level for logger in loggers]
    yield
    for logger, level in zip(loggers, levels, strict=True):
        logger.setLevel(level)


@pytest.fixture
async def octopus_client() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(timeout=Settings().ha_timeout) as client:
        yield client


@pytest.fixture(autouse=True)
def _ignore_dotenv(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep a developer's ``.env`` out of every ``Settings()`` built in tests (#212).

    pydantic-settings reads ``env_file`` at construction, so tests behave as in
    a fresh checkout with no ``.env``.
    """
    monkeypatch.setitem(Settings.model_config, "env_file", None)


@pytest.fixture(scope="module")
def legacy_solis_hub():
    """Run a module written against the pre-0.31 default hub `solis_control` (#567).

    0.31 defaults `solis_control_hub` to empty; these tests exercise the legacy
    overlay path, so they get its hub as the default rather than in every call.
    """
    field = Settings.model_fields["solis_control_hub"]
    default = field.default
    field.default = "solis_control"
    Settings.model_rebuild(force=True)
    yield
    field.default = default
    Settings.model_rebuild(force=True)
