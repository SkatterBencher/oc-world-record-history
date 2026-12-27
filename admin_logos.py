"""
Logo manager for the local admin server.

Manages the vendor logos in _logos/: which vendors have one, uploading a file,
and finding one on Wikimedia Commons. _logos/logos.json keeps the source, author
and licence of every file. build.py puts the logos on the vendor pages.
"""

import base64
import binascii
import html
import io
import json
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

import admin_sources
import profiles

ROOT = Path(__file__).parent.resolve()
LOGO_DIR = ROOT / "_logos"
STORE = LOGO_DIR / "logos.json"
INDEX = ROOT / "site" / "data" / "index.json"

MAX_BYTES = 2 * 1024 * 1024
MAX_REQUEST = MAX_BYTES * 4 // 3 + 10_000       # the file is sent as base64
MAX_SIZE = (480, 240)                           # shown at 200x56 at most
CARD_SIZE = (900, 240)                          # PNG version of an SVG, for the social preview cards
TEXT_FIELDS = {"source": 500, "author": 120, "license": 60}
# Suggestions; build.py shows a credit line for all except profiles.NO_CREDIT_LICENSES
LICENSES = ["Public domain", "CC0", "Used with permission", "CC BY 4.0", "CC BY-SA 4.0"]

COMMONS_API = "https://commons.wikimedia.org/w/api.php"
COMMONS_TYPES = {"image/svg+xml", "image/png", "image/jpeg", "image/webp"}
USER_AGENT = "vendor-logo-manager/1.0"

_lock = threading.Lock()


# ── STORE ─────────────────────────────────────────────

def load_store():
    return json.loads(STORE.read_text(encoding="utf-8")) if STORE.exists() else {}


def save_store(store):
    LOGO_DIR.mkdir(exist_ok=True)
    tmp = STORE.with_suffix(".tmp")
    text = json.dumps(dict(sorted(store.items())), ensure_ascii=False, indent=2) + "\n"
    tmp.write_text(text, encoding="utf-8", newline="\n")
    tmp.replace(STORE)


def list_logos():
    """All vendors on the site, most records first, with their logo if they have one."""
    store = load_store()
    vendors = {}
    for record in json.loads(INDEX.read_text(encoding="utf-8")):
        for name in {vendor for _, vendor in profiles.record_vendors(record).values()}:
            vendors[name] = vendors.get(name, 0) + 1
    out = []
    for name, count in sorted(vendors.items(), key=lambda v: (-v[1], v[0].casefold())):
        slug = profiles.slugify(name)
        logo = store.get(slug)
        if logo:
            path = LOGO_DIR / logo["file"]
            logo = {**logo, "version": path.stat().st_mtime_ns if path.exists() else 0, "missing": not path.exists()}
        out.append({"slug": slug, "name": name, "records": count, "logo": logo})
    return out


def _check_slug(slug):
    known = {profiles.slugify(name) for vendors in
             (profiles.CHIP_VENDORS, profiles.MOTHERBOARD_VENDORS, profiles.MEMORY_VENDORS) for name, _ in vendors}
    if slug not in known:
        raise ValueError("unknown vendor")


def _check_details(details):
    out = {}
    for field, limit in TEXT_FIELDS.items():
        value = details.get(field) or ""
        if not isinstance(value, str) or len(value) > limit:
            raise ValueError(f"invalid {field}")
        out[field] = " ".join(value.split())
    if not out["license"]:
        raise ValueError("fill in the licence")
    if out["source"] and not re.match(r"https?://", out["source"], re.IGNORECASE):
        raise ValueError("the source must be a web address")
    return out


# ── IMAGES ────────────────────────────────────────────

SVG_NS, XLINK_NS = "http://www.w3.org/2000/svg", "http://www.w3.org/1999/xlink"


