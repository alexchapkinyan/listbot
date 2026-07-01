"""Diagnostic script — run inside the container to inspect list.am HTML."""
import asyncio
import re
from curl_cffi.requests import AsyncSession
from bs4 import BeautifulSoup


async def main():
    async with AsyncSession(impersonate="chrome124") as s:
        r = await s.get("https://www.list.am/category/54", timeout=30)
        html = r.text
        print(f"STATUS: {r.status_code} | SIZE: {len(html)} chars")

        # ── Where does 'challenge-platform' appear? ──────────────────
        idx = html.lower().find("challenge-platform")
        if idx >= 0:
            snippet = html[max(0, idx-150):idx+150]
            print(f"\n[challenge-platform context]\n{repr(snippet)}\n")

        soup = BeautifulSoup(html, "lxml")

        # ── Try every plausible selector ─────────────────────────────
        selectors = [
            "div.gl a",
            "div.dl a",
            "a.a",
            ".gl a",
            ".list a",
            "div.co a",
            "ul.list li a",
        ]
        print("=== Selector results ===")
        for sel in selectors:
            found = soup.select(sel)
            print(f"  {sel!r:25} -> {len(found)}")

        # Catch-all: any anchor with /item/ in href
        item_links = soup.find_all("a", href=re.compile(r"/item/\d+"))
        print(f"  {'a[href*/item/]'!r:25} -> {len(item_links)}")

        # ── Print first card in detail ────────────────────────────────
        if item_links:
            first = item_links[0]
            print(f"\n=== First /item/ anchor ===")
            print(str(first)[:1200])
        else:
            # Try to understand the listing container structure
            print("\n=== No /item/ links found. Checking page body structure ===")
            body = soup.find("body")
            if body:
                # Get all divs with a class
                divs = body.find_all("div", class_=True)[:30]
                for d in divs:
                    print(f"  <div class={d.get('class')}> children={len(d.find_all(recursive=False))}")


asyncio.run(main())
