#!/usr/bin/env python3
"""
Build script: walks all category folders, validates record.json files,
generates site/data/index.json and site/data/tags.json,
and copies all record assets into site/assets/.

Asset sync: if image files exist in a record folder but are missing
from the assets[] array, they are added automatically.
"""

import html
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, date
from itertools import groupby
from pathlib import Path

try:
    from PIL import Image as PILImage
    PILLOW_AVAILABLE = True
except ImportError:
    PILLOW_AVAILABLE = False
    print('WARNING: Pillow not installed — images will be copied as-is. Run: pip install Pillow')

ROOT       = Path(__file__).parent
CATEGORIES = ["cpu", "gpu", "memory"]
OUTPUT_DIR = ROOT / "site" / "data"
ASSET_DIR  = ROOT / "site" / "assets"
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}

OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

# ── GENUINE RECORD FILTER ─────────────────────────────
def get_subcategory(record):
    """Always return subcategory as a list of non-null strings."""
    sub = record.get("subcategory")
    if isinstance(sub, list):
        return [s for s in sub if isinstance(s, str) and s]
    if isinstance(sub, str):
        return [sub] if sub else []
    return []


def run_filter(records):
    """
    Walk records chronologically, return set of UIDs that are genuine records.
    Same-day multi-records are all kept (intra-day order confirmed by timestamps).
    Two records with identical MHz on different days: only the first counts
    (strict greater-than comparison).
    """
    genuine_uids = set()
    peak = 0
    sorted_records = sorted(records, key=lambda r: (r["achieved_at"], -r["value_mhz"]))

    for date_key, day_iter in groupby(sorted_records, key=lambda r: r["achieved_at"]):
        day_records = list(day_iter)
        day_genuine = [r for r in day_records if r["value_mhz"] > peak]
        if day_genuine:
            peak = max(r["value_mhz"] for r in day_genuine)
            genuine_uids.update(r["uid"] for r in day_genuine)

    return genuine_uids


def filter_genuine_records(records):
    """
    For a list of records from one category:
    - Exclude manual not_a_record overrides
    - Run overall genuine filter
    - Run per-tag genuine filter for each tag group present
    - A record is included if genuine overall OR genuine in any of its tags
    - Sets _genuine_overall and _genuine_in fields for frontend use
    """
    genuine = []
    excluded = []

    # Separate manual exclusions first
    active = [r for r in records if not r.get("not_a_record")]
    manual_excluded = [r for r in records if r.get("not_a_record")]
    for r in manual_excluded:
        r["_excluded_reason"] = "manual: not_a_record flag set"
        r["_genuine_overall"] = False
        r["_genuine_in"] = []
    excluded.extend(manual_excluded)

    # Overall filter
    overall_genuine_uids = run_filter(active)

    # Per-subcategory filters (guard against legacy null/empty values)
    all_subcats = set(s for r in active for s in get_subcategory(r))
    subcat_genuine_uids = {}
    for subcat in all_subcats:
        subcat_records = [r for r in active if subcat in get_subcategory(r)]
        subcat_genuine_uids[subcat] = run_filter(subcat_records)

    # Classify each record
    for r in active:
        uid = r["uid"]
        is_overall = uid in overall_genuine_uids
        genuine_in_subcats = [
            s for s in get_subcategory(r)
            if uid in subcat_genuine_uids.get(s, set())
        ]

        r["_genuine_overall"] = is_overall
        r["_genuine_in"] = genuine_in_subcats

        if is_overall or genuine_in_subcats:
            r.pop("_excluded_reason", None)
            genuine.append(r)
        else:
            r["_excluded_reason"] = (
                f"computed: {r['value_mhz']} MHz was not a record overall "
                f"or in any subcategory"
            )
            excluded.append(r)

    return genuine, excluded


# ── IMAGE PROCESSING ──────────────────────────────────
MAX_WIDTH    = 1200   # px — wider images get scaled down
MAX_SIZE_KB  = 400    # KB — files under this skip resize (just convert)
WEBP_QUALITY = 82     # 0-100


