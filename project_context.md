# ListBot — Project Context for AI Assistants

## Overview

ListBot is a Telegram bot that monitors Armenian real-estate listings from list.am, notifies users in real-time, and lets them save listings + generate PDF brochures. It uses:

- **aiogram 3.10** — Telegram bot framework (polling, no webhooks)
- **Async SQLAlchemy + SQLite** — per-user data, saved listings, generated PDFs
- **curl_cffi / Playwright** — scraping list.am with Cloudflare bypass
- **fpdf2** — PDF brochure generation (two variants: client "white-label" and agent "detailed")
- **FastAPI + Uvicorn** — REST API backend for the Mini App
- **Telegram Mini App (WebApp)** — frontend SPA (vanilla JS, CSS, HTML)

## File Layout

```
/Users/alexchapkinyan/Desktop/listbot/
├── bot.py                 # Main bot: handlers, scraper orchestration, PDF callbacks
├── database.py            # Async SQLAlchemy ORM: User, SavedListing, GeneratedPdf, etc.
├── config.py              # Central settings (token, DB URL, WEBAPP_URL, etc.)
├── pdf_brochure.py        # PDF generation logic (fpdf2)
├── scraper.py             # list.am scraping logic
├── auth.py                # Telegram login flow (remote browser login)
├── requirements.txt       # Python deps
├── webapp/
│   ├── __init__.py
│   ├── config.py          # WebApp-specific settings (port, token re-export)
│   ├── auth.py            # HMAC-SHA256 initData verification for Mini App
│   ├── api.py             # FastAPI app: all REST endpoints + SPA catch-all
│   └── static/
│       ├── index.html     # SPA shell
│       ├── app.js         # Frontend logic (fetch, search, PDF gen/download)
│       └── style.css      # TG theme-adaptive CSS
├── generated_pdfs/        # PDF files on disk (one per user_id subfolder)
├── saved_images/          # Listing images on disk
```

## How the Mini App Works

### Frontend (Telegram Mini App SPA)
- **`webapp/static/index.html`** — SPA shell with `<script src="https://telegram.org/js/telegram-web-app.js">`, two tabs (saved listings, PDFs), search bar, card grid, modal overlay, toast notifications.
- **`webapp/static/app.js`** — IIFE. Initializes `Telegram.WebApp` (ready/expand), uses `tg.initData` as auth token (sent as `X-Telegram-Init-Data` header). Two tabs: "saved" (paginated grid of saved listings) and "pdfs" (client/agent PDF lists). Key features:
  - **Live search** — 300ms debounce on input, request sequencing discards stale responses.
  - **Card grid** — listing cards with image, title, price, address, note, date, and action buttons ("Հաճախորդ" / "Գործակալ" PDF generate, trash delete).
  - **PDF generation** — POST to `/api/pdfs/generate`, shows spinner on the button, auto-downloads on success via `downloadPdf`, refreshes the PDFs tab.
  - **PDF download** — Uses `Telegram.WebApp.downloadFile()` (Mini App 8.0+), falls back to `openLink()` (unauth fallback noted with TODO).
  - **Delete** — confirm modal, DELETE to `/api/saved/{id}`.
  - **Skeleton loaders** — shimmer animation while data loads.
  - **No emoji** — all icons are inline SVG (monochrome, `currentColor`).
- **`webapp/static/style.css`** — Uses `--tg-theme-*` CSS variables for Telegram theme adaptation. Spacing scale (`--space-2/4/6/8/12/16/20/24`). Dark mode supported via `data-theme` attribute.

### Backend (FastAPI)
- **`webapp/api.py`** — FastAPI app listening on port 8000.
  - **Auth dependency** — `get_current_user_id` extracts user ID from HMAC-verified initData header.
  - **Endpoints**:
    - `GET /api/health` — health check
    - `GET /api/saved?offset=&limit=&q=` — paginated saved listings, optional search
    - `GET /api/saved/{id}` — single listing detail
    - `DELETE /api/saved/{id}` — delete listing + images
    - `GET /api/pdfs` — list all generated PDFs for user
    - `GET /api/pdfs/{id}/download` — download a PDF file (FileResponse)
    - `POST /api/pdfs/generate` — body: `{"saved_id": int, "version": "client"|"agent"}`. Calls `generate_brochure_pdf`, persists file to disk at `generated_pdfs/{user_id}/{listing_id}_{version}.pdf`, upserts DB record.
  - **Static mounts**: `/saved_images` and `/pdfs` serving local files.
  - **SPA catch-all**: `GET /{full_path:path}` — last route, serves static files or falls back to `index.html`.

### Auth (initData verification)
- **`webapp/auth.py`** — `_verify_init_data(init_data, bot_token)`:
  1. Parse query string, extract `hash` param
  2. Sort remaining key=value pairs alphabetically, join with `\n`
  3. Compute HMAC-SHA256 of `"WebAppData"` with bot token as key → get secret key
  4. Compute HMAC-SHA256 of data-check string with secret key
  5. Compare computed hash to provided hash
  6. Return parsed data dict on success, `None` on failure
