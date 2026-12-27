#!/usr/bin/env python3
"""
build_site_files.py

Builds the light files the public pages actually download (Dec 2026). Everything it writes
is generated: edit the sources, never the outputs.

  source                      output                       why
  assets/<cover>.jpg          assets/avif/<cover>-W.avif   the grid used to send one 1200px JPEG per
  assets/<still>.jpg          assets/avif/<still>-W.avif   card at every size, and AVIF weighs about half
                                                           of a JPEG at similar fidelity
  assets/hero-poster.jpg      assets/hero-poster.webp      a <video poster> can't offer several formats,
                                                           and every supported browser reads WebP
  data/projects.json          data/home.json               the grid needs 2 KB of the 58 KB (gzipped):
                              data/p/<id>.json             the rest is stills and palettes
  style.css, site.js, i18n.js *.min.css, *.min.js          the same code without its comments

The pages fall back to the sources: no home.json or p/<id>.json means projects.json, no AVIF
means the JPEG. So a new project works from the moment the admin saves it, and gets lighter a
minute later, when the bump-asset-versions workflow has run this script.

Images are matched to their source by content hash (assets/avif/manifest.json), so only new
or changed ones are encoded, and the ones whose source is gone are deleted.

Run from the repo root, and before committing a change to style.css, site.js or i18n.js:
    python3 scripts/build_site_files.py
Without Pillow (>= 11.3, for AVIF) and NumPy it still writes everything except new images.
"""
import hashlib
import json
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ASSETS = os.path.join(REPO_ROOT, "assets")
AVIF_DIR = os.path.join(ASSETS, "avif")
MANIFEST = os.path.join(AVIF_DIR, "manifest.json")

# A card is 180 to 360px wide on screen, drawn at 1x to 3x and cropped, so the steps are close
# together: with only 640 and 1200, a retina desktop took the 1200 for a 720px slot.
COVER_WIDTHS = (480, 640, 800, 960, 1200)
# 1000 is a third of a 1440px window on a retina screen, the most common gallery slot.
STILL_WIDTHS = (640, 1000, 1280)
# Color is kept at full resolution (4:4:4). Measured on eight stills, grainy ones included:
# at 60 an AVIF is within about 1 dB of the JPEG variant (quality 82) for half its weight,
# more on heavy grain. The few covers, the first thing seen, get 68. The lightbox always
# shows the original. The settings are part of the hash, so changing one encodes every
# image it concerns again.
COVER_AVIF = {"quality": 68, "subsampling": "4:4:4", "speed": 5}
STILL_AVIF = {"quality": 60, "subsampling": "4:4:4", "speed": 6}
POSTER = "hero-poster.jpg"
POSTER_WEBP = {"quality": 86, "method": 6}

HOME_FIELDS = ("id", "title", "type", "client", "artist", "thumbnail", "thumbnailFocus")
NEXT_FIELDS = ("id", "title", "thumbnail", "thumbnailFocus")


def read_json(path, fallback=None):
    if fallback is not None and not os.path.exists(path):
        return fallback
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_text(path, text):
    """Writes only when the content differs, in LF. Returns True if it wrote."""
    data = text.encode("utf-8")
    if os.path.exists(path):
        with open(path, "rb") as f:
            if f.read() == data:
                return False
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    return True


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n"


# ---------------------------------------------------------------- images

def digest(path, salt):
    h = hashlib.sha1(salt.encode())
    with open(path, "rb") as f:
        h.update(f.read())
    return h.hexdigest()[:16]


def avif_path(name, width):
    """boa/boa-cover.jpg + 640 -> assets/avif/boa/boa-cover-640.avif. Mirrored by
    avifSource() in site.js."""
    return os.path.join(AVIF_DIR, *f"{os.path.splitext(name)[0]}-{width}.avif".split("/"))


# The AVIF encoder rounds both color channels down when it converts from RGB, which turned
# every image about 0.8 of a level (out of 255) greener than its original, in Chrome as in
# Pillow. This is the opposite offset, spread by a noise of one level so it can't band.
# Measured in Chrome on ten stills: what is left is under 0.1 of a level, and grays stay
# exactly gray. Measure again before moving to another version of Pillow, which is why the
# workflow pins it.
NEUTRAL_OFFSET = (0.70, -0.53, 0.89)


