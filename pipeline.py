"""
pipeline.py — orchestrator for ALL states.  Politeness first, no bypassing.

    python pipeline.py probe [MD TX ...]     # which states does THIS machine/runner reach?
    python pipeline.py run   [MD TX ...]     # CI run: tier A + tier B (skips WAF states)
    python pipeline.py run --include-waf     # also try MA/MO/OH/OK from CI (usually blocked)
    python pipeline.py local MA MO           # YOUR PC (US VPN): visible browser, you tick the
                                             #   bot-check by hand, then data is merged
    python pipeline.py merge [MA ...]        # only convert existing output/mapping/*.json

Tiers
  A  open endpoint (requests, no browser)           -> lottery_fetcher.STATE_FETCHERS  (MD today)
  B  normal site, headless Playwright, real clicks  -> state_mapping_scraper.py (LOTTERY_CI=1)
  C  WAF states (MA MO OH OK): never auto-attempted in CI; use `local` with a human.

Safety rails
  * a state that is blocked / empty / crashed keeps its previous data/{state}_lottery.json
  * a new result with < 50 % of the old game count is rejected (probably a broken parse)
  * images are downloaded once (images/{state}_{id}.*) and capped per run (MAX_NEW_IMAGES)
Every state's outcome goes to data/status.json (+ the Actions job summary).
"""
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

import lottery_fetcher as lf

DATA_DIR = lf.DATA_DIR
MAPPING_DIR = Path("output/mapping")
STATUS_FILE = DATA_DIR / "status.json"
PROBE_FILE = DATA_DIR / "probe_report.json"

MAX_NEW_IMAGES = int(os.environ.get("MAX_NEW_IMAGES", "400"))   # per run; backlog fills over days
DUAL_IMAGE_STATES = set(os.environ.get("DUAL_IMAGE_STATES", "CA").upper().split())   # states whose LISTING image is cached too
MIN_KEEP_RATIO = float(os.environ.get("MIN_KEEP_RATIO", "0.5"))   # a new result below this share of the old count is rejected (old data kept)
IMAGE_GAP_S = float(os.environ.get("IMAGE_GAP_S", "2"))         # static CDN images; pages stay at 5 s
STATE_TIMEOUT_S = int(os.environ.get("STATE_TIMEOUT_S", str(25 * 60)))

# States skipped in CI because probe + real-browser re-check both got HTTP 403 from the runner
# (Dec 2026): AR AZ IL MS. They are Tier C -> run from your PC with `pipeline.py local AR AZ IL MS`.
# Override from the workflow env, e.g. WAF_STATES="" to try them anyway.
WAF_STATES = set(os.environ.get("WAF_STATES", "AR AZ IL MS").upper().split())

# Listing page per state (used by `probe`, and to tell "direct game link" from "listing link").
STATE_URLS = {
    "PA": "https://www.palottery.pa.gov/scratch-offs",   # landing page not yet confirmed — override with PA_URL
    "AZ": "https://www.arizonalottery.com/scratchers/",
    "IA": "https://ialottery.com/Pages/Games-Scratch/ScratchGamesListing.aspx",
    "NE": "https://nelottery.com/scratch",
    "MI": "https://michiganlottery.com/instant-games",
    "NC": "https://nclottery.com/scratch-off",
    "SC": "https://www.sceducationlottery.com/Games/InstantGames",
    "TX": "https://www.texaslottery.com/export/sites/lottery/Games/Scratch_Offs/index.html",
    "IL": "https://www.illinoislottery.com/games-hub/instant-tickets",
    "LA": "https://louisianalottery.com/scratch-offs/",
    "MN": "https://www.mnlottery.com/games/scratch/",
    "IN": "https://hoosierlottery.com/games/scratch-off/",
    "CO": "https://www.coloradolottery.com/en/games/scratch/",
    "NM": "https://www.nmlottery.com/games/scratchers/",
    "ID": "https://www.idaholottery.com/games/Scratch",
    "AR": "https://www.myarkansaslottery.com/games/instant?amount=All",
    "CA": "https://www.calottery.com/en/scratchers",
    "VA": "https://www.valottery.com/scratcher-search",
    "OH": "https://www.ohiolottery.com/games/scratch-offs",
    "WA": "https://walottery.com/Scratch/Explorer.aspx",
    "GA": "https://www.galottery.com/en-us/games/scratchers/active-games.html",
    "NJ": "https://www.njlottery.com/en-us/scratch-offs.html",
    "NH": "https://www.nhlottery.com/game-collection/in-store",
    "WV": "https://wvlottery.com/games/scratch-offs",
    "RI": "https://www.rilot.com/en-us/instantgames.html",
    "DE": "https://www.delottery.com/Instant-Games",
    "SD": "https://lottery.sd.gov/scratch-games/",
    "KS": "https://playonkansas.com/games/scratch-and-pull-tabs",
    "FL": "https://floridalottery.com/games/scratch-offs",
    "CT": "https://ctlottery.com/games/scratch-games",
    "NY": "https://nylottery.ny.gov/scratch-off-games",
    "MS": "https://www.mslottery.com/gamestatus/active/",
    "OK": "https://www.lottery.ok.gov/scratchers",
    "DC": "https://dclottery.com/dc-scratchers?field_last_date_to_claim_value=1",   # 1 = Active only
    "MO": "https://www.molottery.com/scratchers-list.do",
    "MD": "https://www.mdlottery.com/games/scratch-offs/",
    "KY": "https://www.kylottery.com/apps/scratch_offs/available_games.html",
    "MA": "https://www.masslottery.com/games?lobby=scratch",
}


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


