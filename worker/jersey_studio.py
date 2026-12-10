"""Jersey art made by ChatGPT (image generation through the Codex CLI on the user's ChatGPT Plus login, no API key).

Each concept is an ORIGINAL made-up club in the style of the user's crossover mockups (vintage early-2000s soccer and
basketball streetwear): the palettes and motifs come from the user's catalog, never a real team's logos, names or
players. generate() writes front.png and back.png (and sleeve.png for soccer) plus info.txt into the jersey inbox, where
worker/jersey_shop.py picks it up.

The worker makes `jerseys_per_day` a day from the queue below (plugin_config jersey_line); the user can also run
`python3 -m worker.jersey_studio <slug>` for one now.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parents[1]
INBOX = ROOT / "memory" / "jersey_art" / "inbox"
STATE = ROOT / "memory" / "jersey_studio.json"
NS = "jersey_line"
DEFAULTS = {"enabled": True, "jerseys_per_day": 2, "time": "03:00", "auto_approve": False}

STYLE = """THE STYLE (copy it closely): vintage early-2000s soccer and basketball streetwear. Flowing asymmetric waves and
warped stripes, oversized graphics, washed team colours with aged cream or muted silver accents, distressed varsity
athletic lettering with a printed crackle and faded-ink texture (as if printed on new fabric). One dominant base colour,
one or two supporting colours and one restrained accent. Bold, wearable, eye-catching from across a room.
HARD RULES: no real team logos, crests, wordmarks, team names, league marks, player names, nicknames or likenesses; no
badge that resembles a real club's; no skeletons; spell every word exactly as given."""

