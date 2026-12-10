"""
Source manager for the local admin server.

Groups the source links of all records by website and stores ratings and notes
about each website in _research/sources.json. That file is private: it is not
part of the repository and not used by the public site.
"""

import json
import re
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).parent.resolve()
CATEGORIES = ["cpu", "gpu", "memory"]
STORE = ROOT / "_research" / "sources.json"

TYPES = ["", "personal site", "forum", "database", "news", "video", "manufacturer", "other"]
RESEARCH = ["", "in progress", "done"]
TEXT_FIELDS = {"name": 100, "owner": 200, "language": 60, "notes": 5000}

# ── GROUPING ──────────────────────────────────────────

# Country domains where the registered name is the third part (geocities.co.jp)
SECOND_LEVEL = {"ac", "co", "com", "go", "gr", "ne", "net", "or", "org"}

# Shared hosting: the domain belongs to the host, so group by the person instead.
# Number = how many folders of the path identify the person (0 = the subdomain does).
SHARED_HOSTS = [
    (r"(.+\.)?geocities\.(com|co\.jp|jp)", 2),
    (r"(.+\.)?lib\.net", 0),
    (r".+\.fc2\.com", 0),
    (r".+\.hp\.infoseek\.co\.jp", 0),
    (r"isweb\d*\.infoseek\.co\.jp", 2),
    (r".+\.teacup\.com", 1),
    (r".+\.cool\.ne\.jp", 1),
    (r"(members?|homepage\d*)\.nifty\.(com|ne\.jp)", 1),
    (r"(members?|home)\..+", 1),
    (r".+\.(tok2|gaiax)\.com", 2),
    (r".+\.(so-net|plala|dion|dti|hi-ho|sannet|aitai)\.(ne|or)\.jp", 1),
    (r".+\.tripod\.(com|co\.jp)", 0),
    (r"ne\.jp", 3),  # www.ne.jp/asahi/<group>/<person>
    (r"clio\.ne\.jp|alpha-net\.ne\.jp|interq\.or\.jp", 2),
    (r"mdb\.gr\.jp|gooside\.com", 1),
    (r".+\.(miracle|zaq|airnet)\.ne\.jp", 1),
    (r".+\.moon\.ne\.jp|.+\.pair\.com", 0),
]

# The same source under several addresses. Can be changed on the page.
SAME_SOURCE = {
    "x86-secret.com": "x86.fr",
    "canardpc.com": "x86.fr",
    "futuremark.com": "3dmark.com",
    "madonion.com": "3dmark.com",
    "son.lib.net": "t-next.com",
    "nifty.ne.jp": "nifty.com",
    "youtu.be": "youtube.com",
    "twitter.com": "x.com",
}
DEFAULT_NAMES = {"x86.fr": "CPU-Z Validator", "3dmark.com": "3DMark / Futuremark", "t-next.com": "Son"}


def unwrap_archive(url):
    """Return (original URL, True) for a Wayback Machine link."""
    m = re.match(r"https?://web\.archive\.org/web/[^/]+/(.+)", url)
    if not m:
        return url, False
    inner = m[1]
    return (inner if re.match(r"https?:/", inner) else "http://" + inner), True


def site_key(url):
    """Website a URL belongs to: the top domain, or the person on shared hosting."""
    url, _ = unwrap_archive(url.strip())
    if "://" not in url:
        url = "http://" + url
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().removeprefix("www.")
    except ValueError:
        return None
    if "." not in host:
        return None
    folders = [p for p in parts.path.replace("%7E", "~").replace("%7e", "~").split("/") if p]
    if folders and folders[0].startswith("~"):
        return f"{host}/{folders[0]}"
    for pattern, depth in SHARED_HOSTS:
        if re.fullmatch(pattern, host):
            own = [p for p in folders[:depth] if not re.search(r"\.\w{2,4}$", p)]
            return "/".join([host, *own])
    labels = host.split(".")
    if len(labels) > 2 and len(labels[-1]) == 2 and labels[-2] in SECOND_LEVEL:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


# ── PRIVATE STORE ─────────────────────────────────────

def load_store():
    if not STORE.exists():
        return {"sites": {}, "candidates": {}}
    store = json.loads(STORE.read_text("utf-8"))
    store.setdefault("sites", {})
    store.setdefault("candidates", {})
    return store


