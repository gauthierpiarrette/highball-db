#!/usr/bin/env python3
"""Validate every db/games entry and recipes/*.json against the schema rules CI enforces."""
import re, json, sys, glob

STATUSES = {"verified-local", "reported-upstream", "community", "blocked-anticheat", "blocked-publisher"}
RENDERERS = {"wined3d", "dxmt", "d3dmetal", "dxvk", "vkd3d", None}
# The game's own code: "x64" (64-bit), "x86" (32-bit), "mixed" (a 32-bit launcher or client in
# front of a 64-bit game, or the reverse). Absent or null means nobody has recorded it. It matters
# for the arm64 engine line, where 32-bit code goes through WoW64 and FEX (highball's
# private/notes/rosetta-transition-plan.md), and it turns "which 32-bit titles do we have" from a
# search through prose into a query.
ARCHES = {"x64", "x86", "mixed", None}
errors = []

for f in glob.glob("db/games/*.json"):
    d = json.load(open(f))
    for key in ("id", "title", "status", "provenance", "notes"):
        if key not in d: errors.append(f"{f}: missing {key}")
    if d.get("status") not in STATUSES: errors.append(f"{f}: bad status {d.get('status')}")
    if d.get("renderer") not in RENDERERS: errors.append(f"{f}: bad renderer {d.get('renderer')}")
    if d.get("arch") not in ARCHES: errors.append(f"{f}: arch must be x64, x86, mixed or null, not {d.get('arch')!r}")
    if d.get("status") == "verified-local" and not d.get("lastVerified"):
        errors.append(f"{f}: verified-local requires lastVerified")
    # The app decodes these with fixed types; a wrong shape drops the row silently (2026-09-08:
    # a lastVerified block instead of a date string hid Five Nights at Freddy's from the app).
    if d.get("lastVerified") is not None and not isinstance(d["lastVerified"], str):
        errors.append(f"{f}: lastVerified must be a date string (YYYY-MM-DD) or null; details go under \"verified\"")
    if d.get("verified") is not None and not (isinstance(d["verified"], dict) and all(isinstance(v, str) for v in d["verified"].values())):
        errors.append(f"{f}: verified must be an object of strings (chip, macos, engine, fps)")
    # The app reads this field as "<figure> where it was read" and puts "frames per second" after
    # the figure, one sentence. A figure first, or a short status with no figure at all.
    fps = d["verified"].get("fps") if isinstance(d.get("verified"), dict) else None
    if fps is not None and not (re.match(r"^(about )?[0-9]", fps, re.I) or len(fps) <= 64):
        errors.append(f"{f}: verified.fps must start with the figure ('about 34 in the prologue ride at 1280x720') or be a short status; details go in notes")
    if "nativeVulkan" in d and not isinstance(d["nativeVulkan"], bool):
        errors.append(f"{f}: nativeVulkan must be true or false")
    if "epic_app_name" in d and not isinstance(d["epic_app_name"], str):
        errors.append(f"{f}: epic_app_name must be a string")
    # The app shows startNotice under "<game> is running" for startNoticeMinutes and decodes both
    # with fixed types, so a wrong shape would drop the whole row.
    if d.get("startNotice") is not None and not isinstance(d["startNotice"], str):
        errors.append(f"{f}: startNotice must be a string or absent")
    sm = d.get("startNoticeMinutes")
    if sm is not None and not (isinstance(sm, int) and not isinstance(sm, bool) and sm > 0):
        errors.append(f"{f}: startNoticeMinutes must be a positive whole number of minutes")
    if str(d.get("status")).startswith("blocked-") and d.get("renderer") is not None:
        errors.append(f"{f}: blocked entries must not recommend a renderer")
    # The app decodes both of these with fixed types, and a wrong shape makes the whole row fail
    # to decode, which drops it from the app in silence. Caught on 2026-09-23 only by the app's
    # own test suite a repository away, after satisfactory.json shipped launchArgs as a string
    # and battlebit-remastered.json shipped anticheat as a string.
    if d.get("launchArgs") is not None and not (
            isinstance(d["launchArgs"], list) and all(isinstance(a, str) for a in d["launchArgs"])):
        errors.append(f"{f}: launchArgs must be a list of strings ([\"-d3d11\"]) or null, not a bare string")
    ac = d.get("anticheat")
    if ac is not None:
        if not isinstance(ac, dict):
            errors.append(f"{f}: anticheat must be an object with names/macVerdict/note, or null, not a bare string")
        else:
            if not (isinstance(ac.get("names"), list) and ac["names"]
                    and all(isinstance(n, str) for n in ac["names"])):
                errors.append(f"{f}: anticheat.names must be a non-empty list of strings")
            for k in ("macVerdict", "note"):
                if ac.get(k) is not None and not isinstance(ac[k], str):
                    errors.append(f"{f}: anticheat.{k} must be a string or absent")

