# 🏠 ListBot — List.am Real Estate Telegram Notifier

A production-ready, stealth async Telegram bot that monitors [list.am](https://www.list.am) real estate listings and instantly notifies you of new postings.

## ✨ Features

| Feature | Details |
|---|---|
| 🕵️ Cloudflare Bypass | Playwright + headless Chromium + navigator patching |
| 🔄 Proxy Rotation | Round-robin HTTP/SOCKS5 with auto-failover |
| 🤖 Human Mimicry | Random delays, mouse drift, scroll simulation |
| 📦 Deduplication | SQLite (or PostgreSQL) with listing-ID keying |
| 🔔 Instant Alerts | HTML-formatted Telegram messages with photo |
| 🛡 Admin Lock | All commands locked to your Telegram User ID |
| ♻️ DB Cleanup | Auto-purges listings older than 7 days |
| 📊 Status Dashboard | `/status` command shows uptime, count, last-check |

---

## 📁 Project Structure

```
listbot/
├── bot.py              # Aiogram v3 bot + scrape orchestration loop
├── scraper.py          # Playwright stealth scraper with proxy rotation
├── database.py         # Async SQLAlchemy ORM (SQLite / PostgreSQL)
├── config.py           # All settings loaded from .env
├── requirements.txt    # Pinned Python dependencies
├── .env.example        # Template — copy to .env and fill in
├── .gitignore
├── Dockerfile          # Production Docker image
├── docker-compose.yml  # Docker Compose (recommended for 24/7)
└── listbot.service     # systemd unit (alternative to Docker)
```

---

## 🚀 Quick Start

### 1. Prerequisites

- Python **3.11+**
- Git (optional)
- A Telegram bot token (from [@BotFather](https://t.me/BotFather))
- Your Telegram User ID (from [@userinfobot](https://t.me/userinfobot))

### 2. Clone / Download

```bash
git clone https://github.com/yourname/listbot.git
cd listbot
```

### 3. Create a virtual environment

```bash
python3 -m venv venv
source venv/bin/activate         # Windows: venv\Scripts\activate
```

### 4. Install dependencies

```bash
pip install -r requirements.txt
playwright install chromium --with-deps
```

> `--with-deps` downloads the OS-level libraries Chromium needs (only required once).

### 5. Configure your `.env`

```bash
cp .env.example .env
nano .env           # or use any text editor
```

Fill in the **two required** variables at minimum:

```dotenv
TELEGRAM_BOT_TOKEN=123456789:ABCDefGhIJKlmNoPQRsTUVwxyZ
ADMIN_CHAT_ID=987654321
```

See `.env.example` for all available options.

### 6. Run

```bash
python bot.py
```

Send `/start` to your bot on Telegram. You should receive a startup confirmation message.

---

## 🌐 Proxy Configuration

Add proxies to `.env` as a comma-separated list:

```dotenv
PROXIES=http://user:pass@proxy1.example.com:8080,socks5://user:pass@proxy2.example.com:1080
```

- HTTP and SOCKS5 proxies are both supported.
- The bot automatically rotates through the list on any Cloudflare block.
- **Strongly recommended**: Use residential rotating proxies (e.g., Bright Data, Smartproxy, Oxylabs) for best results against Cloudflare.

---

## 🤖 Bot Commands

| Command | Description |
|---|---|
| `/start` | Confirm the bot is running, show monitored URL |
| `/status` | Uptime, total DB count, new listings this session, last check time |
| `/set_url [URL]` | Change the monitored list.am URL dynamically |
| `/stop_loop` | Pause the scraper (bot stays online, just stops checking) |
| `/start_loop` | Resume a paused scraper |

**Example — monitor a specific filtered search:**
```
/set_url https://www.list.am/category/56?cmtype=1&price1=200&price2=500
```

---

## 🔒 Monitoring URL Examples

| Category | URL |
|---|---|
| All Real Estate | `https://www.list.am/category/56` |
| Apartments for Rent | `https://www.list.am/category/60` |
| Apartments for Sale | `https://www.list.am/category/59` |
| Houses for Sale | `https://www.list.am/category/63` |

---

## 🐳 Running 24/7 — Docker (Recommended)

```bash
# Build and start
docker compose up -d

# View logs
docker compose logs -f listbot

# Stop
docker compose down
```

The SQLite database is persisted in a `./data/` volume on your host machine.

---

## 🐳 Running 24/7 — systemd (Linux VPS)

1. Edit `listbot.service` and replace `YOUR_LINUX_USERNAME` with your actual username.
2. Copy to systemd:
   ```bash
   sudo cp listbot.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable listbot
   sudo systemctl start listbot
   ```
3. Check status:
   ```bash
   sudo systemctl status listbot
   journalctl -u listbot -f
   ```

---

## 🟢 Running 24/7 — PM2 (Node.js process manager)

```bash
npm install -g pm2

# Start
pm2 start "python bot.py" --name listbot --cwd /path/to/listbot

# View logs
pm2 logs listbot

# Save process list & auto-start on reboot
pm2 save
pm2 startup
```

---

## 🛡️ Security Notes

- **Never** commit your `.env` file — it's in `.gitignore`.
- The bot ignores all Telegram messages from users other than `ADMIN_CHAT_ID`.
- All secrets are loaded at runtime from environment variables, not hardcoded.

---

## ⚙️ How the Stealth Scraper Works

```
┌─────────────────────────────────────────────────────┐
│                   Scrape Cycle                       │
│                                                     │
│  1. Launch Chromium (headless, patched navigator)   │
│  2. Apply random User-Agent + viewport              │
│  3. Set proxy (if configured)                       │
│  4. Navigate to target URL                          │
│  5. Check HTTP status + page HTML for CF markers    │
│     ├── Blocked? → rotate proxy, exponential sleep  │
│     └── OK? → proceed                               │
│  6. Human mimicry: mouse drift + random scroll      │
│  7. Parse listing cards from DOM                    │
│  8. Close browser (fresh context next time)         │
│  9. For each listing: DB dedup check                │
│     ├── Exists? → skip                              │
│     └── New? → save to DB + send Telegram alert     │
│ 10. Sleep: random(45s – 90s)                        │
│ 11. Go to step 1                                    │
└─────────────────────────────────────────────────────┘
```

### Exponential Back-off on Blocks

| Attempt | Wait |
|---------|------|
| 1st block | 120s |
| 2nd block | 240s |
| 3rd block | 480s |
| 4th block | 900s (cap) |
| 5th block | Give up this cycle, retry next scheduled cycle |

---

## 📋 Telegram Alert Format

```
🏠 New Real Estate Listing!

📌 Title: 3-bedroom apartment in Kentron
💰 Price: 850 USD/month
🕐 Posted: 5 minutes ago
🔗 Link: https://www.list.am/item/12345678
[photo attached]
```

---

## 🔧 Troubleshooting

| Problem | Solution |
|---|---|
| Bot doesn't respond | Verify `TELEGRAM_BOT_TOKEN` and `ADMIN_CHAT_ID` in `.env` |
| Always getting CF blocked | Add residential proxies via `PROXIES=` in `.env` |
| No listings parsed (0 found) | Run with `HEADLESS=false` to see the browser. Check if list.am changed their HTML selectors |
| SQLite locked error | Use PostgreSQL for multi-process setups |
| Playwright browser not found | Run `playwright install chromium --with-deps` |

---

## 📜 License

MIT — use freely, deploy responsibly.
# listbot