def to_web_filename(filename):
    """Return the web-served filename (always .webp)."""
    return Path(filename).stem + ".webp"


def process_image(src: Path, dest_dir: Path) -> "Path | None":
    """
    Convert src image to a web-optimised WebP in dest_dir.
    - Scales down if wider than MAX_WIDTH
    - Always converts to WebP (handles GIF, PNG, JPEG, etc.)
    - Skips if dest is already newer than src
    Returns dest path if written, None if skipped.
    """
    dest = dest_dir / to_web_filename(src.name)

    # Skip if already up to date
    if dest.exists() and dest.stat().st_mtime >= src.stat().st_mtime:
        return None

    if not PILLOW_AVAILABLE:
        # Fallback: straight copy with original extension
        dest = dest_dir / src.name
        shutil.copy2(src, dest)
        return dest

    try:
        with PILImage.open(src) as im:
            # Flatten transparency for formats that don't support it in WebP lossily
            if im.mode in ("RGBA", "LA", "P"):
                background = PILImage.new("RGB", im.size, (255, 255, 255))
                if im.mode == "P":
                    im = im.convert("RGBA")
                if im.mode in ("RGBA", "LA"):
                    background.paste(im, mask=im.split()[-1])
                im = background
            elif im.mode != "RGB":
                im = im.convert("RGB")

            # Scale down if too wide
            w, h = im.size
            if w > MAX_WIDTH:
                new_h = int(h * MAX_WIDTH / w)
                im = im.resize((MAX_WIDTH, new_h), PILImage.LANCZOS)

            im.save(dest, "WEBP", quality=WEBP_QUALITY, method=6)
        return dest
    except Exception as e:
        print(f"  WARNING: could not process {src.name}: {e}")
        # Fallback: copy original
        shutil.copy2(src, dest_dir / src.name)
        return dest_dir / src.name


records        = []
errors         = []
tag_index      = {}
assets_copied  = 0
assets_skipped = 0
assets_synced  = 0
seen_uids      = {}  # uid -> path, for duplicate detection


def guess_type(filename):
    """
    Guess asset type from filename. Priority order is explicit and documented:
    cpuz > gpuz > validation > photo > other.
    """
    name = filename.lower()
    if "cpuz" in name or "cpu-z" in name:  return "cpuz"
    if "gpuz" in name or "gpu-z" in name:  return "gpuz"
    if "valid" in name:                     return "validation"
    if "photo" in name or "event" in name: return "photo"
    return "other"


