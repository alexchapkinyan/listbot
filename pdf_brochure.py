"""
pdf_brochure.py — White-label PDF brochure generator for real-estate listings.

Generates a clean A4 PDF with:
  - DejaVuSans for full Armenian/Unicode rendering
  - No header placeholders or List.am branding
  - 2-column image grid (bottom 8% cropped to remove watermarks)
  - Full structured specs table instead of raw description
"""

import asyncio
import io
import logging
import os
import re
from pathlib import Path
from typing import Optional

from bs4 import BeautifulSoup
from curl_cffi.requests import AsyncSession

logger = logging.getLogger(__name__)


# ── DejaVuSans font ───────────────────────────────────────────────────────────

def _find_dejavu_font() -> str:
    local_paths = [
        Path("/app/DejaVuSans.ttf"),
        Path("./DejaVuSans.ttf"),
        Path(__file__).parent / "DejaVuSans.ttf",
    ]
    for p in local_paths:
        if p.exists():
            return str(p.absolute())
    try:
        import fpdf
        pkg_dir = Path(fpdf.__file__).parent
        for c in [
            pkg_dir / "fonts" / "DejaVuSans.ttf",
            pkg_dir / "fonts" / "dejavu-sans" / "DejaVuSans.ttf",
        ]:
            if c.exists():
                return str(c)
    except Exception:
        pass
    for s in [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/DejaVuSans.ttf",
        "/Library/Fonts/DejaVuSans.ttf",
    ]:
        if os.path.exists(s):
            return s
    logger.info("DejaVuSans.ttf not found — downloading fallback…")
    dest = Path("/app/DejaVuSans.ttf")
    try:
        import urllib.request
        urllib.request.urlretrieve(
            "https://raw.githubusercontent.com/pyfpdf/fpdf2/master/test/fonts/DejaVuSans.ttf",
            str(dest),
        )
        if dest.exists():
            return str(dest)
    except Exception as e:
        logger.error("Font download failed: %s", e)
    raise FileNotFoundError("DejaVuSans.ttf not found and download failed.")


# ── Spec group ordering & classification ──────────────────────────────────────

_GROUP_ORDER = {
    "Հիմնական": 0,
    "Շենք": 1,
    "Կայանատեղի": 2,
    "Կենցաղ. Տեխ.": 3,
    "Տեսարան": 4,
    "Այլ": 5
}


def _classify_group(rows: list) -> str:
    """Classify listing spec group by checking Armenian keyword matches in its items."""
    all_text = " ".join(" ".join(row) for row in rows).lower()
    
    if any(kw in all_text for kw in ["մակերես", "հարկ", "առաստաղ", "սենյակ"]):
        return "Հիմնական"
    if any(kw in all_text for kw in ["դեպի", "տեսարան"]):
        return "Տեսարան"
    if any(kw in all_text for kw in ["օդորակիչ", "սառնարան", "սալօջախ", "լվացքի", "սպասք", "չորացնող"]):
        return "Կենցաղ. Տեխ."
    if any(kw in all_text for kw in ["կայանատեղի", "ավտոտնակ", "բացօթյա", "ծածկապատ"]):
        return "Կայանատեղի"
    if any(kw in all_text for kw in ["շինության", "նորակառույց", "վերելակ", "դոմոֆոն", "դռնապահ", "խաղահրապարակ"]):
        return "Շենք"
    
    return "Այլ"


# ── Listing detail scraper ────────────────────────────────────────────────────