# ───────────────────────── PROBE ─────────────────────────
def probe_browser(url):
    """Open the page once in a normal headless browser (same honest User-Agent, no stealth).
    Some sites refuse bare `requests` (403/404) but serve a real browser. Returns
    'PASS' / 'BLOCKED <status>' / 'ERROR ...'. Never tries to get around a refusal."""
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            b = pw.chromium.launch(headless=True, args=["--no-sandbox"])
            pg = b.new_context(user_agent=lf.USER_AGENT, locale="en-US").new_page()
            time.sleep(lf.RATE_LIMIT_S)
            resp = pg.goto(url, wait_until="domcontentloaded", timeout=45000)
            status = resp.status if resp else 0
            html = pg.content().lower()
            b.close()
        if status in (403, 429, 503) or (len(html) < 80000 and any(m in html for m in lf.BLOCK_MARKERS)):
            return f"BLOCKED {status}"
        return "PASS" if status == 200 else f"ERROR {status}"
    except Exception as e:
        return f"ERROR {type(e).__name__}"
def probe(states):
    """One polite GET per state listing page. Tells us PASS / BLOCKED / ERROR from THIS ip.
    (It tests access only — not whether our parser still matches the page.)"""
    s = lf.new_session()
    rows = []
    for st in states:
        url = STATE_URLS[st]
        row = {"state": st, "url": url, "checked_at": now()}
        time.sleep(lf.RATE_LIMIT_S)
        try:
            r = s.get(url, timeout=lf.TIMEOUT_S)
            body = r.text[:4000].lower()
            if r.status_code in (403, 429, 503):
                row.update(result="BLOCKED", http=r.status_code)
            elif len(r.text) < 80000 and any(m in body for m in lf.BLOCK_MARKERS):
                row.update(result="BLOCKED", http=r.status_code, note="bot-check page")
            elif r.status_code == 200:
                row.update(result="PASS", http=200, bytes=len(r.content))
            else:
                row.update(result="ERROR", http=r.status_code)
        except Exception as e:
            row.update(result="ERROR", note=f"{type(e).__name__}: {str(e)[:120]}")
        print(f"  {st}: {row['result']} {row.get('http', '')} {row.get('note', '')}")
        rows.append(row)
    for r in rows:                                   # second opinion for non-PASS states
        if r["result"] != "PASS":
            r["browser"] = probe_browser(r["url"])
            print(f"  {r['state']}: real-browser check -> {r['browser']}")
    DATA_DIR.mkdir(exist_ok=True)
    PROBE_FILE.write_text(json.dumps(rows, indent=2), encoding="utf-8")
    write_summary("Probe (can this runner reach the state site?)",
                  ["State", "Result", "HTTP", "Browser re-check", "Note"],
                  [[r["state"], r["result"], r.get("http", ""), r.get("browser", ""), r.get("note", "")]
                   for r in rows])
    return rows


# ───────────────────────── NORMALISE ─────────────────────────
def parse_odds(v):
    if isinstance(v, (int, float)):
        return float(v)
    m = re.search(r"(\d[\d,]*\.?\d*)\s*$", str(v or "").replace("1 in", "").replace("1:", "").strip())
    try:
        return float(m.group(1).replace(",", "")) if m else None
    except ValueError:
        return None