def neutral(im):
    import numpy as np
    from PIL import Image
    pixels = np.asarray(im, dtype=np.float32)
    noise = np.random.default_rng(1).random(pixels.shape, dtype=np.float32)
    shifted = np.floor(pixels + np.array(NEUTRAL_OFFSET, dtype=np.float32) + noise)
    return Image.fromarray(np.clip(shifted, 0, 255).astype(np.uint8))


def encode(name, widths, settings, key):
    """One source image -> its AVIFs. Never upscales: a source narrower than a width is
    encoded once, at its own width."""
    from PIL import Image
    with Image.open(os.path.join(ASSETS, *name.split("/"))) as im:
        size = im.size
        profile = im.info.get("icc_profile")
        rgb = im.convert("RGB")
    made = sorted({min(w, size[0]) for w in widths})
    extra = {"icc_profile": profile} if profile else {}
    for width in made:
        out = avif_path(name, width)
        os.makedirs(os.path.dirname(out), exist_ok=True)
        scaled = rgb if width == size[0] else rgb.resize(
            (width, round(size[1] * width / size[0])), Image.LANCZOS)
        neutral(scaled).save(out + ".tmp", "AVIF", **settings, **extra)
        os.replace(out + ".tmp", out)
    return {"key": key, "w": size[0], "h": size[1], "avif": made}