for category in CATEGORIES:
    cat_dir = ROOT / category
    if not cat_dir.exists():
        continue
    for record_dir in sorted(cat_dir.iterdir()):
        if not record_dir.is_dir():
            continue
        record_file = record_dir / "record.json"
        if not record_file.exists():
            continue
        try:
            with open(record_file, encoding="utf-8") as f:
                record = json.load(f)

            # Basic validation
            required = ["uid", "category", "achieved_at", "value_mhz", "hardware", "overclockers"]
            for field in required:
                if field not in record:
                    raise ValueError(f"Missing required field: {field}")

            # FIX #9: Duplicate UID detection
            uid = record["uid"]
            if uid in seen_uids:
                raise ValueError(
                    f"Duplicate UID '{uid}' — also found in {seen_uids[uid]}"
                )
            seen_uids[uid] = record_file

            # Discover all image files in the record folder
            image_files = sorted([
                f for f in record_dir.iterdir()
                if f.is_file() and f.suffix.lower() in IMAGE_EXTS
            ])

            # Auto-sync: add any image files missing from assets[]
            # FIX: guard against malformed asset entries missing 'file' key
            existing_filenames = {
                a["file"] for a in record.get("assets", [])
                if isinstance(a, dict) and a.get("file")
            }
            new_assets = []
            for img in image_files:
                if img.name not in existing_filenames:
                    new_assets.append({
                        "file": img.name,
                        "type": guess_type(img.name),
                        "caption": None
                    })

            if new_assets:
                record.setdefault("assets", []).extend(new_assets)
                # Write back to record.json (strip internal _ keys)
                record_copy = {k: v for k, v in record.items() if not k.startswith("_")}
                with open(record_file, "w", encoding="utf-8") as f:
                    json.dump(record_copy, f, indent=2, ensure_ascii=False)
                assets_synced += len(new_assets)

            # Copy/convert images into site/assets/category/uid/
            if image_files:
                dest_dir = ASSET_DIR / category / record_dir.name
                dest_dir.mkdir(parents=True, exist_ok=True)
                for img in image_files:
                    result = process_image(img, dest_dir)
                    if result:
                        assets_copied += 1
                    else:
                        assets_skipped += 1

            # Use root-relative path so it works regardless of deploy subdirectory
            record["_asset_base"] = f"/assets/{category}/{record_dir.name}/"

            # Warn if hero references an asset that doesn't exist
            hero = record.get("hero")
            if hero:
                asset_files = {a["file"] for a in record.get("assets", []) if isinstance(a, dict) and a.get("file")}
                if hero not in asset_files:
                    print(f"  WARNING: {record_file}: hero '{hero}' not found in assets[]")

            records.append(record)

            # Build tag index — skip null/empty tags
            for tag in record.get("tags", []):
                if tag:
                    tag_index.setdefault(tag, []).append(record["uid"])

        except Exception as e:
            errors.append(f"{record_file}: {e}")

if errors:
    print("VALIDATION ERRORS:")
    for e in errors:
        print(f"  {e}")
    sys.exit(1)

# Apply genuine record filter per category (overall + per subcategory)
all_excluded = []
filtered_records = []
# FIX #2: use a separator that can't appear in category names to avoid key collision
subcat_index = {}  # category -> sorted list of subcategory names

for cat in CATEGORIES:
    cat_records = [r for r in records if r["category"] == cat]
    genuine, excluded = filter_genuine_records(cat_records)
    filtered_records.extend(genuine)
    all_excluded.extend(excluded)

    # Collect all subcategories declared in this category
    subcats = set()
    for r in cat_records:
        for s in get_subcategory(r):
            subcats.add(s)
    subcat_index[cat] = sorted(subcats)

records = filtered_records

# Write subcategory index for frontend nav
with open(OUTPUT_DIR / "subcategories.json", "w", encoding="utf-8") as f:
    json.dump(subcat_index, f, indent=2, ensure_ascii=False)

# Sort by date ascending, then by value descending (highest freq first on same day)
records.sort(key=lambda r: (r["achieved_at"], -r["value_mhz"]))

# Write excluded report for auditing
excluded_report = []
for r in sorted(all_excluded, key=lambda r: (r["category"], r["achieved_at"])):
    excluded_report.append({
        "uid":      r["uid"],
        "category": r["category"],
        "date":     r["achieved_at"],
        "mhz":      r["value_mhz"],
        "hardware": r.get("hardware", {}).get("primary", "Unknown"),
        "reason":   r.get("_excluded_reason", "unknown"),
    })

with open(OUTPUT_DIR / "excluded.json", "w", encoding="utf-8") as f:
    json.dump(excluded_report, f, indent=2, ensure_ascii=False)

# Write outputs
with open(OUTPUT_DIR / "index.json", "w", encoding="utf-8") as f:
    json.dump(records, f, indent=2, ensure_ascii=False)

with open(OUTPUT_DIR / "tags.json", "w", encoding="utf-8") as f:
    json.dump(tag_index, f, indent=2, ensure_ascii=False)