# (slug, club name, garment, number, palette, graphics, title). The palettes and motifs are from the user's catalog
# (2026-11-19); the club names are ours.
CONCEPTS = [
    # 2026-11-22 Christmas collab: ugly-Christmas-sweater knit meets the vintage jersey. First in the queue so they
    # land before the holiday rush; all motifs are generic (no named characters, songs or films).
    ("north-pole", "NORTH POLE", "basketball", "25", "Christmas red base, pine green and snow white supports, gold accent",
     "a chunky knitted fair-isle band across the chest (snowflakes, pine trees and reindeer as knit stitches) flowing "
     "into the vintage waves, candy-cane striped trim at the hem",
     "North Pole Christmas Basketball Jersey Ugly Sweater Y2K Streetwear Red Green Fair Isle"),
    ("candy-cane", "CANDY CANE", "soccer", "12", "snow white base, candy red support, mint green accent",
     "red-and-white candy-cane stripes twisting into warped diagonal waves, tiny knit-stitch peppermint swirls",
     "Candy Cane Christmas Soccer Jersey Ugly Sweater Y2K Streetwear White Red Mint Stripes"),
    ("frostbite", "FROSTBITE", "soccer", "1", "midnight navy base, icy blue and white supports, silver accent",
     "falling snow, big knitted snowflakes in a fair-isle grid sweeping across frosted waves",
     "Frostbite Christmas Soccer Jersey Ugly Sweater Y2K Streetwear Navy Ice Blue Snowflakes"),
    ("gingerbread", "GINGERBREAD", "basketball", "24", "warm gingerbread brown base, icing white support, "
     "gumdrop red and green accents",
     "white icing squiggles piped like stripes, gingerbread-house rooftops along the hem, knit-stitch texture",
     "Gingerbread Christmas Basketball Jersey Ugly Sweater Y2K Streetwear Brown White Icing"),
    ("mistletoe", "MISTLETOE", "soccer", "25", "deep forest green base, berry red support, gold accent",
     "mistletoe leaves and red berries woven into curved knit-texture stripes, little gold bells",
     "Mistletoe Christmas Soccer Jersey Ugly Sweater Y2K Streetwear Green Red Gold"),
    ("sleigh-ride", "SLEIGH RIDE", "basketball", "12", "black base, Christmas red and white supports, gold accent",
     "a fair-isle reindeer-and-sleigh knit pattern racing across the body as speed waves, starbursts",
     "Sleigh Ride Christmas Basketball Jersey Ugly Sweater Y2K Streetwear Black Red Reindeer"),
    ("starfire", "STARFIRE", "basketball", "10", "navy base, red and sky-blue waves, aged cream accent",
     "a huge cracked-cream star outline behind the chest, red flames climbing from the hem",
     "Starfire Basketball Jersey Vintage Y2K Streetwear Navy Red Flames Star Jersey"),
    ("garnet-royale", "GARNET ROYALE", "soccer", "10", "garnet and royal-blue base stripes, a purple support, gold accent",
     "wavy warped vertical stripes, small gold stars, faint basketball seam contours sweeping across",
     "Garnet Royale Vintage Soccer Jersey Y2K Streetwear Garnet Blue Gold Stripes"),
    ("silver-crown", "SILVER CROWN", "soccer", "7", "white base, black support, muted silver accent",
     "sweeping silver waves, angular shield shapes, one small restrained original crown icon",
     "Silver Crown Vintage Soccer Jersey Y2K Streetwear White Black Silver Waves"),
    ("sunset-tide", "SUNSET TIDE", "soccer", "9", "black base, hot-pink and aqua supports, orange accent",
     "tropical waves, palm-leaf shadows, a pink-to-orange sunset gradient sweeping across",
     "Sunset Tide Vintage Soccer Jersey Y2K Streetwear Pink Aqua Black Tropical"),
    ("serpent-samba", "SERPENT SAMBA", "basketball", "18", "royal purple base, gold support, blue and garnet accents",
     "snake-scale texture flowing into curved football-style stripes, a coiled original serpent motif",
     "Serpent Samba Basketball Jersey Vintage Y2K Streetwear Purple Gold Snake Scales"),
    ("nighthowl", "NIGHTHOWL", "basketball", "21", "deep navy base, electric blue and purple supports, black accent",
     "glowing wolf eyes, sweeping black raven-wing feathers, fast diagonal waves",
     "Nighthowl Basketball Jersey Vintage Y2K Streetwear Navy Purple Wolf Feathers"),
    ("red-district", "RED DISTRICT", "basketball", "9", "red base, black support, white accent",
     "distorted stripes, sharp flowing lines, an original city skyline in faded ink along the hem",
     "Red District Basketball Jersey Vintage Y2K Streetwear Red Black Skyline"),
    ("steel-city-volt", "VOLT WORKS", "soccer", "4", "black base, yellow support, white accent",
     "industrial textures, electric lightning stripes, distressed geometry",
     "Volt Works Vintage Soccer Jersey Y2K Streetwear Black Yellow Lightning"),
    ("golden-gate-waves", "BAY GOLD", "basketball", "15", "royal blue base, gold support, white accent",
     "suspension-bridge cable lines, blue-and-gold waves, an original lion head drawn in faded ink",
     "Bay Gold Basketball Jersey Vintage Y2K Streetwear Royal Blue Gold Bridge"),
    ("emerald", "EMERALD", "basketball", "27", "kelly green base, white support, red accent",
     "vintage striping and an original soaring-bird emblem woven into the waves",
     "Emerald Basketball Jersey Vintage Y2K Streetwear Green White Red Waves"),
    ("sky-claw", "SKY CLAW", "soccer", "6", "sky blue base, navy support, gold outline accent",
     "bear-claw slashes turning into waves, pale-blue gradients, gold outlines",
     "Sky Claw Vintage Soccer Jersey Y2K Streetwear Sky Blue Navy Gold"),
    ("magic-serpent", "STAR TRAIL", "basketball", "1", "electric blue base, black support, silver and white accents",
     "serpentine curves, star trails, distorted blue stripes",
     "Star Trail Basketball Jersey Vintage Y2K Streetwear Blue Black Silver Stars"),
    ("firetide", "FIRETIDE", "basketball", "13", "black base, red support, aqua and orange accents",
     "flames transforming into ocean waves across the body",
     "Firetide Basketball Jersey Vintage Y2K Streetwear Black Red Aqua Flames Waves"),
    ("petal-strike", "PETAL STRIKE", "soccer", "14", "red base, black support, blue and garnet accents",
     "rose petals transforming into curved stripes",
     "Petal Strike Vintage Soccer Jersey Y2K Streetwear Red Black Roses"),
    ("comet-11", "COMET", "basketball", "11", "black base, silver support, French blue and red accents",
     "space-like curves, comet trails, silver starbursts",
     "Comet Basketball Jersey Vintage Y2K Streetwear Black Silver Blue Comet"),
    ("antler-heritage", "ANTLER", "soccer", "12", "forest green base, gold support, cream accent",
     "antler contours, curved stripes, heritage athletic typography",
     "Antler Vintage Soccer Jersey Y2K Streetwear Forest Green Gold Cream"),
    # 2026-11-20: more originals so the queue lasts
    ("aurora", "AURORA", "soccer", "8", "midnight black base, teal and violet supports, silver accent",
     "northern-lights ribbons sweeping diagonally across the body, tiny star specks",
     "Aurora Vintage Soccer Jersey Y2K Streetwear Black Teal Violet Northern Lights"),
    ("jade-dragon", "JADE DRAGON", "basketball", "88", "jade green base, black support, gold accent",
     "an original coiling dragon silhouette wrapping the torso, cloud swirls turning into stripes",
     "Jade Dragon Basketball Jersey Vintage Y2K Streetwear Green Black Gold Dragon"),
    ("koi-city", "KOI CITY", "soccer", "19", "white base, vermilion and gold supports, deep blue accent",
     "koi fish swirling into curved wave stripes, faint scale texture",
     "Koi City Vintage Soccer Jersey Y2K Streetwear White Red Gold Koi Waves"),
    ("ronin", "RONIN", "basketball", "47", "black base, crimson support, off-white accent",
     "brushstroke ink waves, scattered cherry-blossom petals",
     "Ronin Basketball Jersey Vintage Y2K Streetwear Black Crimson Ink Blossom"),
    ("arcade", "ARCADE", "soccer", "64", "black base, neon magenta and cyan supports, yellow accent",
     "a retro pixel grid fading into synthwave sun stripes",
     "Arcade Vintage Soccer Jersey Y2K Streetwear Black Neon Pink Cyan Retro"),
    ("ember", "EMBER", "basketball", "31", "charcoal base, ember orange and gold supports, cream accent",
     "glowing embers rising into flame-shaped stripes",
     "Ember Basketball Jersey Vintage Y2K Streetwear Charcoal Orange Gold Embers"),
    ("glacier", "GLACIER", "soccer", "2", "icy white base, pale blue and navy supports, silver accent",
     "cracked-ice shards and frosted gradient waves",
     "Glacier Vintage Soccer Jersey Y2K Streetwear White Ice Blue Navy"),
    ("mirage", "MIRAGE", "basketball", "17", "sand beige base, terracotta and turquoise supports, black accent",
     "warped shimmering stripes, cactus silhouettes in faded ink",
     "Mirage Basketball Jersey Vintage Y2K Streetwear Sand Terracotta Turquoise Desert"),
    ("lagoon", "LAGOON", "basketball", "20", "teal base, coral and sand supports, white accent",
     "palm silhouettes and lagoon ripples flowing across the body",
     "Lagoon Basketball Jersey Vintage Y2K Streetwear Teal Coral Palms"),
    ("thistle", "THISTLE", "soccer", "16", "deep plum base, sage green support, cream accent",
     "thistle flower motifs woven into curved plaid-like stripes",
     "Thistle Vintage Soccer Jersey Y2K Streetwear Plum Green Cream Floral"),
    ("savanna", "SAVANNA", "soccer", "22", "mustard gold base, black and burnt-orange supports, cream accent",
     "leopard spots morphing into stripes, acacia tree silhouettes at the hem",
     "Savanna Vintage Soccer Jersey Y2K Streetwear Gold Black Orange Leopard"),
    ("skybreak", "SKYBREAK", "basketball", "28", "slate grey base, electric yellow support, white accent",
     "storm-cloud gradients split by jagged lightning",
     "Skybreak Basketball Jersey Vintage Y2K Streetwear Grey Yellow Lightning Clouds"),
]