def money(v):
    if isinstance(v, (int, float)):
        return float(v)
    return lf.to_money(str(v or ""))


def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")[:60]


def normalise(state, e, listing_url):
    """Mapping-scraper entry (strings, varying keys) -> one clean game dict."""
    gid = (e.get("game_number") or "").strip() if isinstance(e.get("game_number"), str) else e.get("game_number")
    gid = str(gid) if gid else slug(e.get("name") or e.get("url") or "unknown")
    prizes = []
    for p in e.get("prizes") or []:
        start = lf.to_int(p.get("start", p.get("total")))
        rem = lf.to_int(p.get("remaining", p.get("unclaimed")))
        prizes.append({"prize": money(p.get("prize")), "prize_text": p.get("prize"),
                       "start": start, "remaining": rem})
    url = e.get("url")
    g = {
        "state": state, "game_id": gid, "name": e.get("name"),
        "price": money(e.get("price")), "url": url,
        "link_type": "game" if url and url.rstrip("/") != listing_url.rstrip("/") else "listing",
        "image_url": e.get("image_url"),
        "top_prize": money(e.get("top_prize")),
        "top_prize_remaining": lf.to_int(e.get("top_prize_remaining")),
        "overall_odds": parse_odds(e.get("overall_odds")),
        "launch_date": e.get("launch_date"),
        "prizes": prizes,
    }
    if e.get("note"):
        g["note"] = e["note"]
    if e.get("listing_image_url"):
        g["listing_image_url"] = e["listing_image_url"]      # image_url came from the detail page
    for k in ("instructions", "status", "prizes_updated", "heading_number", "tickets_printed", "upc",
              "last_day_to_redeem", "rules_url", "top_prize_odds", "tags"):
        if e.get(k):
            g[k] = e[k]
    # keys that make joining with LottoEdge data trivial (same rules as merge_state_urls.py)
    digits = re.sub(r"\D", "", gid).lstrip("0")
    g["name_norm"] = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", " ", re.sub(r"[$,]", "", str(g["name"] or "").lower()))).strip()
    g["merge_key"] = f"{state}:{digits}" if digits else f"{state}:{g['name_norm']}"
    g.update(lf.calc_roi(g))
    return g


# ───────────────────────── RUN ONE STATE ─────────────────────────
def run_tier_a(session, st):
    games = lf.STATE_FETCHERS[st](session)
    for g in games:
        g["link_type"] = "listing"          # MD exposes no per-game URL (JS lightbox)
    return games


def run_tier_b(st, ci=True):
    """Run the mapping scraper for one state in its own process (crash isolation)."""
    out = MAPPING_DIR / f"{st.lower()}_mapping.json"
    if out.exists():
        out.unlink()
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"                      # Windows consoles: emoji in log lines must not crash
    env["PYTHONIOENCODING"] = "utf-8"
    if ci:
        env["LOTTERY_CI"] = "1"
    cmd = [sys.executable, "state_mapping_scraper.py", st]
    try:
        subprocess.run(cmd, env=env, timeout=STATE_TIMEOUT_S, check=False,
                       stdout=None if not ci else sys.stdout, stderr=subprocess.STDOUT)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"timed out after {STATE_TIMEOUT_S}s")
    return convert_mapping(st)


def convert_mapping(st):
    raw = load_json(MAPPING_DIR / f"{st.lower()}_mapping.json", [])
    if not raw:
        dbg = load_json(MAPPING_DIR / f"{st.lower()}_debug.json", [])
        why = "; ".join(sorted({d.get("reason", "")[:90] for d in dbg}))[:240]
        raise RuntimeError(f"0 games ({why or 'no debug info'})")
    seen, games = set(), []
    for e in raw:
        g = normalise(st, e, STATE_URLS[st])
        if g["game_id"] in seen:
            continue
        seen.add(g["game_id"])
        games.append(g)
    return games