# ── STATISTICS ────────────────────────────────────────
def compute_statistics(records):
    """Compute all statistics from genuine records for pre-generated statistics.json"""
    stats = {}

    # Records per country
    country_counts = {}
    for r in records:
        for oc in r.get("overclockers", []):
            if oc.get("country"):
                country_counts[oc["country"]] = country_counts.get(oc["country"], 0) + 1
    stats["countries"] = sorted(
        [{"code": k, "count": v} for k, v in country_counts.items()],
        key=lambda x: x["count"], reverse=True
    )

    # Records per overclocker
    oc_counts = {}
    oc_countries = {}
    for r in records:
        for oc in r.get("overclockers", []):
            handle = oc.get("handle", "Unknown")
            oc_counts[handle] = oc_counts.get(handle, 0) + 1
            if oc.get("country"):
                if handle not in oc_countries:
                    oc_countries[handle] = {}
                c = oc["country"]
                oc_countries[handle][c] = oc_countries[handle].get(c, 0) + 1

    oc_stats = []
    for handle, count in oc_counts.items():
        country = ""
        if handle in oc_countries:
            country = max(oc_countries[handle].items(), key=lambda x: x[1])[0]
        oc_stats.append({"handle": handle, "count": count, "country": country})
    stats["overclockers"] = sorted(oc_stats, key=lambda x: x["count"], reverse=True)

    # Records per decade
    decade_counts = {}
    for r in records:
        year = int(r["achieved_at"][:4])
        decade = (year // 10) * 10
        decade_counts[decade] = decade_counts.get(decade, 0) + 1
    stats["decades"] = sorted(
        [{"decade": k, "count": v} for k, v in decade_counts.items()],
        key=lambda x: x["decade"]
    )

    # Records per year
    year_counts = {}
    for r in records:
        year = int(r["achieved_at"][:4])
        year_counts[year] = year_counts.get(year, 0) + 1
    stats["years"] = sorted(
        [{"year": k, "count": v} for k, v in year_counts.items()],
        key=lambda x: x["year"]
    )

    # Records per category
    cat_counts = {}
    for r in records:
        cat = r.get("category", "unknown")
        cat_counts[cat] = cat_counts.get(cat, 0) + 1
    stats["categories"] = sorted(
        [{"category": k, "count": v} for k, v in cat_counts.items()],
        key=lambda x: x["count"], reverse=True
    )

    # ── LONGEVITY ────────────────────────────────────────
    # Category-level: only _genuine_overall records.
    # Subcategory-level: only records genuine in that specific subcategory.
    today = date.today()

    def compute_longevity_for_group(group_records):
        results = []
        sorted_recs = sorted(group_records, key=lambda x: x["achieved_at"])
        for i, r in enumerate(sorted_recs):
            start_date = datetime.strptime(r["achieved_at"], "%Y-%m-%d").date()
            if i < len(sorted_recs) - 1:
                end_date = datetime.strptime(sorted_recs[i + 1]["achieved_at"], "%Y-%m-%d").date()
            else:
                end_date = today
            days = (end_date - start_date).days
            results.append({
                "uid":         r["uid"],
                "value_mhz":  r["value_mhz"],
                "hardware":   r.get("hardware", {}).get("primary", "Unknown"),
                "achieved_at": r["achieved_at"],
                "days":        days,
                "is_current":  i == len(sorted_recs) - 1,
            })
        return results

    # Category-level longevity
    cat_groups = {}
    for r in records:
        if not r.get("_genuine_overall"):
            continue
        cat = r.get("category", "unknown")
        cat_groups.setdefault(cat, []).append(r)

    # FIX #1: Subcategory longevity — keyed by (category, subcat) tuple to avoid
    # collisions when category or subcategory names contain underscores.
    subcat_groups = {}
    for r in records:
        genuine_in = r.get("_genuine_in", [])
        subcats = get_subcategory(r)
        for subcat in subcats:
            if subcat not in genuine_in:
                continue
            key = (r["category"], subcat)
            subcat_groups.setdefault(key, []).append(r)

    # Build a uid → best longevity entry map
    # FIX #1 (continued): merge by uid across all groups; track category/subcat
    # separately so there's no ambiguity.
    record_max_longevity = {}  # uid -> entry dict

    def apply_longevity(entries, category, subcategory):
        for entry in entries:
            uid = entry["uid"]
            candidate = {**entry, "category": category, "subcategory": subcategory}
            existing = record_max_longevity.get(uid)
            if existing is None or candidate["days"] > existing["days"]:
                record_max_longevity[uid] = candidate

    for cat, group in cat_groups.items():
        apply_longevity(compute_longevity_for_group(group), cat, None)

    for (cat, subcat), group in subcat_groups.items():
        apply_longevity(compute_longevity_for_group(group), cat, subcat)

    longevity_list = list(record_max_longevity.values())

    # Current longest-standing record
    current_records = [r for r in longevity_list if r["is_current"]]
    longest_current = max(current_records, key=lambda x: x["days"]) if current_records else None
    stats["longevity"] = {"current_longest": longest_current}

    # All-time longest-standing (top 10)
    stats["longevity"]["all_time_longest"] = sorted(
        longevity_list, key=lambda x: x["days"], reverse=True
    )[:10]

    # All-time shortest-standing (top 10, min 1 day, excluding current holders)
    stats["longevity"]["all_time_shortest"] = sorted(
        [r for r in longevity_list if r["days"] >= 1 and not r["is_current"]],
        key=lambda x: x["days"]
    )[:10]

    return stats


print("Computing statistics...")
statistics = compute_statistics(records)

with open(OUTPUT_DIR / "statistics.json", "w", encoding="utf-8") as f:
    json.dump(statistics, f, indent=2, ensure_ascii=False)

print(f"Statistics written to {OUTPUT_DIR / 'statistics.json'}")

# ── SITEMAP ───────────────────────────────────────────
BASE_URL = "https://museum.skatterbencher.com"
sitemap_urls = [
    f'  <url><loc>{BASE_URL}/</loc><changefreq>weekly</changefreq><priority>1.0</priority></url>',
    f'  <url><loc>{BASE_URL}/cpu</loc><changefreq>monthly</changefreq><priority>0.9</priority></url>',
    f'  <url><loc>{BASE_URL}/gpu</loc><changefreq>monthly</changefreq><priority>0.9</priority></url>',
    f'  <url><loc>{BASE_URL}/memory</loc><changefreq>monthly</changefreq><priority>0.9</priority></url>',
    f'  <url><loc>{BASE_URL}/statistics</loc><changefreq>weekly</changefreq><priority>0.8</priority></url>',
    f'  <url><loc>{BASE_URL}/about</loc><changefreq>yearly</changefreq><priority>0.5</priority></url>',
]
# Include individual record share pages (generated below)
for r in records:
    sitemap_urls.append(
        f'  <url><loc>{BASE_URL}/r/{r["uid"]}/</loc>'
        f'<changefreq>yearly</changefreq><priority>0.6</priority></url>'
    )

sitemap_xml = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
    + "\n".join(sitemap_urls)
    + "\n</urlset>"
)
with open(ROOT / "site" / "sitemap.xml", "w", encoding="utf-8") as f:
    f.write(sitemap_xml)