# One Steam id, one row: the ingest index refuses duplicates, and a second row for the same game
# broke every ingest run on 2026-09-21 (europa-universalis-5 and europa-universalis-v).
seen_appids = {}
for f in glob.glob("db/games/*.json"):
    d = json.load(open(f))
    a = d.get("steam_appid")
    if a is None: continue
    if a in seen_appids: errors.append(f"{f}: steam_appid {a} is already used by {seen_appids[a]}")
    seen_appids[a] = f

# db/steam-art.json (optional, written by Scripts/steam-art.py) maps a Steam app id to the header
# picture Steam serves for games whose legacy cdn.cloudflare.steamstatic.com header.jpg is a 404
# (highball-db#1769). The website reads it as an object of id strings to https links, so anything
# else would put a broken or foreign picture on a game's page.
ART = "db/steam-art.json"
STEAM_ART_LINK = r"https://[a-z0-9-]+(\.[a-z0-9-]+)*\.steamstatic\.com/[A-Za-z0-9._~%/-]+"
try:
    art = json.load(open(ART))
except FileNotFoundError:
    art = {}
except ValueError as e:
    errors.append(f"{ART}: not valid JSON ({e})")
    art = {}
if not isinstance(art, dict):
    errors.append(f"{ART}: must be a JSON object from app id to link, not a {type(art).__name__}")
    art = {}
row_appids = {str(a) for a in seen_appids}
for k, v in art.items():
    if not re.fullmatch(r"[0-9]+", k):
        errors.append(f"{ART}: key {k!r} must be a Steam app id written in digits")
    elif k not in row_appids:
        errors.append(f"{ART}: {k} is not the steam_appid of any db/games row")
    # A whole-string match, not a URL parser: urlsplit reads 'https://evil.example\@x.steamstatic.com/a.jpg'
    # as host x.steamstatic.com while browsers load it from evil.example. This refuses user parts,
    # backslashes, ports, queries, quotes and whitespace. Scripts/steam-art.py writes only links it matches.
    ok = isinstance(v, str) and re.fullmatch(STEAM_ART_LINK, v) is not None
    if not ok:
        errors.append(f"{ART}: {k}: the link must be a plain https link on a lowercase *.steamstatic.com host, with no user part, port, query or backslash, not {v!r}")

recipe_engines = {}
for f in glob.glob("recipes/*/*.json"):
    if f.endswith("LICENSE"): continue
    d = json.load(open(f))
    if d.get("kind") not in ("launcher", "game", "tweak"): errors.append(f"{f}: bad kind")
    if not isinstance(d.get("steps"), list) or not d["steps"]: errors.append(f"{f}: steps missing")
    recipe_engines[d.get("id")] = d.get("engine")
    # The app decodes minMemoryGB as an integer; anything else makes the whole recipe undecodable, and a recipe the
    # app cannot decode is dropped silently (Play would launch the game without it).
    if "minMemoryGB" in d and not (type(d["minMemoryGB"]) is int and d["minMemoryGB"] > 0):
        errors.append(f"{f}: minMemoryGB must be a positive whole number of GB, not {d['minMemoryGB']!r}")
    # The CLI decodes a recipe's lastVerified as an object of five strings (date, engine, macos,
    # chip, result), unlike a row's, which is a date string. A bare date here fails every CI run
    # that validates recipes against the CLI (2026-09-12, the Metaphor recipe).
    lv = d.get("lastVerified")
    if lv is not None:
        if not isinstance(lv, dict) or not all(isinstance(lv.get(k), str) and lv.get(k) for k in ("date", "engine", "macos", "chip", "result")):
            errors.append(f"{f}: recipe lastVerified must be null or an object with string date, engine, macos, chip, result")

# A fix that lives in an engine only reaches people if a recipe names that engine: Highball offers
# a required engine at Play time, and otherwise the owner has to find "Update engine" in Settings.
# The reporter on highball#63 could not find it, so a published fix never reached them
# (2026-09-09). If a row says an issue is fixedIn some engine, the recipe must ask for that engine.
for f in glob.glob("db/games/*.json"):
    d = json.load(open(f))
    for issue in d.get("knownIssues") or []:
        if not isinstance(issue, dict) or "symptom" not in issue:
            errors.append(f'{f}: every knownIssues entry is an object with a "symptom" (and usually a '
                          f'"cause" and a "fix"), not {json.dumps(issue, ensure_ascii=False)[:60]}')
            continue
        want = issue.get("fixedIn")
        if not want: continue
        have = recipe_engines.get(d["id"], "MISSING")
        if have == "MISSING":
            errors.append(f'{f}: an issue is fixedIn "{want}" but there is no recipe for this game, '
                          f'so Play cannot offer that engine and the fix will not reach anyone')
        elif have != want:
            errors.append(f'{f}: an issue is fixedIn "{want}" but recipes/games/{d["id"]}.json asks for '
                          f'"{have}", so Play offers the wrong engine')

if errors:
    print("\n".join(errors)); sys.exit(1)
print(f"ok: {len(glob.glob('db/games/*.json'))} games, {len(glob.glob('recipes/*/*.json'))} recipes")