def clean_svg(data):
    """
    Adobe Illustrator adds entities, its own elements and sometimes hundreds of
    kilobytes of editing data. Return the SVG with only the drawing left.
    """
    if re.search(rb"<!ENTITY\s+(%|\S+\s+(SYSTEM|PUBLIC))", data, re.IGNORECASE):
        raise ValueError("this SVG loads external files, which isn't allowed")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as e:
        raise ValueError(f"not a valid SVG: {e}")
    for parent in list(root.iter()):
        for name in list(parent.attrib):
            if name.startswith("{") and not name.startswith(("{" + XLINK_NS, "{http://www.w3.org/XML/")):
                del parent.attrib[name]
        for el in list(parent):
            adobe = el.tag == f"{{{SVG_NS}}}foreignObject" and "adobe.com" in el.get("requiredExtensions", "")
            if adobe or not str(el.tag).startswith("{" + SVG_NS):
                parent.remove(el)
    ET.register_namespace("", SVG_NS)
    ET.register_namespace("xlink", XLINK_NS)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def check_svg(data):
    """
    An SVG can contain scripts and load things from elsewhere. Browsers ignore
    that in an <img>, but not when the file is opened directly, so refuse it.
    """
    try:
        root = ET.fromstring(data)
    except ET.ParseError as e:
        raise ValueError(f"not a valid SVG: {e}")
    if root.tag != "{http://www.w3.org/2000/svg}svg":
        raise ValueError("not an SVG file")
    for el in root.iter():
        tag = str(el.tag).rsplit("}", 1)[-1].lower()
        if tag in ("script", "foreignobject", "iframe", "embed", "object"):
            raise ValueError(f"this SVG contains a <{tag}> element, which isn't allowed")
        if tag == "style" and re.search(r"@import|url\(\s*['\"]?(?!#)", el.text or "", re.IGNORECASE):
            raise ValueError("this SVG loads external files, which isn't allowed")
        for attr, value in el.attrib.items():
            attr = attr.rsplit("}", 1)[-1].lower()
            if attr.startswith("on"):
                raise ValueError(f"this SVG contains a script ({attr}), which isn't allowed")
            value = re.sub(r"\s", "", value).lower()
            local = value.startswith("#") or value.startswith("data:image/") and not value.startswith("data:image/svg")
            if attr in ("href", "src") and tag != "a" and value and not local:
                raise ValueError("this SVG loads external files, which isn't allowed")
            if "javascript:" in value or re.search(r"url\(['\"]?(?!#)", value):
                raise ValueError("this SVG links outside itself, which isn't allowed")


def prepare_image(data, max_size=MAX_SIZE):
    """(extension, bytes) to store: SVG as SVG, other images as a trimmed PNG."""
    if not data:
        raise ValueError("the file is empty")
    if len(data) > MAX_BYTES:
        raise ValueError("the file is larger than 2 MB")
    if re.match(rb"\s*(\xef\xbb\xbf)?\s*<", data):
        if re.search(rb"<!ENTITY", data, re.IGNORECASE):
            data = clean_svg(data)
        check_svg(data)
        return "svg", data

    from PIL import Image, ImageOps
    try:
        with Image.open(io.BytesIO(data)) as im:
            if im.format not in ("PNG", "JPEG", "WEBP", "GIF"):
                raise ValueError("use an SVG, PNG, JPEG or WebP file")
            im = ImageOps.exif_transpose(im).convert("RGBA")
    except (OSError, Image.DecompressionBombError):
        raise ValueError("use an SVG, PNG, JPEG or WebP file")
    box = im.getchannel("A").getbbox()          # trim transparent edges
    if not box:
        raise ValueError("the image is completely transparent")
    im = im.crop(box)
    im.thumbnail(max_size, Image.LANCZOS)
    out = io.BytesIO()
    im.save(out, "PNG", optimize=True)
    return "png", out.getvalue()


# ── CHANGES ───────────────────────────────────────────

def _card_path(slug):
    return LOGO_DIR / "png" / f"{slug}.png"


def _store_card(slug, content):
    ext, image = prepare_image(content, CARD_SIZE)
    if ext != "png":
        raise ValueError("the preview isn't a PNG")
    with _lock:
        if load_store().get(slug, {}).get("file") != f"{slug}.svg":
            raise ValueError("this vendor has no SVG logo")
        _card_path(slug).parent.mkdir(parents=True, exist_ok=True)
        _card_path(slug).write_bytes(image)