async def _scrape_listing_detail(listing_id: str) -> dict:
    page_url = f"https://www.list.am/item/{listing_id}"
    phone_url = f"https://www.list.am/rtam?i={listing_id}&_rtt=1"
    
    result: dict = {
        "area_sqm": "",
        "gallery_urls": [],
        "spec_groups": [],
        "full_address": "",
        "description": "",
        "phone": "",
        "owner_name": "Սեփականատեր"
    }

    headers = {
        "Referer":           page_url,
        "X-Requested-With":  "XMLHttpRequest",
        "Accept":            "text/html, */*",
    }

    try:
        async with AsyncSession(impersonate="chrome124") as s:
            # Fetch listing detail page and phone endpoint concurrently
            page_task = asyncio.wait_for(s.get(page_url, timeout=12), timeout=15)
            phone_task = asyncio.wait_for(s.get(phone_url, headers=headers, timeout=8), timeout=10)
            
            page_resp, phone_resp = await asyncio.gather(page_task, phone_task, return_exceptions=True)

            # 1. Parse phone number
            if not isinstance(phone_resp, Exception) and phone_resp.status_code == 200 and phone_resp.text:
                phone_soup = BeautifulSoup(phone_resp.text, "lxml")
                tel_links = phone_soup.select("a[href^='tel:']")
                for a in tel_links:
                    raw = a.get("href", "").replace("tel:", "").strip()
                    if raw and re.match(r"[\d\+\(\)]{6,}", raw):
                        result["phone"] = raw
                        break
                if not result["phone"]:
                    phone_el = phone_soup.select_one(".phone-number")
                    if phone_el:
                        result["phone"] = phone_el.get_text(strip=True)

            if isinstance(page_resp, Exception) or page_resp.status_code != 200 or not page_resp.text:
                return result

            soup = BeautifulSoup(page_resp.text, "lxml")
            raw_html = page_resp.text

            # Location
            loc_el = soup.select_one(".loc, .post-location-title")
            if loc_el:
                result["full_address"] = loc_el.get_text(strip=True)

            # Owner Name
            owner_el = soup.select_one(".username .nmsp")
            if not owner_el:
                owner_el = soup.select_one(".username a.n")
            if owner_el:
                result["owner_name"] = owner_el.get_text(strip=True)

            # Description
            desc_el = soup.select_one(".vi-desc, .vi .de, div.body, .dp")
            if desc_el:
                result["description"] = desc_el.get_text(separator="\n", strip=True)

            # Gallery: regex over raw HTML, deduplicate by image ID, prefer .jpg
            # list.am uses both s.list.am and img.list.am CDN hostnames
            matches = re.findall(r'//(?:s\d*|img)\.list\.am/f/([^\s"\'>< ),;]+)', raw_html)
            seen_ids: set = set()
            gallery_urls: list = []
            for m in matches:
                img_id = m.rsplit(".", 1)[0]
                if img_id in seen_ids or "avatar" in m or "banner" in m:
                    continue
                seen_ids.add(img_id)
                gallery_urls.append(f"https://s.list.am/f/{img_id}.jpg")
            if not gallery_urls:
                for meta in soup.find_all("meta", property="og:image"):
                    content = meta.get("content", "")
                    if content:
                        gallery_urls.append(content)
                        break
            result["gallery_urls"] = gallery_urls

            # Spec groups — only scrape ACTIVE (non-disabled) attribute items.
            # list.am uses class="at2 disabled" for unchecked amenities/views.
            # We must only include div.at2 elements that do NOT have 'disabled' class.
            groups = soup.select("div.attr.g.new")
            spec_groups = []
            for group in groups:
                rows = []
                for item in group.select(".at2"):
                    # Skip disabled (unchecked) items
                    if "disabled" in item.get("class", []):
                        continue
                    wrapper = item.select_one(".bo34.attr-info-wraper")
                    if not wrapper:
                        continue
                    raw_parts = [t.strip() for t in wrapper.get_text(separator="|||").split("|||") if t.strip()]
                    if not raw_parts:
                        continue
                    if len(raw_parts) >= 2:
                        first, second = raw_parts[0], raw_parts[1]
                        # Heuristic: if first part starts with a digit or unit char,
                        # it's the value (e.g. "58 քմ", "4", "2.7 մ").
                        # In that case swap so we have [label, value] order.
                        first_char = first[0] if first else ""
                        if first_char.isdigit() or first_char in ("+", "-"):
                            parts = [second, first]  # swap: [label, value]
                        else:
                            parts = [first, second]  # already [label, value]
                        # Detect area: label contains 'մակերես'
                        if "մակերես" in parts[0].lower() and not result["area_sqm"]:
                            # value is in parts[1], strip parenthetical suffixes
                            area_raw = re.sub(r'\(.*?\)', '', parts[1]).strip()
                            result["area_sqm"] = area_raw
                    else:
                        parts = raw_parts  # single-value checkmark items
                    rows.append(parts)
                if rows:
                    label = _classify_group(rows)
                    spec_groups.append((label, rows))

            # Sort specification groups to display in standard logical order
            spec_groups.sort(key=lambda x: _GROUP_ORDER.get(x[0], 99))
            result["spec_groups"] = spec_groups

    except Exception as e:
        logger.warning("[Brochure] Detail scrape failed for %s: %s", listing_id, e)

    return result



