"""
auth.py — List.am authentication via FlareSolverr with Captcha Relay.

Provides:
  login_to_listam(phone, password, proxy, captcha_code, state_data) -> dict | None
  is_session_expired(html) -> bool
"""
import asyncio
import json
import logging
import os
import random
import re
from urllib.parse import quote_plus

import aiohttp
from bs4 import BeautifulSoup

import config

logger = logging.getLogger(__name__)

# Updated live login endpoint
_LOGIN_URL  = "https://www.list.am/login?next=%2Fmy"
_DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Safari/537.36"
)


def is_session_expired(html: str) -> bool:
    """
    Returns True when a response looks like the List.am login page or has the login form / verification token,
    indicating that we are not logged in or the session has expired/failed.
    """
    if not html:
        return True
    
    # 1. Look for unique login indicators in HTML
    low = html.lower()
    
    # If links to "/my" or logout endpoints exist, we are logged in (session NOT expired)
    logged_in_indicators = [
        'href="/my"', "href='/my'",
        '/my/', '/user/logout', '/logout',
        'my profile', 'իմ էջը', 'мой профиль',
        'ելք', 'выход'
    ]
    if any(ind in low for ind in logged_in_indicators):
        return False
        
    # If the login form or verification token is present, it's the login page
    if 'id="login-form"' in html or "id='login-form'" in html or 'name="timestamp"' in html or 'phone_number_or_email' in html:
        return True
        
    # Check for login form actions aligning with the /login pattern
    if '/login' in low or '/user/login' in low:
        return True
        
    # Check password field presence
    if 'type="password"' in low and ('name="password"' in low or 'id="password"' in low):
        return True

    return True  # default to expired/not-logged-in


def extract_captcha_image(html: str) -> str | None:
    """
    Search for a captcha image on the page.
    1. Explicitly looks for the <img> tag inside the login form.
    2. If found, makes sure we construct the ABSOLUTE URL.
    3. If the image link is missing or broken, logs all <img> tags in the form.
    """
    if not html:
        return None

    try:
        soup = BeautifulSoup(html, "html.parser")
        # Explicitly look for the login form
        form = soup.find("form")
        if not form:
            form = soup.find("form", attrs={"data-testid": "auth-login-form"})
        if not form:
            form = soup.find("form", {"name": "form0"})

        if form:
            form_imgs = form.find_all("img")
            
            # Explicitly log all <img> tags found in the form for diagnostics
            logger.info("[Auth] Form images found: %s", [str(img) for img in form_imgs])

            for img in form_imgs:
                src = img.get("src", "")
                # Match "captcha", "/img/", "token=", etc.
                if src and any(x in src.lower() for x in ["captcha", "/img/", "token="]):
                    if src.startswith("//"):
                        return "https:" + src
                    elif src.startswith("/"):
                        return "https://www.list.am" + src
                    elif not src.startswith("http"):
                        return "https://www.list.am/" + src
                    return src
            
            # Fallback if no matching pattern but an img exists in form
            if form_imgs:
                src = form_imgs[0].get("src", "")
                if src:
                    if src.startswith("//"):
                        return "https:" + src
                    elif src.startswith("/"):
                        return "https://www.list.am" + src
                    elif not src.startswith("http"):
                        return "https://www.list.am/" + src
                    return src
        else:
            logger.warning("[Auth] No form tag found during captcha image extraction.")
    except Exception as e:
        logger.warning("[Auth] BeautifulSoup captcha extraction failed: %s", e)

    # General page level fallback
    try:
        soup = BeautifulSoup(html, "html.parser")
        for img in soup.find_all("img"):
            src = img.get("src", "")
            if src and any(x in src.lower() for x in ["captcha", "/img/", "token="]):
                if src.startswith("//"):
                    return "https:" + src
                elif src.startswith("/"):
                    return "https://www.list.am" + src
                return src
    except Exception:
        pass

    # Substring / regex fallbacks
    low = html.lower()
    if 'name="captcha' in low or 'id="captcha' in low or 'captcha' in low:
        match = re.search(r'["\'](/img/[^"\']*)["\']', html, re.IGNORECASE)
        if match:
            return "https://www.list.am" + match.group(1)
        match = re.search(r'["\'](/captcha[^"\']*)["\']', html, re.IGNORECASE)
        if match:
            return "https://www.list.am" + match.group(1)

    return None


def is_session_valid(cookies: list) -> bool:
    """
    Return True only when the stored cookie list contains BOTH:
      - 'u'            — the List.am authenticated session token.
      - 'cf_clearance' — Cloudflare challenge-cleared token.

    If either cookie is absent the bot MUST trigger re-authentication before
    scraping; requests will be blocked or return the login page otherwise.
    """
    if not cookies:
        return False
    names = {c.get("name", "") for c in cookies}
    has_u            = "u" in names
    has_cf_clearance = "cf_clearance" in names
    if not has_u:
        logger.warning("[Auth] Session invalid — 'u' cookie missing.")
    if not has_cf_clearance:
        logger.warning("[Auth] Session invalid — 'cf_clearance' cookie missing.")
    return has_u and has_cf_clearance


def captcha_exists(html: str) -> bool:
    """
    Check if a captcha input field is present in the HTML by looking for id='captchaContainer'.
    """
    if not html:
        return False
    try:
        soup = BeautifulSoup(html, "html.parser")
        return bool(soup.find(id="captchaContainer"))
    except Exception:
        pass
    return False


def check_captcha_presence(html: str) -> dict | None:
    """
    Checks if a login form/page contains a captcha image and extracts the url and verification token.
    1. Never uses global search for img tags.
    2. Only targets the img tag located inside the div with id="captchaContainer" and class="captchaImg".
       Selector to use: soup.select_one('#captchaContainer .captchaImg img').
    3. Verifies that the src path contains /img/?pp=2&. If not, ignores it.
    4. Extracts verification_numberetoken from name="verification_numberetoken"
       and timestamp from id="idTimestamp".
    5. Returns None if any of these are missing, which triggers a page refresh/re-GET.
    """
    if not html:
        return None
    try:
        soup = BeautifulSoup(html, "html.parser")
        
        # Logical Workflow
        if soup.find(id='captchaContainer'):
            img_el = soup.select_one('#captchaContainer .captchaImg img')
            captcha_url = None
            if img_el:
                src = img_el.get("src", "")
                # Pattern check
                if "/img/?pp=2&" in src:
                    if src.startswith("//"):
                        captcha_url = "https:" + src
                    elif src.startswith("/"):
                        captcha_url = "https://www.list.am" + src
                    elif not src.startswith("http"):
                        captcha_url = "https://www.list.am/" + src
                    else:
                        captcha_url = src
                else:
                    logger.warning("[Auth] Captcha image src %r does not match pattern /img/?pp=2&. Ignoring.", src)
            
            if not captcha_url:
                logger.warning("[Auth] Captcha container present but image missing.")
                return None
                
            # Extract verification_numberetoken
            token_el = soup.find("input", {"name": "verification_numberetoken"})
            captcha_token = token_el.get("value", "") if token_el else ""
            
            # Extract timestamp
            ts_el = soup.find("input", {"id": "idTimestamp"})
            timestamp = ts_el.get("value", "") if ts_el else ""
            
            if not captcha_token or not timestamp:
                logger.warning("[Auth] Invalid form state. verification_numberetoken=%r, timestamp=%r. Requesting refresh.", captcha_token, timestamp)
                return None
                
            logger.info("[Auth] Strictly targeted captcha OK. Image: %s, token: %s, timestamp: %s", captcha_url, captcha_token, timestamp)
            return {
                "captcha_url": captcha_url,
                "captcha_token": captcha_token,
                "timestamp": timestamp
            }
        else:
            return None
    except Exception as e:
        logger.warning("[Auth] check_captcha_presence failed: %s", e)
        
    return None


