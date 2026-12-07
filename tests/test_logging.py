"""Library traces that can carry credentials or personal data stay off."""

import logging

import aiosqlite
import httpx
import respx

from ha_spark.logging import setup_logging


def test_debug_keeps_frame_and_wire_traces_off():
    root = logging.getLogger().level
    try:
        setup_logging("DEBUG")
        assert logging.getLogger("websockets").getEffectiveLevel() == logging.INFO
        assert not logging.getLogger("websockets.client").isEnabledFor(logging.DEBUG)
        assert logging.getLogger("httpcore").getEffectiveLevel() == logging.INFO
    finally:
        logging.getLogger().setLevel(root)


async def test_debug_logs_no_sql_parameters(caplog):
    sentinel = "sql-bound-parameter-canary"
    # Start with aiosqlite inheriting DEBUG so setup has to apply the pin.
    caplog.set_level(logging.NOTSET, logger="aiosqlite")
    # basicConfig is a no-op under pytest's handlers: set DEBUG explicitly.
    caplog.set_level(logging.DEBUG)
    setup_logging("DEBUG")
    async with aiosqlite.connect(":memory:") as db, db.execute("SELECT ?", (sentinel,)) as cur:
        assert await cur.fetchone() == (sentinel,)
    assert all(
        sentinel not in record.getMessage() and sentinel not in repr(record.args)
        for record in caplog.records
    )
    assert logging.getLogger("aiosqlite").getEffectiveLevel() >= logging.INFO


async def test_info_logs_no_request_url(caplog):
    # httpx logs every request URL at INFO; some carry an account number or
    # home coordinates (#493).
    root = logging.getLogger().level
    try:
        setup_logging("INFO")
        # basicConfig is a no-op under pytest's handlers: set INFO explicitly.
        caplog.set_level(logging.INFO)
        with respx.mock:
            respx.get("https://api.example/v1/accounts/A-CANARY01/").respond(200, json={})
            async with httpx.AsyncClient() as client:
                await client.get("https://api.example/v1/accounts/A-CANARY01/")
        assert not [r for r in caplog.records if r.name.startswith("httpx")]
        assert "A-CANARY01" not in caplog.text
    finally:
        logging.getLogger().setLevel(root)