def build_images(projects):
    """Returns (manifest, number of failures)."""
    wanted = {}
    for p in projects:
        for g in p.get("gallery", []):
            wanted[g["filename"]] = (STILL_WIDTHS, STILL_AVIF)
        wanted[p["thumbnail"]] = (COVER_WIDTHS, COVER_AVIF)

    old = read_json(MANIFEST, {})
    manifest, todo, failures = {}, [], 0
    for name, (widths, settings) in wanted.items():
        source = os.path.join(ASSETS, *name.split("/"))
        if not os.path.isfile(source):
            print(f"  missing source, left to validate_projects.py: {name}")
            continue
        key = digest(source, f"avif:{sorted(settings.items())}:{NEUTRAL_OFFSET}:{widths}")
        entry = old.get(name)
        if entry and entry["key"] == key and all(os.path.isfile(avif_path(name, w)) for w in entry["avif"]):
            manifest[name] = entry
        else:
            todo.append((name, widths, settings, key))

    if todo:
        try:
            import numpy  # noqa: F401  (used by neutral())
            from PIL import features
            able = features.check("avif")
        except ImportError:
            able = False
        if not able:
            print(f"  Pillow (with AVIF) or NumPy not available: {len(todo)} image(s) stay JPEG for now")
            failures, todo = len(todo), []

    # The encoder is multithreaded itself; a few at a time keeps the machine usable.
    with ThreadPoolExecutor(max(1, min(4, (os.cpu_count() or 2) // 2))) as pool:
        jobs = [(job[0], pool.submit(encode, *job)) for job in todo]
        for i, (name, job) in enumerate(jobs, 1):
            try:
                manifest[name] = job.result()
            except Exception as exc:  # one unreadable file must not hold back the rest
                failures += 1
                print(f"  FAILED {name}: {exc}")
            if i % 100 == 0:
                print(f"  ...{i}/{len(jobs)}", flush=True)

    keep = {os.path.normpath(avif_path(n, w)) for n, e in manifest.items() for w in e["avif"]}
    removed = 0
    for folder, _, files in os.walk(AVIF_DIR, topdown=False):
        for fn in files:
            full = os.path.normpath(os.path.join(folder, fn))
            if fn.endswith((".avif", ".tmp")) and full not in keep:
                os.remove(full)
                removed += 1
        if folder != AVIF_DIR and not os.listdir(folder):
            os.rmdir(folder)

    write_text(MANIFEST, json.dumps(dict(sorted(manifest.items())), indent=0, ensure_ascii=False) + "\n")
    print(f"images: {len(manifest)} ready, {len(todo)} encoded, {removed} old file(s) removed")
    return manifest, failures


def build_poster():
    source = os.path.join(ASSETS, POSTER)
    out = os.path.join(ASSETS, "hero-poster.webp")
    stamp = os.path.join(AVIF_DIR, "poster.key")
    key = digest(source, f"webp:{POSTER_WEBP}") + "\n"
    if os.path.exists(out) and os.path.exists(stamp):
        with open(stamp, encoding="utf-8") as f:
            if f.read() == key:
                return 0
    try:
        from PIL import Image
        with Image.open(source) as im:
            profile = im.info.get("icc_profile")
            im.convert("RGB").save(out, "WEBP", **POSTER_WEBP, **({"icc_profile": profile} if profile else {}))
    except Exception as exc:
        print(f"  FAILED {POSTER}: {exc}")
        return 1
    write_text(stamp, key)
    print("poster: rebuilt")
    return 0


# ---------------------------------------------------------------- data

def with_cover(project, fields, manifest):
    out = {k: project[k] for k in fields if project.get(k)}
    entry = manifest.get(project["thumbnail"])
    if entry:
        out.update(w=entry["w"], h=entry["h"], avif=entry["avif"])
    return out


def next_project(projects, index):
    """The next one shown on the site, wrapping round. Same rule as the fallback in
    project.html."""
    for p in projects[index + 1:] + projects[:index]:
        if not p.get("hidden"):
            return p
    return None


def build_data(projects, revision, manifest):
    changed = write_text(os.path.join(REPO_ROOT, "data", "home.json"), compact({
        # Which projects.json this was built from. The admin waits for it before saying
        # a save is online: see trackPublish() in admin/index.html.
        "rev": revision,
        "projects": [with_cover(p, HOME_FIELDS, manifest) for p in projects if not p.get("hidden")],
    }))
    folder = os.path.join(REPO_ROOT, "data", "p")
    names = set()
    for i, p in enumerate(projects):
        page = dict(p)
        page["gallery"] = [
            dict(g, avif=manifest[g["filename"]]["avif"]) if g["filename"] in manifest else g
            for g in p.get("gallery", [])
        ]
        following = next_project(projects, i)
        names.add(p["id"] + ".json")
        changed += write_text(os.path.join(folder, p["id"] + ".json"), compact({
            "project": page,
            "next": with_cover(following, NEXT_FIELDS, manifest) if following else None,
        }))
    for fn in os.listdir(folder):
        if fn.endswith(".json") and fn not in names:
            os.remove(os.path.join(folder, fn))
            changed += 1
    print(f"data: {len(names)} projects, {changed} file(s) changed")


# ---------------------------------------------------------------- code

def strip_css(text):
    """Removes comments, blank lines and indentation, leaving quoted strings alone."""
    text = re.sub(r"""("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')|/\*.*?\*/""",
                  lambda m: m.group(1) or "", text, flags=re.S)
    return "\n".join(line.strip() for line in text.splitlines() if line.strip()) + "\n"


def strip_js(text):
    """Removes only comments that fill whole lines, so no string, template or regex can be
    touched. Comments at the end of a line of code stay."""
    out, inside = [], False
    for line in text.splitlines():
        s = line.strip()
        if inside:
            inside = "*/" not in s
            continue
        if s.startswith("/*") and ("*/" not in s or s.endswith("*/")):
            inside = "*/" not in s
            continue
        if s and not s.startswith("//"):
            out.append(line.rstrip())
    return "\n".join(out) + "\n"


def build_code():
    for name, strip in (("style.css", strip_css), ("site.js", strip_js), ("i18n.js", strip_js)):
        with open(os.path.join(REPO_ROOT, name), encoding="utf-8") as f:
            text = f.read()
        stem, ext = os.path.splitext(name)
        header = f"/* Generated from {name} by scripts/build_site_files.py. Edit {name}, not this. */\n"
        if write_text(os.path.join(REPO_ROOT, stem + ".min" + ext), header + strip(text)):
            print(f"code: {stem}.min{ext} rebuilt")


def main():
    source = os.path.join(REPO_ROOT, "data", "projects.json")
    with open(source, "rb") as f:
        revision = hashlib.sha256(f.read()).hexdigest()[:16]
    projects = read_json(source)["projects"]
    build_code()
    manifest, failures = build_images(projects)
    failures += build_poster()
    build_data(projects, revision, manifest)
    if failures:
        sys.exit(f"{failures} image(s) could not be built; the site shows their JPEG instead.")


if __name__ == "__main__":
    main()