# ── Image helpers ─────────────────────────────────────────────────────────────

async def _download_image(url: str, session: AsyncSession) -> Optional[bytes]:
    try:
        r = await asyncio.wait_for(session.get(url, timeout=10), timeout=12)
        if r.status_code == 200 and r.content:
            return bytes(r.content)
    except Exception as e:
        logger.debug("[Brochure] Download failed (%s): %s", url, e)
    return None


def _process_image(img_bytes: bytes, crop: bool = True) -> Optional[bytes]:
    """Convert to JPEG and optionally crop top (10%) and right (8%) to remove all List.am watermarks."""
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(img_bytes))
        if img.mode != "RGB":
            img = img.convert("RGB")
        w, h = img.size
        
        if crop:
            # Crop 10% from top and 8% from right edges, leaving bottom intact
            crop_top = max(1, int(h * 0.10))
            crop_right = max(1, int(w * 0.08))
            img = img.crop((0, crop_top, w - crop_right, h))
        
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=88)
        return out.getvalue()
    except Exception as e:
        logger.warning("[Brochure] Image processing failed: %s", e)
    return None



# ── PDF layout helpers ────────────────────────────────────────────────────────

def _draw_section_header(pdf, label: str, y: float, margin: float, cw: float) -> float:
    pdf.set_draw_color(60, 60, 60)
    pdf.set_line_width(0.25)
    pdf.line(margin, y, margin + cw, y)
    y += 2
    pdf.set_font("DejaVu", style="B", size=9)
    pdf.set_text_color(20, 20, 20)
    pdf.set_xy(margin, y)
    pdf.cell(cw, 6, label.upper(), align="L")
    return y + 7


def _draw_spec_row(pdf, parts: list, y: float, margin: float, cw: float) -> float:
    half = cw / 2
    if len(parts) == 1:
        pdf.set_xy(margin, y)
        pdf.set_font("DejaVu", style="B", size=8.5)
        pdf.set_text_color(25, 25, 25)
        pdf.cell(cw, 5.5, "\u2713  " + parts[0], align="L")
    else:
        pdf.set_xy(margin, y)
        pdf.set_font("DejaVu", size=8.5)
        pdf.set_text_color(110, 110, 110)
        pdf.cell(half, 5.5, parts[0], align="L")
        pdf.set_xy(margin + half, y)
        pdf.set_font("DejaVu", style="B", size=8.5)
        pdf.set_text_color(20, 20, 20)
        pdf.cell(half, 5.5, parts[1], align="L")
    return y + 5.5


# ── Main PDF generator ────────────────────────────────────────────────────────