def extract_captcha_input_name(html: str) -> str:
    """
    Find the name of the captcha input field. Defaults to 'Captcha'.
    """
    if not html:
        return "Captcha"
    try:
        soup = BeautifulSoup(html, "lxml")
        
        # Look for text inputs near captcha or with captcha in name/id
        inputs = soup.find_all("input")
        for inp in inputs:
            name = inp.get("name", "")
            inp_id = inp.get("id", "")
            if "captcha" in name.lower() or "captcha" in inp_id.lower():
                return name
                
        # As a fallback, look for an input that comes after a captcha image
        for img in soup.find_all("img"):
            if "captcha" in img.get("src", "").lower():
                parent = img.parent
                while parent:
                    inp = parent.find("input")
                    if inp:
                        return inp.get("name", "Captcha")
                    parent = parent.parent
    except Exception:
        pass
                
    return "Captcha"


def _log_login_diagnostics(post_html: str, post_cookies: list, phone: str, req_headers: dict = None, get_headers: dict = None):
    """
    Log extensive authentication diagnostics when st cookie verification fails.
    Outputs the entire HTML body, scans for challenges, and outputs challenge tags and headers.
    """
    # 1. Full Body Analysis
    logger.warning("\n--- DIAGNOSTIC FULL HTML START ---")
    print("\n--- DIAGNOSTIC FULL HTML START ---", flush=True)
    # Output the entire html body without truncation
    print(post_html, flush=True)
    logger.warning("%s", post_html)
    print("\n--- DIAGNOSTIC FULL HTML END ---", flush=True)
    logger.warning("--- DIAGNOSTIC FULL HTML END ---")
    
    # 2. Hidden Challenge Detection
    low_html = (post_html or "").lower()
    challenge_keywords = ['captcha', 'recaptcha', 'g-recaptcha', 'verify', 'challenge', 'security check']
    found_keywords = [kw for kw in challenge_keywords if kw in low_html]
    logger.warning("[Auth] Hidden Challenge keywords found: %s", found_keywords)
    print(f"[Auth] DIAGNOSTIC: Hidden Challenge keywords found: {found_keywords}", flush=True)
    
    # Scan response for HTML containers associated with captcha/challenge
    try:
        soup = BeautifulSoup(post_html, "html.parser")
        challenge_elements = []
        for el in soup.find_all(True):
            el_id = str(el.get("id", "")).lower()
            el_classes = [str(c).lower() for c in el.get("class", [])]
            if any(kw in el_id or any(kw in c for kw in el_classes) for kw in challenge_keywords):
                challenge_elements.append(el)
        
        # Also check script sources
        for script in soup.find_all("script"):
            src = script.get("src", "").lower()
            if any(kw in src for kw in challenge_keywords):
                challenge_elements.append(script)
                
        if challenge_elements:
            print("\n--- DIAGNOSTIC CHALLENGE CONTAINERS START ---", flush=True)
            logger.warning("--- DIAGNOSTIC CHALLENGE CONTAINERS START ---")
            for i, el in enumerate(challenge_elements[:10]):  # print top 10 elements
                print(f"Container #{i+1}:\n{el.prettify()}", flush=True)
                logger.warning("Container #%d:\n%s", i+1, el.prettify())
            print("--- DIAGNOSTIC CHALLENGE CONTAINERS END ---\n", flush=True)
            logger.warning("--- DIAGNOSTIC CHALLENGE CONTAINERS END ---")
    except Exception as e:
        logger.warning("[Auth] BeautifulSoup diagnostics parse failed: %s", e)

    # 3. Cookie status logging
    cookie_names = [c.get("name", "") for c in post_cookies] if post_cookies else []
    logger.warning("[Auth] Response cookies returned (phone=%s): %s", phone[:4] + "***", cookie_names)
    print(f"[Auth] DIAGNOSTIC: Response cookies returned: {cookie_names}", flush=True)
    
    # 4. Header Comparison
    if req_headers and get_headers:
        print("\n--- DIAGNOSTIC HEADER COMPARISON ---", flush=True)
        logger.warning("--- DIAGNOSTIC HEADER COMPARISON ---")
        all_keys = set(list(req_headers.keys()) + list(get_headers.keys()))
        for key in sorted(all_keys):
            get_val = get_headers.get(key)
            post_val = req_headers.get(key)
            if get_val != post_val:
                print(f"Header: {key}\n  GET:  {get_val}\n  POST: {post_val}", flush=True)
                logger.warning("Header: %s\n  GET:  %s\n  POST: %s", key, get_val, post_val)
        print("--- DIAGNOSTIC HEADER COMPARISON END ---\n", flush=True)
        logger.warning("--- DIAGNOSTIC HEADER COMPARISON END ---")