# ── SHARE PAGES ───────────────────────────────────────
# The SPA routes via the URL hash (#gpu/<uid>), which link-preview crawlers
# (X, Discord, Slack, Facebook...) never see — they only fetch "/". So for each
# record we emit a tiny static page at /r/<uid>/ carrying record-specific
# Open Graph / Twitter Card tags, which then redirects humans into the SPA.
SHARE_DIR      = ROOT / "site" / "r"
CARD_DIR       = ASSET_DIR / "share"
DEFAULT_IMAGE  = f"{BASE_URL}/assets/og-image.png"
CAT_LABELS     = {"cpu": "CPU", "gpu": "GPU", "memory": "Memory"}

try:
    import share_cards
except ImportError:          # Pillow missing — pages fall back to the default image
    share_cards = None


def format_mhz(v):
    return f"{v:,.2f}".rstrip("0").rstrip(".")


def format_date(record):
    d = datetime.strptime(record["achieved_at"], "%Y-%m-%d")
    if record.get("achieved_at_approximate"):
        return str(d.year)
    return f"{d.strftime('%B')} {d.day}, {d.year}"


def hero_photo(record):
    """Path of the web-processed hero image for a record, if there is one."""
    hero = record.get("hero")
    if not hero:
        return None
    for served in (to_web_filename(hero), hero):
        path = ROOT / "site" / record["_asset_base"].lstrip("/") / served
        if path.exists():
            return path
    return None


