#!/usr/bin/env python3
"""
OC World Record Museum — Local Admin Server
Run: python3 admin_server.py
Opens: http://localhost:7373
"""

import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse
import io

import admin_logos
import admin_sources

ROOT = Path(__file__).parent.resolve()
CATEGORIES = ["cpu", "gpu", "memory"]
PORT = 7373

# ── SECURITY HELPERS ──────────────────────────────────

# FIX #1: Validate that a resolved path stays inside an allowed root.
def safe_path(base: Path, *parts) -> Path:
    """
    Join base / parts and verify the result is inside base.
    Raises ValueError on path traversal attempts.
    """
    joined = (base / Path(*parts)).resolve()
    if not str(joined).startswith(str(base.resolve())):
        raise ValueError(f"Path traversal detected: {parts!r}")
    return joined


def valid_category(cat: str) -> bool:
    return cat in CATEGORIES


def valid_uid(uid: str) -> bool:
    """UID must be YYYYMMDD_digits, optionally with _NN collision suffix."""
    return bool(re.match(r"^\d{8}_\d+(\.\d+)?(_\d{2})?$", uid))


def valid_filename(filename: str) -> bool:
    """Filename must not contain path separators or null bytes."""
    return (
        bool(filename)
        and "/" not in filename
        and "\\" not in filename
        and "\x00" not in filename
        and ".." not in filename
    )


# ── RECORD I/O ────────────────────────────────────────

def get_record(category, uid):
    if not valid_category(category) or not valid_uid(uid):
        return None
    try:
        path = safe_path(ROOT / category, uid, "record.json")
    except ValueError:
        return None
    if not path.exists():
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_record(category, uid, data, old_uid=None):
    """Save record.json. If old_uid differs from uid, rename the folder."""
    # Strip internal/computed fields
    for key in ["_asset_base", "_assets", "_isNew", "_old_uid", "_hero_web",
                "_genuine_overall", "_genuine_in", "_excluded_reason"]:
        data.pop(key, None)

    # FIX #7: Ensure uid in data matches the uid we're saving to
    data["uid"] = uid

    try:
        folder = safe_path(ROOT / category, uid)
    except ValueError:
        raise ValueError(f"Invalid uid path: {uid!r}")

    # Rename folder if UID changed
    if old_uid and old_uid != uid:
        try:
            old_folder = safe_path(ROOT / category, old_uid)
        except ValueError:
            raise ValueError(f"Invalid old_uid path: {old_uid!r}")
        if old_folder.exists():
            if folder.exists():
                # Merge: move files from old into new, keep new if conflict
                for f in old_folder.iterdir():
                    dest = folder / f.name
                    if not dest.exists():
                        shutil.move(str(f), str(dest))
                old_folder.rmdir()
            else:
                old_folder.rename(folder)

    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / "record.json", "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def list_records(category=None):
    records = []
    cats = [category] if category else CATEGORIES
    for cat in cats:
        if not valid_category(cat):
            continue
        cat_dir = ROOT / cat
        if not cat_dir.exists():
            continue
        for uid_dir in sorted(cat_dir.iterdir(), reverse=True):
            if not uid_dir.is_dir():
                continue
            rfile = uid_dir / "record.json"
            if rfile.exists():
                with open(rfile, encoding="utf-8") as f:
                    r = json.load(f)
                r["_asset_base"] = f"{cat}/{uid_dir.name}/"
                records.append(r)
    return records


def list_assets(category, uid):
    if not valid_category(category) or not valid_uid(uid):
        return []
    try:
        folder = safe_path(ROOT / category, uid)
    except ValueError:
        return []
    if not folder.exists():
        return []
    exts = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
    return [f.name for f in sorted(folder.iterdir())
            if f.is_file() and f.suffix.lower() in exts]


def make_uid(date_iso, value_mhz):
    date_part = date_iso.replace("-", "")
    return f"{date_part}_{int(float(value_mhz))}"


_build_lock = threading.Lock()


def rebuild_index():
    # FIX #3: Use subprocess instead of os.system to avoid shell injection
    # and handle paths with spaces correctly.
    # The server is threaded, so serialise builds: two build.py runs writing
    # site/ at the same time would clobber each other.
    with _build_lock:
        subprocess.run(
            [sys.executable, str(ROOT / "build.py")],
            check=False
        )


def collect_all_overclockers():
    """Scan all records and collect unique overclockers by handle."""
    overclockers = {}
    for cat in CATEGORIES:
        cat_dir = ROOT / cat
        if not cat_dir.exists():
            continue
        for uid_dir in cat_dir.iterdir():
            # FIX #10: skip non-directories (e.g. .DS_Store)
            if not uid_dir.is_dir():
                continue
            rfile = uid_dir / "record.json"
            if rfile.exists():
                with open(rfile, encoding="utf-8") as f:
                    r = json.load(f)
                for oc in r.get("overclockers", []):
                    handle = oc.get("handle", "")
                    if not handle:
                        continue
                    if handle not in overclockers:
                        overclockers[handle] = {
                            "handle": handle,
                            "real_name": oc.get("real_name"),
                            "aliases": oc.get("aliases", []),
                            "country": oc.get("country"),
                            "profile_url": oc.get("profile_url"),
                            "records": []
                        }
                    overclockers[handle]["records"].append({
                        "category": cat,
                        "uid": uid_dir.name
                    })
    return overclockers


def update_overclocker_in_records(old_handle, new_data):
    """Update all records that reference the old handle with new data."""
    updated_count = 0
    for cat in CATEGORIES:
        cat_dir = ROOT / cat
        if not cat_dir.exists():
            continue
        for uid_dir in cat_dir.iterdir():
            # FIX #10: skip non-directories
            if not uid_dir.is_dir():
                continue
            rfile = uid_dir / "record.json"
            if rfile.exists():
                with open(rfile, encoding="utf-8") as f:
                    r = json.load(f)
                modified = False
                for oc in r.get("overclockers", []):
                    if oc.get("handle") == old_handle:
                        if "real_name" in new_data:
                            oc["real_name"] = new_data["real_name"]
                        if "aliases" in new_data:
                            oc["aliases"] = new_data["aliases"]
                        if "country" in new_data:
                            oc["country"] = new_data["country"]
                        if "profile_url" in new_data:
                            oc["profile_url"] = new_data["profile_url"]
                        if "handle" in new_data and new_data["handle"] != old_handle:
                            oc["handle"] = new_data["handle"]
                        modified = True
                if modified:
                    save_record(cat, uid_dir.name, r)
                    updated_count += 1
    return updated_count


# ── HTTP HANDLER ──────────────────────────────────────

class AdminServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        # The browser dropped the connection (tab reloaded, request superseded,
        # gave up waiting on a long build). Nothing to report.
        if isinstance(sys.exc_info()[1], CLIENT_GONE):
            return
        super().handle_error(request, client_address)


CLIENT_GONE = (ConnectionAbortedError, ConnectionResetError, BrokenPipeError)


class AdminHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        print(f"  {args[0]} {args[1]}")

    def send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", len(body))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def send_private_json(self, data, status=200):
        """Like send_json, but not readable by other websites."""
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", len(body))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_html(self, html):
        body = html.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", len(body))
        self.end_headers()
        self.wfile.write(body)

    def serve_file(self, path: Path, headers=None):
        # FIX #1: path is already validated by the caller via safe_path
        if not path.exists() or not path.is_file():
            self.send_response(404)
            self.end_headers()
            return
        ext = path.suffix.lower()
        types = {
            ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
            ".webp": "image/webp", ".gif": "image/gif", ".css": "text/css",
            ".js": "application/javascript", ".svg": "image/svg+xml",
        }
        ct = types.get(ext, "application/octet-stream")
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ct)
        self.send_header("Content-Length", len(data))
        self.send_header("Cache-Control", "no-cache")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path in ("/", "/admin", "/admin/"):
            self.send_html(ADMIN_HTML)
            return

        if path in ("/bulk", "/bulk/"):
            self.send_html(BULK_HTML)
            return

        if path == "/api/records":
            cat = qs.get("category", [None])[0]
            self.send_json(list_records(cat))
            return

        if path == "/api/record":
            cat = qs.get("category", [""])[0]
            uid = qs.get("uid", [""])[0]
            r = get_record(cat, uid)
            if r:
                r["_asset_base"] = f"{cat}/{uid}/"
                r["_assets"] = list_assets(cat, uid)
                self.send_json(r)
            else:
                self.send_json({"error": "not found"}, 404)
            return

        if path == "/api/assets":
            cat = qs.get("category", [""])[0]
            uid = qs.get("uid", [""])[0]
            self.send_json(list_assets(cat, uid))
            return

        # FIX #1: Serve asset images — validate all path components before use
        if path.startswith("/asset/"):
            parts = [unquote(p) for p in path[7:].split("/", 2)]
            if len(parts) == 3:
                cat, uid, filename = parts
                if not valid_category(cat) or not valid_uid(uid) or not valid_filename(filename):
                    self.send_response(400)
                    self.end_headers()
                    return
                try:
                    file_path = safe_path(ROOT / cat / uid, filename)
                except ValueError:
                    self.send_response(400)
                    self.end_headers()
                    return
                self.serve_file(file_path)
                return

        if path in ("/overclockers", "/overclockers/"):
            self.send_html(OVERCLOCKERS_HTML)
            return

        if path == "/api/overclockers":
            oc_map = collect_all_overclockers()
            oc_list = sorted(
                oc_map.values(),
                key=lambda x: (-len(x["records"]), x["handle"].lower())
            )
            self.send_json(oc_list)
            return

        if path in ("/sources", "/sources/"):
            self.send_html(admin_sources.SOURCES_HTML)
            return

        if path == "/api/sources":
            if not admin_sources.request_allowed(self.headers):
                self.send_private_json({"error": "not allowed"}, 403)
                return
            try:
                self.send_private_json(admin_sources.list_sources())
            except (OSError, ValueError) as e:
                self.send_private_json({"error": f"{type(e).__name__}: {e}"}, 500)
            return

        if path in ("/logos", "/logos/"):
            self.send_html(admin_logos.LOGOS_HTML)
            return

        if path.startswith("/logo/"):
            logo = admin_logos.logo_path(unquote(path[6:]))
            if logo:
                # An SVG opened directly must not run anything on this site
                self.serve_file(logo, {"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox"})
            else:
                self.send_response(404)
                self.end_headers()
            return

        if path in ("/api/logos", "/api/logos/search"):
            if not admin_sources.request_allowed(self.headers):
                self.send_private_json({"error": "not allowed"}, 403)
                return
            try:
                if path == "/api/logos":
                    self.send_private_json(admin_logos.list_logos())
                else:
                    self.send_private_json(admin_logos.search_commons(qs.get("q", [""])[0]))
            except ValueError as e:
                self.send_private_json({"error": str(e)}, 400)
            except OSError as e:
                self.send_private_json({"error": f"{type(e).__name__}: {e}"}, 500)
            return

        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        try:
            self._do_POST()
        except CLIENT_GONE:
            print("  (client disconnected before the response was sent)")
        except Exception as e:
            import traceback
            traceback.print_exc()
            try:
                self.send_json({"error": f"{type(e).__name__}: {e}"}, 500)
            except Exception:
                pass

    def _do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        length = int(self.headers.get("Content-Length", 0))

        # Save existing record
        if path == "/api/record":
            body = self.rfile.read(length)
            data = json.loads(body)
            cat     = data.get("category", "")
            old_uid = data.get("_old_uid", "")
            date    = data.get("achieved_at", "")
            mhz     = data.get("value_mhz", 0)
            uid     = make_uid(date, mhz)

            if not valid_category(cat):
                self.send_json({"error": "invalid category"}, 400)
                return

            # FIX #6: Collision loop — cap iterations to avoid infinite loop
            if uid != old_uid:
                base_uid = uid
                i = 1
                while (ROOT / cat / uid).exists() and uid != old_uid:
                    uid = f"{base_uid}_{i:02d}"
                    i += 1
                    if i > 99:
                        self.send_json({"error": "too many UID collisions"}, 500)
                        return

            data["uid"] = uid
            if not uid:
                self.send_json({"error": "missing uid"}, 400)
                return
            save_record(cat, uid, data, old_uid=old_uid or uid)
            rebuild_index()
            self.send_json({"ok": True, "uid": uid})
            return

        # Create new record
        if path == "/api/record/new":
            body = self.rfile.read(length)
            data = json.loads(body)
            cat  = data.get("category", "")
            date = data.get("achieved_at", "")
            mhz  = data.get("value_mhz", 0)
            uid  = make_uid(date, mhz)

            if not valid_category(cat):
                self.send_json({"error": "invalid category"}, 400)
                return

            # FIX #6: cap collision loop
            base_uid = uid
            i = 1
            while (ROOT / cat / uid).exists():
                uid = f"{base_uid}_{i:02d}"
                i += 1
                if i > 99:
                    self.send_json({"error": "too many UID collisions"}, 500)
                    return

            data["uid"] = uid
            save_record(cat, uid, data)
            rebuild_index()
            self.send_json({"ok": True, "uid": uid})
            return

        # Upload image
        if path == "/api/upload":
            ct = self.headers.get("Content-Type", "")
            if "multipart/form-data" not in ct:
                self.send_json({"error": "expected multipart"}, 400)
                return

            # FIX #9: Handle boundary with trailing parameters
            # e.g. "multipart/form-data; boundary=abc123; charset=utf-8"
            boundary = None
            for part in ct.split(";"):
                part = part.strip()
                if part.startswith("boundary="):
                    boundary = part[len("boundary="):].strip().encode()
                    break
            if not boundary:
                self.send_json({"error": "missing multipart boundary"}, 400)
                return

            body = self.rfile.read(length)
            parts = body.split(b"--" + boundary)
            cat = uid = filename = file_data = None
            for part in parts:
                if b"Content-Disposition" not in part:
                    continue
                header, _, content = part.partition(b"\r\n\r\n")
                content = content.rstrip(b"\r\n")
                header_str = header.decode("utf-8", errors="ignore")
                if 'name="category"' in header_str:
                    cat = content.decode().strip()
                elif 'name="uid"' in header_str:
                    uid = content.decode().strip()
                elif 'name="file"' in header_str:
                    fn_match = 'filename="'
                    if fn_match in header_str:
                        start = header_str.index(fn_match) + len(fn_match)
                        end = header_str.index('"', start)
                        filename = header_str[start:end]
                    file_data = content

            if not all([cat, uid, filename, file_data is not None]):
                self.send_json({"error": "missing fields"}, 400)
                return

            # FIX #1 & #11: Validate all components before writing
            if not valid_category(cat) or not valid_uid(uid) or not valid_filename(filename):
                self.send_json({"error": "invalid category, uid, or filename"}, 400)
                return

            try:
                dest_folder = safe_path(ROOT / cat, uid)
                dest_folder.mkdir(parents=True, exist_ok=True)
                dest_path = safe_path(dest_folder, filename)
            except ValueError:
                self.send_json({"error": "invalid path"}, 400)
                return

            dest_path.write_bytes(file_data)

            r = get_record(cat, uid)
            if r:
                asset_type = (
                    "cpuz"       if "cpuz" in filename.lower() else
                    "gpuz"       if "gpuz" in filename.lower() else
                    "validation" if "valid" in filename.lower() else
                    "other"
                )
                existing = [a["file"] for a in r.get("assets", []) if a.get("file")]
                if filename not in existing:
                    r.setdefault("assets", []).append({
                        "file": filename,
                        "type": asset_type,
                        "caption": None,
                    })
                    save_record(cat, uid, r)

            self.send_json({"ok": True, "filename": filename})
            return

        # Bulk save — patch specific fields across multiple records
        if path == "/api/records/bulk-save":
            body = self.rfile.read(length)
            changes = json.loads(body)
            saved = 0
            errs = []
            for change in changes:
                cat    = change.get("category", "")
                uid    = change.get("uid", "")
                fields = change.get("fields", {})
                if not valid_category(cat) or not valid_uid(uid):
                    errs.append(f"{uid}: invalid category or uid")
                    continue
                r = get_record(cat, uid)
                if not r:
                    errs.append(f"{uid}: not found")
                    continue
                for k, v in fields.items():
                    if k == "overclockers" and isinstance(v, list):
                        for i, oc_patch in enumerate(v):
                            if i < len(r.get("overclockers", [])):
                                r["overclockers"][i].update(oc_patch)
                    elif k == "hardware" and isinstance(v, dict):
                        r.setdefault("hardware", {}).update(v)
                    elif k == "subcategory":
                        # FIX #8: normalise subcategory to list on bulk save
                        if isinstance(v, str):
                            r[k] = [v] if v else []
                        elif isinstance(v, list):
                            r[k] = [s for s in v if s]
                        else:
                            r[k] = []
                    else:
                        r[k] = v
                save_record(cat, uid, r)
                saved += 1
            rebuild_index()
            self.send_json({"ok": True, "saved": saved, "errors": errs})
            return

        # Update overclocker across all records
        if path == "/api/overclockers":
            body = self.rfile.read(length)
            data = json.loads(body)
            old_handle = data.get("old_handle", "")
            if not old_handle:
                self.send_json({"error": "missing old_handle"}, 400)
                return

            new_data = {}
            if "real_name" in data:
                new_data["real_name"] = data["real_name"] or None
            if "aliases" in data:
                new_data["aliases"] = data["aliases"]
            if "country" in data:
                new_data["country"] = data["country"] or None
            if "profile_url" in data:
                new_data["profile_url"] = data["profile_url"] or None
            if "handle" in data and data["handle"] != old_handle:
                new_data["handle"] = data["handle"]

            count = update_overclocker_in_records(old_handle, new_data)
            rebuild_index()
            self.send_json({"ok": True, "updated_records": count})
            return

        # Save private ratings and notes about a source
        if path == "/api/sources":
            body = self.rfile.read(length)
            if not admin_sources.request_allowed(self.headers, writing=True):
                self.send_private_json({"error": "not allowed"}, 403)
                return
            try:
                admin_sources.update_source(json.loads(body))
            except ValueError as e:
                self.send_private_json({"error": str(e)}, 400)
                return
            self.send_private_json({"ok": True})
            return

        # Add or change a vendor logo
        if path == "/api/logos":
            if not admin_sources.request_allowed(self.headers, writing=True):
                self.send_private_json({"error": "not allowed"}, 403)
                return
            if length > admin_logos.MAX_REQUEST:
                # Read it anyway (within reason), or the browser never sees the answer
                self.close_connection = True
                left = min(length, 50 * 1024 * 1024)
                while left > 0 and (chunk := self.rfile.read(min(left, 65536))):
                    left -= len(chunk)
                self.send_private_json({"error": "the file is larger than 2 MB"}, 413)
                return
            try:
                admin_logos.update_logo(json.loads(self.rfile.read(length)))
            except ValueError as e:
                self.send_private_json({"error": str(e)}, 400)
                return
            self.send_private_json({"ok": True})
            return

        # Rebuild index
        if path == "/api/rebuild":
            rebuild_index()
            self.send_json({"ok": True})
            return

        self.send_json({"error": "not found"}, 404)

    def do_DELETE(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        # FIX #1 & #11: Validate all params before touching the filesystem
        if path == "/api/asset":
            cat      = qs.get("category", [""])[0]
            uid      = qs.get("uid", [""])[0]
            filename = qs.get("filename", [""])[0]
            if not all([cat, uid, filename]):
                self.send_json({"error": "missing params"}, 400)
                return
            if not valid_category(cat) or not valid_uid(uid) or not valid_filename(filename):
                self.send_json({"error": "invalid params"}, 400)
                return
            try:
                file_path = safe_path(ROOT / cat / uid, filename)
            except ValueError:
                self.send_json({"error": "invalid path"}, 400)
                return
            if file_path.exists():
                file_path.unlink()
                r = get_record(cat, uid)
                if r:
                    r["assets"] = [
                        a for a in r.get("assets", [])
                        if a.get("file") != filename
                    ]
                    save_record(cat, uid, r)
            self.send_json({"ok": True})
            return

        if path == "/api/logos":
            if not admin_sources.request_allowed(self.headers, writing=True):
                self.send_private_json({"error": "not allowed"}, 403)
                return
            try:
                admin_logos.delete_logo(qs.get("slug", [""])[0])
            except ValueError as e:
                self.send_private_json({"error": str(e)}, 400)
                return
            self.send_private_json({"ok": True})
            return

        self.send_json({"error": "not found"}, 404)


# ── HTML PAGES ────────────────────────────────────────
# (unchanged from original — only Python backend was modified)

ADMIN_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>OC Museum Admin</title>
<style>
@import url('https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;600&family=Inter:wght@400;500;600&display=swap');
:root {
  --bg: #0f0f13; --bg2: #16161f; --bg3: #1c1c28;
  --border: #2a2a3d; --border-hi: #3a3a5a;
  --accent: #e8490f; --accent-glow: rgba(232,73,15,0.15);
  --green: #00c875; --red: #ff4466; --blue: #4488ff;
  --text: #e8e8f0; --muted: #7070a0; --dim: #3a3a5a;
  --mono: 'IBM Plex Mono', monospace;
  --sans: 'Inter', sans-serif;
  --radius: 6px;
}
*, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
body { background: var(--bg); color: var(--text); font-family: var(--sans);
  font-size: 13px; display: flex; height: 100vh; overflow: hidden; }

/* SIDEBAR */
.sidebar { width: 280px; flex-shrink: 0; border-right: 1px solid var(--border);
  display: flex; flex-direction: column; background: var(--bg2); }
.sidebar-header { padding: 16px; border-bottom: 1px solid var(--border);
  display: flex; align-items: center; justify-content: space-between; }
.sidebar-title { font-family: var(--mono); font-size: 12px; color: var(--accent);
  font-weight: 600; letter-spacing: 0.05em; }
.btn-new { padding: 5px 12px; border-radius: var(--radius); border: none;
  background: var(--accent); color: #fff; font-family: var(--mono); font-size: 11px;
  font-weight: 600; cursor: pointer; transition: opacity 0.15s; }
.btn-new:hover { opacity: 0.85; }

.cat-tabs { display: flex; gap: 2px; padding: 8px; border-bottom: 1px solid var(--border); }
.cat-tab { flex: 1; padding: 5px; border: 1px solid var(--border); border-radius: var(--radius);
  background: transparent; color: var(--muted); font-family: var(--mono); font-size: 10px;
  cursor: pointer; text-align: center; transition: all 0.15s; font-weight: 600; letter-spacing: 0.05em; }
.cat-tab:hover { color: var(--text); border-color: var(--border-hi); }
.cat-tab.active { color: var(--accent); border-color: var(--accent); background: var(--accent-glow); }

.search-wrap { padding: 8px; border-bottom: 1px solid var(--border); }
.search-input { width: 100%; padding: 6px 10px; border-radius: var(--radius);
  border: 1px solid var(--border); background: var(--bg3); color: var(--text);
  font-family: var(--mono); font-size: 11px; outline: none; }
.search-input:focus { border-color: var(--accent); }

.record-list { flex: 1; overflow-y: auto; }
.record-item { padding: 10px 16px; border-bottom: 1px solid var(--border);
  cursor: pointer; transition: background 0.1s; }
.record-item:hover { background: var(--bg3); }
.record-item.active { background: var(--accent-glow); border-left: 2px solid var(--accent); }
.record-item .r-freq { font-family: var(--mono); font-size: 13px; font-weight: 600; color: var(--text); }
.record-item .r-meta { font-size: 11px; color: var(--muted); margin-top: 2px;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.record-item .r-date { font-family: var(--mono); font-size: 10px; color: var(--dim); margin-top: 1px; }

/* EDITOR */
.editor { flex: 1; overflow-y: auto; padding: 32px; }
.editor-empty { display: flex; align-items: center; justify-content: center;
  height: 100%; color: var(--dim); font-family: var(--mono); font-size: 13px; }

.editor-header { display: flex; align-items: center; justify-content: space-between;
  margin-bottom: 28px; }
.editor-title { font-family: var(--mono); font-size: 18px; color: var(--text); font-weight: 600; }
.editor-uid { font-family: var(--mono); font-size: 11px; color: var(--muted); margin-top: 3px; }
.editor-actions { display: flex; gap: 8px; }

.btn { padding: 7px 16px; border-radius: var(--radius); border: 1px solid var(--border);
  background: var(--bg3); color: var(--text); font-family: var(--mono); font-size: 11px;
  cursor: pointer; transition: all 0.15s; font-weight: 600; }
.btn:hover { border-color: var(--border-hi); color: var(--text); }
.btn-save { background: var(--accent); border-color: var(--accent); color: #fff; }
.btn-save:hover { opacity: 0.85; }
.btn-danger { border-color: var(--red); color: var(--red); }
.btn-danger:hover { background: rgba(255,68,102,0.1); }

.section { margin-bottom: 28px; }
.section-title { font-family: var(--mono); font-size: 10px; font-weight: 600;
  color: var(--dim); letter-spacing: 0.1em; text-transform: uppercase;
  margin-bottom: 12px; padding-bottom: 6px; border-bottom: 1px solid var(--border); }

.field-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
.field-grid-3 { display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 12px; }
.field { display: flex; flex-direction: column; gap: 4px; }
.field.span2 { grid-column: span 2; }
.field label { font-family: var(--mono); font-size: 10px; color: var(--muted);
  text-transform: uppercase; letter-spacing: 0.08em; }
.field input, .field select, .field textarea {
  padding: 7px 10px; border-radius: var(--radius); border: 1px solid var(--border);
  background: var(--bg3); color: var(--text); font-family: var(--mono); font-size: 12px;
  outline: none; transition: border-color 0.15s; }
.field input:focus, .field select:focus, .field textarea:focus { border-color: var(--accent); }
.field select option { background: var(--bg3); }
.field textarea { resize: vertical; min-height: 60px; }

/* OVERCLOCKERS */
.oc-list { display: flex; flex-direction: column; gap: 8px; }
.oc-card { padding: 12px; border: 1px solid var(--border); border-radius: var(--radius);
  background: var(--bg3); position: relative; }
.oc-card .oc-remove { position: absolute; top: 8px; right: 8px; background: none;
  border: none; color: var(--dim); cursor: pointer; font-size: 16px; line-height: 1; }
.oc-card .oc-remove:hover { color: var(--red); }
.btn-add { padding: 6px 12px; border: 1px dashed var(--border); border-radius: var(--radius);
  background: transparent; color: var(--muted); font-family: var(--mono); font-size: 11px;
  cursor: pointer; width: 100%; transition: all 0.15s; margin-top: 4px; }
.btn-add:hover { border-color: var(--accent); color: var(--accent); }

/* SOURCES */
.source-list { display: flex; flex-direction: column; gap: 8px; }
.source-row { display: grid; grid-template-columns: 140px 1fr auto; gap: 8px; align-items: center; }
.source-row input { padding: 6px 10px; border-radius: var(--radius); border: 1px solid var(--border);
  background: var(--bg3); color: var(--text); font-family: var(--mono); font-size: 11px; outline: none; }
.source-row input:focus { border-color: var(--accent); }
.source-row .btn-remove { background: none; border: none; color: var(--dim);
  cursor: pointer; font-size: 16px; padding: 4px; }
.source-row .btn-remove:hover { color: var(--red); }

/* TAGS */
.tag-input-wrap { display: flex; flex-wrap: wrap; gap: 6px; padding: 8px;
  border: 1px solid var(--border); border-radius: var(--radius); background: var(--bg3);
  min-height: 38px; cursor: text; }
.tag-input-wrap:focus-within { border-color: var(--accent); }
.tag-chip { display: flex; align-items: center; gap: 4px; padding: 2px 8px;
  border-radius: 3px; background: var(--accent-glow); border: 1px solid var(--accent);
  font-family: var(--mono); font-size: 11px; color: var(--accent); }
.tag-chip button { background: none; border: none; color: var(--accent);
  cursor: pointer; font-size: 14px; line-height: 1; padding: 0; }
.tag-input { border: none; background: transparent; outline: none; color: var(--text);
  font-family: var(--mono); font-size: 11px; min-width: 80px; }

/* ASSETS */
.asset-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(140px, 1fr)); gap: 10px; }
.asset-card { border: 1px solid var(--border); border-radius: var(--radius);
  overflow: hidden; background: var(--bg3); position: relative; }
.asset-card img { width: 100%; aspect-ratio: 16/9; object-fit: cover; display: block; }
.asset-card .asset-name { padding: 6px 8px; font-family: var(--mono); font-size: 10px;
  color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.asset-card .asset-remove { position: absolute; top: 4px; right: 4px; width: 22px; height: 22px;
  border-radius: 3px; background: rgba(0,0,0,0.7); border: none; color: var(--red);
  cursor: pointer; font-size: 14px; display: flex; align-items: center; justify-content: center; }

.upload-zone { border: 2px dashed var(--border); border-radius: var(--radius);
  padding: 24px; text-align: center; cursor: pointer; transition: all 0.15s;
  color: var(--muted); font-family: var(--mono); font-size: 11px; }
.upload-zone:hover, .upload-zone.drag { border-color: var(--accent); color: var(--accent); }
.upload-zone input { display: none; }

/* TOAST */
.toast { position: fixed; bottom: 24px; right: 24px; padding: 10px 18px;
  border-radius: var(--radius); font-family: var(--mono); font-size: 12px;
  font-weight: 600; z-index: 999; transform: translateY(80px); opacity: 0;
  transition: all 0.25s; pointer-events: none; }
.toast.show { transform: translateY(0); opacity: 1; }
.toast.ok { background: var(--green); color: #000; }
.toast.err { background: var(--red); color: #fff; }

/* SCROLLBAR */
::-webkit-scrollbar { width: 5px; } ::-webkit-scrollbar-track { background: transparent; }
::-webkit-scrollbar-thumb { background: var(--border-hi); border-radius: 3px; }

.verified-row { display: flex; align-items: center; gap: 8px; margin-top: 4px; }
.verified-row input[type=checkbox] { width: 14px; height: 14px; accent-color: var(--green); }
.verified-row label { font-family: var(--mono); font-size: 11px; color: var(--muted); }
</style>
</head>
<body>

<div class="sidebar">
  <div class="sidebar-header">
    <div class="sidebar-title">OC / ADMIN</div>
    <button class="btn-new" onclick="newRecord()">+ New</button>
  </div>
  <div style="padding:8px 16px;border-bottom:1px solid var(--border);display:flex;gap:4px;">
    <a class="btn" href="/overclockers" style="flex:1;text-align:center;text-decoration:none;font-size:10px;padding:4px 8px;">Overclockers</a>
    <a class="btn" href="/sources" style="flex:1;text-align:center;text-decoration:none;font-size:10px;padding:4px 8px;">Sources</a>
    <a class="btn" href="/logos" style="flex:1;text-align:center;text-decoration:none;font-size:10px;padding:4px 8px;">Logos</a>
    <a class="btn" href="/bulk" style="flex:1;text-align:center;text-decoration:none;font-size:10px;padding:4px 8px;">Bulk</a>
  </div>
  <div class="cat-tabs">
    <button class="cat-tab active" data-cat="cpu" onclick="setCat('cpu',this)">CPU</button>
    <button class="cat-tab" data-cat="gpu" onclick="setCat('gpu',this)">GPU</button>
    <button class="cat-tab" data-cat="memory" onclick="setCat('memory',this)">MEM</button>
  </div>
  <div class="search-wrap">
    <input class="search-input" type="text" placeholder="Search records…" oninput="filterList(this.value)">
  </div>
  <div class="record-list" id="record-list"></div>
</div>

<div class="editor" id="editor">
  <div class="editor-empty">← Select a record or click + New</div>
</div>

<div class="toast" id="toast"></div>

<script>
let allRecords = [];
let currentCat = 'cpu';
let currentRecord = null;
let searchQuery = '';

async function init() { await loadRecords(); }

async function loadRecords() {
  const res = await fetch(`/api/records?category=${currentCat}`);
  allRecords = await res.json();
  renderList();
}

function setCat(cat, el) {
  currentCat = cat;
  currentRecord = null;
  document.querySelectorAll('.cat-tab').forEach(t => t.classList.remove('active'));
  el.classList.add('active');
  document.getElementById('editor').innerHTML = '<div class="editor-empty">← Select a record or click + New</div>';
  loadRecords();
}

function filterList(q) { searchQuery = q.toLowerCase(); renderList(); }

function renderList() {
  const filtered = allRecords.filter(r => {
    if (!searchQuery) return true;
    const hay = [r.value_mhz, r.achieved_at,
      (r.hardware?.primary || ''),
      (r.overclockers || []).map(o => o.handle).join(' ')
    ].join(' ').toLowerCase();
    return hay.includes(searchQuery);
  });

  const el = document.getElementById('record-list');
  el.innerHTML = filtered.map(r => {
    const ocs = (r.overclockers || []).map(o => o.handle).join(' & ');
    const active = currentRecord?.uid === r.uid ? ' active' : '';
    return `<div class="record-item${active}" onclick="loadRecord('${r.category}','${r.uid}')">
      <div class="r-freq">${r.value_mhz.toFixed(2)} MHz</div>
      <div class="r-meta">${r.hardware?.primary || 'Unknown'} · ${ocs || '—'}</div>
      <div class="r-date">${r.achieved_at}</div>
    </div>`;
  }).join('');
}

async function loadRecord(cat, uid) {
  const res = await fetch(`/api/record?category=${cat}&uid=${uid}`);
  currentRecord = await res.json();
  renderEditor();
  document.querySelectorAll('.record-item').forEach(el => {
    el.classList.toggle('active', el.onclick.toString().includes(uid));
  });
}

function newRecord() {
  currentRecord = {
    uid: '', category: currentCat, subcategory: [],
    achieved_at: new Date().toISOString().slice(0,10),
    achieved_at_approximate: false, value_mhz: 0,
    hardware: { primary: null, motherboard: null, memory: null, cooling: null },
    overclockers: [{ handle: '', real_name: null, aliases: [], country: null, profile_url: null }],
    sources: [], assets: [], tags: [], notes: null,
    not_a_record: false, verified: false, submitted_by: 'skatterbencher',
    _isNew: true, _assets: []
  };
  renderEditor();
}

function renderEditor() {
  const r = currentRecord;
  const isNew = r._isNew;
  const assets = r._assets || [];

  document.getElementById('editor').innerHTML = `
    <div class="editor-header">
      <div>
        <div class="editor-title">${isNew ? 'New Record' : r.value_mhz.toFixed(2) + ' MHz'}</div>
        <div class="editor-uid">${isNew ? 'UID will be generated' : r.uid}</div>
      </div>
      <div class="editor-actions">
        ${!isNew ? `<button class="btn" onclick="reloadRecord()">↺ Reload</button>` : ''}
        <button class="btn btn-save" onclick="saveRecord()">Save ↗</button>
      </div>
    </div>

    <div class="section">
      <div class="section-title">Core</div>
      <div class="field-grid">
        <div class="field">
          <label>Category</label>
          <select id="f-category">
            <option value="cpu" ${r.category==='cpu'?'selected':''}>CPU</option>
            <option value="gpu" ${r.category==='gpu'?'selected':''}>GPU</option>
            <option value="memory" ${r.category==='memory'?'selected':''}>Memory</option>
          </select>
        </div>
        <div class="field">
          <label>Subcategory (comma-separated)</label>
          <input id="f-subcategory" value="${(r.subcategory||[]).join(', ')}" placeholder="e.g. dgpu, amd-dgpu">
        </div>
        <div class="field">
          <label>Date</label>
          <input id="f-date" type="date" value="${r.achieved_at}">
        </div>
        <div class="field">
          <label>Frequency (MHz)</label>
          <input id="f-mhz" type="number" step="0.01" value="${r.value_mhz}">
        </div>
      </div>
      <div class="verified-row" style="margin-top:12px">
        <input type="checkbox" id="f-approximate" ${r.achieved_at_approximate?'checked':''}>
        <label for="f-approximate">Date is approximate</label>
        <input type="checkbox" id="f-verified" ${r.verified?'checked':''} style="margin-left:16px">
        <label for="f-verified">Verified</label>
        <input type="checkbox" id="f-not-a-record" ${r.not_a_record?'checked':''} style="margin-left:16px">
        <label for="f-not-a-record" style="color:var(--red)">Not a record</label>
      </div>
    </div>

    <div class="section">
      <div class="section-title">Hardware</div>
      <div class="field-grid">
        <div class="field span2">
          <label>Primary Component</label>
          <input id="f-primary" value="${r.hardware?.primary||''}" placeholder="e.g. Intel Core i9-14900KF">
        </div>
        <div class="field">
          <label>Motherboard</label>
          <input id="f-mobo" value="${r.hardware?.motherboard||''}" placeholder="optional">
        </div>
        <div class="field">
          <label>Memory</label>
          <input id="f-memory" value="${r.hardware?.memory||''}" placeholder="optional">
        </div>
        <div class="field span2">
          <label>Cooling</label>
          <input id="f-cooling" value="${r.hardware?.cooling||''}" placeholder="e.g. Liquid Nitrogen">
        </div>
      </div>
    </div>

    <div class="section">
      <div class="section-title">Overclockers</div>
      <div class="oc-list" id="oc-list">
        ${(r.overclockers||[]).map((oc,i) => ocCard(oc,i)).join('')}
      </div>
      <button class="btn-add" onclick="addOC()">+ Add overclocker</button>
    </div>

    <div class="section">
      <div class="section-title">Sources & Links</div>
      <div class="source-list" id="source-list">
        ${(r.sources||[]).map((s,i) => sourceRow(s,i)).join('')}
      </div>
      <button class="btn-add" onclick="addSource()">+ Add source</button>
    </div>

    <div class="section">
      <div class="section-title">Tags</div>
      <div class="tag-input-wrap" id="tag-wrap" onclick="document.getElementById('tag-input').focus()">
        ${(r.tags||[]).map(t => tagChip(t)).join('')}
        <input class="tag-input" id="tag-input" placeholder="Add tag…" onkeydown="tagKeydown(event)">
      </div>
    </div>

    <div class="section">
      <div class="section-title">Notes</div>
      <div class="field">
        <textarea id="f-notes" placeholder="Curator notes, context, caveats…">${r.notes||''}</textarea>
      </div>
    </div>

    ${!isNew ? `
    <div class="section">
      <div class="section-title">Assets</div>
      ${assets.length ? `
        <div class="field" style="margin-bottom:12px">
          <label>Hero Image</label>
          <select id="f-hero" style="font-family:var(--mono);font-size:12px">
            <option value="">— none —</option>
            ${assets.map(fn => `<option value="${fn}" ${r.hero === fn ? 'selected' : ''}>${fn}</option>`).join('')}
          </select>
        </div>
      ` : ''}
      <div class="asset-grid" id="asset-grid">
        ${assets.map(fn => assetCard(fn)).join('')}
      </div>
      <div class="upload-zone" id="upload-zone" onclick="document.getElementById('file-input').click()"
        ondragover="event.preventDefault();this.classList.add('drag')"
        ondragleave="this.classList.remove('drag')"
        ondrop="handleDrop(event)">
        <input type="file" id="file-input" accept="image/*" multiple onchange="uploadFiles(this.files)">
        Drop images here or click to upload
      </div>
    </div>
    ` : ''}
  `;
}

function ocCard(oc, i) {
  return `<div class="oc-card" id="oc-${i}">
    <button class="oc-remove" onclick="removeOC(${i})">×</button>
    <div class="field-grid">
      <div class="field"><label>Handle</label>
        <input class="oc-handle" data-i="${i}" value="${oc.handle||''}"></div>
      <div class="field"><label>Real Name</label>
        <input class="oc-realname" data-i="${i}" value="${oc.real_name||''}"></div>
      <div class="field"><label>Country (ISO)</label>
        <input class="oc-country" data-i="${i}" value="${oc.country||''}" placeholder="e.g. TW"></div>
      <div class="field"><label>Profile URL</label>
        <input class="oc-profile" data-i="${i}" value="${oc.profile_url||''}"></div>
      <div class="field span2"><label>Aliases (comma-separated)</label>
        <input class="oc-aliases" data-i="${i}" value="${(oc.aliases||[]).join(', ')}"></div>
    </div>
  </div>`;
}

function sourceRow(s, i) {
  // archived_url has no input here; carry it on the row so a save keeps it.
  return `<div class="source-row" id="src-${i}" data-archived="${escAttr(s.archived_url||'')}">
    <input class="src-label" data-i="${i}" value="${escAttr(s.label||'')}" placeholder="Label">
    <input class="src-url" data-i="${i}" value="${escAttr(s.url||'')}" placeholder="https://…">
    <button class="btn-remove" onclick="removeSource(${i})">×</button>
  </div>`;
}

function tagChip(t) {
  return `<span class="tag-chip">${t}<button onclick="removeTag('${t}')">×</button></span>`;
}

function escAttr(s) {
  return String(s).replace(/&/g,'&amp;').replace(/"/g,'&quot;')
    .replace(/'/g,'&#39;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
}

function assetCard(filename) {
  const r = currentRecord;
  // Filenames can contain quotes, spaces, etc. (e.g. browser screenshots), so
  // never splice them into inline JS: pass them through a data attribute.
  const f = escAttr(filename);
  return `<div class="asset-card">
    <img src="/asset/${r.category}/${r.uid}/${encodeURIComponent(filename)}" alt="${f}">
    <div class="asset-name">${f}</div>
    <button class="asset-remove" data-file="${f}" onclick="deleteAsset(this.dataset.file)">×</button>
  </div>`;
}

function addOC() {
  const list = document.getElementById('oc-list');
  const i = list.children.length;
  list.insertAdjacentHTML('beforeend', ocCard({},i));
}
function removeOC(i) {
  document.getElementById(`oc-${i}`)?.remove();
  document.querySelectorAll('.oc-card').forEach((el,j) => {
    el.id = `oc-${j}`;
    el.querySelectorAll('[data-i]').forEach(inp => inp.dataset.i = j);
    el.querySelector('.oc-remove').setAttribute('onclick', `removeOC(${j})`);
  });
}

function addSource() {
  const list = document.getElementById('source-list');
  const i = list.children.length;
  list.insertAdjacentHTML('beforeend', sourceRow({},i));
}
function removeSource(i) {
  document.getElementById(`src-${i}`)?.remove();
  document.querySelectorAll('.source-row').forEach((el,j) => {
    el.id = `src-${j}`;
    el.querySelectorAll('[data-i]').forEach(inp => inp.dataset.i = j);
    el.querySelector('.btn-remove').setAttribute('onclick', `removeSource(${j})`);
  });
}

function tagKeydown(e) {
  if (e.key === 'Enter' || e.key === ',') {
    e.preventDefault();
    const val = e.target.value.trim().replace(/,$/, '');
    if (val) addTag(val);
    e.target.value = '';
  } else if (e.key === 'Backspace' && !e.target.value) {
    const chips = document.querySelectorAll('.tag-chip');
    if (chips.length) {
      const last = chips[chips.length-1].textContent.replace('×','').trim();
      removeTag(last);
    }
  }
}
function addTag(t) {
  const wrap = document.getElementById('tag-wrap');
  const input = document.getElementById('tag-input');
  wrap.insertBefore(Object.assign(document.createElement('span'), {
    className: 'tag-chip',
    innerHTML: `${t}<button onclick="removeTag('${t}')">×</button>`
  }), input);
}
function removeTag(t) {
  document.querySelectorAll('.tag-chip').forEach(chip => {
    if (chip.textContent.replace('×','').trim() === t) chip.remove();
  });
}
function getTags() {
  return [...document.querySelectorAll('.tag-chip')]
    .map(c => c.textContent.replace('×','').trim()).filter(Boolean);
}

function buildRecord() {
  const r = currentRecord;
  const overclockers = [...document.querySelectorAll('.oc-card')].map(card => ({
    handle: card.querySelector('.oc-handle')?.value || '',
    real_name: card.querySelector('.oc-realname')?.value || null,
    aliases: (card.querySelector('.oc-aliases')?.value || '').split(',').map(s=>s.trim()).filter(Boolean),
    country: card.querySelector('.oc-country')?.value.toUpperCase() || null,
    profile_url: card.querySelector('.oc-profile')?.value || null,
  }));
  const sources = [...document.querySelectorAll('.source-row')].map(row => ({
    label: row.querySelector('.src-label')?.value || '',
    url: row.querySelector('.src-url')?.value || '',
    archived_url: row.dataset.archived || null,
  })).filter(s => s.label || s.url);

  return {
    uid: r._isNew ? '' : r.uid,
    _old_uid: r._isNew ? '' : r.uid,
    category: document.getElementById('f-category').value,
    subcategory: (document.getElementById('f-subcategory').value || '')
      .split(',').map(s => s.trim()).filter(Boolean),
    achieved_at: document.getElementById('f-date').value,
    achieved_at_approximate: document.getElementById('f-approximate').checked,
    value_mhz: parseFloat(document.getElementById('f-mhz').value),
    hardware: {
      primary: document.getElementById('f-primary').value || null,
      motherboard: document.getElementById('f-mobo').value || null,
      memory: document.getElementById('f-memory').value || null,
      cooling: document.getElementById('f-cooling').value || null,
    },
    hero: document.getElementById('f-hero')?.value || null,
    not_a_record: document.getElementById('f-not-a-record')?.checked || false,
    overclockers,
    sources,
    assets: r.assets || [],
    tags: getTags(),
    notes: document.getElementById('f-notes').value || null,
    verified: document.getElementById('f-verified').checked,
    submitted_by: 'skatterbencher',
  };
}

async function saveRecord() {
  const data = buildRecord();
  const endpoint = currentRecord._isNew ? '/api/record/new' : '/api/record';
  try {
    const res = await fetch(endpoint, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(data),
    });
    const json = await res.json();
    if (json.ok) {
      toast('Saved ✓', 'ok');
      await loadRecords();
      await loadRecord(data.category || currentCat, json.uid);
    } else {
      toast('Error: ' + (json.error || 'unknown'), 'err');
    }
  } catch(e) {
    toast('Save failed: ' + e.message, 'err');
  }
}

async function reloadRecord() {
  await loadRecord(currentRecord.category, currentRecord.uid);
}

async function uploadFiles(files) {
  for (const file of files) {
    const fd = new FormData();
    fd.append('category', currentRecord.category);
    fd.append('uid', currentRecord.uid);
    fd.append('file', file, file.name);
    const res = await fetch('/api/upload', { method: 'POST', body: fd });
    const json = await res.json();
    toast(json.ok ? `Uploaded ${file.name}` : `Upload failed: ${file.name}`, json.ok ? 'ok' : 'err');
  }
  const res = await fetch(`/api/assets?category=${currentRecord.category}&uid=${currentRecord.uid}`);
  const assets = await res.json();
  document.getElementById('asset-grid').innerHTML = assets.map(fn => assetCard(fn)).join('');
  document.getElementById('upload-zone').classList.remove('drag');
  const heroSel = document.getElementById('f-hero');
  if (heroSel) {
    const curHero = heroSel.value;
    heroSel.innerHTML = '<option value="">— none —</option>' +
      assets.map(fn => `<option value="${fn}" ${curHero === fn ? 'selected' : ''}>${fn}</option>`).join('');
  }
}

function handleDrop(e) {
  e.preventDefault();
  e.currentTarget.classList.remove('drag');
  uploadFiles(e.dataTransfer.files);
}

async function deleteAsset(filename) {
  if (!confirm(`Delete ${filename}?`)) return;
  const r = currentRecord;
  await fetch(`/api/asset?category=${r.category}&uid=${r.uid}&filename=${encodeURIComponent(filename)}`, { method: 'DELETE' });
  const res = await fetch(`/api/assets?category=${r.category}&uid=${r.uid}`);
  const assets = await res.json();
  document.getElementById('asset-grid').innerHTML = assets.map(fn => assetCard(fn)).join('');
  toast('Deleted', 'ok');
}

function toast(msg, type='ok') {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.className = `toast ${type} show`;
  clearTimeout(el._t);
  el._t = setTimeout(() => el.classList.remove('show'), 2500);
}

init();
</script>
</body>
</html>"""


BULK_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>OC Museum — Bulk Editor</title>
<style>
@import url('https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;600&family=Inter:wght@400;500;600&display=swap');
:root {
  --bg: #0f0f13; --bg2: #16161f; --bg3: #1c1c28;
  --border: #2a2a3d; --border-hi: #3a3a5a;
  --accent: #e8490f; --accent-glow: rgba(232,73,15,0.12);
  --green: #00c875; --red: #ff4466; --yellow: #ffaa00;
  --text: #e8e8f0; --muted: #7070a0; --dim: #3a3a5a;
  --mono: 'IBM Plex Mono', monospace;
  --sans: 'Inter', sans-serif;
}
*, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
body { background: var(--bg); color: var(--text); font-family: var(--sans);
  font-size: 13px; display: flex; flex-direction: column; height: 100vh; overflow: hidden; }
.toolbar { display: flex; align-items: center; gap: 12px; padding: 10px 20px;
  background: var(--bg2); border-bottom: 1px solid var(--border); flex-shrink: 0; }
.toolbar-title { font-family: var(--mono); font-size: 12px; color: var(--accent);
  font-weight: 600; letter-spacing: 0.05em; margin-right: 8px; }
.cat-tabs { display: flex; gap: 4px; }
.cat-tab { padding: 5px 14px; border: 1px solid var(--border); border-radius: 4px;
  background: transparent; color: var(--muted); font-family: var(--mono); font-size: 11px;
  cursor: pointer; transition: all 0.15s; font-weight: 600; }
.cat-tab:hover { color: var(--text); border-color: var(--border-hi); }
.cat-tab.active { color: var(--accent); border-color: var(--accent); background: var(--accent-glow); }
.spacer { flex: 1; }
.col-toggle-wrap { display: flex; align-items: center; gap: 6px; }
.col-toggle-label { font-family: var(--mono); font-size: 10px; color: var(--muted); }
.col-toggle { padding: 4px 10px; border: 1px solid var(--border); border-radius: 3px;
  background: transparent; color: var(--muted); font-family: var(--mono); font-size: 10px;
  cursor: pointer; transition: all 0.15s; }
.col-toggle.active { border-color: var(--accent); color: var(--accent); background: var(--accent-glow); }
.status { font-family: var(--mono); font-size: 11px; color: var(--muted); min-width: 120px; text-align: right; }
.btn { padding: 6px 16px; border-radius: 4px; border: 1px solid var(--border);
  background: var(--bg3); color: var(--text); font-family: var(--mono); font-size: 11px;
  cursor: pointer; font-weight: 600; transition: all 0.15s; }
.btn:hover { border-color: var(--border-hi); }
.btn-save { background: var(--accent); border-color: var(--accent); color: #fff; }
.btn-save:hover { opacity: 0.85; }
.btn-save:disabled { opacity: 0.4; cursor: not-allowed; }
.btn-link { color: var(--muted); text-decoration: none; font-family: var(--mono);
  font-size: 11px; padding: 6px 10px; border-radius: 4px; transition: color 0.15s; }
.btn-link:hover { color: var(--accent); }
.grid-wrap { flex: 1; overflow: auto; }
table { border-collapse: collapse; width: max-content; min-width: 100%; }
thead { position: sticky; top: 0; z-index: 10; }
th { background: var(--bg2); border-bottom: 2px solid var(--border);
  border-right: 1px solid var(--border); padding: 7px 10px;
  font-family: var(--mono); font-size: 10px; font-weight: 600;
  color: var(--muted); text-transform: uppercase; letter-spacing: 0.08em;
  white-space: nowrap; text-align: left; user-select: none; }
th.col-fixed { position: sticky; left: 0; z-index: 11; background: var(--bg2); }
th:last-child { border-right: none; }
tbody tr { border-bottom: 1px solid var(--border); transition: background 0.08s; }
tbody tr:hover { background: var(--bg2); }
tbody tr.dirty { background: rgba(232,73,15,0.06); }
tbody tr.dirty td.col-fixed { background: #1a1208; }
td { border-right: 1px solid var(--border); padding: 0; vertical-align: middle; }
td.col-fixed { position: sticky; left: 0; z-index: 5; background: var(--bg); }
tbody tr:hover td.col-fixed { background: var(--bg2); }
td:last-child { border-right: none; }
.cell-static { padding: 6px 10px; font-family: var(--mono); font-size: 12px;
  color: var(--text); white-space: nowrap; }
.cell-static.muted { color: var(--muted); }
.cell-static.freq { color: var(--accent); font-weight: 600; }
.cell-edit { padding: 0; }
.cell-input { width: 100%; padding: 6px 10px; background: transparent; border: none;
  outline: none; color: var(--text); font-family: var(--mono); font-size: 12px; min-width: 80px; }
.cell-input:focus { background: var(--bg3); box-shadow: inset 0 0 0 2px var(--accent); }
.cell-input.changed { color: var(--yellow); }
.dirty-dot { display: inline-block; width: 6px; height: 6px; border-radius: 50%;
  background: var(--accent); margin-right: 6px; flex-shrink: 0; }
.toast { position: fixed; bottom: 20px; right: 20px; padding: 10px 18px;
  border-radius: 4px; font-family: var(--mono); font-size: 12px; font-weight: 600;
  z-index: 999; transform: translateY(60px); opacity: 0; transition: all 0.2s; }
.toast.show { transform: translateY(0); opacity: 1; }
.toast.ok { background: var(--green); color: #000; }
.toast.err { background: var(--red); color: #fff; }
::-webkit-scrollbar { width: 6px; height: 6px; }
::-webkit-scrollbar-track { background: transparent; }
::-webkit-scrollbar-thumb { background: var(--border-hi); border-radius: 3px; }
</style>
</head>
<body>
<div class="toolbar">
  <a class="btn-link" href="/">← Record Editor</a>
  <div class="toolbar-title">BULK EDITOR</div>
  <div class="cat-tabs">
    <button class="cat-tab active" onclick="setCat('cpu',this)">CPU</button>
    <button class="cat-tab" onclick="setCat('gpu',this)">GPU</button>
    <button class="cat-tab" onclick="setCat('memory',this)">Memory</button>
  </div>
  <div class="spacer"></div>
  <div class="col-toggle-wrap">
    <span class="col-toggle-label">Columns:</span>
    <button class="col-toggle active" data-col="country" onclick="toggleCol('country',this)">Country</button>
    <button class="col-toggle active" data-col="cooling" onclick="toggleCol('cooling',this)">Cooling</button>
    <button class="col-toggle" data-col="mobo" onclick="toggleCol('mobo',this)">Mobo</button>
    <button class="col-toggle" data-col="memory" onclick="toggleCol('memory',this)">Memory</button>
    <button class="col-toggle" data-col="tags" onclick="toggleCol('tags',this)">Tags</button>
    <button class="col-toggle" data-col="notes" onclick="toggleCol('notes',this)">Notes</button>
    <button class="col-toggle" data-col="subcategory" onclick="toggleCol('subcategory',this)">Subcat</button>
  </div>
  <div class="status" id="status">Loading…</div>
  <button class="btn btn-save" id="btn-save" onclick="saveAll()" disabled>Save Changes</button>
</div>
<div class="grid-wrap">
  <table id="grid"><thead id="grid-head"></thead><tbody id="grid-body"></tbody></table>
</div>
<div class="toast" id="toast"></div>
<script>
let records = [];
let currentCat = 'cpu';
let dirty = {};
let visibleCols = new Set(['country', 'cooling']);

const ALL_COLS = [
  { key: 'country',     label: 'Country',    path: 'oc.0.country',   width: 80 },
  { key: 'cooling',     label: 'Cooling',    path: 'hw.cooling',     width: 160 },
  { key: 'mobo',        label: 'Motherboard',path: 'hw.motherboard', width: 200 },
  { key: 'memory',      label: 'Memory',     path: 'hw.memory',      width: 160 },
  { key: 'tags',        label: 'Tags',       path: 'tags',           width: 160 },
  { key: 'notes',       label: 'Notes',      path: 'notes',          width: 220 },
  { key: 'subcategory', label: 'Subcat',     path: 'subcategory',    width: 100 },
];

async function init() { await load(); }

async function load() {
  document.getElementById('status').textContent = 'Loading…';
  const res = await fetch(`/api/records?category=${currentCat}`);
  records = await res.json();
  records.sort((a,b) => new Date(b.achieved_at) - new Date(a.achieved_at));
  dirty = {};
  updateSaveBtn();
  render();
  document.getElementById('status').textContent = `${records.length} records`;
}

function setCat(cat, el) {
  if (Object.keys(dirty).length > 0) {
    if (!confirm('You have unsaved changes. Discard and switch category?')) return;
  }
  currentCat = cat;
  document.querySelectorAll('.cat-tab').forEach(t => t.classList.remove('active'));
  el.classList.add('active');
  load();
}

function toggleCol(key, el) {
  el.classList.toggle('active');
  visibleCols.has(key) ? visibleCols.delete(key) : visibleCols.add(key);
  render();
}

function getVal(r, path) {
  if (path === 'oc.0.country')   return r.overclockers?.[0]?.country || '';
  if (path === 'hw.cooling')     return r.hardware?.cooling || '';
  if (path === 'hw.motherboard') return r.hardware?.motherboard || '';
  if (path === 'hw.memory')      return r.hardware?.memory || '';
  if (path === 'tags')           return (r.tags || []).join(', ');
  if (path === 'notes')          return r.notes || '';
  if (path === 'subcategory')    return (Array.isArray(r.subcategory) ? r.subcategory : []).join(', ');
  return '';
}

function render() {
  const cols = ALL_COLS.filter(c => visibleCols.has(c.key));
  document.getElementById('grid-head').innerHTML = `<tr>
    <th class="col-fixed" style="min-width:30px"></th>
    <th class="col-fixed" style="min-width:100px;left:30px">Date</th>
    <th style="min-width:110px">Frequency</th>
    <th style="min-width:200px">Hardware</th>
    <th style="min-width:140px">Overclocker</th>
    ${cols.map(c => `<th style="min-width:${c.width}px">${c.label}</th>`).join('')}
  </tr>`;
  document.getElementById('grid-body').innerHTML = records.map(r => {
    const isDirty = !!dirty[r.uid];
    const oc = (r.overclockers || []).map(o => o.handle).join(' & ');
    return `<tr class="${isDirty ? 'dirty' : ''}" data-uid="${r.uid}">
      <td class="col-fixed" style="left:0;width:30px;text-align:center">
        ${isDirty ? '<span class="dirty-dot"></span>' : ''}
      </td>
      <td class="col-fixed" style="left:30px">
        <div class="cell-static muted">${r.achieved_at}</div>
      </td>
      <td><div class="cell-static freq">${r.value_mhz.toFixed(2)}</div></td>
      <td><div class="cell-static">${r.hardware?.primary || ''}</div></td>
      <td><div class="cell-static muted">${oc}</div></td>
      ${cols.map(c => {
        const val = dirty[r.uid]?.display?.[c.key] !== undefined
          ? dirty[r.uid].display[c.key]
          : getVal(r, c.path);
        const isChanged = dirty[r.uid]?.display?.[c.key] !== undefined;
        return `<td class="cell-edit">
          <input class="cell-input ${isChanged ? 'changed' : ''}"
            data-uid="${r.uid}" data-col="${c.key}" data-path="${c.path}"
            value="${escHtml(val)}"
            onchange="onCellChange(this)"
            onkeydown="onKeyDown(event,this)">
        </td>`;
      }).join('')}
    </tr>`;
  }).join('');
}

function escHtml(s) {
  return String(s).replace(/&/g,'&amp;').replace(/"/g,'&quot;').replace(/</g,'&lt;');
}

function onCellChange(input) {
  const uid  = input.dataset.uid;
  const col  = input.dataset.col;
  const path = input.dataset.path;
  const val  = input.value.trim();
  const r    = records.find(r => r.uid === uid);
  const orig = getVal(r, path);

  if (!dirty[uid]) dirty[uid] = { fields: {}, display: {} };

  if (val === orig) {
    delete dirty[uid].display[col];
    delete dirty[uid].fields[col];
    input.classList.remove('changed');
    if (!Object.keys(dirty[uid].display).length) delete dirty[uid];
  } else {
    dirty[uid].display[col] = val;
    dirty[uid].fields[col] = { path, value: val };
    input.classList.add('changed');
  }

  const row = input.closest('tr');
  const dotCell = row.querySelector('td:first-child');
  const isDirty = !!dirty[uid];
  row.classList.toggle('dirty', isDirty);
  dotCell.innerHTML = isDirty ? '<span class="dirty-dot"></span>' : '';
  updateSaveBtn();
}

function onKeyDown(e, input) {
  if (e.key === 'Enter' || e.key === 'ArrowUp' || e.key === 'ArrowDown') {
    e.preventDefault();
    const col = input.dataset.col;
    const allInputs = [...document.querySelectorAll(`[data-col="${col}"]`)];
    const idx = allInputs.indexOf(input);
    const next = (e.key === 'ArrowUp') ? allInputs[idx-1] : allInputs[idx+1];
    if (next) next.focus();
  }
}

function updateSaveBtn() {
  const count = Object.keys(dirty).length;
  const btn = document.getElementById('btn-save');
  btn.disabled = count === 0;
  btn.textContent = count > 0 ? `Save ${count} Record${count>1?'s':''}` : 'Save Changes';
  document.getElementById('status').textContent =
    count > 0 ? `${count} unsaved` : `${records.length} records`;
}

async function saveAll() {
  const changes = Object.entries(dirty).map(([uid, d]) => {
    const fields = {};
    for (const [col, {path, value}] of Object.entries(d.fields)) {
      if (path === 'oc.0.country') {
        // FIX: uppercase country on save to match schema pattern ^[A-Z]{2}$
        fields.overclockers = [{ country: value ? value.toUpperCase() : null }];
      } else if (path.startsWith('hw.')) {
        const hw_key = path.replace('hw.', '');
        if (!fields.hardware) fields.hardware = {};
        fields.hardware[hw_key] = value || null;
      } else if (path === 'tags') {
        fields.tags = value ? value.split(',').map(t => t.trim()).filter(Boolean) : [];
      } else if (path === 'notes') {
        fields.notes = value || null;
      } else if (path === 'subcategory') {
        // FIX #8: always send as list, never raw string
        fields.subcategory = value ? value.split(',').map(s => s.trim()).filter(Boolean) : [];
      }
    }
    return { category: currentCat, uid, fields };
  });

  try {
    const res = await fetch('/api/records/bulk-save', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(changes),
    });
    const json = await res.json();
    if (json.ok) {
      toast(`Saved ${json.saved} records ✓`, 'ok');
      await load();
    } else {
      toast('Save failed', 'err');
    }
  } catch(e) {
    toast('Error: ' + e.message, 'err');
  }
}

function toast(msg, type='ok') {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.className = `toast ${type} show`;
  clearTimeout(el._t);
  el._t = setTimeout(() => el.classList.remove('show'), 2500);
}

window.addEventListener('beforeunload', e => {
  if (Object.keys(dirty).length) e.preventDefault();
});

init();
</script>
</body>
</html>"""


OVERCLOCKERS_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>OC Museum — Overclocker Manager</title>
<style>
@import url('https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;600&family=Inter:wght@400;500;600&display=swap');
:root {
  --bg: #0f0f13; --bg2: #16161f; --bg3: #1c1c28;
  --border: #2a2a3d; --border-hi: #3a3a5a;
  --accent: #e8490f; --accent-glow: rgba(232,73,15,0.12);
  --green: #00c875; --red: #ff4466; --blue: #4488ff;
  --text: #e8e8f0; --muted: #7070a0; --dim: #3a3a5a;
  --mono: 'IBM Plex Mono', monospace;
  --sans: 'Inter', sans-serif;
}
*, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
body { background: var(--bg); color: var(--text); font-family: var(--sans);
  font-size: 13px; display: flex; flex-direction: column; height: 100vh; overflow: hidden; }
.toolbar { display: flex; align-items: center; gap: 12px; padding: 10px 20px;
  background: var(--bg2); border-bottom: 1px solid var(--border); flex-shrink: 0; }
.toolbar-title { font-family: var(--mono); font-size: 12px; color: var(--accent);
  font-weight: 600; letter-spacing: 0.05em; margin-right: 8px; }
.spacer { flex: 1; }
.status { font-family: var(--mono); font-size: 11px; color: var(--muted); min-width: 120px; text-align: right; }
.btn { padding: 6px 16px; border-radius: 4px; border: 1px solid var(--border);
  background: var(--bg3); color: var(--text); font-family: var(--mono); font-size: 11px;
  cursor: pointer; font-weight: 600; transition: all 0.15s; }
.btn:hover { border-color: var(--border-hi); }
.btn-save { background: var(--accent); border-color: var(--accent); color: #fff; }
.btn-save:hover { opacity: 0.85; }
.btn-save:disabled { opacity: 0.4; cursor: not-allowed; }
.btn-link { color: var(--muted); text-decoration: none; font-family: var(--mono);
  font-size: 11px; padding: 6px 10px; border-radius: 4px; transition: color 0.15s; }
.btn-link:hover { color: var(--accent); }
.search-wrap { padding: 0 12px; }
.search-input { padding: 5px 10px; border-radius: 4px; border: 1px solid var(--border);
  background: var(--bg3); color: var(--text); font-family: var(--mono); font-size: 11px;
  outline: none; width: 200px; }
.search-input:focus { border-color: var(--accent); }
.main { flex: 1; display: flex; overflow: hidden; }
.oc-list { width: 320px; flex-shrink: 0; border-right: 1px solid var(--border);
  background: var(--bg2); overflow-y: auto; }
.oc-item { padding: 12px 16px; border-bottom: 1px solid var(--border);
  cursor: pointer; transition: background 0.1s; }
.oc-item:hover { background: var(--bg3); }
.oc-item.active { background: var(--accent-glow); border-left: 2px solid var(--accent); }
.oc-item .oc-name { font-family: var(--mono); font-size: 13px; font-weight: 600; color: var(--text); }
.oc-item .oc-meta { font-size: 11px; color: var(--muted); margin-top: 4px; }
.oc-item .oc-count { font-family: var(--mono); font-size: 10px; color: var(--dim); margin-top: 2px; }
.editor { flex: 1; overflow-y: auto; padding: 32px; }
.editor-empty { display: flex; align-items: center; justify-content: center;
  height: 100%; color: var(--dim); font-family: var(--mono); font-size: 13px; }
.editor-header { display: flex; align-items: center; justify-content: space-between; margin-bottom: 28px; }
.editor-title { font-family: var(--mono); font-size: 18px; color: var(--text); font-weight: 600; }
.editor-subtitle { font-family: var(--mono); font-size: 11px; color: var(--muted); margin-top: 4px; }
.editor-actions { display: flex; gap: 8px; }
.section { margin-bottom: 28px; }
.section-title { font-family: var(--mono); font-size: 10px; font-weight: 600;
  color: var(--dim); letter-spacing: 0.1em; text-transform: uppercase;
  margin-bottom: 12px; padding-bottom: 6px; border-bottom: 1px solid var(--border); }
.field-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
.field { display: flex; flex-direction: column; gap: 4px; }
.field.span2 { grid-column: span 2; }
.field label { font-family: var(--mono); font-size: 10px; color: var(--muted);
  text-transform: uppercase; letter-spacing: 0.08em; }
.field input, .field textarea {
  padding: 7px 10px; border-radius: 4px; border: 1px solid var(--border);
  background: var(--bg3); color: var(--text); font-family: var(--mono); font-size: 12px;
  outline: none; transition: border-color 0.15s; }
.field input:focus, .field textarea:focus { border-color: var(--accent); }
.field textarea { resize: vertical; min-height: 40px; }
.records-table { width: 100%; border-collapse: collapse; margin-top: 8px; }
.records-table th { text-align: left; padding: 6px 10px; font-family: var(--mono);
  font-size: 10px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.08em;
  border-bottom: 1px solid var(--border); }
.records-table td { padding: 6px 10px; font-size: 12px; border-bottom: 1px solid var(--border); }
.records-table tr:last-child td { border-bottom: none; }
.records-table a { color: var(--accent); text-decoration: none; font-family: var(--mono); font-size: 11px; }
.records-table a:hover { text-decoration: underline; }
.toast { position: fixed; bottom: 24px; right: 24px; padding: 10px 18px;
  border-radius: 4px; font-family: var(--mono); font-size: 12px; font-weight: 600;
  z-index: 999; transform: translateY(80px); opacity: 0; transition: all 0.25s; pointer-events: none; }
.toast.show { transform: translateY(0); opacity: 1; }
.toast.ok { background: var(--green); color: #000; }
.toast.err { background: var(--red); color: #fff; }
::-webkit-scrollbar { width: 5px; }
::-webkit-scrollbar-track { background: transparent; }
::-webkit-scrollbar-thumb { background: var(--border-hi); border-radius: 3px; }
</style>
</head>
<body>
<div class="toolbar">
  <a class="btn-link" href="/">← Record Editor</a>
  <a class="btn-link" href="/bulk">Bulk Editor</a>
  <div class="toolbar-title">OVERCLOCKER MANAGER</div>
  <div class="search-wrap">
    <input class="search-input" type="text" placeholder="Search overclockers…" oninput="filterList(this.value)">
  </div>
  <div class="spacer"></div>
  <div class="status" id="status">Loading…</div>
  <button class="btn btn-save" id="btn-save" onclick="saveOC()" disabled>Save Changes</button>
</div>
<div class="main">
  <div class="oc-list" id="oc-list"></div>
  <div class="editor" id="editor">
    <div class="editor-empty">← Select an overclocker to edit</div>
  </div>
</div>
<div class="toast" id="toast"></div>
<script>
let allOCs = [];
let filteredOCs = [];
let selectedOC = null;
let originalHandle = null;
let dirty = false;
let searchQuery = '';
let recordCache = {};

async function init() { await loadOCs(); }

async function loadOCs() {
  document.getElementById('status').textContent = 'Loading…';
  const res = await fetch('/api/overclockers');
  allOCs = await res.json();
  filterList(searchQuery);
  document.getElementById('status').textContent = `${allOCs.length} overclockers`;
}

function filterList(q) {
  searchQuery = q.toLowerCase();
  filteredOCs = allOCs.filter(oc => {
    if (!searchQuery) return true;
    const hay = [oc.handle, oc.real_name || '', (oc.aliases || []).join(' '), oc.country || ''].join(' ').toLowerCase();
    return hay.includes(searchQuery);
  });
  renderList();
}

function renderList() {
  const el = document.getElementById('oc-list');
  el.innerHTML = filteredOCs.map(oc => {
    const active = selectedOC?.handle === oc.handle ? ' active' : '';
    const recCount = oc.records?.length || 0;
    const cats = [...new Set((oc.records || []).map(r => r.category))].join('/').toUpperCase();
    const aliasBadge = (oc.aliases && oc.aliases.length > 0)
      ? `<span style="font-size:9px;color:var(--blue);margin-left:6px">[${oc.aliases.length} alias${oc.aliases.length>1?'es':''}]</span>`
      : '';
    return `<div class="oc-item${active}" onclick='selectOC(${JSON.stringify(oc.handle)})'>
      <div class="oc-name">${escHtml(oc.handle)}${aliasBadge}</div>
      <div class="oc-meta">${escHtml(oc.real_name || '—')} ${oc.country ? '· ' + escHtml(oc.country) : ''}</div>
      ${oc.aliases && oc.aliases.length > 0 ? `<div style="font-size:10px;color:var(--dim);margin-top:2px">${oc.aliases.map(a=>escHtml(a)).join(', ')}</div>` : ''}
      <div class="oc-count">${recCount} record${recCount !== 1 ? 's' : ''} · ${cats}</div>
    </div>`;
  }).join('');
}

// FIX #4: escHtml now correctly uses HTML entity strings
function escHtml(s) {
  return String(s)
    .replace(/&/g, '&amp;')
    .replace(/"/g, '&quot;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
}

function selectOC(handle) {
  if (dirty) {
    if (!confirm('You have unsaved changes. Discard?')) return;
    dirty = false;
    updateSaveBtn();
  }
  selectedOC = allOCs.find(o => o.handle === handle);
  originalHandle = handle;
  renderEditor();
  // FIX #5: actually call loadRecordDetails after rendering
  loadRecordDetails();
  renderList();
}

function renderEditor() {
  const oc = selectedOC;
  if (!oc) {
    document.getElementById('editor').innerHTML = '<div class="editor-empty">← Select an overclocker to edit</div>';
    return;
  }
  const recCount = oc.records?.length || 0;
  document.getElementById('editor').innerHTML = `
    <div class="editor-header">
      <div>
        <div class="editor-title">${escHtml(oc.handle)}</div>
        <div class="editor-subtitle">${recCount} record${recCount !== 1 ? 's' : ''} across all categories</div>
      </div>
      <div class="editor-actions">
        <button class="btn" onclick="loadOCs()">↺ Refresh</button>
      </div>
    </div>
    <div class="section">
      <div class="section-title">Profile</div>
      <div class="field-grid">
        <div class="field">
          <label>Current Handle</label>
          <input id="f-handle" value="${escHtml(oc.handle)}" onchange="onFieldChange()">
        </div>
        <div class="field">
          <label>Real Name</label>
          <input id="f-realname" value="${escHtml(oc.real_name || '')}" placeholder="e.g. John Doe" onchange="onFieldChange()">
        </div>
        <div class="field">
          <label>Country (ISO)</label>
          <input id="f-country" value="${escHtml(oc.country || '')}" placeholder="e.g. US, TW, DE" onchange="onFieldChange()">
        </div>
        <div class="field">
          <label>Profile URL</label>
          <input id="f-profile" value="${escHtml(oc.profile_url || '')}" placeholder="https://…" onchange="onFieldChange()">
        </div>
        <div class="field span2">
          <label>Aliases (comma-separated)</label>
          <textarea id="f-aliases" placeholder="Previous handles, alternate spellings…" onchange="onFieldChange()" style="min-height:60px">${escHtml((oc.aliases || []).join(', '))}</textarea>
          <div style="font-size:10px;color:var(--dim);margin-top:4px">Add previous handles here so records keep their historical name but can be found via search.</div>
        </div>
      </div>
    </div>
    <div class="section">
      <div class="section-title">Records (${recCount})</div>
      ${recCount > 0 ? `
        <table class="records-table" id="records-table">
          <thead><tr><th>UID</th><th>Category</th><th>Frequency</th><th>Hardware</th></tr></thead>
          <tbody>
            ${(oc.records || []).map(r => `
              <tr id="rec-row-${r.uid}">
                <td><a href="/?cat=${r.category}&uid=${r.uid}" target="_blank">${escHtml(r.uid)}</a></td>
                <td>${escHtml(r.category.toUpperCase())}</td>
                <td id="rec-freq-${r.uid}">…</td>
                <td id="rec-hw-${r.uid}">…</td>
              </tr>
            `).join('')}
          </tbody>
        </table>
      ` : '<div style="color:var(--dim);font-family:var(--mono);font-size:12px;padding:12px 0">No records found</div>'}
    </div>
  `;
}

// FIX #5: load record details and populate the table cells directly
async function loadRecordDetails() {
  if (!selectedOC) return;
  for (const r of (selectedOC.records || [])) {
    const key = r.category + '/' + r.uid;
    if (!recordCache[key]) {
      try {
        const res = await fetch(`/api/record?category=${r.category}&uid=${r.uid}`);
        const data = await res.json();
        recordCache[key] = {
          freq: data.value_mhz ? data.value_mhz.toFixed(2) + ' MHz' : '—',
          hw:   data.hardware?.primary || '—'
        };
      } catch(e) {
        recordCache[key] = { freq: '—', hw: '—' };
      }
    }
    // Update cells directly without re-rendering the whole editor
    const freqEl = document.getElementById(`rec-freq-${r.uid}`);
    const hwEl   = document.getElementById(`rec-hw-${r.uid}`);
    if (freqEl) freqEl.textContent = recordCache[key].freq;
    if (hwEl)   hwEl.textContent   = recordCache[key].hw;
  }
}

function onFieldChange() { dirty = true; updateSaveBtn(); }

function updateSaveBtn() {
  document.getElementById('btn-save').disabled = !dirty;
}

async function saveOC() {
  if (!selectedOC) return;
  const data = {
    old_handle:  originalHandle,
    handle:      document.getElementById('f-handle').value.trim(),
    real_name:   document.getElementById('f-realname').value.trim() || null,
    country:     document.getElementById('f-country').value.trim().toUpperCase() || null,
    profile_url: document.getElementById('f-profile').value.trim() || null,
    aliases:     document.getElementById('f-aliases').value.split(',').map(s => s.trim()).filter(Boolean)
  };

  if (!data.handle) { toast('Handle is required', 'err'); return; }

  try {
    const res = await fetch('/api/overclockers', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(data),
    });
    const json = await res.json();
    if (json.ok) {
      toast(`Updated ${json.updated_records} records ✓`, 'ok');
      dirty = false;
      updateSaveBtn();
      recordCache = {};
      await loadOCs();
      selectedOC = allOCs.find(o => o.handle === data.handle);
      originalHandle = data.handle;
      renderEditor();
      loadRecordDetails();
      renderList();
    } else {
      toast('Error: ' + (json.error || 'unknown'), 'err');
    }
  } catch(e) {
    toast('Save failed: ' + e.message, 'err');
  }
}

function toast(msg, type='ok') {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.className = `toast ${type} show`;
  clearTimeout(el._t);
  el._t = setTimeout(() => el.classList.remove('show'), 2500);
}

window.addEventListener('beforeunload', e => { if (dirty) e.preventDefault(); });

init();
</script>
</body>
</html>"""


if __name__ == "__main__":
    server = AdminServer(("localhost", PORT), AdminHandler)
    print(f"\n  OC Museum Admin Server")
    print(f"  ─────────────────────────────")
    print(f"  → http://localhost:{PORT}")
    print(f"  → Serving repo at: {ROOT}")
    print(f"  → Ctrl+C to stop\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n  Server stopped.")