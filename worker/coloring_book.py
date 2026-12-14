"""Coloring books for Amazon KDP (paperback, 8.5 x 11 in, black ink, white paper).

A book is planned from a theme (scenes, title, listing words), its pages are drawn by ChatGPT's image tool through the
Codex CLI (on the ChatGPT subscription; Cloudflare FLUX as the fallback), every page is cleaned to pure black and
white and looked over for flaws, and the interior and cover PDFs are laid out ready to upload. KDP has no upload API:
the files go up through kdp.amazon.com by hand, with the AI-content question answered "yes" (KDP requires it).

    python3 -m worker.coloring_book plan cozy-cats "cozy cats" [--designs 50]
    python3 -m worker.coloring_book draw cozy-cats [--engine codex|flux] [--max 8]
    python3 -m worker.coloring_book check cozy-cats
    python3 -m worker.coloring_book build cozy-cats
    python3 -m worker.coloring_book status cozy-cats

Print facts used (KDP help, Dec 2026): minimum 24 pages; page count rounded up to even; cover = bleed + back + spine
+ front + bleed wide and trim + 2 x bleed tall, bleed 0.125 in; spine about 0.002252 in a page on white paper (KDP's
own cover calculator gives the final size at upload). The interior has no bleed: art stays inside 0.75 in margins,
well past KDP's minimums. Each design sits on a right-hand page with a blank back, so markers can't ruin the next one.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Callable, Optional

ROOT = Path(__file__).resolve().parent.parent
BOOKS = ROOT / "memory" / "coloring_books"

DPI = 300
TRIM = (8.5, 11.0)                   # inches
BLEED = 0.125
MARGIN = 0.75                        # interior art box margin (inches)
SPINE_PER_PAGE = 0.002252            # white paper
FONT = "/System/Library/Fonts/Supplemental/Arial Rounded Bold.ttf"
FONT_PLAIN = "/System/Library/Fonts/Supplemental/Arial.ttf"
AUTHOR = "Fieldwork Prints"
PER_RUN = 4                          # pages ChatGPT draws in one Codex run
FLUX = "@cf/black-forest-labs/flux-1-schnell"

STYLE = ("black line art on pure white, VERY thick bold clean outlines of even width (like a marker), simple large "
         "shapes with big open white areas to colour, cute and cozy, no shading, no grey, no gradients, no hatching, "
         "no solid black fills, no text, letters, numbers or signature anywhere, no border frame, every animal with "
         "the right number of legs, ears and eyes")

PLAN_PROMPT = """You plan an adult coloring book for Amazon KDP in the popular "bold and easy" cozy style (thick lines,
simple big shapes, relaxing, cute). Theme: {theme}.

The book has {designs} designs. Give {n} different page scenes (a few spares). Each page is ONE clear scene with one main subject (up to 2 more small ones) in a cozy
everyday setting: seasons, rooms, hobbies, food, plants, little adventures. No two pages alike; vary the setting, the
pose and the props. Nothing that needs text, no brand, character, celebrity or trademark, no scary or sad scenes,
nothing too detailed or tiny. Write each scene as one short drawing instruction (under 35 words).

