"""Drive the preview web app like a phone user (synthetic touch pointers) and screenshot each step.

    PYTHONPATH=. python tools/webapp_preview.py &          # fake exchange, DRY_RUN
    PYTHONPATH=. python tools/webapp_interact.py OUTDIR [chromium|firefox]

Checks: drag TP line -> confirm -> set_tpsl; ✕ on an order line -> cancel_order; pinch zoom; touch pan + Live button;
long-press crosshair; order ticket market + stop entry; symbol menu search; bar replay play/step/exit.
"""
import asyncio
import os
import sys

from playwright.async_api import async_playwright

URL = os.getenv("APP_URL", "http://127.0.0.1:8765/app?token=preview")

PTR = """([type, id, x, y]) => { const c = document.getElementById('chart'), r = c.getBoundingClientRect();
  c.dispatchEvent(new PointerEvent(type, {pointerId: id, pointerType: 'touch', isPrimary: id === 1, clientX: r.left + x, clientY: r.top + y, bubbles: true, cancelable: true})); }"""


async def main(out, engine):
    results = []

    def check(name, ok, extra=""):
        results.append((name, bool(ok), extra))
        print(("PASS " if ok else "FAIL ") + name, extra)

    async with async_playwright() as p:
        bt = getattr(p, engine)
        b = await (bt.launch(firefox_user_prefs={"network.proxy.type": 0}) if engine == "firefox" else bt.launch())
        kw = dict(viewport={"width": 412, "height": 915}, device_scale_factor=2.625, has_touch=True)
        if engine != "firefox":
            kw["is_mobile"] = True
        page = await (await b.new_context(**kw)).new_page()
        errs = []
        page.on("pageerror", lambda e: errs.append(str(e)))
        await page.route("https://telegram.org/**", lambda r: r.fulfill(body="", content_type="application/javascript"))
        await page.goto(URL, wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_function("() => S.candles.length > 100 && S.tl.length > 0 && S.tl.some(l => l.box)", timeout=20000)
        await page.wait_for_timeout(2500)   # overview + symbol info + first ticks settle the price scale
        ev = page.evaluate
        tap = lambda x, y: touch_drag(x, y, x, y, 1)

        async def touch_drag(x0, y0, x1, y1, steps=8, hold=0):
            await ev(PTR, ["pointerdown", 1, x0, y0])
            if hold:
                await page.wait_for_timeout(hold)
            for i in range(1, steps + 1):
                await ev(PTR, ["pointermove", 1, x0 + (x1 - x0) * i / steps, y0 + (y1 - y0) * i / steps])
            await ev(PTR, ["pointerup", 1, x1, y1])

        async def modal_text():
            await page.wait_for_selector("#modal:not(.hidden)", timeout=5000)
            return await ev("() => document.getElementById('mBody').innerText")

        async def confirm():
            await page.click("#mYes")
            await page.wait_for_timeout(1200)
            return await ev("() => document.getElementById('toast').innerText")

        # 1) drag the TP line 40px up
        tp = await ev("() => { const l = S.tl.find(x => x.kind === 'tp'); return {x: l.box.x + l.box.w / 2, y: l._y, p: l.p}; }")
        await touch_drag(tp["x"], tp["y"], tp["x"], tp["y"] - 40)
        t = await modal_text()
        await page.screenshot(path=f"{out}/{engine}-i01-drag-tp-confirm.png")
        check("drag TP opens confirm", "Take profit" in t, t.replace("\n", " ")[:90])
        toast = await confirm()
        check("set_tpsl sent (dry run)", "TP" in toast and ("DRY RUN" in toast or "sent" in toast), toast[:90])
        # 2) ✕ on the open order's tag
        o = await ev("() => { const l = S.tl.find(x => x.kind === 'ord'); return {x: l.xbox.x + 12, y: l.xbox.y + 12}; }")
        await tap(o["x"], o["y"])
        t = await modal_text()
        check("✕ on order asks to cancel", "Cancel" in t, t[:80])
        await page.screenshot(path=f"{out}/{engine}-i02-cancel-order.png")
        toast = await confirm()
        check("cancel_order sent", "Cancel order" in toast, toast[:90])
        # 3) tap the position tag -> action bar
        ps = await ev("() => { const l = S.tl.find(x => x.kind === 'pos'); return {x: l.box.x + 20, y: l.box.y + 11}; }")
        await tap(ps["x"], ps["y"])
        await page.wait_for_timeout(300)
        bar = await ev("() => !document.getElementById('tlBar').classList.contains('hidden') && document.getElementById('tlBar').innerText")
        await page.screenshot(path=f"{out}/{engine}-i03-position-selected.png")
        check("tap position line shows its actions", bar and "Close" in bar and "Reverse" in bar, str(bar)[:80])
        await ev("() => { S.tlSel = null; renderTlBar(); }")
        # 4) pinch zoom in (fingers apart) and out
        n0 = await ev("() => S.view.n")
        await ev(PTR, ["pointerdown", 1, 150, 300]); await ev(PTR, ["pointerdown", 2, 200, 300])
        for i in range(1, 9):
            await ev(PTR, ["pointermove", 1, 150 - i * 10, 300]); await ev(PTR, ["pointermove", 2, 200 + i * 10, 300])
        await ev(PTR, ["pointerup", 2, 280, 300]); await ev(PTR, ["pointerup", 1, 70, 300])
        n1 = await ev("() => S.view.n")
        check("pinch zoom in shows fewer bars", n1 < n0, f"{n0} -> {n1}")
        await page.screenshot(path=f"{out}/{engine}-i04-pinch.png")
        # 5) touch pan to the past, Live button brings it back
        await touch_drag(80, 260, 300, 260)
        await page.wait_for_timeout(200)
        panned = await ev("() => [S.view.end, !document.getElementById('liveBtn').classList.contains('hidden')]")
        check("touch pan moves back in time and shows Live", panned[0] is not None and panned[1], str(panned))
        await page.screenshot(path=f"{out}/{engine}-i05-panned.png")
        await page.click("#liveBtn")
        await page.wait_for_timeout(200)
        check("Live button returns to the last bar", await ev("() => S.view.end === null && S.view.right === 8"))
        await page.click("#goLast")
        # 6) long-press crosshair
        await ev(PTR, ["pointerdown", 1, 200, 250]); await page.wait_for_timeout(550)
        await ev(PTR, ["pointermove", 1, 150, 260]); await ev(PTR, ["pointermove", 1, 120, 270])
        hv = await ev("() => S.hover && S.hover.x")
        await page.screenshot(path=f"{out}/{engine}-i06-crosshair.png")
        await ev(PTR, ["pointerup", 1, 120, 270])
        check("long-press shows the crosshair and follows the finger", hv == 120, f"hover.x={hv}")
        # 7) order ticket: market 50 USDT
        await page.click("#buyBtn")
        await page.fill("#tkQty", "50")
        await page.fill("#tkSl", "")
        await page.wait_for_timeout(300)
        await page.screenshot(path=f"{out}/{engine}-i07-ticket.png")
        await page.click("#tkSubmit")
        t = await modal_text()
        check("ticket shows the order summary", "BUY / LONG" in t and "Margin" in t and "Notional" in t, t.replace("\n", " ")[:100])
        await page.screenshot(path=f"{out}/{engine}-i08-ticket-confirm.png")
        toast = await confirm()
        check("open_position sent", "Buy BTCUSDT Market" in toast, toast[:100])
        # 8) stop entry from the ticket
        await page.wait_for_timeout(800)
        await page.click("#sellBtn")
        await page.click("#tkKinds [data-k=STOP]")
        await ev("() => { document.getElementById('tkStop').value = Math.round(lastPrice() * 0.99); document.getElementById('tkQty').value = 20; renderTicket(); }")
        await page.click("#tkSubmit")
        await modal_text()
        toast = await confirm()
        check("stop entry armed", "Stop" in toast, toast[:100])
        await page.wait_for_timeout(1500)
        has_stop = await ev("() => S.tl.some(l => l.kind === 'stop')")
        check("stop entry drawn as a line", has_stop)
        await ev("() => closeSheets()")
        await page.wait_for_timeout(300)
        await page.screenshot(path=f"{out}/{engine}-i09-stop-line.png")
        # 9) TP/SL preview from the ticket: limit price line
        # 10) bar replay
        await ev("() => { S.view.n = 90; goLive(); }")
        await page.click("#replayBtn")
        await tap(150, 300)
        on = await ev("() => S.rp.on && S.rp.idx")
        await page.click("#rpSpeeds [data-s='10']")
        await page.click("#rpPlay")
        await page.wait_for_timeout(1600)
        idx = await ev("() => S.rp.idx")
        await page.screenshot(path=f"{out}/{engine}-i10-replay.png")
        check("replay starts at the tapped bar and plays at 10x", on and idx > on + 5, f"{on} -> {idx}")
        await page.click("#rpExit")
        check("replay exits to live", await ev("() => !S.rp.on && bars().length === S.candles.length"))
        # 11) symbol menu search
        await page.click("#symBtn")
        await page.fill("#symQ", "eth")
        await page.wait_for_timeout(200)
        await page.screenshot(path=f"{out}/{engine}-i11-symsearch.png")
        await page.press("#symQ", "Enter")
        await page.wait_for_timeout(1500)
        check("symbol switch from the menu", await ev("() => S.sym === 'ETHUSDT' && S.candles.length > 0"))
        await page.screenshot(path=f"{out}/{engine}-i12-eth.png")
        # 12) 1w timeframe
        await page.click("#tfs [data-tf='1w']")
        await page.wait_for_timeout(1500)
        check("1w timeframe loads", await ev("() => S.tf === '1w' && S.ms === 604800000 && S.candles.length > 0"))
        canvas = await ev("() => [document.getElementById('chart').width, document.getElementById('chart').height]")
        check("canvas has a real backing size", canvas[0] > 400 and canvas[1] > 400, str(canvas))
        # 13) the state that used to blank the chart: swipe to the newest bars, then pinch in to 15 bars
        await ev("() => { S.view.right = 40; S.view.n = 15; draw(); }")
        vis = await ev("() => { const v = visible(); return [v.e - v.s, isFinite(S.geo.hi) && isFinite(S.geo.lo)]; }")
        await page.screenshot(path=f"{out}/{engine}-i13-zoomed-right-edge.png")
        check("zoomed in at the right edge still shows candles", vis[0] > 0 and vis[1], str(vis))
        # 14) drawing tools still work: horizontal level by tap, trend line by drag, then 🔔 on the level
        await ev("() => { S.view.n = 90; S.view.right = 8; draw(); }")
        n0 = await ev("() => drawings().length")
        await page.click("#drawBtn"); await page.click("#rail [data-t=hline]")
        await tap(120, 200)
        await page.click("#rail [data-t=trend]")
        await touch_drag(60, 330, 220, 260)
        await page.wait_for_timeout(300)
        n1 = await ev("() => drawings().length")
        await page.click("#dwBar [data-dw=alert]")
        await page.wait_for_timeout(500)
        await page.screenshot(path=f"{out}/{engine}-i14-drawings.png")
        check("hline + trend line drawn, alert armed", n1 == n0 + 2 and await ev("() => drawings().some(d => d.alert)"), f"{n0} -> {n1}")
        check("no page errors", not errs, "; ".join(errs)[:200])
        await b.close()
    bad = [r for r in results if not r[1]]
    print(f"{len(results) - len(bad)}/{len(results)} passed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else ".", sys.argv[2] if len(sys.argv) > 2 else "chromium")))
