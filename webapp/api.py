"""
webapp/api.py — FastAPI REST API for the ListBot Telegram Mini App.
Serves as an isolated backend alongside the existing aiogram bot.
"""

import json
import logging
import time
from pathlib import Path

from fastapi import FastAPI, Depends, HTTPException, Header, Query, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

import config as bot_config
import database
from pdf_brochure import generate_brochure_pdf
from webapp.auth import (
    _verify_init_data,
    create_download_token,
    get_current_user_id,
    verify_download_token,
)
from webapp.config import TELEGRAM_BOT_TOKEN, WEBAPP_URL

logger = logging.getLogger(__name__)

app = FastAPI(title="ListBot WebApp API", version="1.0.0")

# ── CORS — allow the Mini App origin (any HTTPS origin is fine for TG) ──────
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Static file directories ──────────────────────────────────────────────────
BASE_DIR = bot_config.BASE_DIR
webapp_static = BASE_DIR / "webapp" / "static"
saved_images_dir = BASE_DIR / "saved_images"
generated_pdfs_dir = BASE_DIR / "generated_pdfs"

saved_images_dir.mkdir(parents=True, exist_ok=True)
generated_pdfs_dir.mkdir(parents=True, exist_ok=True)

# Mount API-accessible file directories only (NOT at / — that would shadow routes)
app.mount("/saved_images", StaticFiles(directory=str(saved_images_dir)), name="saved_images")
app.mount("/pdfs", StaticFiles(directory=str(generated_pdfs_dir)), name="generated_pdfs")


# ── Helpers ─────────────────────────────────────────────────────────────────

def _listing_to_dict(listing) -> dict:
    """Convert a SavedListing ORM row to a safe JSON dict."""
    image_list = []
    if listing.image_paths:
        try:
            image_list = json.loads(listing.image_paths)
        except (json.JSONDecodeError, TypeError):
            image_list = []
    # Make image paths relative so the frontend can fetch them
    # Paths are stored as absolute; convert to /saved_images/<listing_id>/<file>
    rel_images = []
    for p in image_list:
        p_obj = Path(p)
        if p_obj.exists():
            try:
                rel = p_obj.relative_to(saved_images_dir)
                rel_images.append(f"/saved_images/{rel}")
            except ValueError:
                rel_images.append(p)
    return {
        "id": listing.id,
        "user_id": listing.user_id,
        "listing_id": listing.listing_id,
        "title": listing.title,
        "price": listing.price,
        "full_address": listing.full_address,
        "owner_name": listing.owner_name,
        "phone": listing.phone,
        "description": listing.description,
        "note": listing.note,
        "timestamp": listing.timestamp,
        "image_paths": rel_images,
        "saved_at": listing.saved_at.isoformat() if listing.saved_at else None,
    }


def _pdf_to_dict(pdf, user_id: int | None = None) -> dict:
    """Convert a GeneratedPdf ORM row to a safe JSON dict.

    If *user_id* is provided a short-lived signed token is embedded in the
    download URL so that Telegram's native ``WebApp.downloadFile()`` (which
    cannot send custom HTTP headers) can fetch the file without the
    ``X-Telegram-Init-Data`` header.
    """
    token_qs = ""
    if user_id is not None:
        token = create_download_token(pdf.id, user_id, TELEGRAM_BOT_TOKEN)
        token_qs = f"?token={token}"
    return {
        "id": pdf.id,
        "user_id": pdf.user_id,
        "listing_id": pdf.listing_id,
        "version": pdf.version,
        "title": pdf.title,
        "price": pdf.price,
        "generated_at": pdf.generated_at.isoformat() if pdf.generated_at else None,
        "download_url": f"/api/pdfs/{pdf.id}/download{token_qs}",
    }


# ── Endpoints ───────────────────────────────────────────────────────────────


@app.get("/api/health")
async def health_check():
    return {"status": "ok", "timestamp": time.time()}


# ── Saved listings ──────────────────────────────────────────────────────────


@app.get("/api/saved")
async def list_saved_listings(
    offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    q: str | None = Query(None, alias="q"),
    user_id: int = Depends(get_current_user_id),
):
    """List saved listings with optional search."""
    if q and q.strip():
        rows = await database.search_saved_listings(user_id, q.strip())
        # Apply offset/limit after search (search returns full list)
        total = len(rows)
        rows = rows[offset : offset + limit]
    else:
        total = await database.count_saved_listings(user_id)
        rows = await database.list_saved_listings(user_id, offset=offset, limit=limit)
    items = [_listing_to_dict(r) for r in rows]
    return {"items": items, "total": total, "offset": offset, "limit": limit}


@app.get("/api/saved/{saved_id}")
async def get_saved_listing(
    saved_id: int,
    user_id: int = Depends(get_current_user_id),
):
    """Full detail of one saved listing."""
    listing = await database.get_saved_listing_by_id(user_id, saved_id)
    if listing is None:
        raise HTTPException(status_code=404, detail="Saved listing not found.")
    return _listing_to_dict(listing)