# The user, 2026-11-22: no white parts. The basketball blank (949) always has white neck/armhole trim, so every new
# jersey is made as a soccer jersey (its collar and sleeves print with the design), whatever the concept says.
GARMENT = "soccer"

PANEL = """Make it as FLAT PRINT ARTWORK for an all-over-print {garment} jersey, NOT a photo of a jersey: artwork only,
edge to edge, no garment shape, no mannequin, no shadows, no folds, no collar, no background, no margins, no mockup.
The pattern fills the whole image (its edges get trimmed off at the seams). Keep every letter and number inside the
middle 60% across and between 35% and 90% down from the top (the top corners become the armholes and neckline)."""


def settings() -> dict:
    try:
        from memory.config_manager import get_plugin_config
        stored = get_plugin_config(NS)
    except Exception:
        stored = {}
    return {**DEFAULTS, **{k: v for k, v in stored.items() if k in DEFAULTS}}


def load(path: Path = STATE) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {"made": {}, "failed": {}}


def save(st: dict, path: Path = STATE) -> None:
    path.write_text(json.dumps(st, indent=1))


def all_concepts(path: Path = STATE) -> list:
    """The hand-written concepts, then the ones invent() made up once those ran out (kept in the studio state)."""
    return list(CONCEPTS) + [tuple(c) for c in load(path).get("invented", [])]


