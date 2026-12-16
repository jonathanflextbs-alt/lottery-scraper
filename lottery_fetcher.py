"""
lottery_fetcher.py — polite, modular fetcher for official US state lottery
scratch-off data. Runs from GitHub Actions (US IP).

Per state it writes   data/{state}_lottery.json
and caches images in  images/{state}_{game_id}.<ext>   (downloaded once only).

Rules baked in:
  * descriptive User-Agent, time.sleep(RATE_LIMIT_S) before EVERY request
  * public JSON/XHR/HTML endpoints only. NO WAF/CAPTCHA bypass: if a site
    answers 403/429/challenge, that state is skipped, logged, and its previous
    JSON is left untouched.
  * a state that returns 0 games never overwrites good old data.

ADD A STATE: write `fetch_xx(session) -> list[dict]` returning games shaped like
`make_game(...)`, then register it in STATE_FETCHERS. MD is a working example.

Run:  python lottery_fetcher.py            # all states
      python lottery_fetcher.py MD         # chosen states
"""
import json
import os
import logging
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup

DATA_DIR = Path("data")
IMAGES_DIR = Path("images")
RATE_LIMIT_S = 5
TIMEOUT_S = 30
USER_AGENT = os.environ.get("LOTTERY_UA") or (
    "ScratchTicketGenieBot/1.0 (+https://scratchticketgenie.us; "
    "contact: YOUR_EMAIL_HERE) public-data-collector"
)
BLOCK_MARKERS = ("verify you are human", "verifying you are not a bot",
                 "request blocked", "access denied", "just a moment")

log = logging.getLogger("lottery")


# ───────────────────────── HTTP ─────────────────────────
class Blocked(Exception):
    """Site refused us (WAF / 403 / 429). We do NOT try to get around it."""


def new_session():
    s = requests.Session()
    s.headers.update({"User-Agent": USER_AGENT,
                      "Accept": "text/html,application/json;q=0.9,*/*;q=0.8"})
    return s


def polite_get(session, url, gap=None, **kw):
    time.sleep(RATE_LIMIT_S if gap is None else gap)
    r = session.get(url, timeout=TIMEOUT_S, **kw)
    if r.status_code in (403, 429, 503):
        raise Blocked(f"{r.status_code} from {url}")
    r.raise_for_status()
    head = r.text[:3000].lower() if "text" in r.headers.get("content-type", "") else ""
    if head and len(r.text) < 80000 and any(m in head for m in BLOCK_MARKERS):
        raise Blocked(f"bot-check page from {url}")
    return r


# ───────────────────────── Data shape / ROI ─────────────────────────
def to_money(s):
    """'$1,000' -> 1000.0 ; 'Free Ticket' / '' -> None"""
    m = re.search(r"\$\s*([\d,]+(?:\.\d+)?)", s or "")
    return float(m.group(1).replace(",", "")) if m else None


def to_int(s):
    m = re.search(r"\d[\d,]*", str(s or ""))
    return int(m.group(0).replace(",", "")) if m else None


def make_game(state, game_id, name, price, url, image_url,
              top_prize=None, overall_odds=None, prizes=None):
    """prizes: [{"prize": 1000.0, "start": 22, "remaining": 20}, ...]"""
    game = {"state": state, "game_id": str(game_id), "name": name,
            "price": price, "url": url, "image_url": image_url,
            "top_prize": top_prize, "overall_odds": overall_odds,
            "prizes": prizes or []}
    game.update(calc_roi(game))
    return game


def calc_roi(game):
    """
    ESTIMATE of the ticket's current return (not an official figure).
      total tickets   ≈ (sum of starting winners) × overall odds   [odds = 1 in X]
      tickets left    ≈ total × (remaining winners / starting winners)
      payout left     = Σ prize × remaining
      roi_remaining   = payout left / (tickets left × price)       (1.00 = break-even)
    Only valid if the prize table lists ALL winning tiers and odds are known;
    otherwise the fields come back None instead of a made-up number.
    """
    price, odds = game["price"], game["overall_odds"]
    rows = [p for p in game["prizes"]
            if p.get("prize") is not None and p.get("start") and p.get("remaining") is not None]
    if not (price and odds and rows):
        return {"roi_remaining": None, "roi_original": None, "roi_method": "insufficient data"}
    start_winners = sum(p["start"] for p in rows)
    left_winners = sum(p["remaining"] for p in rows)
    if start_winners <= 0:
        return {"roi_remaining": None, "roi_original": None, "roi_method": "insufficient data"}
    total_tickets = start_winners * odds
    tickets_left = total_tickets * (left_winners / start_winners)
    payout_left = sum(p["prize"] * p["remaining"] for p in rows)
    payout_orig = sum(p["prize"] * p["start"] for p in rows)
    return {
        "roi_remaining": round(payout_left / (tickets_left * price), 4) if tickets_left else None,
        "roi_original": round(payout_orig / (total_tickets * price), 4),
        "roi_method": "estimate: winners x overall odds",
    }