@app.delete("/api/saved/{saved_id}")
async def delete_saved_listing(
    saved_id: int,
    user_id: int = Depends(get_current_user_id),
):
    """Delete a saved listing (row + image files on disk)."""
    ok = await database.delete_saved_listing(user_id, saved_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Saved listing not found.")
    return {"ok": True}


# ── Generated PDFs ──────────────────────────────────────────────────────────


@app.get("/api/pdfs")
async def list_generated_pdfs(
    user_id: int = Depends(get_current_user_id),
):
    """List all generated PDFs for the authenticated user."""
    rows = await database.list_generated_pdfs(user_id)
    items = [_pdf_to_dict(r, user_id=user_id) for r in rows]
    return {"items": items, "total": len(items)}


@app.get("/api/pdfs/{pdf_id}/download")
async def download_pdf(
    pdf_id: int,
    token: str | None = Query(None),
    x_telegram_init_data: str | None = Header(None, alias="X-Telegram-Init-Data"),
):
    """Download a previously generated PDF file.

    Accepts either:
    * ``X-Telegram-Init-Data`` header (used by ``apiFetch`` calls), or
    * a short-lived signed ``token`` query parameter (used by
      ``Telegram.WebApp.downloadFile()`` which cannot send custom headers).
    """
    user_id: int | None = None
    # Try header-based auth first
    if x_telegram_init_data:
        data = _verify_init_data(x_telegram_init_data, TELEGRAM_BOT_TOKEN)
        if data:
            user_info = data.get("user")
            if isinstance(user_info, dict):
                user_id = user_info.get("id")
    # Fall back to signed download token
    if user_id is None and token:
        payload = verify_download_token(token, TELEGRAM_BOT_TOKEN)
        if payload and payload.get("pdf_id") == pdf_id:
            user_id = payload.get("user_id")
    if user_id is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required.")
    pdf = await database.get_generated_pdf(pdf_id, user_id)
    if pdf is None:
        raise HTTPException(status_code=404, detail="PDF not found.")
    pdf_path = Path(pdf.file_path)
    if not pdf_path.exists():
        raise HTTPException(status_code=404, detail="PDF file not found on disk.")
    return FileResponse(
        str(pdf_path),
        media_type="application/pdf",
        filename=pdf_path.name,
    )


@app.post("/api/pdfs/generate")
async def generate_pdf(
    body: dict,
    user_id: int = Depends(get_current_user_id),
):
    """
    Generate a PDF from a saved listing.

    Request body:
      - saved_id: int  (the saved_listings row id)
      - version: "client" | "agent"

    Calls the existing generate_brochure_pdf function (from pdf_brochure.py)
    and persists the result.
    """
    saved_id = body.get("saved_id")
    version = body.get("version")
    if not saved_id or version not in ("client", "agent"):
        raise HTTPException(status_code=400, detail="saved_id (int) and version ('client'|'agent') required.")

    listing = await database.get_saved_listing_by_id(user_id, saved_id)
    if listing is None:
        raise HTTPException(status_code=404, detail="Saved listing not found.")

    is_agent = version == "agent"

    # Build scraped_data from what the saved listing has
    scraped_data = {
        "title": listing.title or "",
        "price": listing.price or "",
        "link": f"https://www.list.am/item/{listing.listing_id}",
        "timestamp": listing.timestamp or "",
        "phone": listing.phone or "",
    }

    try:
        pdf_bytes, area_sqm, phone_out, full_address, owner_name = await generate_brochure_pdf(
            listing_id=listing.listing_id,
            title=listing.title or "N/A",
            price=listing.price or "N/A",
            timestamp=listing.timestamp or "N/A",
            phone=listing.phone or "",
            is_agent_version=is_agent,
            user_id=user_id,
            scraped_data=scraped_data,
        )
    except Exception as exc:
        logger.error("[WebApp API] PDF generation failed for saved_id=%d: %s", saved_id, exc)
        raise HTTPException(status_code=500, detail=f"PDF generation failed: {exc}")

    # Persist to disk (deterministic filename → overwrites on regenerate)
    user_pdf_dir = generated_pdfs_dir / str(user_id)
    user_pdf_dir.mkdir(parents=True, exist_ok=True)
    pdf_filename = f"{listing.listing_id}_{version}.pdf"
    pdf_path = user_pdf_dir / pdf_filename
    with open(pdf_path, "wb") as f:
        f.write(pdf_bytes)

    p = await database.save_generated_pdf(
        user_id=user_id,
        listing_id=listing.listing_id,
        version=version,
        file_path=str(pdf_path),
        title=listing.title or "N/A",
        price=listing.price or "N/A",
    )

    return {"ok": True, "pdf": _pdf_to_dict(p, user_id=user_id)}


# ── Startup/shutdown ────────────────────────────────────────────────────────

@app.on_event("startup")
async def startup():
    # Ensure DB is initialised (idempotent — will no-op if already done)
    import sys
    if "database" in sys.modules and database.engine is None:
        await database.init_db()
    logger.info("[WebApp API] FastAPI server started.")


# ── SPA frontend catch-all (must be LAST — after all API routes) ────────────


@app.get("/{full_path:path}")
async def serve_frontend(full_path: str):
    """Serve static frontend files; SPA fallback to index.html."""
    if not full_path or full_path == "/":
        full_path = "index.html"
    # Resolve and guard against directory traversal
    file_path = (webapp_static / full_path).resolve()
    try:
        file_path.relative_to(webapp_static.resolve())
    except ValueError:
        raise HTTPException(status_code=404)
    if file_path.is_file():
        return FileResponse(str(file_path))
    # SPA fallback
    index = (webapp_static / "index.html").resolve()
    return FileResponse(str(index))