def save_store(store):
    STORE.parent.mkdir(exist_ok=True)
    tmp = STORE.with_suffix(".tmp")
    tmp.write_text(json.dumps(store, indent=2, ensure_ascii=False), "utf-8")
    tmp.replace(STORE)


def resolve(key, sites):
    """Follow merges to the site a key is shown under."""
    seen = set()
    while key not in seen:
        seen.add(key)
        target = sites.get(key, {}).get("merged_into", SAME_SOURCE.get(key, ""))
        if not target:
            break
        key = target
    return key


# ── API ───────────────────────────────────────────────

def record_links():
    for cat in CATEGORIES:
        for rfile in sorted((ROOT / cat).glob("*/record.json")):
            r = json.loads(rfile.read_text("utf-8"))
            for s in r.get("sources") or []:
                if s.get("url") and site_key(s["url"]):
                    yield cat, rfile.parent.name, r, s


def list_sources():
    store = load_store()
    sites, out = store["sites"], {}

    def entry(key):
        if key not in out:
            info = sites.get(key, {})
            out[key] = {
                "key": key, "domains": [], "links": [], "linked_by": [],
                "name": info.get("name") or DEFAULT_NAMES.get(key, ""),
                **{f: info.get(f, "") for f in ("type", "owner", "language", "notes", "research")},
                "trust": info.get("trust", 0), "pictures": info.get("pictures", 0),
                "rejected": info.get("rejected", False),
            }
        return out[key]

    def add_domain(e, key):
        if key not in e["domains"]:
            e["domains"].append(key)

    for cat, uid, r, s in record_links():
        own = site_key(s["url"])
        e = entry(resolve(own, sites))
        add_domain(e, own)
        e["links"].append({
            "category": cat, "uid": uid, "mhz": r.get("value_mhz"), "date": r.get("achieved_at"),
            "overclockers": [o.get("handle") for o in r.get("overclockers") or []],
            "label": s.get("label"), "url": s["url"],
            "archived": s.get("archived_url") or (s["url"] if unwrap_archive(s["url"])[1] else None),
        })
    for own, c in store["candidates"].items():
        e = entry(resolve(own, sites))
        add_domain(e, own)
        e["linked_by"] = sorted(set(e["linked_by"]) | set(c.get("linked_by", [])))
        e["url"] = c.get("url")
    return sorted(out.values(), key=lambda e: (-len(e["links"]), -len(e["linked_by"]), e["key"]))


def update_source(data):
    """Validate and store changes for one site. Raises ValueError on bad input."""
    key, changes = data.get("key"), data.get("changes")
    known = {e["key"]: e for e in list_sources()}
    domains = {d for e in known.values() for d in e["domains"]}
    if not isinstance(changes, dict) or key not in known.keys() | domains:
        raise ValueError("unknown source")
    store = load_store()
    info = store["sites"].setdefault(key, {})
    for field, value in changes.items():
        if field in ("trust", "pictures"):
            ok = type(value) is int and 0 <= value <= 5
        elif field == "type":
            ok = value in TYPES
        elif field == "research":
            ok = value in RESEARCH
        elif field == "rejected":
            ok = isinstance(value, bool)
        elif field in TEXT_FIELDS:
            ok = isinstance(value, str) and len(value) <= TEXT_FIELDS[field]
        elif field == "merged_into":
            ok = value == "" or (value in known and resolve(value, store["sites"]) != key)
        else:
            ok = False
        if not ok:
            raise ValueError(f"invalid value for {field}")
        info[field] = value
    save_store(store)


def request_allowed(headers, writing=False):
    """Only the admin page itself may use this API: the notes are private."""
    host = headers.get("Host", "")
    if host.rsplit(":", 1)[0] not in ("localhost", "127.0.0.1"):
        return False
    origin = headers.get("Origin")
    return origin == f"http://{host}" if writing or origin else True


# ── PAGE ──────────────────────────────────────────────

