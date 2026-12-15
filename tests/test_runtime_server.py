"""Hub, recorded frames, the web app and the static export. No network.

Written by Roman Baranov.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from arb_radar.runtime import (
    MATRIX_PAIRS,
    FrameRecorder,
    Hub,
    cex_dex_basis,
    demo_frames_path,
    load_frames,
    play_frames,
)
from arb_radar.server import STATIC_DIR, create_app, export_demo


def dex_frame(chain: str = "base", block: int = 1) -> dict[str, Any]:
    pools = [{"dex": "Uniswap V3", "variant": "0.05%", "pool": "0xabc", "price": "2000.00",
              "dev_bps": "0", "fee_bps": "5", "depth_usd": "1000"}]
    return {"type": "dex", "chain": chain, "block": block, "usd_symbol": "USDC",
            "opportunities": [{"id": "x", "history": [1, 2, 3], "net_usd": "-0.1"}],
            "near": [{"id": "n", "hops": [{"dex": "d", "variant": "v", "pool": "0x1",
                                           "token_in": "A", "token_out": "B", "fee_bps": "5",
                                           "depth_usd": "9", "reserve_in": "1"}]}],
            "matrix": [{"pair": f"WETH/USDC{i}" if i else "WETH/USDC", "depth_usd": "1",
                        "pools": pools} for i in range(9)],
            "series": [1, 2, 3]}


def cex_frame() -> dict[str, Any]:
    return {"type": "cex", "cross": [{}] * 14, "triangles": [{}] * 8, "basis": [{}] * 6,
            "heatmap": {"big": 1}, "hist": [1], "health": {}, "stats": {},
            "mids": {"ETH/USD": {"kraken": "2010.00"}, "ETH/USDT": {"okx": "2000"},
                     "BTC/USD": {"kraken": "50000"}}}


def test_hub_keeps_latest_and_fans_out() -> None:
    async def run() -> None:
        hub = Hub()
        seen: list[str] = []
        hub.listen(lambda f: seen.append(Hub.key(f)))
        queue = hub.subscribe()
        hub.publish(cex_frame())
        hub.publish(dex_frame("base", 1))
        hub.publish(dex_frame("base", 2))
        assert seen == ["cex", "dex:base", "dex:base"]
        assert hub.latest["dex:base"]["block"] == 2
        assert queue.qsize() == 3
        hub.unsubscribe(queue)
        hub.publish(dex_frame("base", 3))
        assert queue.qsize() == 3

    asyncio.run(run())


def test_slow_reader_drops_old_frames_instead_of_blocking() -> None:
    async def run() -> None:
        hub = Hub()
        queue = hub.subscribe()
        for block in range(450):
            hub.publish(dex_frame("base", block))
        assert queue.full()
        last = None
        while not queue.empty():
            last = queue.get_nowait()
        assert last is not None and last["block"] == 449

    asyncio.run(run())


def test_cex_dex_basis_uses_matching_dollar_markets_only() -> None:
    rows = cex_dex_basis(dex_frame(), cex_frame())
    assert {(r["venue"], r["market"]) for r in rows} == {("kraken", "ETH/USD")}
    assert rows[0]["bps"] == "-49.75"  # 2000 on chain against 2010 on the exchange
    assert cex_dex_basis(dex_frame(), None) == []


def test_recorder_trims_frames(tmp_path: Path) -> None:
    rec = FrameRecorder()
    rec.add(dex_frame())
    rec.add(cex_frame())
    rec.add(cex_frame())  # too soon after the last exchange frame, skipped
    dex, cex = rec.frames
    assert "series" not in dex and "history" not in dex["opportunities"][0]
    assert len(dex["matrix"]) == MATRIX_PAIRS and "pool" not in dex["matrix"][0]["pools"][0]
    assert "reserve_in" not in dex["near"][0]["hops"][0]
    assert dex["near"][0]["hops"][0]["pool"] == "0x1"
    assert len(cex["cross"]) == 6 and "heatmap" not in cex and "mids" not in cex
    assert dex["t"] <= cex["t"]
    path = tmp_path / "frames.json.gz"
    rec.save(path)
    data = load_frames(path)
    assert data["chains"] == ["base"] and len(data["frames"]) == 2
    assert data["recorded_at"].endswith("+00:00")


def test_bundled_demo_frames_are_usable() -> None:
    data = load_frames()
    assert demo_frames_path().stat().st_size < 1_500_000
    assert len(data["chains"]) >= 2 and data["duration_s"] > 60
    times = [f["t"] for f in data["frames"]]
    assert times == sorted(times)
    dex = [f for f in data["frames"] if f["type"] == "dex"]
    assert {f["chain"] for f in dex} == set(data["chains"])
    for f in dex:
        for key in ("block", "gas", "opportunities", "near", "matrix", "graph", "stats", "rpc"):
            assert key in f
        for opp in f["opportunities"]:
            # Net is gross minus gas, to the cent fractions the frame carries.
            assert opp["hops"] and opp["curve"]
            assert float(opp["net_usd"]) <= float(opp["gross_usd"])
    assert any(f["type"] == "cex" for f in data["frames"])


def test_play_frames_publishes_everything_once() -> None:
    async def run() -> int:
        hub = Hub()
        count = 0

        def on_frame(_: dict[str, Any]) -> None:
            nonlocal count
            count += 1

        hub.listen(on_frame)
        await play_frames(hub, load_frames(), asyncio.Event(), speed=None, loop=False)
        assert hub.meta["mode"] == "demo"
        return count

    assert asyncio.run(run()) == len(load_frames()["frames"])


def test_app_serves_page_state_and_assets() -> None:
    hub = Hub()
    hub.meta.update({"mode": "demo"})
    hub.publish(dex_frame("base", 7))
    with TestClient(create_app(hub)) as client:
        page = client.get("/")
        assert page.status_code == 200 and "arb-radar" in page.text
        assert '<meta name="arb-radar-mode" content="live">' in page.text
        state = client.get("/api/state").json()
        assert state["meta"] == {"mode": "demo"}
        assert state["frames"][0]["block"] == 7
        for asset in ("app.js", "style.css"):
            assert client.get(f"/{asset}").status_code == 200
        assert client.get("/nope.txt").status_code == 404


LOCAL_REF = re.compile(r"""(?:src|href)=["']([^"']+)["']""")


def test_page_has_no_absolute_or_external_assets() -> None:
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    refs = LOCAL_REF.findall(html)
    assets = [r for r in refs if not r.startswith(("https://github.com/", "#", "data:"))]
    assert assets, "the page must load its script and styles"
    for ref in assets:
        assert not ref.startswith(("/", "http:", "https:", "//")), ref
        assert (STATIC_DIR / ref).is_file(), ref


def test_script_uses_relative_urls_only() -> None:
    js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    assert "EventSource('api/stream')" in js and "fetch('demo.json')" in js
    assert "fetch('/" not in js and "EventSource('/" not in js


def test_export_demo_writes_a_complete_static_site(tmp_path: Path) -> None:
    out = tmp_path / "site"
    info = export_demo(out)
    names = {p.name for p in out.iterdir()}
    assert {"index.html", "app.js", "style.css", "demo.json", ".nojekyll"} <= names
    html = (out / "index.html").read_text(encoding="utf-8")
    assert '<meta name="arb-radar-mode" content="static">' in html
    for ref in LOCAL_REF.findall(html):
        if ref.startswith(("https://github.com/", "#", "data:")):
            continue
        assert not ref.startswith(("/", "http", "//")), f"not relative: {ref}"
        assert (out / ref).is_file(), ref
    data = json.loads((out / "demo.json").read_text(encoding="utf-8"))
    assert data["frames"] and data["chains"] and data["recorded_at"]
    assert info["frames"] == len(data["frames"])
    assert info["bytes"] == sum(p.stat().st_size for p in out.iterdir())
    # The source page itself must stay in live mode.
    assert 'content="live"' in (STATIC_DIR / "index.html").read_text(encoding="utf-8")
