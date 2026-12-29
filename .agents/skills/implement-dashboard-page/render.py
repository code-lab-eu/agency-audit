"""Render a dashboard template with sample values to a PNG file, at the size of the design.

Usage: uv run --extra dev python .agents/skills/implement-dashboard-page/render.py \
           <template> <sample.py> <output.png>

<sample.py> defines the dict ``context``, the values that the route passes to the
template. The PNG file is 1440 CSS pixels wide at a device scale factor of 2, like the
exports in docs/design/, and the signed-in user is the one of the design.
"""

import asyncio
import mimetypes
import runpy
import shutil
import sys
from types import SimpleNamespace
from urllib.parse import urlsplit

from playwright.async_api import Route, async_playwright

from agency_audit.web.app import STATIC_DIR
from agency_audit.web.templating import templates

ORIGIN = "http://dashboard.test"


async def main(template: str, sample: str, output: str) -> None:
    context = runpy.run_path(sample)["context"]
    templates.env.globals["signed_in_user"] = lambda request: SimpleNamespace(
        name="Pieter Frenssen"
    )
    html = templates.env.get_template(template).render(request=None, **context)

    async def serve(route: Route) -> None:
        path = urlsplit(route.request.url).path
        if path == "/":
            await route.fulfill(body=html, content_type="text/html")
        elif path.startswith("/static/"):
            file = STATIC_DIR / path.removeprefix("/static/")
            content_type = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
            await route.fulfill(body=file.read_bytes(), content_type=content_type)
        else:
            await route.fulfill(status=404)

    async with async_playwright() as p:
        # The installed Chromium, else the one of `playwright install chromium`.
        browser = await p.chromium.launch(executable_path=shutil.which("chromium"))
        page = await browser.new_page(
            viewport={"width": 1440, "height": 900}, device_scale_factor=2
        )
        await page.route(f"{ORIGIN}/**", serve)
        await page.goto(f"{ORIGIN}/", wait_until="networkidle")
        await page.evaluate("document.fonts.ready")
        await page.screenshot(path=output, full_page=True)
        await browser.close()


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:]))
