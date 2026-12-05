"""Log card on the dashboard: the newest log lines from memory."""
import logging

import pytest

from app import log_buffer


def test_buffer_keeps_the_newest_lines_and_filters_by_level():
    buf = log_buffer.LogBuffer(maxlen=3)
    buf.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    log = logging.getLogger("test.logbuf")
    log.addHandler(buf)
    try:
        for i in range(4):
            log.warning("w%d", i)
        log.error("boom")
    finally:
        log.removeHandler(buf)
    assert [t for _, t in buf.tail()] == ["WARNING w2", "WARNING w3", "ERROR boom"]
    assert [t for _, t in buf.tail(logging.ERROR)] == ["ERROR boom"]


@pytest.mark.asyncio
async def test_log_fragment_newest_first_escaped_and_filtered(async_client):
    assert log_buffer.buffer in logging.getLogger().handlers
    log = logging.getLogger("test.logcard")
    log.warning("first <b>")
    log.error("second")
    resp = await async_client.get("/dashboard/log")
    assert resp.status_code == 200
    html = resp.text
    assert html.index("second") < html.index("first")          # newest first
    assert "first &lt;b&gt;" in html and 'class="log-error"' in html
    resp = await async_client.get("/dashboard/log?level=error")
    assert "second" in resp.text and "first &lt;b&gt;" not in resp.text


@pytest.mark.asyncio
async def test_dashboard_has_the_collapsed_log_card(async_client):
    html = (await async_client.get("/")).text
    assert '<details id="log-card"' in html and '<details id="log-card" class="card mt-4" open' not in html
