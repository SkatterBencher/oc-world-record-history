"""
Social preview (Open Graph / Twitter Card) image rendering.

Used by build.py to produce:
  - site/assets/og-image.png          — the site-wide default card
  - site/assets/share/<uid>.jpg       — one card per record

Cards are 1200x630 (1.91:1), the size X, Facebook, LinkedIn, Discord and
Slack all display uncropped. Fonts live in _fonts/ (SIL OFL) and flags in
_flags/ (Twemoji, CC-BY 4.0) so CI renders identically to local builds.
"""

from datetime import date, datetime
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

FONT_DIR = Path(__file__).parent / "_fonts"
FLAG_DIR = Path(__file__).parent / "_flags"   # Twemoji, CC-BY 4.0

W, H = 1200, 630
SS   = 2            # supersampling factor for smooth text and lines

BG, CARD, BORDER = "#f7f7f5", "#ffffff", "#e5e5df"
ACCENT, TEXT, MUTED, DIM = "#e8490f", "#1a1a18", "#6b6b5e", "#b0b0a0"
SERIES = {"cpu": (ACCENT, "CPU"), "gpu": (TEXT, "GPU"), "memory": (DIM, "MEMORY")}
CAT_LABELS = {"cpu": "CPU", "gpu": "GPU", "memory": "Memory"}
HISTORY_START = date(1996, 1, 1)

_font_cache = {}


def _font(name, size, weight=None):
    key = (name, size, weight)
    if key not in _font_cache:
        f = ImageFont.truetype(str(FONT_DIR / name), size * SS)
        if weight is not None:
            values = []
            for axis in f.get_variation_axes():
                axis_name = axis.get("name", b"")
                if isinstance(axis_name, bytes):
                    axis_name = axis_name.decode(errors="ignore")
                if "eight" in axis_name:
                    values.append(weight)
                elif "ptical" in axis_name:
                    values.append(min(max(size, axis["minimum"]), axis["maximum"]))
                else:
                    values.append(axis["default"])
            f.set_variation_by_axes(values)
        _font_cache[key] = f
    return _font_cache[key]


def inter(size, weight=400):   return _font("Inter-Variable.ttf", size, weight)
def serif(size, weight=600):   return _font("SourceSerif4-Variable.ttf", size, weight)
def mono(size, bold=False):    return _font("IBMPlexMono-SemiBold.ttf" if bold else "IBMPlexMono-Regular.ttf", size)


def _s(v):
    """Scale a 1x coordinate to the supersampled canvas."""
    return int(v * SS)


def _fit(draw, text, make_font, size, max_w, min_size):
    """Return the largest font (<= size) at which text fits max_w, truncating if needed."""
    while size > min_size and draw.textlength(text, font=make_font(size)) > _s(max_w):
        size -= 2
    f = make_font(size)
    if draw.textlength(text, font=f) > _s(max_w):
        while text and draw.textlength(text + "…", font=f) > _s(max_w):
            text = text[:-1]
        text = text.rstrip() + "…"
    return text, f


def _canvas():
    im = Image.new("RGB", (_s(W), _s(H)), BG)
    d = ImageDraw.Draw(im)
    d.rectangle([0, 0, _s(W), _s(8)], fill=ACCENT)
    return im, d


def _logo(d, x, y, size=24):
    f = inter(size, 700)
    for text, col, gap in (("Skatter", ACCENT, 0), ("Bencher", TEXT, 14), ("|", DIM, 14), ("OC Museum", TEXT, 0)):
        d.text((x, y), text, font=f, fill=col)
        x += d.textlength(text, font=f) + _s(gap)


def _finish(im, out: Path):
    out.parent.mkdir(parents=True, exist_ok=True)
    im = im.resize((W, H), Image.LANCZOS)
    if out.suffix.lower() == ".png":
        im.save(out, "PNG", optimize=True)
    else:
        im.save(out, "JPEG", quality=88, subsampling=0, optimize=True, progressive=True)


def _parse(d):
    return datetime.strptime(d, "%Y-%m-%d").date()


