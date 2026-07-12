"""
Standalone diagnostic: find every .username element on a list.am item page,
loaded with the admin's authenticated session, to identify a selector that
distinguishes the seller's name from the admin's nav-bar name.
Run:  cd /Users/alexchapkinyan/Desktop/listbot && python3 diag_username.py
"""
import asyncio
import json
import sys
import os
sys.path.insert(0, os.path.dirname(__file__))
import config
import database as _db
from playwright.async_api import async_playwright


LISTING_ID = "23318612"
URL = f"https://www.list.am/item/{LISTING_ID}"


async def main():
    stored_cookies = []
    stored_ua = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )

    # ── Init DB ───────────────────────────────────────────────────────────
    await _db.init_db()

    # ── Load admin session ────────────────────────────────────────────────
    sess = await _db.get_listam_session(config.ADMIN_CHAT_ID)
    if sess:
        stored_cookies = json.loads(sess.cookies_json)
        if sess.user_agent:
            stored_ua = sess.user_agent
        print(f"[OK] Loaded {len(stored_cookies)} cookies for admin")
    else:
        print("[FAIL] No admin session found in DB")
        return

    pw_cookies = []
    for c in stored_cookies:
        pw_c = {
            "name":   c.get("name", ""),
            "value":  c.get("value", ""),
            "domain": c.get("domain", ".list.am"),
            "path":   c.get("path", "/"),
        }
        if "httpOnly" in c:
            pw_c["httpOnly"] = c["httpOnly"]
        if "secure" in c:
            pw_c["secure"] = c["secure"]
        pw_cookies.append(pw_c)

    # ── Launch Playwright ──────────────────────────────────────────────────
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=[
            "--no-sandbox", "--disable-setuid-sandbox",
            "--disable-dev-shm-usage", "--disable-blink-features=AutomationControlled",
        ])
        context = await browser.new_context(
            user_agent=stored_ua,
            viewport={"width": 1280, "height": 800},
            locale="hy-AM",
            timezone_id="Asia/Yerevan",
        )
        await context.add_init_script(
            "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
            "window.chrome={runtime:{}};"
        )
        if pw_cookies:
            await context.add_cookies(pw_cookies)

        page = await context.new_page()
        await page.goto(URL, wait_until="domcontentloaded", timeout=35000)
        await asyncio.sleep(3)

        # ── Find ALL .username elements ────────────────────────────────────
        username_els = await page.query_selector_all(".username")
        print(f"\n{'='*70}")
        print(f"Found {len(username_els)} element(s) matching '.username'")
        print(f"{'='*70}")

        for idx, el in enumerate(username_els):
            outer = await el.evaluate("el => el.outerHTML")
            print(f"\n--- .username match #{idx+1} ---")
            # Try to determine if inside header/nav
            in_header = await el.evaluate("""
                el => {
                    let cur = el.parentElement;
                    let depth = 0;
                    while (cur && depth < 10) {
                        const tag = cur.tagName.toLowerCase();
                        if (tag === 'header' || tag === 'nav') return true;
                        depth++;
                        cur = cur.parentElement;
                    }
                    return false;
                }
            """)
            print(f"Inside <header>/<nav>: {in_header}")
            # Print first 1500 chars of outerHTML
            print(outer[:1500])
            print("--- end ---")

        # ── Find nearest distinctive ancestor of SELLER's .username ────────
        print(f"\n{'='*70}")
        print("Ancestor chain of the SELLER's .username (the one with 'Կարեն'):")
        print(f"{'='*70}")
        for el in username_els:
            text = await el.inner_text()
            if "Կարեն" in text:
                ancestors = await el.evaluate("""
                    el => {
                        const tags = [];
                        let cur = el.parentElement;
                        let depth = 0;
                        while (cur && depth < 15) {
                            const tag = cur.tagName.toLowerCase();
                            const cls = cur.className || '';
                            const id = cur.id || '';
                            tags.push({tag, class: cls, id});
                            if (id) break;  // id is uniquely identifying, stop
                            depth++;
                            cur = cur.parentElement;
                        }
                        return tags;
                    }
                """)
                for i, a in enumerate(ancestors):
                    print(f"  depth {i+1}: <{a['tag']}>  id={a['id']!r}  class={a['class']!r}")
                break
        else:
            print("  (seller .username not found on page)")

        # ── Also check for span.nmsp in header/nav area ────────────────────
        print(f"\n{'='*70}")
        print("All <span.nmsp> elements on the page:")
        print(f"{'='*70}")
        nmsp_els = await page.query_selector_all("span.nmsp")
        for idx, el in enumerate(nmsp_els):
            text = await el.inner_text()
            in_header = await el.evaluate("""
                el => {
                    let cur = el.parentElement;
                    let depth = 0;
                    while (cur && depth < 10) {
                        if (cur.tagName.toLowerCase() === 'header' || cur.tagName.toLowerCase() === 'nav') return true;
                        depth++;
                        cur = cur.parentElement;
                    }
                    return false;
                }
            """)
            outer = await el.evaluate("el => el.outerHTML")
            print(f"\n  span.nmsp #{idx+1}: text={text!r}  in_header={in_header}")
            print(f"  outerHTML: {outer[:600]}")

        await context.close()
        await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