async def _download_captcha_image(
    captcha_url: str,
    cookies: list,
    user_agent: str,
    phone: str,
    session_id: str | None = None
) -> dict:
    """
    Downloads the captcha image as raw bytes.
    Strategy 1: Direct curl_cffi GET with Cookie header — returns r.content directly.
    Strategy 2: FlareSolverr request.get with the same session — reads binary from solution.
    The response is always binary (JPEG/PNG), never JSON. Never call .get() on it.
    """
    _MIN_IMAGE_BYTES = 500
    captcha_bytes = None
    cookie_header = "; ".join(f"{c['name']}={c['value']}" for c in cookies)

    # ── Strategy 1: curl_cffi direct GET (fastest, no FlareSolverr overhead) ──
    try:
        from curl_cffi.requests import AsyncSession as _AsyncSession
        async with _AsyncSession(impersonate="chrome120") as sess:
            r = await sess.get(
                captcha_url,
                headers={
                    "User-Agent": user_agent,
                    "Cookie": cookie_header,
                    "Referer": _LOGIN_URL,
                    "Accept": "image/jpeg,image/png,image/webp,image/avif,*/*",
                    "Host": "www.list.am",
                },
                timeout=15,
            )
        if r.status_code == 200 and r.content and len(r.content) >= _MIN_IMAGE_BYTES:
            # Verify it looks like an image (JPEG: ff d8  PNG: 89 50  GIF: 47 49)
            if r.content[:2] in (b"\xff\xd8", b"\x89P", b"GI") or len(r.content) > _MIN_IMAGE_BYTES:
                captcha_bytes = bytes(r.content)
                logger.info("[Auth] curl_cffi captcha OK (%d bytes)", len(captcha_bytes))
        else:
            logger.warning(
                "[Auth] curl_cffi captcha: HTTP %s, size %d bytes. Preview: %s",
                r.status_code, len(r.content or b""), (r.content or b"")[:120]
            )
    except Exception as e:
        logger.warning("[Auth] curl_cffi captcha strategy failed: %s", e)

    # ── Strategy 2: FlareSolverr request.get (fallback) ──────────────────────
    if not captcha_bytes and config.FLARESOLVERR_URL:
        try:
            fs_payload = {
                "cmd": "request.get",
                "url": captcha_url,
                "maxTimeout": 30000,
                "headers": {
                    "User-Agent": user_agent,
                    "Cookie": cookie_header,
                    "Referer": _LOGIN_URL,
                },
            }
            if session_id:
                fs_payload["session"] = session_id
            async with aiohttp.ClientSession() as http:
                async with http.post(
                    config.FLARESOLVERR_URL,
                    json=fs_payload,
                    timeout=aiohttp.ClientTimeout(total=40),
                ) as resp:
                    fs_data = await resp.json()

            if fs_data.get("status") == "ok":
                # response field may be base64-encoded binary or latin-1 string
                raw_str = fs_data.get("solution", {}).get("response", "")
                if isinstance(raw_str, str) and raw_str:
                    # Try base64 first
                    try:
                        import base64 as _b64
                        decoded = _b64.b64decode(raw_str)
                        if len(decoded) >= _MIN_IMAGE_BYTES:
                            captcha_bytes = decoded
                    except Exception:
                        pass
                    # Try latin-1 re-encode
                    if not captcha_bytes:
                        try:
                            raw_bytes = raw_str.encode("latin-1")
                            if len(raw_bytes) >= _MIN_IMAGE_BYTES:
                                captcha_bytes = raw_bytes
                        except Exception:
                            pass
                if captcha_bytes:
                    logger.info("[Auth] FlareSolverr captcha OK (%d bytes)", len(captcha_bytes))
                else:
                    logger.warning("[Auth] FlareSolverr returned non-binary or too-small response for captcha.")
        except Exception as fs_exc:
            logger.warning("[Auth] FlareSolverr captcha strategy failed: %s", fs_exc)

    # ── Save to workspace file ────────────────────────────────────────────────
    captcha_file_path = None
    if captcha_bytes:
        try:
            safe_phone = re.sub(r"\D", "", phone)
            filename = f"captcha_{safe_phone}.png"
            with open(filename, "wb") as f:
                f.write(captcha_bytes)
            captcha_file_path = filename
            logger.info("[Auth] Captcha saved → %s (%d bytes)", filename, len(captcha_bytes))
        except Exception as e:
            logger.error("[Auth] Failed to write captcha file: %s", e)
    else:
        logger.error("[Auth] All captcha download strategies failed. URL: %s", captcha_url)

    return {
        "captcha_bytes": captcha_bytes,
        "captcha_file_path": captcha_file_path
    }




async def _create_flaresolverr_session(proxy: str | None = None) -> str | None:
    try:
        payload = {"cmd": "sessions.create"}
        if proxy:
            payload["proxy"] = {"url": proxy}
        async with aiohttp.ClientSession() as http:
            async with http.post(config.FLARESOLVERR_URL, json=payload, timeout=20) as resp:
                data = await resp.json()
                if data.get("status") == "ok":
                    session_id = data.get("session")
                    logger.info("[Auth] FlareSolverr session created: %s", session_id)
                    return session_id
    except Exception as e:
        logger.error("[Auth] Failed to create FlareSolverr session: %s", e)
    return None


async def _destroy_flaresolverr_session(session_id: str | None):
    if not session_id:
        return
    try:
        payload = {"cmd": "sessions.destroy", "session": session_id}
        async with aiohttp.ClientSession() as http:
            async with http.post(config.FLARESOLVERR_URL, json=payload, timeout=10) as resp:
                data = await resp.json()
                logger.info("[Auth] FlareSolverr session destroyed: %s", data.get("message"))
    except Exception as e:
        logger.warning("[Auth] Failed to destroy FlareSolverr session %s: %s", session_id, e)