# ───────────────────────── Images (cached) ─────────────────────────
def cache_image(session, state, game_id, image_url, gap=None):
    """Download once. If images/{state}_{game_id}.* exists, no request is made.
    Returns the repo-relative path or None."""
    if not image_url:
        return None
    IMAGES_DIR.mkdir(exist_ok=True)
    stem = f"{state.lower()}_{re.sub(r'[^A-Za-z0-9_-]', '', str(game_id)) or 'x'}"
    existing = next(IMAGES_DIR.glob(f"{stem}.*"), None)
    if existing:
        return existing.as_posix()
    ext = (Path(image_url.split("?")[0]).suffix or ".jpg").lower()
    if ext not in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
        ext = ".jpg"
    dest = IMAGES_DIR / f"{stem}{ext}"
    try:
        r = polite_get(session, image_url, gap=gap)
        head = r.content[:12]
        magic = (head[:3] == b"\xff\xd8\xff" or head[:8] == b"\x89PNG\r\n\x1a\n" or head[:4] == b"GIF8"
                 or (head[:4] == b"RIFF" and head[8:12] == b"WEBP"))
        ctype = r.headers.get("content-type", "").lower()
        # accept by content-type OR by the file's own magic bytes (e.g. NJ serves .gif as octet-stream);
        # reject HTML error pages / bot-check bodies
        if not (magic or ctype.startswith("image/")) or head[:1] == b"<":
            log.warning("not an image: %s (content-type %s)", image_url, ctype or "?")
            return None
        if head[:4] == b"GIF8" and ext not in (".gif",):
            dest = IMAGES_DIR / f"{stem}.gif"
        elif head[:8] == b"\x89PNG\r\n\x1a\n" and ext != ".png":
            dest = IMAGES_DIR / f"{stem}.png"
        dest.write_bytes(r.content)
        return dest.as_posix()
    except Exception as e:
        log.warning("image failed %s: %s", image_url, e)
        return None


# ───────────────────────── State fetchers ─────────────────────────
def fetch_md(session):
    """MD — public WordPress AJAX endpoint the site's own page calls.
    Verified on a real dump: li.ticket#ticket_N, .name, .price, .gamenumber,
    .topprize, .probability, .art img, #prize_details_N table (Prize/Start/Remaining).
    One request returns all tickets. No per-game URL -> listing URL is used."""
    base = "https://www.mdlottery.com"
    listing = f"{base}/games/scratch-offs/"
    r = polite_get(session,
                   f"{base}/wp-admin/admin-ajax.php?action=jquery_shortcode&shortcode=scratch_offs",
                   headers={"Referer": f"{base}/scratch-offs/", "X-Requested-With": "XMLHttpRequest"})
    return parse_md(r.text, base, listing)


def parse_md(html, base, listing):
    soup = BeautifulSoup(html, "html.parser")
    games = []
    for li in soup.select("li.ticket"):
        txt = lambda sel: (li.select_one(sel).get_text(" ", strip=True)
                           if li.select_one(sel) else None)
        gid = (re.search(r"\d+", txt(".gamenumber") or "") or
               re.search(r"\d+", li.get("id", "")))
        name = txt(".name")
        if not (gid and name):
            log.warning("MD: skipped a ticket (no id/name)")
            continue
        gid = gid.group(0)
        img = li.select_one(".art img")
        image_url = img.get("src") if img else None
        prizes = []
        for row in li.select(f"#prize_details_{gid} table tbody tr"):
            c = [td.get_text(" ", strip=True) for td in row.find_all("td")]
            if len(c) >= 3:
                prizes.append({"prize": to_money(c[0]), "start": to_int(c[1]),
                               "remaining": to_int(c[2])})
        odds = re.search(r"[\d.]+", txt(".probability") or "")
        games.append(make_game("MD", gid, name, to_money(txt(".price")), listing, image_url,
                               top_prize=to_money(txt(".topprize")),
                               overall_odds=float(odds.group(0)) if odds else None,
                               prizes=prizes))
    return games


# Plug more states in here (public JSON/XHR/HTML only):
STATE_FETCHERS = {
    "MD": fetch_md,
    # "TX": fetch_tx,
}


# ───────────────────────── Runner ─────────────────────────
def run_state(session, state):
    games = STATE_FETCHERS[state](session)
    if not games:
        raise RuntimeError("0 games parsed — keeping previous data")
    for g in games:
        g["image_path"] = cache_image(session, state, g["game_id"], g["image_url"])
    out = DATA_DIR / f"{state.lower()}_lottery.json"
    DATA_DIR.mkdir(exist_ok=True)
    out.write_text(json.dumps({
        "state": state,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "count": len(games),
        "games": games,
    }, indent=2, ensure_ascii=False), encoding="utf-8")
    return len(games)


def main(argv):
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    wanted = [a.upper() for a in argv] or sorted(STATE_FETCHERS)
    session = new_session()
    failed = []
    for st in wanted:
        if st not in STATE_FETCHERS:
            log.error("%s: no fetcher registered", st)
            failed.append(st)
            continue
        try:
            n = run_state(session, st)
            log.info("%s: saved %d games", st, n)
        except Blocked as e:
            log.error("%s: BLOCKED (skipped, old data kept) — %s", st, e)
            failed.append(st)
        except Exception as e:
            log.error("%s: failed (old data kept) — %s: %s", st, type(e).__name__, e)
            failed.append(st)
    # exit 1 only if EVERYTHING failed, so one bad state doesn't stop the commit
    return 1 if failed and len(failed) == len(wanted) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