def save_state(st, games, tier, session, image_budget):
    out = DATA_DIR / f"{st.lower()}_lottery.json"
    old = load_json(out, {})
    old_n = old.get("count", 0)
    if old_n and len(games) < MIN_KEEP_RATIO * old_n:
        raise RuntimeError(f"new result has {len(games)} games vs {old_n} before — rejected, kept old")
    for g in games:
        stem = f"{st.lower()}_{re.sub(r'[^A-Za-z0-9_-]', '', g['game_id'])}"
        existed = next(lf.IMAGES_DIR.glob(f"{stem}.*"), None) if lf.IMAGES_DIR.exists() else None
        if existed or image_budget[0] > 0:
            g["image_path"] = lf.cache_image(session, st, g["game_id"], g["image_url"], gap=IMAGE_GAP_S)
            if g["image_path"] and not existed:
                image_budget[0] -= 1
        else:
            g["image_path"] = None      # cap reached — picked up on a later run
        lst = g.get("listing_image_url")
        if st in DUAL_IMAGE_STATES and lst and lst != g.get("image_url"):      # BOTH images: listing + detail
            lstem = f"{stem}_listing"
            lex = next(lf.IMAGES_DIR.glob(f"{lstem}.*"), None) if lf.IMAGES_DIR.exists() else None
            if lex or image_budget[0] > 0:
                g["listing_image_path"] = lf.cache_image(session, st, f"{g['game_id']}_listing", lst, gap=IMAGE_GAP_S)
                if g["listing_image_path"] and not lex:
                    image_budget[0] -= 1
    DATA_DIR.mkdir(exist_ok=True)
    out.write_text(json.dumps({
        "state": st, "tier": tier, "updated_at": now(), "count": len(games),
        "direct_game_links": sum(1 for g in games if g["link_type"] == "game"),
        "games": games}, indent=2, ensure_ascii=False), encoding="utf-8")
    return len(games)


# ───────────────────────── MAIN ─────────────────────────
def write_summary(title, header, rows):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    md = f"### {title}\n\n| " + " | ".join(header) + " |\n|" + "---|" * len(header) + "\n"
    md += "\n".join("| " + " | ".join(str(c) for c in r) + " |" for r in rows) + "\n"
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(md + "\n")


def main(argv):
    if not argv or argv[0] not in ("probe", "run", "local", "merge"):
        print(__doc__)
        return 2
    cmd, rest = argv[0], argv[1:]
    include_waf = "--include-waf" in rest
    codes = [a.upper() for a in rest if not a.startswith("--")] or sorted(STATE_URLS)
    bad = [c for c in codes if c not in STATE_URLS]
    if bad:
        print(f"unknown state(s): {bad}")
        return 2

    if cmd == "probe":
        rows = probe(codes)
        return 0 if any(r["result"] == "PASS" for r in rows) else 1

    session = lf.new_session()
    status = load_json(STATUS_FILE, {})
    image_budget = [MAX_NEW_IMAGES]
    ok = 0
    table = []
    for st in codes:
        t0 = time.time()
        print(f"\n{'─' * 50}\n {st}\n{'─' * 50}")
        entry = {"checked_at": now()}
        try:
            if cmd == "run" and st in WAF_STATES and not include_waf and st not in lf.STATE_FETCHERS:
                entry.update(status="skipped", tier="C",
                             note="WAF state — use `pipeline.py local` from your PC; old data kept")
            else:
                if st in lf.STATE_FETCHERS and cmd != "local":
                    games, tier = run_tier_a(session, st), "A"
                elif cmd == "merge":
                    games, tier = convert_mapping(st), "merge"
                else:
                    games, tier = run_tier_b(st, ci=(cmd == "run")), ("C-local" if cmd == "local" else "B")
                if not games:
                    raise RuntimeError("0 games")
                n = save_state(st, games, tier, session, image_budget)
                entry.update(status="ok", tier=tier, count=n, last_success=now(),
                             direct_links=sum(1 for g in games if g["link_type"] == "game"))
                ok += 1
        except lf.Blocked as e:
            entry.update(status="blocked", note=str(e)[:200])
        except Exception as e:
            entry.update(status="error", note=f"{type(e).__name__}: {str(e)[:200]}")
        prev = status.get(st, {})
        if entry["status"] != "ok" and prev.get("last_success"):
            entry["last_success"] = prev["last_success"]
            entry["count"] = prev.get("count")
        status[st] = entry
        print(f"  → {st}: {entry['status']} {entry.get('count', '')} {entry.get('note', '')} "
              f"({time.time() - t0:.0f}s)")
        table.append([st, entry["status"], entry.get("tier", ""), entry.get("count", ""),
                      entry.get("direct_links", ""), entry.get("note", "")])
        DATA_DIR.mkdir(exist_ok=True)
        STATUS_FILE.write_text(json.dumps(status, indent=2), encoding="utf-8")   # survive a timeout

    write_summary("Scrape results", ["State", "Status", "Tier", "Games", "Direct links", "Note"], table)
    print(f"\n{ok}/{len(codes)} states updated")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