def _decode(content):
    try:
        return base64.b64decode(content, validate=True)
    except (binascii.Error, TypeError, ValueError):
        raise ValueError("the file didn't arrive correctly")


def _store_logo(slug, data, details):
    ext, content = prepare_image(data)
    with _lock:
        store = load_store()
        old = store.get(slug)
        name = f"{slug}.{ext}"
        LOGO_DIR.mkdir(exist_ok=True)
        (LOGO_DIR / name).write_bytes(content)
        store[slug] = {"file": name, **details}
        save_store(store)
        _card_path(slug).unlink(missing_ok=True)        # the page sends a new one
        if old and old["file"] != name and old["file"].startswith(f"{slug}."):
            (LOGO_DIR / old["file"]).unlink(missing_ok=True)


def update_logo(data):
    """
    Save a logo. data has the vendor slug and one of:
    - commons: title of a Wikimedia Commons file; details are looked up
    - content: the file as base64, plus source, author and license
    - card: PNG version of the current SVG logo as base64, drawn by the page
    - only source, author and license, to correct those of the current logo
    """
    slug = data.get("slug")
    _check_slug(slug)
    if data.get("commons"):
        info = _commons_query({"titles": f"File:{data['commons']}"})
        if not info:
            raise ValueError("file not found on Wikimedia Commons")
        content = _fetch(info[0]["url"], MAX_BYTES)
        _store_logo(slug, content, _check_details(
            {"source": info[0]["page"], "author": info[0]["author"], "license": info[0]["license"]}))
        return
    if data.get("card") is not None:
        _store_card(slug, _decode(data["card"]))
        return
    details = _check_details(data)
    if data.get("content") is not None:
        _store_logo(slug, _decode(data["content"]), details)
        return
    with _lock:
        store = load_store()
        if slug not in store:
            raise ValueError("choose a file first")
        store[slug].update(details)
        save_store(store)


def delete_logo(slug):
    _check_slug(slug)
    with _lock:
        store = load_store()
        logo = store.pop(slug, None)
        if not logo:
            raise ValueError("this vendor has no logo")
        save_store(store)
        if logo["file"].startswith(f"{slug}."):
            (LOGO_DIR / logo["file"]).unlink(missing_ok=True)
        _card_path(slug).unlink(missing_ok=True)


def logo_path(filename):
    """Path of a logo listed in logos.json, or None."""
    if any(logo["file"] == filename for logo in load_store().values()):
        path = (LOGO_DIR / filename).resolve()
        return path if path.parent == LOGO_DIR and path.is_file() else None
    return None


# ── WIKIMEDIA COMMONS ─────────────────────────────────

def _fetch(url, limit):
    if urllib.parse.urlsplit(url).hostname not in ("commons.wikimedia.org", "upload.wikimedia.org"):
        raise ValueError("unexpected address")
    try:
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(request, timeout=20) as res:
            data = res.read(limit + 1)
    except urllib.error.HTTPError as e:
        if e.code == 429:
            wait = e.headers.get("Retry-After") or ""
            when = f"in {max(1, round(int(wait) / 60))} min" if wait.isdigit() else "later"
            raise ValueError(f"Wikimedia Commons is limiting requests; try again {when}")
        raise ValueError(f"Wikimedia Commons answered with an error ({e.code})")
    except OSError as e:
        raise ValueError(f"Wikimedia Commons can't be reached: {e}")
    if len(data) > limit:
        raise ValueError("the file is larger than 2 MB")
    return data