def progressions(records):
    """category -> chronological [(date, mhz, uid)] of overall world records."""
    out = {}
    for r in sorted(records, key=lambda r: (r["achieved_at"], -r["value_mhz"])):
        if r.get("_genuine_overall"):
            out.setdefault(r["category"], []).append((_parse(r["achieved_at"]), r["value_mhz"], r["uid"]))
    return out


def _step_chart(d, box, pts, color, today, width=4, highlight=None):
    x0, y0, x1, y1 = box
    span = max((today - HISTORY_START).days, 1)
    vmax = max(v for _, v, _ in pts)

    def tx(t): return x0 + (x1 - x0) * (t - HISTORY_START).days / span
    def ty(v): return y1 - (y1 - y0) * v / vmax

    line = []
    for t, v, _ in pts:
        if line:
            line.append((tx(t), line[-1][1]))
        line.append((tx(t), ty(v)))
    line.append((x1, line[-1][1]))
    d.line(line, fill=color, width=_s(width), joint="curve")

    if highlight:
        for t, v, uid in pts:
            if uid == highlight:
                cx, cy, r = tx(t), ty(v), _s(9)
                d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=ACCENT, outline=CARD, width=_s(3))


# ── DEFAULT SITE CARD ─────────────────────────────────
def render_default(records, out: Path, today=None):
    today = today or date.today()
    im, d = _canvas()
    x0 = _s(80)
    _logo(d, x0, _s(70), 26)
    d.text((x0, _s(130)), "OC World Record Museum", font=serif(72), fill=TEXT)
    d.text((x0, _s(228)), "CPU, GPU & memory frequency world records since 1996",
           font=inter(28), fill=MUTED)

    box = (_s(80), _s(330), _s(W - 80), _s(540))
    d.rounded_rectangle([box[0] - _s(24), box[1] - _s(28), box[2] + _s(24), box[3] + _s(28)],
                        radius=_s(10), fill=CARD, outline=BORDER, width=_s(2))
    prog = progressions(records)
    for cat, (color, _) in SERIES.items():
        if prog.get(cat):
            _step_chart(d, box, prog[cat], color, today)

    for i, (cat, (color, label)) in enumerate(SERIES.items()):
        lx = box[0] + _s(i * 150)
        d.rectangle([lx, box[3] + _s(46), lx + _s(22), box[3] + _s(50)], fill=color)
        d.text((lx + _s(32), box[3] + _s(37)), label, font=mono(16, bold=True), fill=MUTED)
    url = "museum.skatterbencher.com"
    d.text((box[2] - d.textlength(url, font=mono(18)), box[3] + _s(36)), url, font=mono(18), fill=MUTED)
    _finish(im, out)


_flag_cache = {}


def _flag(code, height):
    """Twemoji flag for an ISO country code scaled to height px, or None."""
    code = (code or "").upper()
    key = (code, height)
    if key not in _flag_cache:
        path = FLAG_DIR / f"{code}.png"
        img = None
        if len(code) == 2 and path.exists():
            with Image.open(path) as src:
                src = src.convert("RGBA")
                bbox = src.getbbox()                  # trim transparent padding
                if bbox:
                    src = src.crop(bbox)
                img = src.resize((round(src.width * height / src.height), height), Image.LANCZOS)
        _flag_cache[key] = img
    return _flag_cache[key]


def _overclockers(im, d, ocs, x, y, max_w):
    """Draw "[flag] handle   [flag] handle  +N", shrinking to fit max_w."""
    def layout(size, count):
        f = inter(size, 500)
        flag_h = round(f.size * 0.72)
        items, w = [], 0
        for i, oc in enumerate(ocs[:count]):
            flag = _flag(oc.get("country"), flag_h)
            label = oc["handle"] if flag or not oc.get("country") else f"{oc['handle']} ({oc['country']})"
            if i:
                w += _s(22)
            items.append((flag, label, w))
            if flag:
                w += flag.width + _s(10)
            w += d.textlength(label, font=f)
        more = f"+{len(ocs) - count}" if len(ocs) > count else ""
        if more:
            w += _s(16) + d.textlength(more, font=f)
        return f, flag_h, items, more, w

    for count in range(min(len(ocs), 3), 0, -1):
        for size in range(26, 17, -2):
            f, flag_h, items, more, w = layout(size, count)
            if w <= _s(max_w):
                break
        if w <= _s(max_w):
            break

    ascent, descent = f.getmetrics()
    mid = y + (ascent + descent) // 2 + _s(1)
    end = x
    for flag, label, off in items:
        cx = x + off
        if flag:
            im.paste(flag, (int(cx), int(mid - flag_h / 2)), flag)
            cx += flag.width + _s(10)
        d.text((cx, y), label, font=f, fill=TEXT)
        end = cx + d.textlength(label, font=f)
    if more:
        d.text((end + _s(16), y), more, font=f, fill=MUTED)


