"""04.85 fixed service; immutable WaterCrawl MIT source, Chromium only.

Ported from WaterCrawl/playwright@a653e8c0ed313352a7584a00bef96290d9f8787d
services.py:PlaywrightService (with changes). Revision is an OCI provenance label;
source bytes are pinned by official image sha256:a7047db077376ef0c3254c3bc524d74ee06b5df6a388d17e1790b96ec687926c,
services.py sha256:7ad682c830e1c71eb4fa54f9f00a5e8ddf64f67b06a00d0858adca838428e904.
No backend, HTTP listener, model scripts or browser actions are exposed.
"""


class PlaywrightService:
    def __init__(self, playwright):
        self.playwright = playwright
        self.browser = None

    @classmethod
    async def create(cls):
        from playwright.async_api import async_playwright
        playwright = await async_playwright().start()
        return cls(playwright=playwright)

    async def start_browser(self):
        self.browser = await self.playwright.chromium.launch(headless=True)
        return self

    async def stop(self):
        try:
            if self.browser:
                await self.browser.close()
                self.browser = None
        finally:
            await self.playwright.stop()

    async def new_context(self, **kwargs):
        return await self.browser.new_context(**kwargs)