def render_share_page(record, image_url):
    cat      = CAT_LABELS.get(record["category"], record["category"])
    mhz      = format_mhz(record["value_mhz"])
    handles  = [oc.get("handle") for oc in record.get("overclockers", []) if oc.get("handle")]
    who      = " & ".join(handles) or "Unknown"
    hw       = record.get("hardware") or {}
    title    = f"{mhz} MHz {cat} World Record by {who}"
    desc     = f"{cat} frequency world record of {mhz} MHz"
    if hw.get("primary"):
        desc += f" on a {hw['primary']}"
    if hw.get("cooling"):
        desc += f" ({hw['cooling']})"
    desc    += f", set by {who} on {format_date(record)}."
    page_url = f"{BASE_URL}/r/{record['uid']}/"
    target   = f"/#{record['category']}/{record['uid']}"
    e = lambda v: html.escape(str(v), quote=True)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <title>{e(title)} — OC World Record Museum</title>
  <meta name="description" content="{e(desc)}">
  <link rel="canonical" href="{e(page_url)}">
  <meta property="og:type"         content="article">
  <meta property="og:url"          content="{e(page_url)}">
  <meta property="og:site_name"    content="OC World Record Museum">
  <meta property="og:title"        content="{e(title)}">
  <meta property="og:description"  content="{e(desc)}">
  <meta property="og:image"        content="{e(image_url)}">
  <meta property="og:image:width"  content="1200">
  <meta property="og:image:height" content="630">
  <meta property="og:image:alt"    content="{e(title)}">
  <meta name="twitter:card"        content="summary_large_image">
  <meta name="twitter:site"        content="@SkatterBencher">
  <meta name="twitter:title"       content="{e(title)}">
  <meta name="twitter:description" content="{e(desc)}">
  <meta name="twitter:image"       content="{e(image_url)}">
  <meta name="twitter:image:alt"   content="{e(title)}">
  <meta http-equiv="refresh" content="0; url={e(target)}">
  <script>location.replace({json.dumps(target)});</script>
</head>
<body>
  <p><a href="{e(target)}">{e(title)}</a></p>
</body>
</html>
"""


print("Rendering share pages and preview cards...")
if share_cards:
    share_cards.render_default(records, ASSET_DIR / "og-image.png")
else:
    print("  WARNING: Pillow not installed — skipping preview cards")

prog = share_cards.progressions(records) if share_cards else {}
for path in (SHARE_DIR, CARD_DIR):
    if path.exists():
        shutil.rmtree(path)
for r in records:
    image_url = DEFAULT_IMAGE
    if share_cards:
        card = CARD_DIR / f"{r['uid']}.jpg"
        try:
            share_cards.render_record(r, card, hero_photo(r), prog)
            image_url = f"{BASE_URL}/assets/share/{card.name}"
        except Exception as ex:
            print(f"  WARNING: could not render card for {r['uid']}: {ex}")
    page_dir = SHARE_DIR / r["uid"]
    page_dir.mkdir(parents=True, exist_ok=True)
    (page_dir / "index.html").write_text(render_share_page(r, image_url), encoding="utf-8")
print(f"Share pages: {len(records)} written to {SHARE_DIR}")

print(f"Built {len(records)} genuine records across {len(CATEGORIES)} categories")
print(f"Excluded {len(all_excluded)} non-records (see site/data/excluded.json)")
print(f"Tags found: {sorted(tag_index.keys())}")
print(f"Assets: {assets_copied} converted, {assets_skipped} up-to-date, {assets_synced} auto-synced to records")
print(f"Output: {OUTPUT_DIR}")