def concept(slug: str, path: Path = STATE) -> Optional[tuple]:
    return next((c for c in all_concepts(path) if c[0] == slug), None)


# Real clubs' and franchises' names and nicknames that are also ordinary words: an invented club may not use them
# (the BLOCKED list in shop.py covers brands and characters, not team names).
TEAM_WORDS = re.compile(r"(?<![a-z])(" + "|".join([
    "lakers", "celtics", "bulls", "warriors", "heat", "knicks", "nets", "sixers", "76ers", "raptors", "bucks", "cavaliers",
    "cavs", "pistons", "pacers", "hawks", "hornets", "magic", "wizards", "nuggets", "timberwolves", "thunder",
    "blazers", "jazz", "suns", "kings", "clippers", "mavericks", "mavs", "rockets", "spurs", "grizzlies", "pelicans",
    "sonics", "supersonics", "chiefs", "raiders", "broncos", "chargers", "cowboys", "eagles", "giants", "commanders",
    "packers", "bears", "lions", "vikings", "saints", "falcons", "panthers", "buccaneers", "bucs", "49ers", "niners",
    "seahawks", "rams", "cardinals", "patriots", "dolphins", "jets", "bills", "ravens", "steelers", "bengals",
    "browns", "texans", "colts", "titans", "jaguars", "yankees", "red sox", "dodgers", "mets", "cubs", "white sox",
    "astros", "braves", "phillies", "padres", "mariners", "orioles", "blue jays", "rays", "twins", "guardians",
    "tigers", "royals", "angels", "athletics", "brewers", "reds", "pirates", "rockies", "diamondbacks", "marlins",
    "nationals", "maple leafs", "canadiens", "bruins", "blackhawks", "red wings", "penguins", "flyers", "rangers",
    "islanders", "devils", "capitals", "lightning", "hurricanes", "predators", "blues", "wild", "avalanche",
    "stars", "oilers", "flames", "canucks", "kraken", "golden knights", "ducks", "sharks", "sabres", "senators",
    "galaxy", "sounders", "timbers", "fire", "crew", "union", "dynamo", "earthquakes", "whitecaps", "revolution",
    "united", "city", "real", "inter", "atletico", "athletic", "sporting", "olympique", "juventus", "barcelona",
    "barca", "madrid", "arsenal", "chelsea", "liverpool", "tottenham", "hotspur", "everton", "villa", "wolves",
    "rovers", "wanderers", "albion", "palace", "forest", "hammers", "toffees", "gunners", "red devils", "citizens",
    "bayern", "borussia", "dortmund", "ajax", "celtic", "benfica", "porto", "milan", "roma", "lazio", "napoli",
    "boca", "river plate", "flamengo", "santos", "corinthians", "galatasaray", "psg", "monaco", "marseille",
]) + r")(?![a-z])", re.I)