SOURCES_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>OC Museum — Source Manager</title>
<style>
@import url('https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;600&family=Inter:wght@400;500;600&display=swap');
:root { color-scheme: dark;
  --bg: #0f0f13; --bg2: #16161f; --bg3: #1c1c28;
  --border: #2a2a3d; --border-hi: #3a3a5a;
  --accent: #e8490f; --accent-glow: rgba(232,73,15,0.15);
  --green: #00c875; --red: #ff4466; --blue: #4488ff;
  --text: #e8e8f0; --muted: #8c8cb8; --dim: #55557c;
  --mono: 'IBM Plex Mono', monospace; --sans: 'Inter', sans-serif;
}
* { box-sizing: border-box; margin: 0; padding: 0; }
body { background: var(--bg); color: var(--text); font-family: var(--sans); font-size: 13px;
  display: flex; flex-direction: column; height: 100vh; overflow: hidden; }
.toolbar { display: flex; align-items: center; gap: 10px; padding: 10px 16px; flex-wrap: wrap;
  border-bottom: 1px solid var(--border); background: var(--bg2); }
.title { font-family: var(--mono); font-size: 12px; font-weight: 600; color: var(--accent); margin: 0 8px; }
a { color: var(--blue); }
.btn, input, select, textarea { font-family: var(--mono); font-size: 11px; color: var(--text);
  background: var(--bg3); border: 1px solid var(--border); border-radius: 4px; padding: 6px 10px; outline: none; }
.btn { cursor: pointer; text-decoration: none; font-weight: 600; }
.btn:hover { border-color: var(--border-hi); }
.btn.on { color: var(--accent); border-color: var(--accent); background: var(--accent-glow); }
input:focus, select:focus, textarea:focus { border-color: var(--accent); }
.status { margin-left: auto; font-family: var(--mono); font-size: 11px; color: var(--muted); }
.main { flex: 1; display: flex; min-height: 0; }
.list { flex: 1; overflow: auto; }
table { width: 100%; border-collapse: collapse; }
th { position: sticky; top: 0; background: var(--bg2); text-align: left; padding: 8px 10px; cursor: pointer;
  font-family: var(--mono); font-size: 10px; color: var(--muted); text-transform: uppercase; white-space: nowrap; z-index: 1; }
td { padding: 7px 10px; border-bottom: 1px solid var(--border); vertical-align: middle; }
.list tbody tr { cursor: pointer; }
.list tbody tr:hover { background: var(--bg3); }
.list tbody tr.sel { background: var(--accent-glow); }
.num { font-family: var(--mono); white-space: nowrap; }
.sub { font-size: 11px; color: var(--muted); }
.rate { white-space: nowrap; }
.rate button { background: none; border: none; color: var(--dim); font-size: 17px; line-height: 1; cursor: pointer; padding: 2px 1px; }
.rate button.on { color: var(--accent); }
.detail { width: 460px; flex-shrink: 0; border-left: 1px solid var(--border); overflow-y: auto; padding: 20px; background: var(--bg2); }
.detail h2 { font-family: var(--mono); font-size: 16px; overflow-wrap: anywhere; }
.detail h3 { font-family: var(--mono); font-size: 10px; text-transform: uppercase; color: var(--muted);
  margin: 20px 0 8px; padding-bottom: 5px; border-bottom: 1px solid var(--border); }
