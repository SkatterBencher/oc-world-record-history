"""
Profiles: who and what is behind the records.

Used by build.py to group records by overclocker, hardware vendor and country.
Each group gets a page (/overclocker/<slug>/, /vendor/<slug>/, /country/<code>/)
and a row in the rankings on the statistics page.
"""

import re
import unicodedata
from collections import Counter
from urllib.parse import quote

# ── VENDORS ───────────────────────────────────────────
# Matched against the start of the name, case-insensitive, first match wins.
# Many early entries only give the board model, so those are listed as well.
MOTHERBOARD_VENDORS = [
    ("ASUS",     r"asus|A8N-VM|P[2345][A-Z]|P4\d"),
    ("Gigabyte", r"gigabyt?e|GA-|X99-SOC"),
    ("MSI",      r"msi\b|MS-\d|Z68A-GD80"),
    ("ASRock",   r"asrock"),
    ("ABIT",     r"abit|BH6|BX133|BD7|KD7|KT7|KX7"),
    ("DFI",      r"dfi\b"),
    ("EPoX",     r"epox|EP-\d"),
    ("EVGA",     r"evga|X79 Classified"),
    ("Biostar",  r"biostar"),
    ("Foxconn",  r"foxconn"),
    ("AOpen",    r"aopen|AX6B|AX59"),
    ("FIC",      r"fic\b"),
    ("Matsonic", r"matsonic"),
    ("PINE",     r"pine\b"),
    ("Shuttle",  r"shuttle"),
    ("Soltek",   r"soltek"),
    ("Tyan",     r"tyan"),
    ("UMAX",     r"umax"),
]

# ATI and AMD stay separate, following the name used on the record
CHIP_VENDORS = [
    ("Intel",     r"intel\b"),
    ("AMD",       r"amd\b"),
    ("NVIDIA",    r"nvidia|geforce"),
    ("ATI",       r"ati\b"),
    ("3dfx",      r"3dfx"),
    ("Matrox",    r"matrox"),
    ("Rendition", r"rendition"),
]

# Uses the vendor named on the record, so chip makers and module brands are mixed
MEMORY_VENDORS = [
    ("G.SKILL",    r"g\.?skill"),
    ("Corsair",    r"corsair"),
    ("Crucial",    r"crucial"),
    ("ADATA",      r"a-?data"),
    ("Micron",     r"micron\b"),
    ("Kingston",   r"kingston"),
    ("Team Group", r"team ?group"),
    ("Gigabyte",   r"gigabyte"),
    ("V-Color",    r"v-color"),
    ("Patriot",    r"patriot"),
    ("Samsung",    r"samsung"),
    ("Intel",      r"intel MIO"),
    ("Qimonda",    r"qimonda"),
    ("SK Hynix",   r"sk hynix"),
    ("Hyundai",    r"hyundai"),
    ("Infineon",   r"infineon"),
    ("Kingmax",    r"kingmax"),
    ("GeIL",       r"geil"),
    ("Avexir",     r"avexir"),
    ("ARC",        r"arc\b"),
    ("ASUS",       r"asus"),
    ("Melco",      r"melco"),
    ("Mushkin",    r"mushkin"),
    ("OCZ",        r"ocz"),
    ("Transcend",  r"transcend"),
    ("TwinMOS",    r"twinmos"),
    ("V-Data",     r"v-data"),
    ("Zadak",      r"zadak"),
]

# Logos under these licences are shown without a credit line
NO_CREDIT_LICENSES = {"Public domain", "CC0", "Used with permission"}

VENDOR_ROLES = ("chips", "motherboard", "memory")

# ── COUNTRIES ─────────────────────────────────────────
# Codes missing here still work; the code itself is shown instead of a name.
COUNTRY_NAMES = {
    "AR": "Argentina", "AT": "Austria", "AU": "Australia", "BE": "Belgium", "BG": "Bulgaria",
    "BR": "Brazil", "CA": "Canada", "CH": "Switzerland", "CL": "Chile", "CN": "China",
    "CZ": "Czechia", "DE": "Germany", "DK": "Denmark", "EE": "Estonia", "ES": "Spain",
    "FI": "Finland", "FR": "France", "GB": "United Kingdom", "GR": "Greece", "HK": "Hong Kong",
    "HR": "Croatia", "HU": "Hungary", "ID": "Indonesia", "IE": "Ireland", "IL": "Israel",
    "IN": "India", "IR": "Iran", "IT": "Italy", "JP": "Japan", "KR": "South Korea",
    "KZ": "Kazakhstan", "LT": "Lithuania", "LV": "Latvia", "MX": "Mexico", "MY": "Malaysia",
    "NL": "Netherlands", "NO": "Norway", "NZ": "New Zealand", "PH": "Philippines", "PL": "Poland",
    "PT": "Portugal", "RO": "Romania", "RS": "Serbia", "RU": "Russia", "SE": "Sweden",
    "SG": "Singapore", "SI": "Slovenia", "SK": "Slovakia", "TH": "Thailand", "TR": "Turkey",
    "TW": "Taiwan", "UA": "Ukraine", "US": "United States", "VN": "Vietnam", "ZA": "South Africa",
}

# Placeholders for "we don't know who": counted, but they don't get a page
PLACEHOLDER_HANDLES = {"unknown", "anonymous", "tbd"}


def country_name(code):
    return COUNTRY_NAMES.get(code, code)


def slugify(name):
    """Lowercase, URL-safe version of a name. Non-Latin letters are kept."""
    text = unicodedata.normalize("NFKC", name).casefold()
    return re.sub(r"[\W_]+", "-", text).strip("-")