def _commons_query(params):
    query = urllib.parse.urlencode({
        "action": "query", "format": "json", "prop": "imageinfo", "iiurlwidth": 250,
        "iiprop": "url|mime|extmetadata", "iiextmetadatafilter": "LicenseShortName|Artist", **params,
    })
    result = json.loads(_fetch(f"{COMMONS_API}?{query}", MAX_BYTES))
    if "error" in result:
        raise ValueError(f"Wikimedia Commons: {result['error'].get('info', 'unknown error')}")
    files = []
    for page in sorted(result.get("query", {}).get("pages", {}).values(), key=lambda p: p.get("index", 0)):
        info = (page.get("imageinfo") or [None])[0]
        if not info or info.get("mime") not in COMMONS_TYPES:
            continue
        meta = info.get("extmetadata", {})
        author = re.sub(r"<[^>]+>", " ", meta.get("Artist", {}).get("value", ""))
        author = "" if "unknown author" in author.lower() else html.unescape(author)
        files.append({
            "title": page["title"].split(":", 1)[1], "url": info["url"], "page": info["descriptionurl"],
            "thumb": info.get("thumburl") or info["url"],
            "author": " ".join(author.split())[:TEXT_FIELDS["author"]],
            "license": meta.get("LicenseShortName", {}).get("value", "")[:TEXT_FIELDS["license"]] or "Unknown",
        })
    return files


def search_commons(text):
    text = " ".join(text.split())
    if not text or len(text) > 100:
        raise ValueError("enter a search term")
    return _commons_query({"generator": "search", "gsrsearch": text, "gsrnamespace": 6, "gsrlimit": 18})


# ── PAGE ──────────────────────────────────────────────

# Same look as the source manager
_STYLE = admin_sources.SOURCES_HTML.split("<style>", 1)[1].split("</style>", 1)[0]

