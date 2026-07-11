"""
Consolidated debugging utilities for Listbot listing scraping and gallery verification.
"""
import asyncio
import logging
from playwright.async_api import async_playwright
from bs4 import BeautifulSoup
from curl_cffi.requests import AsyncSession

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("debug_utils")

async def verify_gallery_selector(listing_id: str = "23415760"):
    """Verify the gallery image selector on the live list.am listing page."""
    url = f"https://www.list.am/item/{listing_id}"
    logger.info("Verifying gallery selector for: %s", url)
    
    # 1. BeautifulSoup (Static HTML) check
    try:
        async with AsyncSession(impersonate="chrome124") as session:
            resp = await session.get(url, timeout=20)
            if resp.status_code == 200:
                soup = BeautifulSoup(resp.text, "lxml")
                imgs = soup.select('div.vit div.po89 div.p img')
                logger.info("[BS4] Selector 'div.vit div.po89 div.p img' found %d images", len(imgs))
                for i, img in enumerate(imgs[:3]):
                    src = img.get("src") or img.get("data-src") or ""
                    logger.info("  [%d] src: %s", i, src)
            else:
                logger.warning("[BS4] HTTP error: %d", resp.status_code)
    except Exception as e:
        logger.error("[BS4] Failed to scrape: %s", e)

    # 2. Playwright (Rendered DOM) check
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            page = await browser.new_page()
            await page.goto(url, wait_until="domcontentloaded")
            await page.wait_for_timeout(2000)
            imgs = await page.query_selector_all("div.vit div.po89 div.p img")
            logger.info("[Playwright] Selector 'div.vit div.po89 div.p img' found %d images", len(imgs))
            for i, img in enumerate(imgs[:3]):
                src = await img.get_attribute("src") or ""
                logger.info("  [%d] src: %s", i, src)
            await browser.close()
    except Exception as e:
        logger.error("[Playwright] Failed to scrape: %s", e)

if __name__ == "__main__":
    asyncio.run(verify_gallery_selector())
