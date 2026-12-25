#!/usr/bin/env python3
"""Find the Steam header picture for games whose legacy picture link is missing.

The website and the app build Steam's legacy picture link,
https://cdn.cloudflare.steamstatic.com/steam/apps/<appid>/header.jpg, and it answers 404 for
some newer games (highball-db#1769, measured on 2863680, 3665520 and 4025700). Steam's store
API names the link that works, a hashed one, in data.header_image of
https://store.steampowered.com/api/appdetails?appids=<appid>&filters=basic.

db/steam-art.json maps those app ids, as strings, to that link without its ?t= query. Only
ids whose legacy link is missing are stored. A reader uses the map's link when there is one
and the legacy link otherwise.

For every steam_appid in db/games that the map does not have yet, the script sends one HEAD
to the legacy link. Only a 404 there makes it ask appdetails, once, and it stores the
header_image if that is an https link on a *.steamstatic.com host. Ids go newest first
(highest id first), since the missing pictures are the newer games', so a run cut short has
covered the likeliest ones. There is one request a second at most.

The map is written after each new entry, atomically, with sorted keys, so a run that stops
keeps what it found and the next run goes on from there. An HTTP 429 or 403, or three network
errors in a row, stop the run with a message, and the exit code is then 2. Ids whose legacy
link works are not stored, so a rerun checks them again. An entry whose id is no longer any
row's steam_appid is dropped at the start of every run.

Run it from anywhere in the repo, with nothing but Python 3:

  python3 Scripts/steam-art.py                      every id not in the map yet (about 20 min)
  python3 Scripts/steam-art.py --only 2863680,3665520
  python3 Scripts/steam-art.py --limit 50           stop after 50 ids that needed the network
  python3 Scripts/steam-art.py --recheck            HEAD every stored link, drop the ones that
                                                    no longer answer 200 and check those again
  python3 Scripts/steam-art.py --dry-run            print what it would do, write nothing

--only and --limit work with --recheck too. validate-db.py checks the map's shape.
"""
import argparse, glob, json, os, re, sys, tempfile, time
import http.client, socket, urllib.error, urllib.request

ROOT = os.path.abspath(os.path.dirname(os.path.dirname(__file__)))
GAMES = os.path.join(ROOT, "db", "games")
MAP = os.path.join(ROOT, "db", "steam-art.json")
LEGACY = "https://cdn.cloudflare.steamstatic.com/steam/apps/{}/header.jpg"
APPDETAILS = "https://store.steampowered.com/api/appdetails?appids={}&filters=basic"
USER_AGENT = "highball-db steam-art script"
# The whole link, as validate-db.py's STEAM_ART_LINK: https, a lowercase *.steamstatic.com host,
# then a plain path. No user part, port, backslash, query, quote or space can pass, so no
# browser can read another host out of it.
LINK = re.compile(r"https://[a-z0-9-]+(\.[a-z0-9-]+)*\.steamstatic\.com/[A-Za-z0-9._~%/-]+")
GAP = 1.0          # seconds between two requests, at least
TIMEOUT = 20
MAX_ERRORS = 3     # network errors in a row before the run stops


class Stop(Exception):
    """Steam refused us (429, 403) or the network keeps failing: save and stop."""


class NetError(Exception):
    """One request failed without a usable HTTP answer."""


def good_link(url):
    """The link without its query and fragment if it is https on a *.steamstatic.com host.

    It must match LINK as a whole, the rule validate-db.py checks the map with, so the script
    never writes an entry that fails validation.
    """
    if not isinstance(url, str):
        return None
    link = re.split(r"[?#]", url.strip(), maxsplit=1)[0]
    return link if LINK.fullmatch(link) else None


def load_appids():
    ids = set()
    for f in glob.glob(os.path.join(GAMES, "*.json")):
        a = json.load(open(f)).get("steam_appid")
        if a is not None:
            ids.add(str(a))
    return ids


def load_map():
    if not os.path.exists(MAP):
        return {}
    m = json.load(open(MAP))
    if not isinstance(m, dict):
        sys.exit(f"{MAP} is not a JSON object, fix or remove it first")
    return m


def save_map(m):
    fd, tmp = tempfile.mkstemp(prefix=".steam-art.", suffix=".tmp", dir=os.path.dirname(MAP))
    try:
        with os.fdopen(fd, "w") as out:
            json.dump(m, out, indent=2, sort_keys=True, ensure_ascii=False)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, MAP)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