Also write the listing: a title under 60 characters that starts with the main search phrase (like "Cozy Cats Coloring
Book for Adults"), a subtitle under 120 characters ({designs} designs, "bold and easy", who it's for, relaxation), a
warm 120-180 word description that says {designs} designs in plain sentences (what's inside, single-sided pages, simple designs for all levels, a
gift idea), 7 Amazon search phrases of 2-5 words each that buyers would type (no words already in the title, no brand
names, no "bestseller", "free" or "new"), 2 Amazon book categories for coloring books (like "Coloring Books for Grown-Ups / Animals"), and one cover scene (the cutest, most giftable
scene, described for a full colour illustration in the same style).

Answer only JSON: {{"title": "", "subtitle": "", "description": "", "keywords": ["", ...], "categories": ["", ""],
"cover_scene": "", "scenes": ["", ...]}}"""

CHECK_PROMPT = """This is a page from an adult "bold and easy" coloring book. The scene asked for: {scene}

Look closely and answer only JSON {{"ok": true/false, "problems": ["..."]}}. It is NOT ok if any of these is true:
- any text, letters, numbers, signature or watermark
- grey shading, hatching, gradients or big solid black areas (small black eyes, noses and pupils are fine)
- a body that is wrong: extra or missing legs, paws, ears, eyes or tails, two heads, bodies merged into each other or
  into furniture, a limb coming from the wrong place
- an object that makes no sense or is badly broken, or a shape so tangled it can't be coloured
- the main subject cut off by the edge of the picture in an ugly way, or a border frame drawn around it
- lines so thin or so sketchy that it isn't bold and easy
- it doesn't show the scene asked for
Small charming quirks are fine. Be strict about bodies and text."""


# ── the book file ────────────────────────────────────────────────────────────
def book_dir(slug: str, root: Path = BOOKS) -> Path:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,60}", slug):
        raise ValueError(f"bad book name {slug!r}: use lowercase letters, numbers and dashes")
    return root / slug


def load(slug: str, root: Path = BOOKS) -> dict:
    p = book_dir(slug, root) / "book.json"
    if not p.is_file():
        raise FileNotFoundError(f"no book called {slug}: plan it first")
    return json.loads(p.read_text())


def save(slug: str, book: dict, root: Path = BOOKS) -> None:
    d = book_dir(slug, root)
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / "book.json.tmp"
    tmp.write_text(json.dumps(book, indent=1))
    tmp.replace(d / "book.json")


def clean_plan(raw: dict, n: int) -> dict:
    """The planner's answer, checked: enough scenes, listing fields inside Amazon's limits."""
    if not isinstance(raw, dict):
        raise ValueError("the plan came back empty")
    scenes = [" ".join(str(s).split()) for s in raw.get("scenes") or [] if str(s).strip()]
    seen, uniq = set(), []
    for s in scenes:
        if s.lower() not in seen:
            seen.add(s.lower())
            uniq.append(s)
    if len(uniq) < max(12, n * 4 // 5):
        raise ValueError(f"the plan has only {len(uniq)} scenes")
    kws = []
    for k in raw.get("keywords") or []:
        k = " ".join(str(k).split())[:50]
        if k and k.lower() not in (x.lower() for x in kws):
            kws.append(k)
    title = " ".join(str(raw.get("title") or "").split())
    if not title or not raw.get("description") or not raw.get("cover_scene"):
        raise ValueError("the plan is missing its title, description or cover")
    return {"title": title[:120], "subtitle": " ".join(str(raw.get("subtitle") or "").split())[:200],
            "description": str(raw["description"]).strip()[:3900], "keywords": kws[:7],
            "categories": [str(c) for c in (raw.get("categories") or [])][:3],
            "cover_scene": " ".join(str(raw["cover_scene"]).split()),
            "pages": [{"n": i + 1, "scene": s, "state": "todo", "tries": 0, "problems": []}
                      for i, s in enumerate(uniq[:n])]}


def plan(slug: str, theme: str, designs: int = 50, ask: Optional[Callable] = None, root: Path = BOOKS) -> dict:
    if (book_dir(slug, root) / "book.json").is_file():
        raise FileExistsError(f"{slug} is already planned")
    if ask is None:
        from core import gemini
        ask = lambda prompt: gemini.as_json(prompt, tier=gemini.SMART, timeout_ms=240_000)  # noqa: E731
    raw = ask(PLAN_PROMPT.format(theme=theme, n=designs + 6, designs=designs))        # a few spare scenes for pages that keep failing
    book = clean_plan(raw, designs + 6)
    book.update({"slug": slug, "theme": theme, "designs": designs, "author": AUTHOR, "made": time.time(),
                 "cover": {"state": "todo", "tries": 0}})
    save(slug, book, root)
    return book


# ── drawing ──────────────────────────────────────────────────────────────────
def codex_prompt(jobs: list) -> str:
    lines = ["You are illustrating an adult coloring book in the popular \"bold and easy\" cozy style. Use your image "
             "generation tool to make these coloring pages and save each one into the current directory.",
             f"Style for every page: {STYLE}. A full scene that fills the tall page (portrait 2:3, 1024x1536).", ""]
    for i, (name, scene) in enumerate(jobs, 1):
        lines.append(f"{i}. {name}: {scene}")
    lines += ["", "When the files are saved, reply with just their file names."]
    return "\n".join(lines)


def cover_prompt(scene: str) -> str:
    return ("Use your image generation tool to make the FRONT COVER illustration for an adult \"bold and easy\" coloring "
            f"book and save it as cover.png in the current directory: {scene}. Fully coloured in soft warm cozy pastel "
            "colours, the same thick bold black outlines and simple shapes as the pages inside, cute and inviting. "
            "Portrait 2:3 (1024x1536). Keep the top 35% a plain soft light background with nothing in it (the title "
            "goes there). No text, letters or numbers anywhere. When saved, reply with just the file name.")


def codex_draw(prompt: str, names: list, timeout: int = 1200, run=subprocess.run) -> dict:
    """ChatGPT draws; returns {name: png bytes} for each file it made."""
    from core.gemini import _codex_bin
    exe = _codex_bin()
    if not exe:
        raise RuntimeError("the Codex CLI is not installed")
    env = {k: v for k, v in os.environ.items() if k not in ("OPENAI_API_KEY", "CODEX_API_KEY")}   # the subscription
    with tempfile.TemporaryDirectory(prefix="jarvis-coloring-") as tmp:
        r = run([exe, "exec", "--skip-git-repo-check", "--sandbox", "workspace-write", "--ephemeral", "-"],
                input=prompt, capture_output=True, text=True, cwd=tmp, env=env, timeout=timeout)
        got = {n: (Path(tmp) / n).read_bytes() for n in names if (Path(tmp) / n).is_file()}
        if not got:
            blob = (r.stderr or r.stdout or "")[-300:]
            raise RuntimeError(f"ChatGPT made no pages (exit {r.returncode}): {blob}")
        return got


def flux_draw(scene: str) -> bytes:
    import requests
    from memory.config_manager import get_plugin_config
    cf = get_plugin_config("cloudflare")
    r = requests.post(f"https://api.cloudflare.com/client/v4/accounts/{cf['account_id']}/ai/run/{FLUX}",
                      headers={"Authorization": f"Bearer {cf['api_token']}"},
                      json={"prompt": f"{scene} Black and white coloring book page for adults, {STYLE}.", "steps": 8},
                      timeout=120)
    if r.status_code != 200:
        raise RuntimeError(f"Cloudflare image failed ({r.status_code}): {r.text[:160]}")
    return base64.b64decode(r.json()["result"]["image"])


def draw(slug: str, engine: str = "codex", most: int = 0, log=print, root: Path = BOOKS,
         codex=codex_draw, flux=flux_draw) -> int:
    """Draws the pages still to do (new ones and ones that failed the check), PER_RUN at a time. Returns pages drawn."""
    book = load(slug, root)
    raw = book_dir(slug, root) / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    good = sum(1 for p in book["pages"] if p["state"] == "ok")
    todo = [p for p in book["pages"] if p["state"] in ("todo", "bad") and p["tries"] < 3]
    todo = todo[:max(0, book["designs"] - good)] if good < book["designs"] else []
    if most:
        todo = todo[:most]
    done = 0
    for i in range(0, len(todo), PER_RUN if engine == "codex" else 1):
        batch = todo[i:i + (PER_RUN if engine == "codex" else 1)]
        names = [f"page{p['n']:03d}.png" for p in batch]
        try:
            if engine == "codex":
                got = codex(codex_prompt([(nm, p["scene"]) for nm, p in zip(names, batch)]), names)
            else:
                got = {names[0]: flux(batch[0]["scene"])}
        except Exception as exc:
            log(f"coloring book {slug}: drawing failed: {str(exc)[:300]}")
            if "limit" in str(exc).lower() or "quota" in str(exc).lower():
                break
            for p in batch:
                p["tries"] += 1
            save(slug, book, root)
            continue
        for nm, p in zip(names, batch):
            p["tries"] += 1
            if nm in got:
                (raw / nm).write_bytes(got[nm])
                p.update(state="drawn", engine=engine, problems=[])
                done += 1
        save(slug, book, root)
        log(f"coloring book {slug}: drew {', '.join(n for n in names if n in got) or 'nothing'}")
    return done


def draw_cover(slug: str, log=print, root: Path = BOOKS, codex=codex_draw) -> bool:
    book = load(slug, root)
    got = codex(cover_prompt(book["cover_scene"]), ["cover.png"])
    if "cover.png" not in got:
        return False
    (book_dir(slug, root) / "cover_art.png").write_bytes(got["cover.png"])
    book["cover"] = {"state": "drawn", "tries": book["cover"].get("tries", 0) + 1}
    save(slug, book, root)
    log(f"coloring book {slug}: cover drawn")
    return True


# ── cleaning and checking ────────────────────────────────────────────────────
def art_box() -> tuple:
    return int((TRIM[0] - 2 * MARGIN) * DPI), int((TRIM[1] - 2 * MARGIN) * DPI)


def clean(img, box: Optional[tuple] = None, speck: int = 40):
    """Any drawing → a pure black-and-white page (mode "1") that fills `box` keeping its shape, with smooth edges and
    no stray specks. Returns (image, stats) where stats say how much was ink and how much was grey before."""
    import numpy as np
    from PIL import Image, ImageFilter, ImageOps
    box = box or art_box()
    a = np.asarray(img.convert("L"))
    grey = float(((a > 70) & (a < 185)).mean())               # shading shows up as lots of mid-grey (measured first:
    g = ImageOps.autocontrast(img.convert("L"))                # the stretch would turn an all-grey wash white)
    bbox = ImageOps.invert(g).point(lambda v: 255 if v > 60 else 0).getbbox()
    if bbox:
        pad = 8
        bbox = (max(0, bbox[0] - pad), max(0, bbox[1] - pad), min(g.width, bbox[2] + pad), min(g.height, bbox[3] + pad))
        g = g.crop(bbox)
    scale = min(box[0] / g.width, box[1] / g.height)
    g = g.resize((max(1, round(g.width * scale)), max(1, round(g.height * scale))), Image.LANCZOS)
    g = g.filter(ImageFilter.GaussianBlur(radius=max(0.6, scale * 0.5)))
    bw = np.asarray(g) < 150
    bw = drop_specks(bw, speck)
    out = Image.fromarray(np.where(bw, 0, 255).astype("uint8")).convert("1")
    return out, {"grey": round(grey, 4), "ink": round(float(bw.mean()), 4), "scale": round(scale, 2)}


def drop_specks(bw, smallest: int):
    """Loose dots smaller than `smallest` pixels (noise from the drawing and upscaling) are cleared."""
    import cv2
    import numpy as np
    n, labels, stats, _ = cv2.connectedComponentsWithStats(bw.astype("uint8"), connectivity=8)
    keep = np.zeros(n, dtype=bool)
    keep[1:] = stats[1:, cv2.CC_STAT_AREA] >= smallest
    return keep[labels]


def numbers_ok(stats: dict) -> list:
    """Problems the numbers alone can show."""
    out = []
    if stats["grey"] > 0.12:
        out.append(f"grey shading ({stats['grey']:.0%} grey)")
    if stats["ink"] > 0.38:
        out.append(f"too much solid black ({stats['ink']:.0%} ink)")
    if stats["ink"] < 0.025:
        out.append(f"almost empty ({stats['ink']:.1%} ink)")
    return out


def look(img, scene: str) -> Optional[dict]:
    """The smart model (Claude, then the fallbacks) looks the page over. None if nobody answered."""
    import io
    from core import gemini
    from google.genai import types
    small = img.convert("L").copy()
    small.thumbnail((1000, 1000))
    buf = io.BytesIO()
    small.save(buf, "JPEG", quality=88)
    return gemini.as_json([types.Part.from_bytes(data=buf.getvalue(), mime_type="image/jpeg"),
                           CHECK_PROMPT.format(scene=scene)], tier=gemini.SMART, timeout_ms=180_000)


def check(slug: str, log=print, root: Path = BOOKS, looker=look) -> dict:
    """Every drawn page is cleaned and looked over; it becomes "ok" or "bad" (to be drawn again)."""
    from PIL import Image
    book = load(slug, root)
    d = book_dir(slug, root)
    (d / "pages").mkdir(exist_ok=True)
    counts = {"ok": 0, "bad": 0, "unchecked": 0}
    for p in book["pages"]:
        if p["state"] != "drawn":
            continue
        name = f"page{p['n']:03d}.png"
        with Image.open(d / "raw" / name) as im:
            page, stats = clean(im)
        problems = numbers_ok(stats)
        if not problems:
            verdict = looker(page, p["scene"])
            if verdict is None:
                counts["unchecked"] += 1
                log(f"coloring book {slug}: nobody could look at {name}; left for the next check")
                continue
            if not verdict.get("ok"):
                problems = [str(x) for x in verdict.get("problems") or ["the checker said no"]]
        p["stats"] = stats
        if problems:
            p.update(state="bad", problems=problems[:4])
            counts["bad"] += 1
            log(f"coloring book {slug}: {name} failed: {'; '.join(problems)[:200]}")
        else:
            page.save(d / "pages" / name)
            p.update(state="ok", problems=[])
            counts["ok"] += 1
        save(slug, book, root)
    return counts


# ── layout ───────────────────────────────────────────────────────────────────
def page_count(designs: int) -> int:
    """Title + copyright, each design on a right-hand page with a blank back, then a thank-you page and its back."""
    return max(24, 2 + 2 * designs + 2)


def spine_width(pages: int) -> float:
    return round(pages * SPINE_PER_PAGE, 4)


def cover_size(pages: int) -> tuple:
    """Inches: full wrap with bleed."""
    return (round(2 * BLEED + 2 * TRIM[0] + spine_width(pages), 4), round(TRIM[1] + 2 * BLEED, 4))


def px(inches: float) -> int:
    return int(round(inches * DPI))


def _font(size: int, plain: bool = False):
    from PIL import ImageFont
    return ImageFont.truetype(FONT_PLAIN if plain else FONT, size)


def _wrap(draw, text: str, font, width: int) -> list:
    words, lines, cur = text.split(), [], ""
    for w in words:
        trial = (cur + " " + w).strip()
        if draw.textlength(trial, font=font) <= width or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def _text_page(lines: list):
    """A plain white page with centred lines of (text, size, gap-after-in-px)."""
    from PIL import Image, ImageDraw
    W, H = px(TRIM[0]), px(TRIM[1])
    page = Image.new("L", (W, H), 255)
    d = ImageDraw.Draw(page)
    blocks = []
    for text, size, gap, plain in lines:
        f = _font(size, plain)
        for ln in _wrap(d, text, f, W - 2 * px(MARGIN + 0.25)) if text else [""]:
            blocks.append((ln, f, size))
        blocks[-1] = blocks[-1] + (gap,)
    total = sum(int(b[2] * 1.25) + (b[3] if len(b) > 3 else 0) for b in blocks)
    y = (H - total) // 2
    for b in blocks:
        ln, f, size = b[:3]
        if ln:
            d.text((W // 2, y), ln, font=f, fill=0, anchor="ma")
        y += int(size * 1.25) + (b[3] if len(b) > 3 else 0)
    return page


def interior_pages(book: dict, d: Path) -> list:
    from PIL import Image, ImageDraw
    W, H = px(TRIM[0]), px(TRIM[1])
    ok = [p for p in book["pages"] if p["state"] == "ok"][:book["designs"]]
    title = _text_page([(book["title"], 110, 70, False), ("This book belongs to:", 70, 60, False)])
    dd = ImageDraw.Draw(title)
    y = H // 2 + px(1.6)
    dd.line([(px(1.75), y), (W - px(1.75), y)], fill=0, width=6)
    year = time.strftime("%Y")
    legal = _text_page([(f"{book['title']}", 54, 30, False),
                        (f"Copyright © {year} {book['author']}. All rights reserved.", 40, 40, True),
                        ("No part of this book may be copied or reproduced without written permission, except "
                         "for personal use of the coloring pages.", 36, 70, True),
                        ("Coloring tip: each design is printed on one side only. Slip a sheet of card behind "
                         "the page you are coloring so markers don't bleed through.", 40, 0, True)])
    pages = [title, legal]
    blank = Image.new("L", (W, H), 255)
    for p in ok:
        art = Image.open(d / "pages" / f"page{p['n']:03d}.png").convert("L")
        page = Image.new("L", (W, H), 255)
        page.paste(art, ((W - art.width) // 2, (H - art.height) // 2))
        pages += [page, blank]
    pages.append(_text_page([("Thank you for coloring with us!", 84, 60, False),
                             ("If you enjoyed this book, a short review on Amazon helps other colorists find it "
                              "and means the world to a small studio.", 46, 0, True)]))
    pages.append(blank)
    while len(pages) < 24:
        pages.append(blank)
    if len(pages) % 2:
        pages.append(blank)
    return [pg.convert("1") for pg in pages]


def accent(art) -> tuple:
    """The art's strongest colour (a common, saturated one), for the title and spine."""
    import colorsys
    small = art.convert("RGB").resize((96, 144)).quantize(colors=10).convert("RGB")
    best, score = (90, 60, 50), -1.0
    for count, rgb in small.getcolors(96 * 144) or []:
        h, l, sat = colorsys.rgb_to_hls(*(c / 255 for c in rgb))
        if 0.25 < l < 0.75 and count * sat > score:
            best, score = rgb, count * sat
    return best


def shade(rgb: tuple, k: float) -> tuple:
    """k < 1 darkens towards black, k > 1 lightens towards white."""
    if k <= 1:
        return tuple(int(c * k) for c in rgb)
    return tuple(int(c + (255 - c) * (k - 1)) for c in rgb)


def cover_image(book: dict, d: Path, pages: int, sample: list):
    """The full wrap (back | spine | front) as one RGB image at 300 DPI. KDP prints the barcode at the bottom right of
    the back, so that corner is left empty."""
    from PIL import Image, ImageDraw, ImageOps
    Wi, Hi = cover_size(pages)
    W, H = px(Wi), px(Hi)
    art = Image.open(d / "cover_art.png").convert("RGB")
    acc = accent(art)
    deep = shade(acc, 0.45)
    paper = shade(art.resize((1, 1), Image.LANCZOS).getpixel((0, 0)), 1.6)
    cv = Image.new("RGB", (W, H), paper)
    dr = ImageDraw.Draw(cv)
    spine_x, front_x = px(BLEED + TRIM[0]), px(BLEED + TRIM[0] + spine_width(pages))
    fw = W - front_x
    # front: the art fills the panel, the title in the empty top
    cv.paste(ImageOps.fit(art, (fw, H), Image.LANCZOS, centering=(0.5, 0.55)), (front_x, 0))
    safe = px(0.5)
    cx = front_x + (fw - px(BLEED)) // 2
    tw = fw - px(BLEED) - 2 * safe
    dr.text((cx, px(BLEED + 0.4)), book["author"].upper(), font=_font(46), fill=deep, anchor="ma",
            stroke_width=6, stroke_fill=(255, 255, 255))
    size = 200
    while size > 90:
        f = _font(size)
        lines = _wrap(dr, book["title"], f, tw)
        if len(lines) <= 3:
            break
        size -= 10
    y = px(BLEED + 0.75)
    for ln in lines:
        dr.text((cx, y), ln, font=f, fill=deep, anchor="ma", stroke_width=14, stroke_fill=(255, 255, 255))
        y += int(size * 1.1)
    if book.get("subtitle"):
        sf = _font(60)
        sub = _wrap(dr, book["subtitle"], sf, tw - px(0.5))[:3]
        pad, lh = px(0.12), 74
        dr.rounded_rectangle([cx - tw // 2, y + 20, cx + tw // 2, y + 20 + len(sub) * lh + 2 * pad], radius=40,
                             fill=deep)
        yy = y + 20 + pad
        for ln in sub:
            dr.text((cx, yy), ln, font=sf, fill=(255, 255, 255), anchor="ma")
            yy += lh
    # spine: a solid band in the title colour
    dr.rectangle([spine_x, 0, front_x, H], fill=deep)
    # back: a heading, six sample pages, a short blurb left of the barcode corner
    bx0, bx1 = px(BLEED + 0.5), px(BLEED + TRIM[0] - 0.5)
    dr.text(((bx0 + bx1) // 2, px(BLEED + 0.45)), "Relax, color, unwind", font=_font(96), fill=deep, anchor="ma")
    cols, gap = 3, px(0.2)
    tw2 = (bx1 - bx0 - (cols - 1) * gap) // cols
    th2 = int(tw2 * 1.3)
    top = px(BLEED + 1.3)
    for i, pg in enumerate(sample[:6]):
        x = bx0 + (i % cols) * (tw2 + gap)
        yv = top + (i // cols) * (th2 + gap)
        dr.rounded_rectangle([x, yv, x + tw2, yv + th2], radius=26, fill=(255, 255, 255), outline=deep, width=7)
        thumb = ImageOps.contain(Image.open(pg).convert("RGB"), (tw2 - 60, th2 - 60))
        cv.paste(thumb, (x + (tw2 - thumb.width) // 2, yv + (th2 - thumb.height) // 2))
    n = min(sum(1 for p in book["pages"] if p["state"] == "ok"), book["designs"])
    barcode_left = px(BLEED + TRIM[0] - 0.25 - 2.3)
    pf = _font(50, plain=True)
    yy = top + 2 * th2 + gap + px(0.35)
    for para in (f"{n} bold and easy designs, each printed on its own page with a blank back.",
                 "Big simple shapes, thick lines and cozy little moments: easy to finish, lovely to give."):
        for ln in _wrap(dr, para, pf, barcode_left - bx0 - px(0.3)):
            dr.text((bx0, yy), ln, font=pf, fill=deep)
            yy += 64
        yy += 30
    return cv


def build(slug: str, log=print, root: Path = BOOKS) -> dict:
    """interior.pdf, cover.pdf, preview.pdf and listing.txt in the book's out/ folder."""
    from PIL import Image
    book = load(slug, root)
    d = book_dir(slug, root)
    ok = [p for p in book["pages"] if p["state"] == "ok"]
    if len(ok) < book["designs"]:
        raise RuntimeError(f"only {len(ok)} of {book['designs']} pages are ready")
    if not (d / "cover_art.png").is_file():
        raise RuntimeError("the cover isn't drawn yet")
    out = d / "out"
    out.mkdir(exist_ok=True)
    pages = interior_pages(book, d)
    pages[0].save(out / "interior.pdf", save_all=True, append_images=pages[1:], resolution=DPI)
    sample = [d / "pages" / f"page{p['n']:03d}.png" for p in ok[:book["designs"]]]
    sample = [sample[round(i * (len(sample) - 1) / 5)] for i in range(6)] if len(sample) >= 6 else sample
    cover = cover_image(book, d, len(pages), sample)
    cover.save(out / "cover.pdf", resolution=DPI)
    front = cover.crop((cover.width - px(BLEED + TRIM[0]), 0, cover.width, cover.height))
    prev = [front.resize((850, int(850 * front.height / front.width)))]
    prev += [pg.convert("L").resize((850, 1100)) for pg in pages if pg.getbbox() is not None
             and pg.convert("L").getextrema()[0] < 255]
    prev[0].convert("RGB").save(out / "preview.pdf", save_all=True,
                                append_images=[p.convert("RGB") for p in prev[1:]], resolution=100)
    cover.resize((cover.width // 4, cover.height // 4)).save(out / "cover-preview.jpg", quality=85)
    Wi, Hi = cover_size(len(pages))
    listing = "\n".join([
        f"Title: {book['title']}", f"Subtitle: {book['subtitle']}", f"Author: {book['author']}", "",
        "Description:", book["description"], "", "Keywords (one per box):", *[f"  {k}" for k in book["keywords"]], "",
        "Categories:", *[f"  {c}" for c in book["categories"]], "",
        "Print: paperback, black & white interior, white paper, 8.5 x 11 in, no bleed, matte cover",
        f"Pages: {len(pages)}   Cover PDF: {Wi} x {Hi} in (spine {spine_width(len(pages))} in)",
        "AI content: YES - images (interior and cover) were generated with AI tools.",
        "Low-content book: no (it has original illustrations). Adult content: no.",
        "Price: $9.99 (60% royalty starts at $9.99)."])
    (out / "listing.txt").write_text(listing + "\n")
    book.update(built=time.time(), pages_total=len(pages))
    save(slug, book, root)
    log(f"coloring book {slug}: built {len(pages)} pages in {out}")
    return {"pages": len(pages), "out": str(out), "cover_in": (Wi, Hi)}


def status(slug: str, root: Path = BOOKS) -> str:
    book = load(slug, root)
    from collections import Counter
    c = Counter(p["state"] for p in book["pages"])
    bad = [f"  page {p['n']}: {'; '.join(p['problems'])[:140]}" for p in book["pages"] if p["state"] == "bad"]
    return "\n".join([f"{book['title']} ({book['designs']} designs wanted)",
                      "  " + ", ".join(f"{k} {v}" for k, v in sorted(c.items())),
                      f"  cover: {book['cover']['state']}", *bad])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="worker.coloring_book")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan")
    p.add_argument("slug")
    p.add_argument("theme")
    p.add_argument("--designs", type=int, default=50)
    p = sub.add_parser("draw")
    p.add_argument("slug")
    p.add_argument("--engine", choices=["codex", "flux"], default="codex")
    p.add_argument("--max", type=int, default=0)
    p.add_argument("--cover", action="store_true")
    for name in ("check", "build", "status"):
        sub.add_parser(name).add_argument("slug")
    a = ap.parse_args(argv)
    if a.cmd == "plan":
        b = plan(a.slug, a.theme, a.designs)
        print(f"{b['title']}: {len(b['pages'])} scenes planned")
    elif a.cmd == "draw":
        if a.cover:
            draw_cover(a.slug)
        else:
            print(f"drew {draw(a.slug, a.engine, a.max)} pages")
    elif a.cmd == "check":
        print(check(a.slug))
    elif a.cmd == "build":
        print(build(a.slug))
    print(status(a.slug))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