def match_vendor(name, vendors):
    name = (name or "").strip()
    return next((v for v, pat in vendors if re.match(pat, name, re.IGNORECASE)), None) if name else None


def record_vendors(record):
    """role -> (hardware field, vendor) for each vendor named on a record."""
    hw = record["hardware"]
    if record["category"] == "memory":
        # A few entries only name the module in the memory field
        candidates = [("memory", "primary", MEMORY_VENDORS), ("memory", "memory", MEMORY_VENDORS)]
    else:
        candidates = [("chips", "primary", CHIP_VENDORS)]
    candidates.append(("motherboard", "motherboard", MOTHERBOARD_VENDORS))

    found = {}
    for role, field, vendors in candidates:
        vendor = match_vendor(hw.get(field), vendors)
        if vendor and role not in found:
            found[role] = (field, vendor)
    return found


def _report_unmatched(records):
    """List hardware names without a known vendor, to spot typos and new brands."""
    unmatched = {}
    for r in records:
        found = record_vendors(r)
        main_role = "memory" if r["category"] == "memory" else "chips"
        for role, field in ((main_role, "primary"), ("motherboard", "motherboard")):
            name = (r["hardware"].get(field) or "").strip()
            if name and name.lower() != "unknown" and role not in found:
                unmatched.setdefault(role, set()).add(name)
    for role, names in unmatched.items():
        # ascii(): some names are Japanese, which a Windows console can't print
        print(f"  No vendor identified for {role}: {', '.join(ascii(n) for n in sorted(names))}")


def _by_count(groups):
    return sorted(groups, key=lambda g: (-len(g["records"]), g["name"].casefold()))


def handle_key(handle):
    """Spellings that only differ in case are the same overclocker."""
    return unicodedata.normalize("NFKC", handle).casefold()


def _merge_aliases(records):
    """handle key -> shared key for overclockers with records under several names."""
    credits = [oc for r in records for oc in r["overclockers"]]
    parent = {handle_key(oc["handle"]): handle_key(oc["handle"]) for oc in credits}

    def find(key):
        while parent[key] != key:
            key = parent[key]
        return key

    for oc in credits:
        for alias in oc.get("aliases") or []:
            if handle_key(alias) in parent:
                parent[find(handle_key(alias))] = find(handle_key(oc["handle"]))
    return {key: find(key) for key in parent}


def build_profiles(records):
    """
    Group records into overclockers, vendors and countries, largest first.

    Every group has: kind, name, path (None if it has no page) and records.
    Also sets record["_links"], which the frontend uses to link a record to the
    pages of its overclockers, countries and vendors.
    """
    overclockers, vendors, countries = {}, {}, {}
    person = _merge_aliases(records)

    for r in records:
        for oc in r["overclockers"]:
            key = person[handle_key(oc["handle"])]
            g = overclockers.setdefault(key, {
                "kind": "overclocker", "records": [], "spellings": {}, "countries": Counter(),
                "real_names": Counter(), "aliases": [], "profile_url": None,
            })
            if r not in g["records"]:
                g["records"].append(r)
            count = g["spellings"].get(oc["handle"], (0, ""))[0]
            g["spellings"][oc["handle"]] = (count + 1, r["achieved_at"])
            if oc.get("country"):
                g["countries"][oc["country"]] += 1
            if oc.get("real_name"):
                g["real_names"][oc["real_name"]] += 1
            g["aliases"] += [oc["handle"], *(oc.get("aliases") or [])]
            g["profile_url"] = g["profile_url"] or oc.get("profile_url")

        for code in dict.fromkeys(oc["country"] for oc in r["overclockers"] if oc.get("country")):
            countries.setdefault(code, {
                "kind": "country", "code": code, "name": country_name(code),
                "path": f"/country/{code.lower()}/", "records": [],
            })["records"].append(r)

        for role, (_, vendor) in record_vendors(r).items():
            g = vendors.setdefault(vendor, {
                "kind": "vendor", "name": vendor, "path": f"/vendor/{quote(slugify(vendor))}/",
                "records": [], "roles": {},
            })
            g["roles"].setdefault(role, []).append(r)
            if r not in g["records"]:
                g["records"].append(r)

    used = set()
    for key, g in overclockers.items():
        # The name used on most records; if tied, the one used most recently
        g["name"] = max(g["spellings"], key=g["spellings"].get)
        g["country"] = g["countries"].most_common(1)[0][0] if g["countries"] else None
        g["real_name"] = g["real_names"].most_common(1)[0][0] if g["real_names"] else None
        known = {handle_key(g["name"]), handle_key(g["real_name"] or "")}
        g["aliases"] = [a for i, a in enumerate(g["aliases"]) if handle_key(a) not in known
                        and handle_key(a) not in map(handle_key, g["aliases"][:i])]
        g["path"] = None
        if key not in PLACEHOLDER_HANDLES:
            base = slug = slugify(g["name"]) or "overclocker"
            n = 2
            while slug in used:
                slug, n = f"{base}-{n}", n + 1
            used.add(slug)
            g["path"] = f"/overclocker/{quote(slug)}/"

    for r in records:
        r["_links"] = {
            "overclockers": [
                overclockers[person[handle_key(oc["handle"])]]["path"]
                for oc in r["overclockers"]
            ],
            "countries": [
                countries[oc["country"]]["path"] if oc.get("country") else None for oc in r["overclockers"]
            ],
            "vendors": {
                field: {"name": vendor, "path": vendors[vendor]["path"]}
                for field, vendor in record_vendors(r).values()
            },
        }

    _report_unmatched(records)
    return {
        "overclocker": _by_count(overclockers.values()),
        "vendor": _by_count(vendors.values()),
        "country": _by_count(countries.values()),
    }