LOGOS_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>OC Museum — Logo Manager</title>
<style>__STYLE__
.paper { background: #fff; border-radius: 4px; display: flex; align-items: center; justify-content: center; }
.paper img { object-fit: contain; }
td .paper { width: 110px; height: 40px; padding: 5px; }
td .paper img { width: 100%; height: 100%; }
td .paper.none { background: none; border: 1px dashed var(--border-hi); color: var(--muted); font-size: 11px; }
.big { height: 110px; margin-top: 14px; }
.big img { height: 56px; max-width: 200px; }
.big.none { background: none; border: 1px dashed var(--border-hi); color: var(--muted); }
.big.over { border: 1px dashed var(--accent); }
.row { display: flex; gap: 8px; margin-top: 10px; flex-wrap: wrap; }
.row input[type=search] { flex: 1; }
.btn:disabled { opacity: .5; cursor: default; }
.btn.go { background: var(--accent); border-color: var(--accent); color: #fff; }
.found { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-top: 12px; }
.hit { border: 1px solid var(--border); border-radius: 4px; padding: 8px; display: flex; flex-direction: column; gap: 6px; }
.hit .paper { height: 70px; }
.hit .paper img { width: 90%; height: 54px; }
.hit .sub { overflow-wrap: anywhere; flex: 1; }
</style>
</head>
<body>
<div class="toolbar">
  <a class="btn" href="/">← Record Editor</a>
  <div class="title">LOGO MANAGER</div>
  <button class="btn on" data-tab="missing">Missing</button>
  <button class="btn" data-tab="done">With logo</button>
  <input id="q" type="search" placeholder="Search vendor…" style="width:180px">
  <button class="btn" id="rebuild">Rebuild site</button>
  <div class="status" id="status">Loading…</div>
</div>
<div class="main">
  <div class="list"><table><thead><tr><th>Logo</th><th>Vendor</th><th>Records</th><th>Licence</th></tr></thead><tbody id="rows"></tbody></table></div>
  <div class="detail" id="detail"></div>
</div>
<div class="toast" id="toast"></div>
<datalist id="licenses">__LICENSES__</datalist>
<script>
let all = [], tab = 'missing', selected = null, picked = null, unbuilt = false;
const $ = id => document.getElementById(id);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => '&#' + c.charCodeAt(0) + ';');
const href = u => /^https?:\/\//i.test(u || '') ? esc(u) : '#';
const src = l => `/logo/${encodeURIComponent(l.file)}?v=${l.version}`;
const has = v => v.logo && !v.logo.missing;
const current = () => all.find(v => v.slug === selected);

function render() {
  const q = $('q').value.trim().toLowerCase();
  const list = all.filter(v => (tab === 'done') === !!has(v) && v.name.toLowerCase().includes(q));
  $('rows').innerHTML = list.map(v => `<tr data-slug="${esc(v.slug)}" class="${v.slug === selected ? 'sel' : ''}">
    <td><div class="paper ${has(v) ? '' : 'none'}">${has(v) ? `<img src="${src(v.logo)}" alt="">` : 'none'}</div></td>
    <td><b>${esc(v.name)}</b></td><td class="num">${v.records}</td><td class="sub">${esc(v.logo?.license || '—')}</td></tr>`).join('')
    || '<tr><td colspan="4" class="empty">Nothing here</td></tr>';
  const done = all.filter(has).length;
  document.querySelectorAll('[data-tab]').forEach(b => {
    b.classList.toggle('on', b.dataset.tab === tab);
    b.textContent = b.dataset.tab === 'done' ? `With logo ${done}` : `Missing ${all.length - done}`;
  });
  $('status').textContent = `${done} of ${all.length} vendors have a logo` + (unbuilt ? ' · rebuild to update the site' : '');
  $('rebuild').classList.toggle('on', unbuilt);
}

function renderDetail() {
  const v = current();
  if (!v) { $('detail').innerHTML = '<div class="empty">← Select a vendor</div>'; return; }
  const l = v.logo || {};
  $('detail').innerHTML = `
    <h2>${esc(v.name)}</h2>
    <div class="sub" style="margin-top:6px">${v.records} record${v.records === 1 ? '' : 's'}${
      l.source ? ` · <a href="${href(l.source)}" target="_blank" rel="noreferrer">Logo source</a>` : ''}</div>
    <div class="paper big ${has(v) ? '' : 'none'}" id="drop">${has(v) ? `<img src="${src(l)}" alt="">` : 'Drop a file here'}</div>
    <h3>Upload</h3>
    <div class="field"><label for="file">File</label><input id="file" type="file" accept=".svg,.png,.jpg,.jpeg,.webp"></div>
    <div class="field"><label for="license">Licence</label><input id="license" list="licenses" maxlength="60" value="${esc(l.license)}" placeholder="Public domain"></div>
    <div class="field"><label for="author">Author</label><input id="author" maxlength="120" value="${esc(l.author)}" placeholder="${esc(v.name)}"></div>
    <div class="field"><label for="source">Source</label><input id="source" maxlength="500" value="${esc(l.source)}" placeholder="https://…"></div>
    <div class="row"><button class="btn go" id="save">Save</button>
      ${v.logo ? '<button class="btn" id="remove">Remove logo</button>' : ''}</div>
    <div class="sub" style="margin-top:8px">SVG is best. Other images are trimmed and saved as PNG. The page has a white background, so avoid white logos.</div>
    <h3>Find on Wikimedia Commons</h3>
    <div class="row" style="margin-top:0"><input id="term" type="search" maxlength="100" value="${esc(v.name)} logo" aria-label="Search term">
      <button class="btn" id="find">Search</button></div>
    <div class="found" id="found"></div>`;
}

function toast(msg, err) {
  const t = $('toast');
  t.textContent = msg; t.className = 'toast show' + (err ? ' err' : '');
  clearTimeout(t._t); t._t = setTimeout(() => t.classList.remove('show'), err ? 6000 : 1500);
}

async function call(url, options) {
  const res = await fetch(url, options);
  const json = await res.json();
  if (!res.ok) throw new Error(json.error);
  return json;
}
const post = data => call('/api/logos', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) });

// Run an action with its button disabled, and report what went wrong
async function run(button, action) {
  button.disabled = true;
  try { await action(); } catch (e) { toast(e.message, true); } finally { button.disabled = false; }
}

// The build can't draw SVGs, so send a PNG version for the social preview card
async function sendCard(slug) {
  const l = all.find(v => v.slug === slug).logo;
  if (!l || !l.file.endsWith('.svg')) return;
  const img = new Image();
  img.src = src(l);
  await img.decode();
  const w = img.naturalWidth || 300, h = img.naturalHeight || 150, scale = Math.min(900 / w, 240 / h);
  const canvas = document.createElement('canvas');
  canvas.width = Math.round(w * scale); canvas.height = Math.round(h * scale);
  canvas.getContext('2d').drawImage(img, 0, 0, canvas.width, canvas.height);
  await post({ slug, card: canvas.toDataURL('image/png').split(',')[1] });
}

