# Vendor logos

Logos shown on the vendor pages (`/vendor/<slug>/`). `build.py` copies them to
`site/assets/logos/`. Vendors without a logo here simply don't show one.

`logos.json` lists each file with its source, author and licence. The vendor
page shows a credit line, except for "Public domain", "CC0" and "Used with
permission".

The logos are trademarks of their respective owners and are used here only to
identify the vendor.

## Adding a logo

The easiest way is the admin server: run `python3 admin_server.py` and open
<http://localhost:7373/logos>. Upload a file there, or pick one from Wikimedia
Commons. Then rebuild the site.

By hand:

1. Save it as `<slug>.svg` (preferred) or `<slug>.png`, where the slug is the
   last part of the vendor page's address, e.g. `g-skill`.
2. For an SVG, also save a PNG version (up to 900×240) as `png/<slug>.png`. It is
   used on the social preview card; the logo manager makes it for you.
3. Add an entry with `file`, `source`, `author` and `license` to `logos.json`.