- `get_current_user_id` FastAPI dependency — reads `X-Telegram-Init-Data` header, verifies, returns `user.id`.

### Bot-side Integration (`bot.py`)
- **`MenuButtonWebApp`** set on startup — persistent "Dashboard" button in chat menu.
- **`/dashboard` command** — sends inline keyboard with "Բացել Dashboard" WebApp button.
- **`/commands` command** — shows full command list (including `/dashboard` and `/commands`).
- PDF buttons removed from alert keyboards (`_build_pdf_keyboard`, `cb_save_listing`'s `new_kb`) — PDF generation now only via Mini App.
- **PDF callback persists to DB** — both `cb_pdf_client` and `cb_pdf_agent` save generated files to `generated_pdfs/` and call `database.save_generated_pdf()`.

## Database Tables

### `saved_listings`
| Column | Type | Notes |
|--------|------|-------|
| id | Integer PK | autoincrement |
| user_id | BigInteger | FK to users |
| listing_id | String(64) | list.am item ID |
| title | Text | listing title |
| price | String(128) | |
| full_address | Text | |
| owner_name | String(256) | |
| phone | String(128) | |
| description | Text | |
| spec_groups | Text | JSON list |
| image_paths | Text | JSON list of local absolute paths |
| note | Text | user-editable note |
| timestamp | Text | list.am timestamp |
| saved_at | DateTime | when saved |

Unique constraint: `(user_id, listing_id)`

### `generated_pdfs`
| Column | Type | Notes |
|--------|------|-------|
| id | Integer PK | autoincrement |
| user_id | BigInteger | |
| listing_id | String(64) | list.am item ID |
| version | String(16) | "client" or "agent" |
| file_path | Text | absolute path to PDF on disk |
| title | Text | |
| price | String(128) | |
| generated_at | DateTime | |

Unique constraint: `(user_id, listing_id, version)` — regenerating overwrites.

## PDF Generation (`pdf_brochure.py`)
- Two versions: **client** (white-label, no bot branding, phone number included) and **agent** (detailed with spec groups, agent info, disclaimer).
- Uses fpdf2. Generates A4 PDF with images, title, price, address, phone, description, spec groups.
- Called from both the bot (`cb_pdf_client`/`cb_pdf_agent`) and the Mini App API (`POST /api/pdfs/generate`).
- Deterministic filename: `{listing_id}_{version}.pdf` per user.

## Key Design Decisions
1. **No emoji in Mini App** — monochrome SVG icons instead (consistency with native TG appearance).
2. **Static mount ordering** — catch-all `/{full_path:path}` is registered last, after all `/api/*` routes, so API endpoints aren't shadowed.
3. **Deterministic PDF filenames** — regenerating overwrites the same file (upsert in DB).
4. **Search in Python** — SQLite's `LOWER()` is ASCII-only (breaks Armenian); search fetches all user rows and filters in Python.
5. **Request sequencing** — live search tracks a sequence number; stale responses are discarded to avoid race conditions.
6. **Skeleton loaders** — shown immediately on data fetch for perceived performance.

## Infrastructure
- Two systemd services: `listbot-webapp.service` (uvicorn) and `cloudflared-webapp.service` (Cloudflare Tunnel for HTTPS).
- `WEBAPP_URL` env var is the public HTTPS URL pointing to the Cloudflare tunnel endpoint.
- VPS deployment: VDS with Docker + Python venv.

---

## Instructions for AI Assistant

When I ask questions about the Mini App or PDF generation, please refer to the project context above. Use the file paths and line numbers to pinpoint exactly where changes should be made. Consider:

- **Mini App frontend**: files in `webapp/static/` — HTML structure, JS logic (download, search, PDF gen), CSS styling.
- **Mini App backend**: `webapp/api.py` — REST endpoints, auth, static mounts, SPA serving.
- **Auth**: `webapp/auth.py` — initData HMAC verification.
- **Bot handlers**: `bot.py` — `/dashboard`, `/commands`, PDF callback persist blocks, `MenuButtonWebApp`.
- **Database**: `database.py` — `GeneratedPdf` model, `SavedListing` model, `save_generated_pdf()` upsert, `update_saved_listing_note()`.
- **PDF generation**: `pdf_brochure.py` — fpdf2 brochure generation logic.
- **Config**: `config.py` — `WEBAPP_URL`, `webapp/config.py` — `API_PORT`, `TELEGRAM_BOT_TOKEN`.

Always consider auth scope — all API endpoints require valid `X-Telegram-Init-Data` header. The `openLink()` download fallback lacks auth headers and needs signed tokens to work outside the Mini App WebView.