async def launch_guided_login(
    on_success,
    on_timeout=None,
    proxy: str | None = None,
    timeout_seconds: int = 300,
) -> None:
    """
    Open a VISIBLE undetected-chromedriver browser window pointed at list.am/login.

    The user logs in manually inside the browser. This function monitors the
    current URL; as soon as it contains '/my' (successful login redirect), it
    extracts all cookies from the context, saves them to playwright_cookies.json,
    and calls ``on_success(cookies: list[dict])`` with the extracted cookie list.
    The browser then closes automatically.

    If the user doesn't log in within ``timeout_seconds`` the browser closes and
    ``on_timeout()`` is called (if provided).
    """
    logger.info("[UC-Guide] Launching visible browser for guided login...")

    cookies_file = str(config.BASE_DIR / "playwright_cookies.json")

    def run_blocking():
        import undetected_chromedriver as uc
        import time
        import random as _random
        import os
        import shutil
        from selenium_stealth import stealth

        # Pool of realistic modern desktop UAs — pick one randomly each run
        _UA_POOL = [
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 13_4) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        ]
        ua = _random.choice(_UA_POOL)
        logger.info("[UC-Guide] Selected UA: %s", ua)

        def _clean_uc_cache():
            cache_dir = "/Users/alexchapkinyan/Library/Application Support/undetected_chromedriver"
            if os.path.exists(cache_dir):
                try:
                    logger.info("[UC-Guide] Cleaning undetected_chromedriver cache at %s", cache_dir)
                    shutil.rmtree(cache_dir, ignore_errors=True)
                except Exception as e:
                    logger.warning("[UC-Guide] Failed to clean UC cache: %s", e)

        def _build_driver() -> "uc.Chrome":
            opts = uc.ChromeOptions()
            opts.add_argument("--no-sandbox")
            opts.add_argument("--disable-setuid-sandbox")
            opts.add_argument("--disable-infobars")
            opts.add_argument("--disable-dev-shm-usage")
            opts.add_argument("--disable-blink-features=AutomationControlled")
            opts.add_argument(f"--user-agent={ua}")
            if proxy:
                opts.add_argument(f"--proxy-server={proxy}")
            
            d = uc.Chrome(options=opts, headless=False)
            
            # Apply selenium-stealth to mask automation
            try:
                stealth(
                    d,
                    languages=["en-US", "en", "hy-AM", "hy"],
                    vendor="Google Inc.",
                    platform="MacIntel",
                    webgl_vendor="Intel Inc.",
                    renderer="Intel Iris OpenGL Engine",
                    fix_hairline=True,
                )
            except Exception as se:
                logger.warning("[UC-Guide] Failed to apply selenium-stealth: %s", se)
            
            return d

        # ── Launch with one restart attempt on failure ────────────────────────
        driver = None
        consecutive_failures = 0
        for launch_attempt in range(2):
            try:
                logger.info("[UC-Guide] Launching Chrome (attempt %d)...", launch_attempt + 1)
                driver = _build_driver()
                # Stability delay — let the process fully initialise before any navigation
                logger.info("[UC-Guide] Waiting 2s for browser to stabilise...")
                time.sleep(2.0)
                consecutive_failures = 0
                break
            except Exception as launch_err:
                logger.error("[UC-Guide] Chrome launch failed (attempt %d): %s", launch_attempt + 1, launch_err)
                consecutive_failures += 1
                if driver:
                    try:
                        driver.quit()
                    except Exception:
                        pass
                    driver = None
                
                # Cleanup cache if driver fails twice in a row
                if consecutive_failures >= 2:
                    _clean_uc_cache()
                
                if launch_attempt == 1:
                    return "error"
                time.sleep(2.0)

        if driver is None:
            return "error"

        try:
            # Navigate directly to list.am/login
            logger.info("[UC-Guide] Navigating directly to https://www.list.am/login...")
            try:
                driver.get("https://www.list.am/login")
                # Check-before-action to ensure window/page is reachable
                _ = driver.current_url
            except Exception as nav_err:
                logger.error(
                    "[UC-Guide] driver.get('list.am/login') failed/unreachable: %s — attempting restart with fresh profile...", nav_err
                )
                try:
                    driver.quit()
                except Exception:
                    pass
                
                # Clean environment cache folder
                _clean_uc_cache()
                
                try:
                    driver = _build_driver()
                    time.sleep(2.0)
                    driver.get("https://www.list.am/login")
                    _ = driver.current_url
                    logger.info("[UC-Guide] Restart navigation succeeded.")
                except Exception as restart_err:
                    logger.error("[UC-Guide] Restart also failed: %s. Giving up.", restart_err)
                    try:
                        driver.quit()
                    except Exception:
                        pass
                    return "error"

            # Poll until the URL includes /my or we hit the timeout
            deadline = time.time() + timeout_seconds
            poll_interval = 1.0

            while time.time() < deadline:
                try:
                    current_url = driver.current_url
                except Exception:
                    # User might have closed the browser window manually
                    logger.warning("[UC-Guide] Browser window closed or unreachable.")
                    break

                if "/my" in current_url:
                    logger.info("[UC-Guide] Login detected (URL=%s). Extracting cookies...", current_url)
                    break
                time.sleep(poll_interval)
            else:
                logger.warning("[UC-Guide] Guided login timed out after %ds.", timeout_seconds)
                try:
                    driver.quit()
                except Exception:
                    pass
                return "timeout"



            # ── Wait for async cookie settling ────────────────────────────────
            # list.am sets 'st' asynchronously upon redirect; grab cookies from
            # the final settled state, not just the moment the URL changed.
            logger.info("[UC-Guide] Waiting 3s for session cookies to settle...")
            time.sleep(3.0)

            # ── Retry loop: verify session is present ─────────────────────────
            max_retries = 3
            cookies = []
            u_from_localstorage = None
            session_confirmed = False

            for retry in range(max_retries):
                # ── Layer 1: Full-domain cookie grab ──────────────────────────
                try:
                    # get_cookies() returns ALL cookies for the current domain.
                    # Navigate to root first to maximise the domain scope captured.
                    driver.get("https://www.list.am")
                    time.sleep(1.5)
                    cookies = driver.get_cookies()
                except Exception as e:
                    logger.error("[UC-Guide] get_cookies() failed (attempt %d): %s", retry + 1, e)
                    cookies = []

                cookie_names = {c.get("name", "") for c in cookies}
                logger.info(
                    "[UC-Guide] Attempt %d: captured %d cookies — names: %s",
                    retry + 1, len(cookies), sorted(cookie_names)
                )

                # Check if u or st cookie is present
                has_session_cookie = "u" in cookie_names or "st" in cookie_names

                # ── Check DOM elements on /my page to confirm authentication ──
                is_authenticated_dom = False
                try:
                    driver.get("https://www.list.am/my")
                    time.sleep(1.5)
                    is_authenticated_dom = driver.execute_script("""
                        const hasLogout = !!document.querySelector("a[href*='logout'], a[href*='signout']");
                        const hasProfile = !!document.querySelector(".username, .user-name, #ma a");
                        return hasLogout || hasProfile;
                    """)
                    logger.info("[UC-Guide] DOM authentication check on /my: %s", is_authenticated_dom)
                except Exception as je:
                    logger.warning("[UC-Guide] DOM auth check failed: %s", je)

                if has_session_cookie or is_authenticated_dom:
                    logger.info(
                        "[UC-Guide] Session confirmed (cookie=%s, DOM=%s) on attempt %d.",
                        has_session_cookie, is_authenticated_dom, retry + 1
                    )
                    session_confirmed = True
                    break

                # ── Layer 2: localStorage inspection ─────────────────────────
                logger.warning(
                    "[UC-Guide] Session not confirmed (attempt %d). Checking localStorage...",
                    retry + 1
                )
                try:
                    ls_raw = driver.execute_script("return JSON.stringify(localStorage);")
                    if ls_raw:
                        import json as _json_inner
                        ls_data = _json_inner.loads(ls_raw)
                        logger.info(
                            "[UC-Guide] localStorage keys found: %s",
                            sorted(ls_data.keys()) if ls_data else []
                        )
                        # Look for 'u' or 'st' directly or a key containing the token
                        for key, value in ls_data.items():
                            if key in ("u", "st") or key.lower() in ("session_token", "auth_token", "token"):
                                u_from_localstorage = value
                                logger.info(
                                    "[UC-Guide] Found session token in localStorage[%r] = %r...",
                                    key, value[:20] if value else value
                                )
                                break
                except Exception as ls_err:
                    logger.warning("[UC-Guide] localStorage check failed: %s", ls_err)

                if u_from_localstorage:
                    logger.info("[UC-Guide] Using localStorage session token — injecting as synthetic cookie.")
                    session_confirmed = True
                    break

                # ── Retry: reload /my to force server to re-issue cookies ─────
                logger.warning(
                    "[UC-Guide] Session still missing after attempt %d — reloading /my to force re-issue...",
                    retry + 1
                )
                try:
                    driver.get("https://www.list.am/my")
                    time.sleep(2.0)
                except Exception:
                    pass

            else:
                logger.error(
                    "[UC-Guide] Session still missing after %d retries (checked cookies, DOM, and localStorage). Aborting.",
                    max_retries
                )
                try:
                    driver.quit()
                except Exception:
                    pass
                return "missing_session"

            # ── Layer 3: Inject localStorage session token as synthetic cookies 
            if u_from_localstorage:
                # Add synthetic cookie entries for both 'u' and 'st' to satisfy all checks
                cookies.append({
                    "name":   "u",
                    "value":  u_from_localstorage,
                    "domain": ".list.am",
                    "path":   "/",
                })
                cookies.append({
                    "name":   "st",
                    "value":  u_from_localstorage,
                    "domain": ".list.am",
                    "path":   "/",
                })
                logger.info("[UC-Guide] Injected localStorage session token as synthetic 'u' and 'st' cookies.")

            try:
                driver.quit()
            except Exception:
                pass

            return cookies


        except Exception as exc:
            logger.error("[UC-Guide] Guided login session error: %s", exc, exc_info=True)
            try:
                driver.quit()
            except Exception:
                pass
            return "error"

    # Run blocking selenium code in a background thread to prevent event loop blocking
    res = await asyncio.to_thread(run_blocking)

    if isinstance(res, list) and res:
        cookie_list = []
        for c in res:
            cookie_list.append({
                "name":   c.get("name", ""),
                "value":  c.get("value", ""),
                "domain": c.get("domain", ".list.am"),
                "path":   c.get("path", "/"),
            })

        # Final guard: confirm 'u' or 'st' is actually in the list before saving
        if not any(c["name"] in ("u", "st") for c in cookie_list):
            logger.error("[UC-Guide] Post-processing guard: session cookie ('u' or 'st') missing from cookie_list. Aborting success callback.")
            if on_timeout:
                await on_timeout()
            return

        cookie_names = [c["name"] for c in cookie_list]
        logger.info("[UC-Guide] Extracted %d cookies: %s", len(cookie_list), cookie_names)

        # Persist to disk
        try:
            with open(cookies_file, "w") as f:
                json.dump(cookie_list, f, indent=2)
            logger.info("[UC-Guide] Cookies saved to %s", cookies_file)
        except Exception as save_err:
            logger.warning("[UC-Guide] Failed to save cookies to disk: %s", save_err)

        # Notify caller
        await on_success(cookie_list)
    else:
        # "timeout", "error", "missing_session", or empty list
        if res == "missing_session":
            logger.error("[UC-Guide] Login aborted: session token ('u' or 'st') never appeared.")
        if on_timeout:
            await on_timeout()



