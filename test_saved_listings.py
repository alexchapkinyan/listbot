"""
Throwaway test of the saved-listings CRUD in database.py.
Run:  venv/bin/python3 test_saved_listings.py
"""
import asyncio
import json
import os
import sys
import shutil

sys.path.insert(0, os.path.dirname(__file__))
import database as db


SAMPLE_SNAPSHOT = {
    "title":         "Բնակարան վարձով Կենտրոնում",
    "price":         "1500$",
    "full_address":  "Երևան, Կենտրոն, Աբովյան 15",
    "owner_name":    "Կարեն",
    "phone":         "+374 99 123-456",
    "description":   "Հարմարավետ բնակարան քաղաքի կենտրոնում",
    "spec_groups":   [["Հիմնական", [["Մակերես", "65 մ²"], ["Հարկ", "4"]]]],
    "gallery_urls":  [
        "https://placehold.co/200x150/EEE/999?text=1",
        "https://placehold.co/200x150/EEE/999?text=2",
        "https://placehold.co/200x150/EEE/999?text=3",
    ],
}


async def main():
    await db.init_db()

    USER_ID = 999999
    LISTING_ID = "test-001"

    # ── Clean up any leftover from previous runs ───────────────────────────────
    existing = await db.list_saved_listings(USER_ID, offset=0, limit=100)
    for sl in existing:
        await db.delete_saved_listing(USER_ID, sl.id)
    saved_dir = os.path.join(os.path.dirname(__file__), "saved_images", LISTING_ID)
    if os.path.isdir(saved_dir):
        shutil.rmtree(saved_dir)

    # ── CREATE ─────────────────────────────────────────────────────────────────
    print("=== CREATE (save_listing) ===")
    row = await db.save_listing(USER_ID, LISTING_ID, SAMPLE_SNAPSHOT)
    assert row.id is not None, "No ID returned"
    print(f"  Saved listing id={row.id}, title={row.title}, listing_id={row.listing_id}")

    # Verify images were downloaded to disk
    image_paths = json.loads(row.image_paths)
    print(f"  Image paths ({len(image_paths)}):")
    for p in image_paths:
        exists = os.path.exists(p)
        print(f"    {p}  exists={exists}")
        assert exists, f"Image file missing: {p}"

    # ── LIST ───────────────────────────────────────────────────────────────────
    print("\n=== LIST (list_saved_listings) ===")
    listings = await db.list_saved_listings(USER_ID)
    print(f"  Found {len(listings)} listing(s)")
    assert len(listings) == 1
    assert listings[0].id == row.id

    # ── SEARCH ─────────────────────────────────────────────────────────────────
    print("\n=== SEARCH (search_saved_listings) ===")
    # Exact-case Armenian (matches stored capitalization)
    hits = await db.search_saved_listings(USER_ID, "Կենտրոն")
    print(f"  Search 'Կենտրոն' → {len(hits)} hit(s)")
    assert len(hits) >= 1
    for h in hits:
        print(f"    id={h.id} title={h.title}")

    # Mixed-case Armenian (lowercase query, capitalized stored — proves
    # Python str.lower() case-folding works for Armenian)
    hits_mixed = await db.search_saved_listings(USER_ID, "կենտրոն")
    print(f"  Search 'կենտրոն' (lowercase) → {len(hits_mixed)} hit(s)")
    assert len(hits_mixed) >= 1, "Mixed-case Armenian search should match!"

    hits2 = await db.search_saved_listings(USER_ID, "Աբովյան")
    print(f"  Search 'Աբովյան' → {len(hits2)} hit(s)")
    assert len(hits2) >= 1

    hits3 = await db.search_saved_listings(USER_ID, "zzzzz")
    print(f"  Search 'zzzzz' → {len(hits3)} hit(s)")
    assert len(hits3) == 0

    # ── UPDATE NOTE ────────────────────────────────────────────────────────────
    print("\n=== UPDATE NOTE ===")
    ok = await db.update_saved_listing_note(USER_ID, row.id, "Client is interested")
    print(f"  update_note → {ok}")
    assert ok

    ok2 = await db.update_saved_listing_note(99999999, row.id, "hacker")
    print(f"  update_note wrong user → {ok2}")
    assert not ok2

    # ── COUNT ──────────────────────────────────────────────────────────────────
    print("\n=== COUNT ===")
    count = await db.count_saved_listings(USER_ID)
    print(f"  count → {count}")
    assert count == 1

    count_other = await db.count_saved_listings(0)
    print(f"  count (other user) → {count_other}")
    assert count_other == 0

    # ── DELETE ─────────────────────────────────────────────────────────────────
    print("\n=== DELETE ===")
    failed = await db.delete_saved_listing(99999999, row.id)
    print(f"  delete wrong user → {failed}")
    assert not failed

    ok3 = await db.delete_saved_listing(USER_ID, row.id)
    print(f"  delete correct → {ok3}")
    assert ok3

    # Verify images removed from disk
    image_dir = os.path.join(os.path.dirname(__file__), "saved_images", LISTING_ID)
    still_exists = os.path.isdir(image_dir)
    print(f"  Image dir still on disk after delete → {still_exists}")
    assert not still_exists

    # Verify row gone
    remaining = await db.list_saved_listings(USER_ID)
    print(f"  Listings after delete → {len(remaining)}")
    assert len(remaining) == 0

    print("\n=== ALL TESTS PASSED ===")


if __name__ == "__main__":
    asyncio.run(main())