async def generate_brochure_pdf(
    listing_id: str,
    title: str,
    price: str,
    timestamp: str,
    is_agent_version: bool = False,
) -> tuple:
    """
    Return (pdf_bytes: bytes, area_sqm: str).
    If is_agent_version is True: includes owner phone, original link, exact address, and description.
    If is_agent_version is False: white-label version, crops watermarks, keeps address general.
    """
    from fpdf import FPDF

    detail = await _scrape_listing_detail(listing_id)

    # Download + process images (no crop for agent version)
    images_data: list = []
    if detail["gallery_urls"]:
        async with AsyncSession(impersonate="chrome124") as s:
            raw_results = await asyncio.wait_for(
                asyncio.gather(*[_download_image(u, s) for u in detail["gallery_urls"]], return_exceptions=True),
                timeout=45,
            )
        for r in raw_results:
            if isinstance(r, bytes) and r:
                processed = _process_image(r, crop=True)
                if processed:
                    images_data.append(processed)

    # Init PDF
    font_path = _find_dejavu_font()
    pdf = FPDF(orientation="P", unit="mm", format="A4")
    pdf.set_auto_page_break(auto=True, margin=16)
    pdf.add_font("DejaVu", style="",  fname=font_path)
    pdf.add_font("DejaVu", style="B", fname=font_path)
    pdf.add_page()

    W      = pdf.w
    MARGIN = 16
    CW     = W - 2 * MARGIN

    # ── Red banner for Agent version ──────────────────────────────────────────
    initial_y = 14
    if is_agent_version:
        pdf.set_fill_color(180, 40, 40)
        pdf.rect(0, 0, W, 8, style="F")
        pdf.set_font("DejaVu", style="B", size=8)
        pdf.set_text_color(255, 255, 255)
        pdf.set_xy(MARGIN, 2)
        pdf.cell(CW, 4, "ԳՈՐԾԱԿԱԼԻ ՏԱՐԲԵՐԱԿ — ԱՆՁՆԱԿԱՆ ՕԳՏԱԳՈՐԾՄԱՆ ՀԱՄԱՐ", align="C")
        initial_y = 18

    # Title
    y = initial_y
    pdf.set_xy(MARGIN, y)
    pdf.set_font("DejaVu", style="B", size=17)
    pdf.set_text_color(15, 15, 15)
    pdf.multi_cell(CW, 9, title, align="L")
    y = pdf.get_y() + 3

    # Price chip
    if price:
        price_text = "  " + price + "  "
        pdf.set_font("DejaVu", style="B", size=13)
        pw = pdf.get_string_width(price_text) + 4
        pdf.set_fill_color(20, 20, 20)
        pdf.set_text_color(200, 170, 110)
        pdf.set_xy(MARGIN, y)
        pdf.cell(pw, 8, price_text, fill=True, align="C")
        y += 11

    # Meta line: location, sqm, date
    meta_parts = []
    
    # Dynamic location processing
    # Client version shows region/city + neighborhood (no specific street/house number)
    # Agent version shows the full address
    full_addr = detail.get("full_address", "")
    if is_agent_version:
        if full_addr:
            meta_parts.append("Հասցե՝ " + full_addr)
    else:
        # Client: parse district (neighborhood) from title, and city/region from full_addr
        district = ""
        if " — " in title:
            district = title.split(" — ")[-1].strip()
        
        city_region = ""
        if "," in full_addr:
            parts = [p.strip() for p in full_addr.split(",")]
            city_region = parts[-1]
            if len(parts) >= 3:
                district = parts[-2]
        else:
            city_region = full_addr.strip()
            
        loc_parts = []
        if city_region:
            loc_parts.append(city_region)
        if district and district not in loc_parts:
            loc_parts.append(district)
            
        if loc_parts:
            meta_parts.append(", ".join(loc_parts))

    if detail["area_sqm"]:
        meta_parts.append("M\u00b2 " + detail["area_sqm"])
    if timestamp:
        meta_parts.append(timestamp.split("|")[0].strip())
        
    if meta_parts:
        pdf.set_font("DejaVu", size=8.5)
        pdf.set_text_color(100, 100, 100)
        pdf.set_xy(MARGIN, y)
        pdf.cell(CW, 5, "  \u2022  ".join(meta_parts), align="L")
        y += 7

    # ── Agent details section ─────────────────────────────────────────────────
    if is_agent_version:
        pdf.set_draw_color(180, 40, 40)
        pdf.set_line_width(0.35)
        pdf.line(MARGIN, y, W - MARGIN, y)
        y += 3
        
        # Phone
        pdf.set_font("DejaVu", style="B", size=9)
        pdf.set_text_color(30, 30, 30)
        pdf.set_xy(MARGIN, y)
        phone_val = detail.get("phone") or "N/A"
        owner_name = detail.get("owner_name") or "Սեփականատեր"
        pdf.cell(CW, 5, f"Հեռախոս ({owner_name})՝ {phone_val}", align="L")
        y += 5.5
        
        # Original URL
        pdf.set_font("DejaVu", size=8.5)
        pdf.set_text_color(20, 50, 150)
        pdf.set_xy(MARGIN, y)
        item_url = f"https://www.list.am/item/{listing_id}"
        pdf.cell(CW, 5, f"Հղում՝ {item_url}", align="L")
        y += 6


    # Divider
    pdf.set_draw_color(210, 210, 210)
    pdf.set_line_width(0.3)
    pdf.line(MARGIN, y, W - MARGIN, y)
    y += 5

    # ── Description (Agent version only) ──────────────────────────────────────
    if is_agent_version:
        desc = detail.get("description", "").strip()
        if desc:
            if y + 25 > pdf.h - MARGIN:
                pdf.add_page()
                y = MARGIN
            y = _draw_section_header(pdf, "Նկարագրություն (Գործակալի համար)", y, MARGIN, CW)
            pdf.set_font("DejaVu", size=8.5)
            pdf.set_text_color(60, 60, 60)
            pdf.set_xy(MARGIN, y)
            pdf.multi_cell(CW, 5, desc, align="L")
            y = pdf.get_y() + 6

    # Specs table
    for group_label, rows in detail["spec_groups"]:
        if not rows:
            continue
        if y + 14 > pdf.h - MARGIN:
            pdf.add_page()
            y = MARGIN
        y = _draw_section_header(pdf, group_label, y, MARGIN, CW)

        kv_rows     = [r for r in rows if len(r) >= 2]
        single_rows = [r for r in rows if len(r) == 1]

        for row in kv_rows:
            if y + 6 > pdf.h - MARGIN:
                pdf.add_page()
                y = MARGIN
            y = _draw_spec_row(pdf, row, y, MARGIN, CW)

        half = CW / 2
        i = 0
        while i < len(single_rows):
            if y + 6 > pdf.h - MARGIN:
                pdf.add_page()
                y = MARGIN
            pdf.set_xy(MARGIN, y)
            pdf.set_font("DejaVu", style="B", size=8.5)
            pdf.set_text_color(25, 25, 25)
            pdf.cell(half, 5.5, "\u2713  " + single_rows[i][0], align="L")
            if i + 1 < len(single_rows):
                pdf.set_xy(MARGIN + half, y)
                pdf.cell(half, 5.5, "\u2713  " + single_rows[i+1][0], align="L")
            y += 5.5
            i += 2

        y += 4

    # Image grid on dedicated page — full-width, one per row, max size
    if images_data:
        pdf.add_page()
        pdf.set_auto_page_break(auto=False)

        GAP   = 5
        IMG_W = CW                      # Full content width (~178 mm)
        IMG_H = round(IMG_W * 0.67)     # 2:3 landscape ratio → ~119 mm per image

        current_y = MARGIN
        for idx, img_bytes in enumerate(images_data):
            # Start new page if this image won't fit
            if current_y + IMG_H > pdf.h - MARGIN:
                pdf.add_page()
                pdf.set_auto_page_break(auto=False)
                current_y = MARGIN

            try:
                pdf.image(io.BytesIO(img_bytes), x=MARGIN, y=current_y, w=IMG_W, h=IMG_H, type="JPEG", keep_aspect_ratio=True)
            except Exception as e:
                logger.debug("[Brochure] Embed img %d failed: %s", idx, e)
                pdf.set_fill_color(235, 235, 235)
                pdf.rect(MARGIN, current_y, IMG_W, IMG_H, style="F")

            current_y += IMG_H + GAP

    return bytes(pdf.output()), detail["area_sqm"], detail["full_address"], detail["owner_name"]