INVENT_PROMPT = """You invent clubs for a line of ORIGINAL vintage-style all-over-print soccer jerseys sold online.
{style}

Invent {n} NEW concepts. Today is {today}: make one of them fit the season ({season}); the rest are evergreen.
Each club name is ONE or TWO everyday English words that evoke a mood, element or landscape (in the spirit of AURORA,
EMBER, GLACIER and MIRAGE, all already used), never a real club, franchise, city team, league, brand, film, game or
person, and never a word real teams use as a nickname (no CITY, UNITED, STARS, HEAT, THUNDER, GALAXY and the like). Make each concept clearly different from these already made:
{used}

JSON only:
{{"concepts": [{{"name": "CLUB NAME in capitals", "number": "a jersey number 1-99",
                "palette": "base colour, supporting colours and one accent, like the examples",
                "graphics": "the motifs and how they flow into the waves/stripes, 10-25 words",
                "title": "<Name> Vintage Soccer Jersey Y2K Streetwear <3-5 colour or motif words>"}}]}}"""

SEASONS = {12: "winter and the holidays, without named characters or songs", 1: "winter, new year", 2: "Valentine's Day",
           3: "spring", 4: "spring", 5: "early summer", 6: "summer", 7: "summer", 8: "late summer",
           9: "autumn", 10: "Halloween and autumn", 11: "autumn and Thanksgiving"}


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def clean_invented(raw, taken: set) -> list:
    """The usable concepts out of the model's answer, as concept tuples. Anything incomplete, too long, naming a real
    team, brand or character, or repeating a name already used is dropped."""
    from worker.shop import BLOCKED
    out = []
    if isinstance(raw, dict):
        raw = raw.get("concepts")
    for c in raw if isinstance(raw, list) else []:
        if not isinstance(c, dict):
            continue
        name = " ".join(str(c.get("name") or "").upper().split())
        number = re.sub(r"\D", "", str(c.get("number") or ""))
        palette, graphics = (" ".join(str(c.get(k) or "").split()) for k in ("palette", "graphics"))
        title = " ".join(str(c.get("title") or "").split())
        slug = _slug(name)
        if not (name and 2 <= len(name) <= 14 and len(name.split()) <= 2 and re.fullmatch(r"[A-Z ]+", name)):
            continue
        if not (number and 1 <= int(number) <= 99 and palette and graphics and title and len(title) <= 120):
            continue
        if "soccer jersey" not in title.lower() or not title.lower().startswith(name.lower()):
            title = f"{name.title()} Vintage Soccer Jersey Y2K Streetwear {' '.join(palette.split()[:4]).title()}"[:120]
        text = " ".join((name, palette, graphics, title))
        if slug in taken or BLOCKED.search(text) or TEAM_WORDS.search(name):
            continue
        taken.add(slug)
        out.append((slug, name, "soccer", str(int(number)), palette, graphics, title))
    return out


def invent(n: int = 6, path: Path = STATE, log=print, ask=None) -> list:
    """Made-up concepts once the hand-written ones are all drawn (the queue ran dry on 2026-11-30 and the line made
    nothing for ten days). Kept in the studio state, so they are drawn like any other. Returns the new slugs."""
    from datetime import date
    if ask is None:
        from core import gemini
        ask = lambda prompt: gemini.as_json(prompt, tier=gemini.SMART, timeout_ms=300000)
    st = load(path)
    have = all_concepts(path)
    taken = {c[0] for c in have}
    today = date.today()
    prompt = INVENT_PROMPT.format(style=STYLE, n=n, today=today.isoformat(), season=SEASONS[today.month],
                                  used="; ".join(f"{c[1]} ({c[5][:60]})" for c in have))
    new = clean_invented(ask(prompt), taken)
    if new:
        st = load(path)
        st.setdefault("invented", []).extend([list(c) for c in new])
        save(st, path)
        log(f"jersey studio: the concept list ran out; invented {', '.join(c[1] for c in new)}")
    else:
        log("jersey studio: the concept list ran out and no usable new concept came back; trying again next time")
    return [c[0] for c in new]