class Client:
    """One request a second, and the stop rules in one place."""

    def __init__(self):
        self.last = 0.0
        self.errors_in_a_row = 0

    def _pace(self):
        wait = self.last + GAP - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self.last = time.monotonic()

    def request(self, url, method):
        """(status, body) for an HTTP answer. Raises Stop on 429/403 or too many errors in a
        row, NetError on a single failure (no answer, or a 5xx)."""
        self._pace()
        req = urllib.request.Request(url, method=method, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                status, body = r.status, (r.read() if method == "GET" else b"")
        except urllib.error.HTTPError as e:
            status, body = e.code, b""
        except (urllib.error.URLError, http.client.HTTPException, socket.timeout, OSError) as e:
            return self._failed(f"{method} {url}: {getattr(e, 'reason', e)}")
        if status in (429, 403):
            raise Stop(f"Steam answered HTTP {status} to {method} {url}. It is limiting or refusing "
                       f"this address. Wait a while (an hour or more) before running again.")
        if status >= 500:
            return self._failed(f"{method} {url}: HTTP {status}")
        self.errors_in_a_row = 0
        return status, body

    def _failed(self, what):
        self.errors_in_a_row += 1
        if self.errors_in_a_row >= MAX_ERRORS:
            raise Stop(f"{MAX_ERRORS} network errors in a row, the last: {what}")
        raise NetError(what)


def header_from_appdetails(client, appid):
    """(link, why) from appdetails: the cleaned link, or None and the reason there is none."""
    status, body = client.request(APPDETAILS.format(appid), "GET")
    if status != 200:
        return None, f"appdetails answered HTTP {status}"
    try:
        reply = json.loads(body)
    except ValueError:
        raise NetError(f"appdetails for {appid} did not answer JSON")
    entry = reply.get(appid) if isinstance(reply, dict) else None
    if not isinstance(entry, dict):
        raise NetError(f"appdetails for {appid} answered without that id")
    if not entry.get("success"):
        return None, "appdetails has no store page for it here"
    data = entry.get("data")
    raw = data.get("header_image") if isinstance(data, dict) else None
    if not raw:
        return None, "appdetails gives no header_image"
    link = good_link(raw)
    if not link:
        return None, f"appdetails header_image is not https on a steamstatic.com host: {raw}"
    return link, ""


def check_legacy(client, appid, m, tally, dry):
    """HEAD the legacy link, and on a 404 look the picture up and store it."""
    status, _ = client.request(LEGACY.format(appid), "HEAD")
    if status == 200:
        tally["legacy ok"] += 1
        print(f"{appid}  legacy link works")
        return
    if status != 404:
        tally["other"] += 1
        print(f"{appid}  legacy link answered HTTP {status}, not a 404, left alone")
        return
    link, why = header_from_appdetails(client, appid)
    if not link:
        tally["not found"] += 1
        print(f"{appid}  legacy link 404, {why}")
        return
    tally["mapped"] += 1
    m[appid] = link
    print(f"{appid}  legacy link 404, mapped to {link}")
    if not dry:
        save_map(m)


def recheck(client, appid, m, tally, dry):
    """HEAD the stored link. Keep it on a 200, else drop it and check the id from the start."""
    status, _ = client.request(m[appid], "HEAD")
    if status == 200:
        tally["kept"] += 1
        print(f"{appid}  stored link works")
        return
    tally["dropped"] += 1
    print(f"{appid}  stored link answered HTTP {status}, dropped: {m[appid]}")
    del m[appid]
    if not dry:
        save_map(m)
    check_legacy(client, appid, m, tally, dry)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--only", help="comma-separated app ids, just those")
    ap.add_argument("--limit", type=int, help="stop after this many ids that needed the network")
    ap.add_argument("--recheck", action="store_true",
                    help="HEAD the stored links, drop those that no longer answer 200 and check them again")
    ap.add_argument("--dry-run", action="store_true", help="print what would change, write nothing")
    a = ap.parse_args()
    if a.limit is not None and a.limit < 1:
        ap.error("--limit must be 1 or more")

    appids = load_appids()
    m = load_map()
    # validate-db wants every key to be some row's steam_appid, so a row that went away or
    # changed its id takes its entry with it.
    gone = sorted((x for x in m if x not in appids), key=lambda x: (len(x), x))
    for x in gone:
        print(f"{x}  no db/games row has this steam_appid any more, entry dropped: {m.pop(x)}")
    if gone and not a.dry_run:
        save_map(m)
    if a.only:
        want = [x.strip() for x in a.only.split(",") if x.strip()]
        bad = [x for x in want if not x.isascii() or not x.isdigit()]
        if bad:
            ap.error(f"--only takes app ids (digits), not {', '.join(bad)}")
        unknown = [x for x in want if x not in appids]
        if unknown:
            ap.error(f"no db/games row has steam_appid {', '.join(unknown)}")
        pool = set(want)
    else:
        pool = appids

    if a.recheck:
        todo, step, skipped = [x for x in pool if x in m], recheck, len([x for x in pool if x not in m])
        skip_note = "not in the map"
    else:
        todo, step, skipped = [x for x in pool if x not in m], check_legacy, len([x for x in pool if x in m])
        skip_note = "already mapped"
    todo.sort(key=int, reverse=True)
    if a.limit is not None:
        todo = todo[:a.limit]
    print(f"{len(todo)} to check, {skipped} {skip_note}" + (", dry run" if a.dry_run else ""))

    tally = dict.fromkeys(["checked", "kept", "dropped", "legacy ok", "mapped", "not found",
                           "other", "errors"], 0)
    client, code = Client(), 0
    try:
        for appid in todo:
            tally["checked"] += 1
            try:
                step(client, appid, m, tally, a.dry_run)
            except NetError as e:
                tally["errors"] += 1
                print(f"{appid}  network error, skipped: {e}")
    except Stop as e:
        print(f"stopped: {e}", file=sys.stderr)
        code = 2
    except KeyboardInterrupt:
        print("stopped by Ctrl-C", file=sys.stderr)
        code = 130
    # Every change was saved as it happened, so this only guards against one that was not.
    if not a.dry_run and m != load_map():
        save_map(m)

    shown = ["checked"] + (["kept", "dropped"] if a.recheck else []) + ["legacy ok", "mapped", "not found"]
    shown += [k for k in ("other", "errors") if tally[k]]
    print(", ".join(f"{k} {tally[k]}" for k in shown) + f". The map has {len(m)} entries"
          + (" (dry run, nothing written)." if a.dry_run else "."))
    return code


if __name__ == "__main__":
    sys.exit(main())
