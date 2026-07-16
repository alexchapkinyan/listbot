"""
Dump admin cookie structure from DB — values redacted, keys/domain/path visible.
Run:  venv/bin/python3 diag_cookies.py
"""
import asyncio, json, sys, os
sys.path.insert(0, os.path.dirname(__file__))
import config, database, json


async def main():
    await database.init_db()
    sess = await database.get_listam_session(config.ADMIN_CHAT_ID)
    if not sess:
        print("No admin session found")
        return

    cookies = json.loads(sess.cookies_json)
    print(f"Total cookies: {len(cookies)}\n")
    for i, c in enumerate(cookies):
        keys = sorted(c.keys())
        val = c.get("value", "")
        print(f"[{i}] name={c.get('name','')!r}  value_len={len(val)}  keys={keys}")
        print(f"    domain={c.get('domain')!r}  path={c.get('path')!r}")
        print(f"    httpOnly={c.get('httpOnly')!r}  secure={c.get('secure')!r}")
        if "sameSite" in c:
            print(f"    sameSite={c['sameSite']!r}")
        # Check for leading dot
        d = c.get("domain", "")
        if d:
            print(f"    leading_dot={d.startswith('.')!r}")
        print()

    domains = {c.get("domain") for c in cookies if c.get("domain")}
    print(f"Unique domains: {domains}")
    has_dot = any(d.startswith(".") for d in domains if d)
    has_no_dot = any(not d.startswith(".") for d in domains if d)
    print(f"Leading-dot domains: {has_dot}")
    print(f"No-dot domains:     {has_no_dot}")


asyncio.run(main())
