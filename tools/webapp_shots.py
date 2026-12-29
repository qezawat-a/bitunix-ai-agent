"""Headless mobile screenshots of the preview web app (tools/webapp_preview.py must be running).

    PYTHONPATH=. python tools/webapp_shots.py [outdir] [chromium|firefox] [scenario...]
"""
import asyncio
import sys

from playwright.async_api import async_playwright

import os
URL = os.getenv("APP_URL", "http://127.0.0.1:8765/app?token=preview")


async def main(out, engine, scen):
    async with async_playwright() as p:
        bt = getattr(p, engine)
        b = await (bt.launch(firefox_user_prefs={"network.proxy.type": 0}) if engine == "firefox" else bt.launch())
        kw = dict(viewport={"width": 412, "height": 915}, device_scale_factor=2.625, has_touch=True)
        if engine != "firefox":
            kw["is_mobile"] = True
        ctx = await b.new_context(**kw)
        page = await ctx.new_page()
        errs = []
        page.on("pageerror", lambda e: errs.append(str(e)))
        page.on("console", lambda m: m.type == "error" and errs.append(m.text))
        await page.route("https://telegram.org/**", lambda r: r.fulfill(body="", content_type="application/javascript"))
        await page.goto(URL, wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(2500)
        await page.screenshot(path=f"{out}/{engine}-01-chart.png")
        info = await page.evaluate("() => { const c = document.getElementById('chart'); const r = c.getBoundingClientRect();"
                                   " return {w: c.width, h: c.height, cw: r.width, ch: r.height, n: (window.S && S.candles.length)} }")
        print(engine, "canvas", info)
        for name, js in scen:
            await page.evaluate(js)
            await page.wait_for_timeout(900)
            await page.screenshot(path=f"{out}/{engine}-{name}.png", full_page=name.endswith("full"))
        print("errors:", errs)
        await b.close()


SCEN = {
    "02-symmenu": "document.getElementById('symBtn').click()",
    "03-ticket": "document.getElementById('symMenu').classList.add('hidden'); document.getElementById('buyBtn').click()",
    "04-indmenu": "closeSheets(); document.getElementById('indBtn').click()",
    "05-book": "closeSheets(); document.getElementById('bookBtn').click()",
    "06-tabs-full": "closeSheets(); document.getElementById('book').classList.remove('show'); document.querySelector('[data-tab=pos]').click()",
    "07-replay": "startReplay(S.candles.length-120); replayStep(); replayStep()",
    "08-orders-full": "exitReplay(); document.querySelector('[data-tab=ord]').click()",
    "09-fills-full": "document.querySelector('[data-tab=fills]').click()",
    "10-alerts-full": "document.querySelector('[data-tab=alerts]').click()",
}

if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else "."
    eng = sys.argv[2] if len(sys.argv) > 2 else "chromium"
    names = sys.argv[3:] if len(sys.argv) > 3 else []
    asyncio.run(main(out, eng, [(n, SCEN[n]) for n in names]))
