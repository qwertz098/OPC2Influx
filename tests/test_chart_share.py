"""Share menu of the Live Chart and History: image copy / download, History view link."""
import pytest


@pytest.mark.asyncio
async def test_both_charts_have_the_share_menu(async_client):
    live = (await async_client.get("/chart")).text
    hist = (await async_client.get("/chart/history")).text
    for page in (live, hist):
        assert 'class="share-menu"' in page and "chart_share.js" in page and "function shareSpec()" in page
        assert "shareImage('png', 'copy')" in page and "shareImage('svg', 'download')" in page
    assert "shareViewLink(this)" in hist and "share-fixed" in hist and "takeSharedView().then(restoreState)" in hist
    assert "shareViewLink" not in live                    # the live buffer cannot be shared as a link


@pytest.mark.asyncio
async def test_share_script_is_served(async_client):
    js = (await async_client.get("/static/js/chart_share.js")).text
    for name in ("chartSnapshotSvg", "renderToSVGString", "encodeView", "decodeView", "isSecureContext"):
        assert name in js
