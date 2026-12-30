import asyncio
import random
import re
import time
from urllib.parse import urlparse, urlunparse

import httpx
from lxml import html as lxml_html
from playwright.async_api import Browser, Playwright, async_playwright

from backend.core.config import (
    DOMAIN_DELAY_MAX_SEC,
    DOMAIN_DELAY_MIN_SEC,
    REQUEST_TIMEOUT_SEC,
    USER_AGENT,
)

SPA_MARKERS = ("__NEXT_DATA__", 'id="root"', 'id="__next"', "id='root'", "id='__next'")


def has_spa_skeleton(html: str) -> bool:
    """檢查 HTML 是否包含常見 SPA 骨架特徵。"""
    return any(marker in html for marker in SPA_MARKERS)


class ArticleFetcher:
    """雙引擎抓取器：優先使用 httpx，必要時降級至 Playwright 單例。"""

    def __init__(self) -> None:
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._browser_lock = asyncio.Lock()
        self._domain_last_request: dict[str, float] = {}

    async def _respect_rate_limit(self, url: str) -> None:
        domain = urlparse(url).netloc
        now = time.monotonic()
        last = self._domain_last_request.get(domain, 0.0)
        target_delay = random.uniform(DOMAIN_DELAY_MIN_SEC, DOMAIN_DELAY_MAX_SEC)
        wait = target_delay - (now - last)
        if wait > 0:
            await asyncio.sleep(wait)
        self._domain_last_request[domain] = time.monotonic()

    async def _get_browser(self) -> Browser:
        async with self._browser_lock:
            if self._browser is None:
                self._playwright = await async_playwright().start()
                self._browser = await self._playwright.chromium.launch(headless=True)
            return self._browser

    async def fetch_with_httpx(self, url: str) -> tuple[int, str]:
        await self._respect_rate_limit(url)
        async with httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT},
            timeout=REQUEST_TIMEOUT_SEC,
            follow_redirects=True,
        ) as client:
            resp = await client.get(url)
            return resp.status_code, resp.text

    async def fetch_wp_pages_with_httpx(
        self, url: str, start_page: int = 1, end_page: int = 1
    ) -> tuple[list[str], int | None]:
        """針對標準 WordPress 分類頁，直接透過 httpx 抓取 /page/{n}/ 並解析總頁數。"""
        parsed = urlparse(url)
        base_path = re.sub(r"/page/\d+/?$", "", parsed.path).rstrip("/")
        pages_html: list[str] = []
        total_pages: int | None = None

        def _page_url(page_num: int) -> str:
            path = f"{base_path}/" if page_num <= 1 else f"{base_path}/page/{page_num}/"
            return urlunparse(parsed._replace(path=path, fragment=""))

        def _parse_total_pages(raw_html: str) -> int | None:
            try:
                doc = lxml_html.fromstring(raw_html)
                nums: list[int] = []
                for el in doc.xpath("//*[contains(@class, 'page-numbers')]"):
                    txt = (el.text_content() or "").strip().replace(",", "")
                    if txt.isdigit():
                        nums.append(int(txt))
                return max(nums) if nums else None
            except Exception:
                return None

        # 先抓取 start_page 以取得 HTML 與 total_pages
        first_url = _page_url(start_page)
        code, first_html = await self.fetch_with_httpx(first_url)
        if code != 200 or not first_html:
            return [], None

        total_pages = _parse_total_pages(first_html)
        if total_pages is not None and start_page > total_pages:
            return [], total_pages

        pages_html.append(first_html)
        actual_end = min(end_page, total_pages) if total_pages is not None else end_page

        for page_num in range(start_page + 1, actual_end + 1):
            code, html = await self.fetch_with_httpx(_page_url(page_num))
            if code != 200 or not html:
                break
            pages_html.append(html)
            if total_pages is None:
                total_pages = _parse_total_pages(html)

        return pages_html, total_pages

    async def fetch_with_playwright(self, url: str) -> str:
        await self._respect_rate_limit(url)
        browser = await self._get_browser()
        page = await browser.new_page(user_agent=USER_AGENT)
        try:
            await page.goto(url, wait_until="networkidle", timeout=30000)
            return await page.content()
        finally:
            await page.close()

    async def fetch_pages_with_playwright(
        self, url: str, start_page: int = 1, end_page: int = 1
    ) -> tuple[list[str], int | None]:
        """使用 Playwright 抓取列表頁，並嘗試點擊「下一頁」收集指定頁數區間的 HTML 與總頁數。"""
        await self._respect_rate_limit(url)
        browser = await self._get_browser()
        page = await browser.new_page(user_agent=USER_AGENT)
        pages_html: list[str] = []
        total_pages: int | None = None
        next_selectors = (
            "#lblNext",
            "a.next.page-numbers",
            "a.nav-next",
            ".nav-previous a",
            'a[rel="next"]',
            "li.next a",
            'a:has-text("下一頁")',
            'a:has-text("後一頁")',
            'button:has-text("下一頁")',
            'a:has-text("Next")',
            '.pagination a:has-text("›")',
            '.pagination a:has-text(">")',
        )
        try:
            await page.goto(url, wait_until="networkidle", timeout=30000)
            total_loc = page.locator("#lblTotalPage").first
            if await total_loc.count() > 0:
                total_text = (await total_loc.inner_text()).strip()
                if total_text.isdigit():
                    total_pages = int(total_text)
                    end_page = min(end_page, total_pages)

            prev_html = await page.content()
            if start_page <= 1:
                pages_html.append(prev_html)

            for current_page in range(2, end_page + 1):
                clicked = False
                for selector in next_selectors:
                    loc = page.locator(selector).first
                    if await loc.count() > 0 and await loc.is_visible():
                        await loc.click()
                        current_loc = page.locator("#lblCurrent").first
                        if await current_loc.count() > 0:
                            try:
                                await page.wait_for_function(
                                    f"document.querySelector('#lblCurrent')?.textContent?.trim() === '{current_page}'",
                                    timeout=8000,
                                )
                            except Exception:
                                await asyncio.sleep(1.5)
                        else:
                            try:
                                await page.wait_for_load_state("networkidle", timeout=8000)
                            except Exception:
                                await asyncio.sleep(1.5)
                        clicked = True
                        break
                if not clicked:
                    break

                current_html = await page.content()
                if current_html == prev_html:
                    break
                if current_page >= start_page:
                    pages_html.append(current_html)
                prev_html = current_html
                await asyncio.sleep(random.uniform(1.5, 3.0))

            return pages_html, total_pages
        finally:
            await page.close()

    async def close(self) -> None:
        if self._browser is not None:
            await self._browser.close()
            self._browser = None
        if self._playwright is not None:
            await self._playwright.stop()
            self._playwright = None