# ── PER-RECORD CARD ───────────────────────────────────
def format_mhz(v):
    return f"{v:,.2f}".rstrip("0").rstrip(".")


def format_date(record):
    d = _parse(record["achieved_at"])
    if record.get("achieved_at_approximate"):
        return str(d.year)
    return f"{d.strftime('%B')} {d.day}, {d.year}"


def _cover(photo: Path, w, h):
    """Crop-to-fill, biased toward the top for portrait shots (faces, screens)."""
    with Image.open(photo) as src:
        src = ImageOps.exif_transpose(src).convert("RGB")
        return ImageOps.fit(src, (w, h), Image.LANCZOS, centering=(0.5, 0.3))


def render_record(record, out: Path, photo: "Path | None", prog, today=None):
    today = today or date.today()
    im, d = _canvas()
    cat = record["category"]
    hw = record.get("hardware") or {}

    split = 640 if photo else 600          # x where the right-hand panel begins
    text_w = split - 64 - 48

    x = _s(64)
    _logo(d, x, _s(56), 22)

    d.text((x, _s(148)), f"{CAT_LABELS.get(cat, cat).upper()} FREQUENCY WORLD RECORD",
           font=mono(18, bold=True), fill=ACCENT)

    mhz, f = _fit(d, f"{format_mhz(record['value_mhz'])} MHz", serif, 92, text_w, 56)
    d.text((x, _s(178)), mhz, font=f, fill=TEXT)

    y = 310
    if hw.get("primary"):
        t, f = _fit(d, hw["primary"], lambda s: inter(s, 600), 34, text_w, 22)
        d.text((x, _s(y)), t, font=f, fill=TEXT)
        y += 50
    if hw.get("cooling"):
        t, f = _fit(d, hw["cooling"], inter, 24, text_w, 18)
        d.text((x, _s(y)), t, font=f, fill=MUTED)
        y += 38

    ocs = [oc for oc in record.get("overclockers", []) if oc.get("handle")]
    if ocs:
        _overclockers(im, d, ocs, x, _s(H - 150), text_w)

    d.text((x, _s(H - 96)), format_date(record), font=mono(20), fill=MUTED)

    if photo:
        im.paste(_cover(photo, _s(W - split), _s(H - 8)), (_s(split), _s(8)))
    else:
        px0, py0, px1, py1 = split, 64, W - 56, H - 64
        d.rounded_rectangle([_s(px0), _s(py0), _s(px1), _s(py1)],
                            radius=_s(10), fill=CARD, outline=BORDER, width=_s(2))
        pts = prog.get(cat) or []
        label = f"{CAT_LABELS.get(cat, cat).upper()} RECORD PROGRESSION"
        d.text((_s(px0 + 28), _s(py0 + 24)), label, font=mono(14, bold=True), fill=MUTED)
        if pts:
            _step_chart(d, (_s(px0 + 32), _s(py0 + 80), _s(px1 - 32), _s(py1 - 60)),
                        pts, TEXT, today, width=3, highlight=record["uid"])
        d.text((_s(px0 + 28), _s(py1 - 40)), "1996", font=mono(14), fill=DIM)
        yr = str(today.year)
        d.text((_s(px1 - 28) - d.textlength(yr, font=mono(14)), _s(py1 - 40)), yr, font=mono(14), fill=DIM)

    _finish(im, out)