async function changed(message, slug) {
  all = await call('/api/logos');
  if (slug) try { await sendCard(slug); } catch (e) { message = 'Saved, but without a preview card image: ' + e.message; }
  picked = null; unbuilt = true;
  render(); renderDetail(); toast(message);
}

function pick(file) {
  if (!file) return;
  if (file.size > 2 * 1024 * 1024) { toast('The file is larger than 2 MB', true); return; }
  const reader = new FileReader(), slug = selected;
  reader.onload = () => {
    if (slug !== selected) return;
    picked = reader.result.split(',')[1] || '';
    $('drop').className = 'paper big';
    $('drop').innerHTML = `<img src="${esc(reader.result)}" alt="Preview">`;
    // Details of the previous logo don't apply to a new file
    const l = current().logo;
    for (const f of ['license', 'author', 'source']) if (l && $(f).value === (l[f] || '')) $(f).value = '';
  };
  reader.readAsDataURL(file);
}

document.addEventListener('click', e => {
  const b = e.target.closest('button'), tr = e.target.closest('tr[data-slug]');
  if (b?.dataset.tab) { tab = b.dataset.tab; render(); return; }
  if (tr) { selected = tr.dataset.slug; picked = null; render(); renderDetail(); return; }
  if (!b) return;
  const slug = selected;
  if (b.id === 'save') run(b, async () => {
    await post({ slug, content: picked, license: $('license').value, author: $('author').value, source: $('source').value });
    await changed('Saved', picked === null ? '' : slug);
  });
  if (b.id === 'remove' && confirm(`Remove the ${current().name} logo?`)) run(b, async () => {
    await call('/api/logos?slug=' + encodeURIComponent(slug), { method: 'DELETE' });
    await changed('Removed');
  });
  if (b.id === 'find') run(b, async () => {
    $('found').innerHTML = '<div class="sub">Searching…</div>';
    let hits = [];
    try { hits = await call('/api/logos/search?q=' + encodeURIComponent($('term').value)); }
    catch (err) { if (slug === selected) $('found').innerHTML = ''; throw err; }
    if (slug !== selected) return;
    $('found').innerHTML = hits.map(h => `<div class="hit"><div class="paper"><img src="${href(h.thumb)}" alt="" loading="lazy" referrerpolicy="no-referrer"></div>
      <div class="sub"><a href="${href(h.page)}" target="_blank" rel="noreferrer">${esc(h.title)}</a><br>${esc(h.license)}</div>
      <button class="btn" data-use="${esc(h.title)}">Use this</button></div>`).join('') || '<div class="sub">Nothing found</div>';
  });
  if (b.dataset.use) run(b, async () => { await post({ slug, commons: b.dataset.use }); await changed('Saved', slug); });
  if (b.id === 'rebuild') run(b, async () => {
    $('status').textContent = 'Rebuilding the site, this takes about a minute…';
    try { await call('/api/rebuild', { method: 'POST' }); unbuilt = false; toast('Site rebuilt'); } finally { render(); }
  });
});
document.addEventListener('change', e => { if (e.target.id === 'file') pick(e.target.files[0]); });
document.addEventListener('keydown', e => { if (e.key === 'Enter' && e.target.id === 'term') $('find').click(); });
document.addEventListener('dragover', e => { e.preventDefault(); $('drop')?.classList.toggle('over', !!e.target.closest('#drop')); });
document.addEventListener('drop', e => { e.preventDefault(); $('drop')?.classList.remove('over'); if (e.target.closest('#drop')) pick(e.dataTransfer.files[0]); });
$('q').addEventListener('input', render);
call('/api/logos').then(data => { all = data; render(); renderDetail(); })
  .catch(e => { $('status').textContent = 'Could not load: ' + e.message; });
</script>
</body>
</html>""".replace("__STYLE__", _STYLE).replace(
    "__LICENSES__", "".join(f'<option value="{name}">' for name in LICENSES))