.field { display: grid; grid-template-columns: 110px minmax(0, 1fr); align-items: center; gap: 8px; margin-bottom: 8px; }
.field label { font-family: var(--mono); font-size: 11px; color: var(--muted); }
.field input, .field select { width: 100%; }
textarea { width: 100%; min-height: 70px; resize: vertical; }
.link { padding: 7px 0; border-bottom: 1px solid var(--border); overflow-wrap: anywhere; font-size: 12px; }
.empty { color: var(--muted); font-family: var(--mono); padding: 30px; }
.toast { position: fixed; bottom: 20px; right: 20px; padding: 9px 16px; border-radius: 4px; font-family: var(--mono);
  font-size: 12px; font-weight: 600; opacity: 0; transition: opacity .2s; pointer-events: none; background: var(--green); color: #000; }
.toast.err { background: var(--red); color: #fff; }
.toast.show { opacity: 1; }
</style>
</head>
<body>
<div class="toolbar">
  <a class="btn" href="/">← Record Editor</a>
  <div class="title">SOURCE MANAGER</div>
  <button class="btn on" data-tab="museum">In the museum</button>
  <button class="btn" data-tab="candidates">Candidates</button>
  <button class="btn" data-tab="rejected">Rejected</button>
  <input id="q" type="search" placeholder="Search site, person, notes…" style="width:220px">
  <select id="f-type"></select>
  <select id="f-todo">
    <option value="">All ratings</option>
    <option value="unrated">Not fully rated</option>
    <option value="next">Pictures 4+, research not done</option>
  </select>
  <div class="status" id="status">Loading…</div>
</div>
<div class="main">
  <div class="list"><table><thead><tr id="head"></tr></thead><tbody id="rows"></tbody></table></div>
  <div class="detail" id="detail"><div class="empty">← Select a source</div></div>
</div>
<div class="toast" id="toast"></div>
<script>
const TYPES = __TYPES__, RESEARCH = __RESEARCH__;
let all = [], tab = 'museum', selected = null, sort = { by: null, dir: -1 };
const $ = id => document.getElementById(id);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => '&#' + c.charCodeAt(0) + ';');
const href = u => /^https?:\/\//i.test(u || '') ? esc(u) : '#';
const years = s => { const y = s.links.map(l => (l.date || '').slice(0, 4)).filter(Boolean).sort();
  return !y.length ? '' : y[0] === y[y.length - 1] ? y[0] : y[0] + '–' + y[y.length - 1]; };
const records = s => new Set(s.links.map(l => l.category + l.uid)).size;
const archived = s => s.links.filter(l => l.archived).length;
const label = s => s.name || s.key;
const COLS = {
  museum: [['Source', s => label(s).toLowerCase()], ['Type', s => s.type], ['Records', records], ['Years', years],
    ['Archived', s => archived(s) / (s.links.length || 1)], ['Trust', s => s.trust], ['Pictures', s => s.pictures]],
  candidates: [['Source', s => label(s).toLowerCase()], ['Type', s => s.type], ['Linked by', s => s.linked_by.length],
    ['Trust', s => s.trust], ['Pictures', s => s.pictures], ['', null]],
};
COLS.rejected = COLS.candidates;

function rating(s, f) {
  return `<span class="rate">${[1, 2, 3, 4, 5].map(n =>
    `<button data-rate="${f}" data-n="${n}" class="${n <= s[f] ? 'on' : ''}" aria-label="${f} ${n} of 5">★</button>`).join('')}</span>`;
}

const inTab = (s, t) => s.rejected ? t === 'rejected' : t === (s.links.length ? 'museum' : 'candidates');

function visible() {
  const q = $('q').value.trim().toLowerCase(), type = $('f-type').value, todo = $('f-todo').value;
  const list = all.filter(s => inTab(s, tab)
    && (!type || s.type === type)
    && (todo !== 'unrated' || !s.trust || !s.pictures)
    && (todo !== 'next' || (s.pictures >= 4 && s.research !== 'done'))
    && (!q || [s.key, s.name, s.owner, s.notes, s.language, ...s.domains, ...s.links.flatMap(l => l.overclockers)]
      .join(' ').toLowerCase().includes(q)));
  if (sort.by !== null && COLS[tab][sort.by]?.[1]) {
    const f = COLS[tab][sort.by][1];
    list.sort((a, b) => (f(a) < f(b) ? -1 : f(a) > f(b) ? 1 : 0) * sort.dir);
  }
  return list;
}

function render() {
  const list = visible();
  $('head').innerHTML = COLS[tab].map((c, i) =>
    `<th data-col="${i}">${c[0]}${sort.by === i ? (sort.dir > 0 ? ' ↑' : ' ↓') : ''}</th>`).join('');
  $('rows').innerHTML = list.map(s => {
    const extra = [s.name ? s.key : '', s.domains.length > 1 ? s.domains.length + ' addresses' : '', s.owner].filter(Boolean).join(' · ');
    const first = `<td><b>${esc(label(s))}</b>${extra ? `<div class="sub">${esc(extra)}</div>` : ''}</td><td class="sub">${esc(s.type || '—')}</td>`;
    const rates = `<td>${rating(s, 'trust')}</td><td>${rating(s, 'pictures')}</td>`;
    const rest = tab === 'museum'
      ? `<td class="num">${records(s)}</td><td class="num">${years(s)}</td><td class="num">${archived(s)}/${s.links.length}</td>${rates}`
      : `<td class="sub">${esc(s.linked_by.join(', '))}</td>${rates}<td><button class="btn" data-reject="${!s.rejected}">${s.rejected ? 'Restore' : 'Reject'}</button></td>`;
    return `<tr data-key="${esc(s.key)}" class="${s.key === selected ? 'sel' : ''}">${first}${rest}</tr>`;
  }).join('') || `<tr><td colspan="9" class="empty">Nothing here</td></tr>`;
  const n = t => all.filter(s => inTab(s, t)).length;
  const mine = all.filter(s => inTab(s, 'museum'));
  document.querySelectorAll('[data-tab]').forEach(b => {
    b.classList.toggle('on', b.dataset.tab === tab);
    b.textContent = { museum: 'In the museum', candidates: 'Candidates', rejected: 'Rejected' }[b.dataset.tab] + ' ' + n(b.dataset.tab);
  });
  $('status').textContent = `${list.length} shown · ${mine.filter(s => s.trust && s.pictures).length}/${mine.length} rated`;
}

function renderDetail() {
  const s = all.find(x => x.key === selected);
  if (!s) { $('detail').innerHTML = '<div class="empty">← Select a source</div>'; return; }
  const opt = (list, v, none) => list.map(o => `<option value="${esc(o)}" ${o === v ? 'selected' : ''}>${esc(o || none)}</option>`).join('');
  const who = {};
  s.links.forEach(l => l.overclockers.forEach(o => who[o] = (who[o] || 0) + 1));
  const top = Object.entries(who).sort((a, b) => b[1] - a[1]).slice(0, 8).map(([o, n]) => `${o} (${n})`).join(', ');
  const site = s.url || 'http://' + s.key;
  const others = all.filter(x => x.key !== s.key).sort((a, b) => label(a).localeCompare(label(b)));
  $('detail').innerHTML = `
    <h2>${esc(label(s))}</h2>
    <div class="sub" style="margin-top:6px"><a href="${href(site)}" target="_blank" rel="noreferrer">Open site</a> ·
      <a href="${href('https://web.archive.org/web/*/' + site)}" target="_blank" rel="noreferrer">Wayback Machine</a></div>
    ${top ? `<div class="sub" style="margin-top:6px">${esc(top)}</div>` : ''}
    ${s.linked_by.length ? `<div class="sub" style="margin-top:6px">Linked by ${esc(s.linked_by.join(', '))}</div>` : ''}
    <h3>Your assessment</h3>
    <div class="field"><label>Trust</label><div>${rating(s, 'trust')} <span class="sub">as proof of a record</span></div></div>
    <div class="field"><label>Pictures</label><div>${rating(s, 'pictures')} <span class="sub">chance of system photos</span></div></div>
    <div class="field"><label for="d-name">Name</label><input id="d-name" data-field="name" maxlength="100" value="${esc(s.name)}" placeholder="${esc(s.key)}"></div>
    <div class="field"><label for="d-type">Type</label><select id="d-type" data-field="type">${opt(TYPES, s.type, '—')}</select></div>
    <div class="field"><label for="d-owner">Owner</label><input id="d-owner" data-field="owner" maxlength="200" value="${esc(s.owner)}"></div>
    <div class="field"><label for="d-lang">Language</label><input id="d-lang" data-field="language" maxlength="60" value="${esc(s.language)}"></div>
    <div class="field"><label for="d-res">Research</label><select id="d-res" data-field="research">${opt(RESEARCH, s.research, 'not started')}</select></div>
    <textarea data-field="notes" maxlength="5000" aria-label="Notes" placeholder="Notes">${esc(s.notes)}</textarea>
    <h3>Addresses</h3>
    ${s.domains.map(d => `<div class="field" style="grid-template-columns:1fr auto"><span class="num">${esc(d)}</span>
      ${d !== s.key ? `<button class="btn" data-split="${esc(d)}">Separate</button>` : ''}</div>`).join('')}
    <div class="field"><label for="d-merge">Merge into</label><select id="d-merge"><option value="">—</option>${
      others.map(o => `<option value="${esc(o.key)}">${esc(label(o))}${o.name ? ' (' + esc(o.key) + ')' : ''}</option>`).join('')}</select></div>
    ${s.links.length ? `<h3>Links (${s.links.length})</h3>` : ''}
    ${s.links.slice().sort((a, b) => (a.date || '').localeCompare(b.date || '')).map(l => `<div class="link">
      <b class="num">${esc(l.mhz)} MHz</b> <span class="sub">${esc(l.category.toUpperCase())} · ${esc(l.date)} · ${esc(l.overclockers.join(' & '))}</span><br>
      <a href="${href(l.url)}" target="_blank" rel="noreferrer">${esc(l.url)}</a>
      ${l.archived && l.archived !== l.url ? ` · <a href="${href(l.archived)}" target="_blank" rel="noreferrer">archived</a>` : ''}</div>`).join('')}`;
}

async function load() {
  const res = await fetch('/api/sources');
  const data = await res.json();
  if (!res.ok) throw new Error(data.error);
  all = data;
}

async function save(key, changes, reload) {
  try {
    const res = await fetch('/api/sources', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ key, changes }) });
    const json = await res.json();
    if (!res.ok) throw new Error(json.error);
    if (reload) await load(); else Object.assign(all.find(s => s.key === key), changes);
    toast('Saved');
    return true;
  } catch (e) { toast('Not saved: ' + e.message, true); return false; }
}