async def _playwright_login(
    phone: str,

    password: str,
    proxy: str | None = None,
    captcha_code: str | None = None,
    captcha_state: dict | None = None,
) -> dict | None:
    """
    Log in to list.am using a real Playwright Chromium browser.

    This method CLICKS the submit button so the page's onsubmit JS handler
    (feval.valRequired) runs natively — which is required for the server to
    accept the POST.

    Returns the same dict shape as login_to_listam:
      {"status": "success",  "cookies": [...], "user_agent": ..., "account_name": ...}
      {"status": "captcha",  "captcha_url": ..., "captcha_bytes": ..., "state_data": {...}}
      None  — on failure
    """
    from playwright.async_api import async_playwright, TimeoutError as PWTimeout
    from playwright_stealth import Stealth

    logger.info("[PW] Starting Playwright login for phone=%s", phone[:4] + "***")

    cookies_file = str(config.BASE_DIR / "playwright_cookies.json")
    loaded_cookies = []
    if os.path.exists(cookies_file):
        try:
            with open(cookies_file, "r") as f:
                loaded_cookies = json.load(f)
                logger.info("[PW] Loaded %d cookies from %s", len(loaded_cookies), cookies_file)
        except Exception as e:
            logger.warning("[PW] Failed to load cookies: %s", e)

    pw_proxy = None
    if proxy:
        pw_proxy = {"server": proxy}

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=True,
            proxy=pw_proxy,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-blink-features=AutomationControlled",
            ],
        )
        context = await browser.new_context(
            user_agent=_DEFAULT_UA,
            locale="hy-AM",
            extra_http_headers={
                "Accept-Language": "hy,en-US;q=0.9,en;q=0.8,ru;q=0.7",
            },
            ignore_https_errors=True,
        )
        # If we have existing state cookies (captcha resubmission), restore them.
        # Otherwise, restore from playwright_cookies.json.
        raw_cookies = []
        if captcha_state:
            raw_cookies = captcha_state.get("post_cookies") or captcha_state.get("cf_cookies") or []
        elif loaded_cookies:
            raw_cookies = loaded_cookies

        if raw_cookies:
            pw_cookies = []
            for c in raw_cookies:
                entry = {
                    "name":   c.get("name", ""),
                    "value":  c.get("value", ""),
                    "domain": c.get("domain", ".list.am"),
                    "path":   c.get("path", "/"),
                }
                if c.get("httpOnly"):
                    entry["httpOnly"] = True
                if c.get("secure"):
                    entry["secure"] = True
                pw_cookies.append(entry)
            await context.add_cookies(pw_cookies)
            logger.info("[PW] Restored %d cookies to context", len(pw_cookies))

        page = await context.new_page()
        await Stealth().apply_stealth_async(page)

        try:
            # ── Navigate to the login page ────────────────────────────────────
            logger.info("[PW] Navigating to %s", _LOGIN_URL)
            await page.goto(_LOGIN_URL, wait_until="domcontentloaded", timeout=60_000)

            # Check if loaded session allows us to bypass the challenge/login entirely
            current_url = page.url
            if "/my" in current_url:
                logger.info("[PW] Already logged in (redirected to /my). Bypassing credentials form.")
                all_cookies = await context.cookies()
                pw_cookie_list = [
                    {"name": c["name"], "value": c["value"],
                     "domain": c["domain"], "path": c["path"]}
                    for c in all_cookies
                ]
                try:
                    with open(cookies_file, "w") as f:
                        json.dump(pw_cookie_list, f, indent=2)
                except Exception as save_err:
                    logger.warning("[PW] Failed to save cookies: %s", save_err)

                post_html = await page.content()
                account_name = _parse_profile_name(post_html)
                await browser.close()
                return {
                    "status": "success",
                    "cookies": pw_cookie_list,
                    "user_agent": _DEFAULT_UA,
                    "account_name": account_name,
                }

            # Wait for the phone input to be visible (confirms the form loaded)
            await page.wait_for_selector("#_idphone_number_or_email", timeout=30_000)
            logger.info("[PW] Login page loaded.")

            # ── Check for captcha on the GET page ─────────────────────────────
            page_html = await page.content()
            if captcha_exists(page_html):
                captcha_info = check_captcha_presence(page_html)
                if captcha_info and captcha_info.get("captcha_url"):
                    if captcha_code:
                        # Fill in the captcha answer before submitting
                        logger.info("[PW] Captcha present — filling code.")
                        try:
                            await page.fill("input[name='verification_number']", captcha_code)
                        except Exception:
                            logger.warning("[PW] Could not fill captcha input.")
                    else:
                        # No code yet — return captcha state so bot can ask the user
                        logger.info("[PW] Captcha required on GET page. Returning captcha state.")
                        current_cookies = await context.cookies()
                        pw_cookie_list = [
                            {"name": c["name"], "value": c["value"],
                             "domain": c["domain"], "path": c["path"]}
                            for c in current_cookies
                        ]
                        try:
                            with open(cookies_file, "w") as f:
                                json.dump(pw_cookie_list, f, indent=2)
                        except Exception as save_err:
                            logger.warning("[PW] Failed to save cookies: %s", save_err)

                        dl_res = await _download_captcha_image(
                            captcha_info["captcha_url"], pw_cookie_list, _DEFAULT_UA, phone
                        )
                        await browser.close()
                        return {
                            "status": "captcha",
                            "captcha_url": captcha_info["captcha_url"],
                            "captcha_bytes": dl_res.get("captcha_bytes"),
                            "captcha_file_path": dl_res.get("captcha_file_path"),
                            "captcha_headers": {
                                "User-Agent": _DEFAULT_UA,
                                "Cookie": "; ".join(
                                    f"{c['name']}={c['value']}" for c in pw_cookie_list
                                ),
                            },
                            "state_data": {
                                "step": "get_captcha",
                                "phone": phone,
                                "password": password,
                                "cf_cookies": pw_cookie_list,
                                "post_cookies": pw_cookie_list,
                                "user_agent": _DEFAULT_UA,
                                "csrf_token": captcha_info.get("timestamp", ""),
                                "captcha_token": captcha_info.get("captcha_token", ""),
                                "session_id": None,
                            },
                        }

            # ── Fill in credentials ───────────────────────────────────────────
            await page.fill("#_idphone_number_or_email", phone)
            await page.fill("#_idpassword", password)
            logger.info("[PW] Credentials filled.")

            # Human-like delay before click
            delay_before = random.uniform(1.5, 3.5)
            logger.info("[PW] Waiting %.2fs before clicking submit...", delay_before)
            await asyncio.sleep(delay_before)

            # ── Click submit to trigger feval JS handler ──────────────────────
            logger.info("[PW] Clicking submit button #action__form_action0")
            await page.click("#action__form_action0")

            # Human-like delay after click
            delay_after = random.uniform(1.0, 2.5)
            logger.info("[PW] Waiting %.2fs after clicking submit...", delay_after)
            await asyncio.sleep(delay_after)

            # ── Wait for navigation (redirect to /my) or 5s timeout ───────────
            try:
                await page.wait_for_url("**/my**", timeout=12_000)
                logger.info("[PW] Redirected to /my — login appears successful.")
            except PWTimeout:
                logger.warning("[PW] No redirect to /my within 12s — checking cookies/page state.")

            # Small pause to let cookies settle
            await asyncio.sleep(1)

            # ── Extract cookies ───────────────────────────────────────────────
            all_cookies = await context.cookies()
            pw_cookie_list = [
                {"name": c["name"], "value": c["value"],
                 "domain": c["domain"], "path": c["path"]}
                for c in all_cookies
            ]

            cookie_names = [c["name"] for c in pw_cookie_list]
            logger.info("[PW] Cookies after submit: %s", cookie_names)
            print(f"[PW] Cookies after submit: {cookie_names}", flush=True)

            has_session = any(c["name"] in ("u", "st") for c in pw_cookie_list)

            # ── Check if a captcha was triggered by the POST ──────────────────
            post_html = await page.content()
            print(f"[PW] Post-submit HTML preview (500 chars): {post_html[:500]}", flush=True)

            if not has_session:
                if captcha_exists(post_html):
                    captcha_info = check_captcha_presence(post_html)
                    if captcha_info and captcha_info.get("captcha_url"):
                        logger.info("[PW] Captcha triggered after POST. URL: %s", captcha_info["captcha_url"])
                        try:
                            with open(cookies_file, "w") as f:
                                json.dump(pw_cookie_list, f, indent=2)
                        except Exception as save_err:
                            logger.warning("[PW] Failed to save cookies: %s", save_err)

                        dl_res = await _download_captcha_image(
                            captcha_info["captcha_url"], pw_cookie_list, _DEFAULT_UA, phone
                        )
                        await browser.close()
                        return {
                            "status": "captcha",
                            "captcha_url": captcha_info["captcha_url"],
                            "captcha_bytes": dl_res.get("captcha_bytes"),
                            "captcha_file_path": dl_res.get("captcha_file_path"),
                            "captcha_headers": {
                                "User-Agent": _DEFAULT_UA,
                                "Cookie": "; ".join(
                                    f"{c['name']}={c['value']}" for c in pw_cookie_list
                                ),
                            },
                            "state_data": {
                                "step": "post_captcha",
                                "phone": phone,
                                "password": password,
                                "cf_cookies": pw_cookie_list,
                                "post_cookies": pw_cookie_list,
                                "user_agent": _DEFAULT_UA,
                                "csrf_token": captcha_info.get("timestamp", ""),
                                "captcha_token": captcha_info.get("captcha_token", ""),
                                "session_id": None,
                            },
                        }

                logger.warning("[PW] 'u' or 'st' cookie not found after login. Login failed.")
                print(f"[PW] Full post-submit HTML:\n{post_html}", flush=True)
                await browser.close()
                return None

            # ── Success ───────────────────────────────────────────────────────
            account_name = _parse_profile_name(post_html)
            logger.info("[PW] Login successful! Account: %s, Cookies: %d", account_name, len(pw_cookie_list))
            try:
                with open(cookies_file, "w") as f:
                    json.dump(pw_cookie_list, f, indent=2)
            except Exception as save_err:
                logger.warning("[PW] Failed to save cookies: %s", save_err)

            await browser.close()
            return {
                "status": "success",
                "cookies": pw_cookie_list,
                "user_agent": _DEFAULT_UA,
                "account_name": account_name,
            }

        except Exception as exc:
            logger.error("[PW] Playwright login error: %s", exc, exc_info=True)
            try:
                await browser.close()
            except Exception:
                pass
            return None