def prompt(c: tuple) -> str:
    slug, name, garment, number, palette, graphics, _ = c
    garment = GARMENT or garment
    kind = "sleeveless basketball" if garment == "basketball" else "short-sleeve soccer"
    parts = [
        f"You are my sportswear designer. Use your image generation tool to make the print artwork for one {kind} jersey "
        f"for an invented club called {name}.", STYLE,
        f"THIS CONCEPT: palette {palette}; graphics: {graphics}.",
        "Make these images, each one tall portrait (2:3, 1024x1536), and save each into the current directory:",
        f"1. front.png: the FRONT panel. {name} in big arched distressed varsity letters over a huge number {number}, "
        "over the waves and motifs.",
        f"2. back.png: the BACK panel, matching the front's colours, waves and texture so the two line up at the side "
        f"seams: a huge number {number} in the same lettering style, and no other words.",
    ]
    if garment == "soccer":
        parts.append("3. sleeve.png: a WIDE landscape image (3:2, 1536x1024) of the sleeve pattern: the same waves, stripes "
                     "and colours, no letters or numbers.")
    parts += [PANEL.format(garment=kind), "When the files are saved, reply with just their file names."]
    return "\n\n".join(parts)


def codex_bin() -> str:
    from core.gemini import _codex_bin
    exe = _codex_bin()
    if not exe:
        raise RuntimeError("the Codex CLI is not installed")
    return exe


def generate(slug: str, inbox: Path = INBOX, timeout: int = 900, run=subprocess.run, state: Path = STATE) -> Path:
    """ChatGPT draws one concept's art; it lands in inbox/<slug>/ for the jersey worker. Returns that folder."""
    from PIL import Image
    c = concept(slug, state)
    if not c:
        raise ValueError(f"no concept called {slug}")
    soccer = (GARMENT or c[2]) == "soccer"
    need = ["front.png", "back.png"] + (["sleeve.png"] if soccer else [])
    with tempfile.TemporaryDirectory(prefix="jarvis-jersey-") as tmp:
        env = {k: v for k, v in os.environ.items() if k not in ("OPENAI_API_KEY", "CODEX_API_KEY")}  # the subscription only
        r = run([codex_bin(), "exec", "--skip-git-repo-check", "--sandbox", "workspace-write", "--ephemeral", "-"],
                input=prompt(c), capture_output=True, text=True, cwd=tmp, env=env, timeout=timeout)
        missing = [n for n in need if not (Path(tmp) / n).is_file()]
        if missing:
            raise RuntimeError(f"ChatGPT didn't make {', '.join(missing)} (exit {r.returncode}): "
                               f"{(r.stderr or r.stdout or '')[-200:]}")
        for n in need:
            with Image.open(Path(tmp) / n) as im:
                if min(im.size) < 700:
                    raise RuntimeError(f"{n} came back too small ({im.size})")
        dest = inbox / slug
        staging = inbox.parent / f".{slug}-staging"
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True)
        for n in need:
            shutil.copy2(Path(tmp) / n, staging / n)
        (staging / "info.txt").write_text(f"name: {c[1]}\ntitle: {c[6]}\n" + ("soccer\n" if soccer else ""))
        inbox.mkdir(parents=True, exist_ok=True)
        staging.rename(dest)                     # the folder appears whole, never half-written for the worker
    return dest


def next_concepts(n: int, path: Path = STATE, made_by_hand: set = frozenset(), log=print, invent_more: bool = False) -> list:
    """The next `n` concepts not yet drawn. With invent_more, new ones are made up when every concept is drawn."""
    for attempt in range(2):
        st = load(path)
        out = []
        for c in all_concepts(path):
            if c[0] in st["made"] or c[0] in made_by_hand or st["failed"].get(c[0], 0) >= 2:
                continue
            out.append(c[0])
            if len(out) >= n:
                break
        if out or not invent_more or attempt:
            return out
        invent(max(6, n), path, log)
    return out


def make(slugs: list, path: Path = STATE, log=print) -> list:
    st = load(path)
    done = []
    for slug in slugs:
        try:
            generate(slug, state=path)
            st["made"][slug] = time.time()
            done.append(slug)
            log(f"jersey studio: ChatGPT drew {slug}")
        except Exception as exc:
            st["failed"][slug] = st["failed"].get(slug, 0) + 1
            log(f"jersey studio: {slug} failed: {str(exc)[:300]}")
        save(st, path)
    return done


if __name__ == "__main__":
    import sys
    args = sys.argv[1:] or next_concepts(1, invent_more=True)
    print(make(args))