function toast(msg, err) {
  const t = $('toast');
  t.textContent = msg; t.className = 'toast show' + (err ? ' err' : '');
  clearTimeout(t._t); t._t = setTimeout(() => t.classList.remove('show'), err ? 5000 : 1200);
}

document.addEventListener('click', async e => {
  const b = e.target.closest('button'), th = e.target.closest('th'), tr = e.target.closest('tr[data-key]');
  if (b?.dataset.tab) { tab = b.dataset.tab; sort = { by: null, dir: -1 }; selected = null; render(); renderDetail(); return; }
  if (th) {
    const i = +th.dataset.col;
    if (COLS[tab][i][1]) { sort = { by: i, dir: sort.by === i ? -sort.dir : i ? -1 : 1 }; render(); }
    return;
  }
  const key = tr ? tr.dataset.key : selected, s = all.find(x => x.key === key);
  if (b?.dataset.rate) {
    const n = +b.dataset.n, f = b.dataset.rate;
    if (await save(key, { [f]: s[f] === n ? 0 : n })) {
      document.querySelectorAll('[data-rate="' + f + '"]').forEach(x => {
        const k = x.closest('tr[data-key]')?.dataset.key ?? selected;
        if (k === key) x.classList.toggle('on', +x.dataset.n <= s[f]);
      });
      const mine = all.filter(x => inTab(x, 'museum'));
      $('status').textContent = `${visible().length} shown · ${mine.filter(x => x.trust && x.pictures).length}/${mine.length} rated`;
    }
    return;
  }
  if (b?.dataset.reject) { if (await save(key, { rejected: b.dataset.reject === 'true' })) { render(); renderDetail(); } return; }
  if (b?.dataset.split) { if (await save(b.dataset.split, { merged_into: '' }, true)) { render(); renderDetail(); } return; }
  if (tr) { selected = key; render(); renderDetail(); }
});

document.addEventListener('change', async e => {
  const key = selected, f = e.target.dataset.field;
  if (e.target.id === 'd-merge' && e.target.value) {
    const target = e.target.value;
    if (await save(key, { merged_into: target }, true)) selected = target;
    render(); renderDetail();
  } else if (f) {
    if (await save(key, { [f]: e.target.value.trim() })) render();
  } else if (e.target.id.startsWith('f-')) render();
});
$('q').addEventListener('input', render);
$('f-type').innerHTML = '<option value="">All types</option>' + TYPES.filter(Boolean).map(t => `<option>${esc(t)}</option>`).join('');
load().then(render).catch(e => { $('status').textContent = 'Could not load: ' + e.message; });
</script>
</body>
</html>""".replace("__TYPES__", json.dumps(TYPES)).replace("__RESEARCH__", json.dumps(RESEARCH))