async def login_to_listam(

    phone:        str,
    password:     str,
    proxy:        str | None = None,
    captcha_code: str | None = None,
    state_data:   dict | None = None,
) -> dict | None:
    """
    Log in to list.am via FlareSolverr. Supports multi-step Captcha Relay.

    Returns:
      {"status": "success", "cookies": ..., "user_agent": ..., "account_name": ...}
      {"status": "captcha", "captcha_url": ..., "captcha_headers": ..., "state_data": ...}
      None (on absolute failure or invalid credentials)
    """
    # ── CASE A: Resume login after solving a Captcha ─────────────────────────
    if captcha_code and state_data:
        # If session_id is None this captcha came from a Playwright-originated session.
        # Route back through Playwright so the browser fills in the captcha answer.
        if not state_data.get("session_id"):
            logger.info("[Auth] Case A — captcha from Playwright session, re-delegating to _playwright_login.")
            return await _playwright_login(
                phone, password,
                proxy=proxy,
                captcha_code=captcha_code,
                captcha_state=state_data,
            )

        logger.info("[Auth] Resubmitting login form with Captcha solution (phone=%s)...", phone[:4] + "***")

        
        # current_timestamp was extracted from <input id="idTimestamp"> during the GET phase
        current_timestamp = state_data.get("csrf_token", "")
        cf_cookies = state_data.get("cf_cookies", [])
        post_cookies = state_data.get("post_cookies", [])
        session_id = state_data.get("session_id")
        user_agent = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36'
        step = state_data.get("step", "get_captcha")

        # Choose cookies depending on which phase the captcha was generated in
        active_cookies = post_cookies if step == "post_captcha" else cf_cookies
        cookie_header = "; ".join(f"{c['name']}={c['value']}" for c in active_cookies)

        captcha_token = state_data.get("captcha_token", "")
        payload_dict = {
            "phone_number_or_email": phone,
            "password": password,
            "form0_form_visited": "1",
            "_form_action": "Login",
            "verification_number": captcha_code
        }
        if captcha_token:
            payload_dict["verification_numberetoken"] = captcha_token
        if current_timestamp:
            payload_dict["timestamp"] = current_timestamp

        # Log cf_clearance cookie before POST request
        before_cf = next((c.get("value") for c in active_cookies if c.get("name") == "cf_clearance"), None)
        logger.warning("[Auth] cf_clearance BEFORE POST (Case A): %s", before_cf)
        print(f"[Auth] DIAGNOSTIC: cf_clearance BEFORE POST (Case A): {before_cf}", flush=True)

        # Log the final dictionary being sent — verify timestamp matches the GET-phase value
        print(f"[Auth] Sending POST payload (Case A) — timestamp='{current_timestamp}': {payload_dict}", flush=True)
        logger.info("[Auth] Sending POST payload (Case A) — timestamp='%s': %s", current_timestamp, payload_dict)

        from urllib.parse import urlencode
        post_body = urlencode(payload_dict)

        post_payload: dict = {
            "cmd":        "request.post",
            "url":        _LOGIN_URL,
            "postData":   post_body,
            "maxTimeout": 60000,
            "headers": {
                "Content-Type":    "application/x-www-form-urlencoded; charset=UTF-8",
                "Referer":         "https://www.list.am/login",
                "Origin":          "https://www.list.am",
                "User-Agent":      user_agent,
                "Accept":          "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "hy,en-US;q=0.9,en;q=0.8,ru;q=0.7",
                "Cookie":          cookie_header,
            },
        }
        if session_id:
            post_payload["session"] = session_id
        if proxy:
            post_payload["proxy"] = {"url": proxy}

        try:
            async with aiohttp.ClientSession() as http:
                async with http.post(
                    config.FLARESOLVERR_URL,
                    json=post_payload,
                    timeout=aiohttp.ClientTimeout(total=70),
                ) as resp:
                    post_data = await resp.json()
        except Exception as exc:
            logger.error("[Auth] Error POSTing login form with Captcha solution: %s", exc)
            # Do NOT destroy session — the CF clearance cookies are still valid.
            # The caller (bot.py) will retry or prompt the user to try again.
            return None

        if post_data.get("status") != "ok":
            logger.error("[Auth] FlareSolverr POST login with Captcha failed: %s", post_data.get("message"))
            # Do NOT destroy session on FlareSolverr error — keep the cookie jar intact.
            return None

        # Insert Debugging
        class ResponseWrapperA:
            def __init__(self, aiohttp_resp, post_data_dict):
                sol = post_data_dict.get("solution", {}) if post_data_dict else {}
                self.status_code = sol.get("status", aiohttp_resp.status)
                self.headers = sol.get("headers", aiohttp_resp.headers)
                cookies_list = sol.get("cookies", [])
                self._cookies_dict = {c["name"]: c["value"] for c in cookies_list if "name" in c and "value" in c}
            @property
            def cookies(self):
                class CookiesObj:
                    def __init__(self, d): self.d = d
                    def get_dict(self): return self.d
                return CookiesObj(self._cookies_dict)
        response = ResponseWrapperA(resp, post_data)
        print(f"DEBUG: Status Code: {response.status_code}")
        print(f"DEBUG: Headers: {response.headers}")
        print(f"DEBUG: Cookies after POST: {response.cookies.get_dict()}")

        # Fix Session Leak (The Mandatory GET)
        my_get_payload = {
            "cmd": "request.get",
            "url": "https://www.list.am/my",
            "maxTimeout": 60000,
            "headers": {
                "User-Agent": user_agent,
            }
        }
        if session_id:
            my_get_payload["session"] = session_id
        if proxy:
            my_get_payload["proxy"] = {"url": proxy}

        try:
            async with aiohttp.ClientSession() as http:
                async with http.post(
                    config.FLARESOLVERR_URL,
                    json=my_get_payload,
                    timeout=aiohttp.ClientTimeout(total=70),
                ) as my_resp:
                    my_get_data = await my_resp.json()
        except Exception as exc:
            logger.error("[Auth] Error on mandatory GET to /my in Case A: %s", exc)
            my_get_data = {}

        my_solution = my_get_data.get("solution", {}) if my_get_data.get("status") == "ok" else {}
        my_cookies = my_solution.get("cookies", [])
        my_status = my_solution.get("status")
        logger.info("[Auth] Mandatory GET to /my in Case A returned status: %s, cookies count: %d", my_status, len(my_cookies))
        print(f"DEBUG: GET /my Status (Case A): {my_status}")
        print(f"DEBUG: GET /my Cookies (Case A): {[c.get('name') for c in my_cookies]}")

        # Update the cookies / response with the GET /my response
        post_solution = my_solution if my_solution else post_data.get("solution", {})
        post_html     = post_solution.get("response", "")
        post_cookies_new = post_solution.get("cookies", [])
        post_ua       = post_solution.get("userAgent", user_agent)

        # 2. Print first 500 chars of the response body
        print(f"[Auth] Response body preview (Case A - first 500 chars): {post_html[:500]}", flush=True)
        logger.info("[Auth] Response body preview (Case A - first 500 chars): %s", post_html[:500])

        # Enforce strict cookie-based login validation: check for 'u' or 'st' cookie
        has_session_cookie = any(c.get("name") in ("u", "st") for c in post_cookies_new)

        # Log cf_clearance cookie after POST request
        after_cf = next((c.get("value") for c in post_cookies_new if c.get("name") == "cf_clearance"), None)
        logger.warning("[Auth] cf_clearance AFTER POST (Case A): %s", after_cf)
        print(f"[Auth] DIAGNOSTIC: cf_clearance AFTER POST (Case A): {after_cf}", flush=True)
        if before_cf and not after_cf:
            logger.warning("[Auth] DIAGNOSTIC: cf_clearance was INVALIDATED/LOST during the POST request (Case A)!")
            print("[Auth] DIAGNOSTIC: cf_clearance was INVALIDATED/LOST during the POST request (Case A)!", flush=True)

        if not has_session_cookie:
            # Log the full request and response headers
            req_headers = post_payload.get("headers", {})
            resp_headers = post_solution.get("headers", {})
            logger.warning("[Auth] Login failed (Case A) - 'u' or 'st' cookie missing. Request Headers: %s. Response Headers: %s", req_headers, resp_headers)
            print(f"[Auth] DEBUG: Case A Request Headers: {req_headers}", flush=True)
            print(f"[Auth] DEBUG: Case A Response Headers: {resp_headers}", flush=True)

            # Trigger Diagnostics log
            get_headers_dummy = {
                "User-Agent": user_agent,
                "Referer": "https://www.list.am/login",
                "Origin": "https://www.list.am"
            }
            _log_login_diagnostics(post_html, post_cookies_new, phone, req_headers=req_headers, get_headers=get_headers_dummy)


            # Failed to log in. Check if it's another captcha challenge
            captcha_info = None
            if captcha_exists(post_html):
                captcha_info = check_captcha_presence(post_html)

            if captcha_info:
                captcha_url = captcha_info["captcha_url"]
                captcha_token = captcha_info.get("captcha_token", "")
                # Use timestamp from the new captcha page if provided, else keep existing
                fresh_timestamp = captcha_info.get("timestamp", "") or current_timestamp
                logger.info("[Auth] Another Captcha required (resubmission failed). URL: %s", captcha_url)
                
                # Fetch image binary — reuse same session, do NOT re-GET the login page
                dl_res = await _download_captcha_image(captcha_url, post_cookies_new, post_ua, phone, session_id=session_id)
                
                return {
                    "status": "captcha",
                    "captcha_url": captcha_url,
                    "captcha_bytes": dl_res.get("captcha_bytes"),
                    "captcha_file_path": dl_res.get("captcha_file_path"),
                    "captcha_headers": {
                        "User-Agent": post_ua,
                        "Cookie": "; ".join(f"{c['name']}={c['value']}" for c in post_cookies_new)
                    },
                    "state_data": {
                        "step": "post_captcha",
                        "phone": phone,
                        "password": password,
                        "cf_cookies": cf_cookies,
                        # Merge cf_cookies + post_cookies_new — never discard cf_clearance
                        "post_cookies": list({
                            c["name"]: c
                            for c in (cf_cookies + post_cookies_new)
                        }.values()),
                        "user_agent": post_ua,
                        "csrf_token": fresh_timestamp,
                        "captcha_token": captcha_token,
                        "session_id": session_id   # keep session alive for next POST
                    }
                }
            
            # No captcha found, no valid path forward for this attempt.
            # Do NOT destroy session — let the bot loop decide when to give up.
            logger.warning("[Auth] Captcha login failed: 'u' or 'st' cookie not found and no new captcha (phone=%s).", phone[:4] + "***")
            return None

        # Parse profile name
        account_name = _parse_profile_name(post_html)

        # Merge Cookies
        all_cookies_map = {c["name"]: c for c in active_cookies}
        for c in post_cookies_new:
            all_cookies_map[c["name"]] = c
        merged_cookies = list(all_cookies_map.values())

        if session_id:
            await _destroy_flaresolverr_session(session_id)

        return {
            "status": "success",
            "cookies": merged_cookies,
            "user_agent": post_ua,
            "account_name": account_name
        }

    # ── CASE B: Initial login — use Playwright to trigger real JS form submission ──
    # FlareSolverr raw POST cannot pass the feval.valRequired() onsubmit guard.
    # Playwright clicks the actual submit button so all JS validation runs natively.
    logger.info("[Auth] Case B — delegating to Playwright login (phone=%s)", phone[:4] + "***")
    return await _playwright_login(phone, password, proxy=proxy)



def _parse_profile_name(html: str) -> str:
    """
    Parse the true profile identity name from successfully loaded user dashboard.
    Enforces rejection of unauthenticated header tags like "Login", "Մուտք", etc.
    """
    soup = BeautifulSoup(html, "lxml")
    account_name = "List.am Օգտատեր"
    
    # Try finding username selectors first
    username_el = soup.select_one(".username, .user-name, #ma a")
    if username_el:
        txt = username_el.get_text(strip=True)
        if txt and len(txt) < 40 and not any(x in txt.lower() for x in ["my profile", "իմ էջը", "мой профиль", "my page", "login", "մուտք", "вход"]):
            account_name = txt
            
    # Try fallback: find link to '/my' page and extract its text
    if account_name == "List.am Օգտատեր":
        my_link = soup.find("a", href=lambda h: h and ("/my" in h or "/my/" in h))
        if my_link:
            txt = my_link.get_text(strip=True)
            if txt and len(txt) < 40 and not any(x in txt.lower() for x in ["my profile", "իմ էջը", "мой профиль", "my page", "login", "մուտք", "вход"]):
                account_name = txt
                
    return account_name
