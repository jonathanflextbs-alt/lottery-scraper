"""
state_mapping_scraper.py
──────────────────────────
ONE file for ALL states. Adding a new state = adding a config block,
NOT writing a new file. This is the whole point — don't duplicate
browser setup / install logic 34 times.

Two state "modes":
  STATIC  → plain requests/playwright fetch, no scroll/wait needed,
            whole game list is in the raw HTML (Texas, Pennsylvania,
            Arizona, Illinois confirmed this way).
  JS      → page renders game list via JS/AJAX after load, needs
            Selenium/Playwright with scroll + wait (Georgia, New York,
            Florida, Massachusetts, New Jersey, Kentucky confirmed
            this way — configs pending your HTML dump for these).

Some states have a structure so different they need a custom parser
function instead of a generic CSS-selector config. Those go in
CUSTOM_PARSERS.

DEBUGGING: every failure — a page that wouldn't fetch, a card that
matched the selector but had no usable name, a detail page missing
its game_number — is logged with WHAT failed, WHERE (which URL), and
WHY. Nothing fails silently. Two files are written per state:
    output/mapping/<code>_mapping.json   — successful entries
    output/mapping/<code>_debug.json     — every issue encountered,
                                            with url + reason + stage

Run:
    python state_mapping_scraper.py            # all configured states
    python state_mapping_scraper.py TX PA GA   # specific states
    python state_mapping_scraper.py MA --details
        # --details: also open EVERY game's detail page where the listing alone
        # has no prize tables (MA). DC/MD/KY/MO already carry price / top prize /
        # odds / dates / prize tables straight from their listings.
    MA / MO / OH may show a Cloudflare "verify you are human" page: solve it in
    the browser window that opens — the run continues by itself (cookie is
    kept in ./browser_profile).
"""
import re, json, sys, time, traceback
from pathlib import Path
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout

OUTPUT_DIR  = Path("output")
MAPPING_DIR = OUTPUT_DIR / "mapping"
MAPPING_DIR.mkdir(parents=True, exist_ok=True)

_playwright = None
_browser = None
_page = None


# ══════════════════════════════════════════════════════════════════
# DEBUG LOG — every skip/failure gets recorded with enough context to
# find and fix it, instead of just vanishing from the output count.
# ══════════════════════════════════════════════════════════════════
_debug_log = []


def log_issue(code, stage, reason, url=None, context=None):
    """Record a scraping issue. Always include `code` (state) and
    `stage` (which step: listing_fetch, card_parse, detail_fetch,
    number_extract, etc) so a debug file read cold still tells you
    where to look."""
    entry = {"state": code, "stage": stage, "reason": reason}
    if url:
        entry["url"] = url
    if context:
        entry["context"] = context
    _debug_log.append(entry)
    print(f"    ⚠️  [{code}/{stage}] {reason}" + (f" — {url}" if url else ""))


def save_debug_log(code):
    entries = [e for e in _debug_log if e["state"] == code]
    if not entries:
        return
    out = MAPPING_DIR / f"{code.lower()}_debug.json"
    out.write_text(json.dumps(entries, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"  [{code}] 🐛 {len(entries)} issue(s) logged → {out.name}")


def clear_debug_log(code):
    global _debug_log
    _debug_log = [e for e in _debug_log if e["state"] != code]


# ══════════════════════════════════════════════════════════════════
# BROWSER
# ══════════════════════════════════════════════════════════════════
# ══════════════════════════════════════════════════════════════════
# RUN OPTIONS + BOT-CHECK HANDLING + IMAGE HELPERS
# ══════════════════════════════════════════════════════════════════
try:
    import requests          # only used by MD's AJAX endpoint; the browser path covers its absence
except ImportError:
    requests = None

import os
CI_MODE = os.environ.get("LOTTERY_CI") == "1"   # GitHub Actions: headless, descriptive UA, NO stealth,
                                                # NO waiting on bot-checks (a blocked state is skipped)
CI_USER_AGENT = os.environ.get("LOTTERY_UA", "ScratchTicketGenieBot/1.0 (+contact: YOUR_EMAIL_HERE) public-data-collector")
NAV_GAP_S = 5.0                                 # CI: minimum seconds between page loads
_last_nav = 0.0
DETAILS = False              # set by --details: also open every game's detail page where the
                             # listing alone doesn't carry prize tables (currently MA)
STEALTH_STATES = {"MA", "MO", "OH"}   # states that served a Cloudflare/WAF check to plain fetches
PROFILE_DIR = Path("browser_profile")  # persistent Chrome profile → a solved check survives re-runs

# Hides the obvious automation flag so the bot-check page appears and can be solved BY HAND.
STEALTH_JS = """
    Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
    Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
    Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] });
    window.chrome = { runtime: {} };
"""

_CHALLENGE_TITLE = ("just a moment", "attention required", "security verification",
                    "access denied", "403")
_CHALLENGE_BODY = ("verifying you are not a bot", "verify you are human", "unable to access",
                   "request blocked", "performing security verification")


def _looks_blocked():
    try:
        title = (_page.title() or "").lower()
        html = (_page.content() or "").lower()
    except Exception:
        return False
    if any(t in title for t in _CHALLENGE_TITLE):
        return True
    # real pages are far bigger than a challenge interstitial — avoids false positives
    return len(html) < 80000 and any(m in html for m in _CHALLENGE_BODY)


def pause_if_challenge(code, url=None, wait_s=180):
    """Checks whether the live page is a Cloudflare/WAF bot-check. If so, tells
    the user to solve it in the open browser window and keeps polling (no
    ENTER needed) until it clears or `wait_s` runs out.
    Returns "clear" (nothing to do), "solved" (the caller should re-fetch the
    real page, now that the cookie exists) or "blocked" (gave up — the page is
    saved to output/mapping/<code>_blocked.html and logged)."""
    if not _looks_blocked():
        return "clear"
    if CI_MODE:
        wait_s = 0   # CI has no human to tick the box — give up at once, state gets skipped
    print(f"    🛑 [{code}] bot-check page — solve it in the open browser window "
          f"(tick 'Verify you are human'). Continuing automatically, waiting up to {wait_s}s...")
    waited = 0
    while waited < wait_s:
        time.sleep(3)
        waited += 3
        if not _looks_blocked():
            time.sleep(2)
            print(f"    ✅ [{code}] verification passed")
            return "solved"
    try:
        (MAPPING_DIR / f"{code.lower()}_blocked.html").write_text(_page.content(),
                                                                   encoding="utf-8")
    except Exception:
        pass
    log_issue(code, "listing_fetch", f"still on a bot-check page after {wait_s}s — page saved "
              f"to {code.lower()}_blocked.html (try a VPN / fresh browser_profile)", url=url)
    return "blocked"


def abs_url(v, base):
    if not v:
        return None
    if v.startswith("http"):
        return v
    if v.startswith("//"):
        return "https:" + v
    return normalize_url(v, base)


_PLACEHOLDER_IMG = re.compile(
    r"(^data:)|((blank|spacer|placeholder|pixel|transparent|loading|lazy|1x1|grey|gray)"
    r"[^/]*\.(gif|png|jpe?g|svg|webp)(\?|$))", re.I)


def img_of(el, base):
    """Best ticket-image URL inside `el` (or `el` itself if it is an <img>).
    Lazy-load aware: data-src / data-lazy-src / data-original are tried BEFORE src (src is often a
    blank placeholder), then src, then the first srcset entry. Placeholders (data: URIs, blank.gif,
    spacer, 1x1, loading...) are skipped. Returns None (never raises) if nothing usable."""
    try:
        if el is None:
            return None
        img = el if getattr(el, "name", None) == "img" else el.find("img")
        if not img:
            return None
        for attr in ("data-src", "data-lazy-src", "data-original", "data-lazy", "src"):
            v = img.get(attr)
            if v and not _PLACEHOLDER_IMG.search(v.strip()):
                return abs_url(v.strip(), base)
        ss = img.get("data-srcset") or img.get("srcset")
        if ss:
            first = ss.split(",")[0].strip().split(" ")[0]
            if first and not _PLACEHOLDER_IMG.search(first):
                return abs_url(first, base)
    except Exception:
        pass
    return None


def init_browser(stealth=False):
    """stealth=True (when MA/MO/OH are requested): persistent Chrome profile
    (./browser_profile) + the STEALTH_JS init script, so a Cloudflare check
    solved by hand once is remembered. Falls back to the normal browser."""
    global _playwright, _browser, _page
    try:
        _playwright = sync_playwright().start()
    except Exception as e:
        print(f"❌ Could not start Playwright: {e}")
        raise
    if CI_MODE:
        _browser = _playwright.chromium.launch(headless=True, args=["--no-sandbox"])
        context = _browser.new_context(user_agent=CI_USER_AGENT, locale="en-US",
                                       viewport={"width": 1366, "height": 900})
        _page = context.new_page()
        _page.set_default_timeout(45000)
        print("🌐 Browser initialized (CI: headless, descriptive User-Agent, no stealth)")
        return
    if stealth:
        try:
            PROFILE_DIR.mkdir(exist_ok=True)
            kwargs = dict(
                user_data_dir=str(PROFILE_DIR), headless=False,
                viewport={"width": 1920, "height": 1080}, locale="en-US",
                user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"),
                args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
            )
            try:
                ctx = _playwright.chromium.launch_persistent_context(channel="chrome", **kwargs)
            except Exception:
                ctx = _playwright.chromium.launch_persistent_context(**kwargs)
            ctx.add_init_script(STEALTH_JS)
            _browser = ctx
            _page = ctx.pages[0] if ctx.pages else ctx.new_page()
            _page.set_default_timeout(45000)
            print("🌐 Browser initialized (persistent profile — for MA/MO/OH bot checks)")
            return
        except Exception as e:
            print(f"⚠️  Persistent/stealth launch failed ({type(e).__name__}: {e}) — "
                  f"using the normal browser")
    _browser = None
    for opts in (dict(headless=False, channel="chrome"),    # installed Chrome, visible
                 dict(headless=False),                       # bundled Chromium, visible (human can tick a check)
                 dict(headless=True)):                       # last resort (servers without a display)
        try:
            _browser = _playwright.chromium.launch(**opts)
            break
        except Exception:
            continue
    if _browser is None:
        print("❌ Could not launch any browser")
        raise RuntimeError("no browser could be launched (run: py -m playwright install chromium)")
    try:
        context = _browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            )
        )
        _page = context.new_page()
        _page.set_default_timeout(45000)
    except Exception as e:
        print(f"❌ Could not create browser context/page: {e}")
        raise
    print("🌐 Browser initialized")


def close_browser():
    global _playwright, _browser
    try:
        if _browser:
            _browser.close()
    except Exception as e:
        print(f"⚠️  Error closing browser: {e}")
    try:
        if _playwright:
            _playwright.stop()
    except Exception as e:
        print(f"⚠️  Error stopping playwright: {e}")


def fetch(url, js_mode=False, retries=3, code=None, stage="fetch"):
    """js_mode=True → scroll to trigger lazy-load before grabbing HTML.
    Every failure is logged via log_issue (if `code` given) so a caller
    that just gets None back still has a record of why."""
    global _page, _last_nav
    last_error = None
    for attempt in range(retries):
        try:
            if CI_MODE:   # polite: >= NAV_GAP_S seconds between page navigations
                wait = NAV_GAP_S - (time.time() - _last_nav)
                if wait > 0:
                    time.sleep(wait)
            resp = _page.goto(url, wait_until="domcontentloaded", timeout=30000)
            _last_nav = time.time()
            if CI_MODE and resp is not None and resp.status in (403, 429, 503):
                # refused — do NOT retry or work around it; the state gets skipped
                if code:
                    log_issue(code, stage, f"HTTP {resp.status} — site refused this runner "
                              f"(skipped, not bypassed)", url=url)
                return None
            if CI_MODE and _looks_blocked():
                if code:
                    log_issue(code, stage, "bot-check page — skipped, not bypassed", url=url)
                return None
            if js_mode:
                for pct in [25, 50, 75, 100]:
                    try:
                        _page.evaluate(f"window.scrollTo(0, document.body.scrollHeight*{pct/100})")
                    except Exception:
                        pass  # scroll failing shouldn't abort the whole fetch
                    time.sleep(1)
                time.sleep(2)
            return _page.content()
        except PlaywrightTimeout:
            last_error = f"timeout (attempt {attempt+1}/{retries})"
            if attempt < retries - 1:
                time.sleep(2)
        except Exception as e:
            last_error = f"{type(e).__name__}: {e} (attempt {attempt+1}/{retries})"
            if attempt < retries - 1:
                time.sleep(2)

    if code:
        log_issue(code, stage, f"fetch failed after {retries} attempts — {last_error}", url=url)
    else:
        print(f"   ❌ Fetch failed: {url} — {last_error}")
    return None


def scroll_until_stable(code, count_fn, max_scrolls=20, stable_after=3, wait_ms=1200):
    """For listings that lazy-load on scroll and need more than the default
    4-step scroll in fetch() (e.g. CA loads its full ~50+ game list this
    way). Scrolls the shared _page, calling count_fn() after each scroll
    to check progress, and stops once count_fn() stops increasing for
    `stable_after` scrolls in a row. Returns the final page HTML."""
    global _page
    last_count = 0
    no_change = 0
    for i in range(max_scrolls):
        try:
            _page.mouse.wheel(0, 4000)
        except Exception as e:
            log_issue(code, "listing_fetch", f"scroll failed on iteration {i}: {e}")
            break
        time.sleep(wait_ms / 1000)
        try:
            current = count_fn()
        except Exception:
            current = last_count
        if current > last_count:
            last_count = current
            no_change = 0
        else:
            no_change += 1
            if no_change >= stable_after:
                break
    try:
        _page.evaluate("window.scrollTo(0, 0)")
    except Exception:
        pass
    time.sleep(1)
    try:
        return _page.content()
    except Exception as e:
        log_issue(code, "listing_fetch", f"couldn't read page_source after scrolling: {e}")
        return None


def scroll_full_cycles(code, count_fn, max_cycles=4, stable_after=2, cycle_wait_s=4,
                        step_wait_s=0.6):
    """For grids that don't respond to one continuous scroll-down (e.g.
    Isotope.js masonry on GA) but DO load more when the page is scrolled
    from the TOP down to the bottom again, repeated, with a real pause
    between cycles — confirmed live by the user (one continuous scroll
    only loaded ~18 at a time; repeated top→bottom passes with waits
    got the rest). Each cycle: jump to top, then scroll down in several
    steps to the bottom, then wait `cycle_wait_s` seconds before the
    next cycle. Stops once count_fn() hasn't grown for `stable_after`
    consecutive cycles. Returns the final page HTML."""
    global _page
    last_count = 0
    no_change = 0
    for cycle in range(max_cycles):
        try:
            _page.evaluate("window.scrollTo(0, 0)")
        except Exception as e:
            log_issue(code, "listing_fetch", f"scroll-to-top failed on cycle {cycle}: {e}")
            break
        time.sleep(0.5)
        try:
            height = _page.evaluate("document.body.scrollHeight")
        except Exception:
            height = 20000
        steps = 10
        for s in range(1, steps + 1):
            try:
                _page.evaluate(f"window.scrollTo(0, {height} * {s / steps})")
            except Exception:
                pass
            time.sleep(step_wait_s)
        time.sleep(cycle_wait_s)  # real pause at the bottom for lazy content to load

        try:
            current = count_fn()
        except Exception:
            current = last_count
        print(f"    cycle {cycle + 1}/{max_cycles}: {current} items")
        if current > last_count:
            last_count = current
            no_change = 0
        else:
            no_change += 1
            if no_change >= stable_after:
                break

    try:
        _page.evaluate("window.scrollTo(0, 0)")
    except Exception:
        pass
    time.sleep(1)
    try:
        return _page.content()
    except Exception as e:
        log_issue(code, "listing_fetch", f"couldn't read page_source after scrolling: {e}")
        return None


def click_load_more(code, count_fn, button_texts, button_selectors=(), max_clicks=20,
                    wait_s=2.5, settle_s=1.5):
    """Shared click-loop for AJAX "Load more" lists where each click APPENDS
    cards to the same page (DC, MD — same idea as the hand-written loops in
    scrape_florida()/scrape_connecticut(), which are left untouched since they
    already work).

    Finds the button by CSS selectors first (button_selectors), then by
    accessible role+name (button/link) matching any of button_texts
    (case-insensitive substring). After each click it calls count_fn() (number
    of cards currently in the DOM) and stops when the count hasn't grown for 2
    consecutive clicks, when the button disappears/is disabled, or at
    max_clicks. Every abnormal stop is logged via log_issue(). The caller must
    re-parse the full page afterwards (_page.content()). Returns clicks done."""
    global _page

    def find_button():
        for sel in button_selectors:
            try:
                loc = _page.locator(sel).first
                if loc.count() > 0 and loc.is_visible():
                    return loc
            except Exception:
                continue
        for text in button_texts:
            pat = re.compile(re.escape(text), re.I)
            for role in ("button", "link"):
                try:
                    loc = _page.get_by_role(role, name=pat).first
                    if loc.count() > 0 and loc.is_visible():
                        return loc
                except Exception:
                    continue
        return None

    clicks, stagnant = 0, 0
    try:
        last = count_fn()
    except Exception:
        last = 0
    print(f"    start: {last} items")

    while clicks < max_clicks:
        btn = find_button()
        if btn is None:
            break
        try:
            if btn.get_attribute("disabled") is not None or \
                    btn.get_attribute("aria-disabled") == "true":
                break
            btn.scroll_into_view_if_needed()
            time.sleep(0.3)
            btn.click()
        except Exception as e:
            log_issue(code, "listing_fetch",
                      f"load-more click failed on attempt {clicks + 1}: {type(e).__name__}: {e}")
            break
        clicks += 1
        time.sleep(wait_s)
        try:
            now = count_fn()
        except Exception:
            now = last
        print(f"    after {clicks} click(s): {now} items")
        if now <= last:
            stagnant += 1  # tolerate ONE slow/empty load before giving up
            if stagnant >= 2:
                break
        else:
            stagnant = 0
        last = now

    if clicks >= max_clicks and find_button() is not None:
        log_issue(code, "listing_fetch",
                  f"hit MAX_CLICKS={max_clicks} and the load-more button is still "
                  f"present — list may be incomplete")
    elif clicks == 0:
        print(f"    (no load-more button found — assuming everything is already loaded)")
    time.sleep(settle_s)
    return clicks


def clean(s):
    return re.sub(r"\s+", " ", (s or "")).strip()


def normalize_url(href, base):
    if href.startswith("http"):
        return href
    return base.rstrip("/") + "/" + href.lstrip("/")


def extract_image(card, base):
    """Best-effort ticket image inside a card (lazy-load + placeholder aware, see img_of).
    Returns None — never raises; a missing image is never a reason to drop a game."""
    return img_of(card, base)


# ══════════════════════════════════════════════════════════════════
# GENERIC CONFIG — for states whose game list is one CSS-selector
# card away from name+number+url (most states, once verified).
# ══════════════════════════════════════════════════════════════════
STATE_CONFIGS = {
    "PA": dict(
        url="https://www.palottery.pa.gov/Scratch-Offs/Active-Games.aspx",
        base="https://www.palottery.pa.gov",
        mode="static",
        # Verified live: game links look like
        # <a href="...View-Scratch-Off.aspx?id=3375">NAME ... $PRICE</a>
        card_selector="a[href*='View-Scratch-Off.aspx?id=']",
        # PA's own internal id (from the URL) — NOT necessarily lottoedge's
        # printed game_number. merge_state_urls.py falls back to fuzzy name
        # match if the numeric match misses, so this is fine as a first pass.
        number_regex=r"id=(\d+)",
        name_strip_patterns=[
            r"\bNEW\b",
            r"Second Chance Eligible(\s+Second Chance Eligible)?",
            r"Sales Ending Soon(\s+Sales Ending Soon)?\s*\d{1,2}/\d{1,2}/\d{4}",
            r"Available as Online Game(\s+Available as Online Game)?",
            r"Available as Fast Play(\s+Available as Fast Play)?",
            r"\$\d+\s*$",   # trailing price
        ],
    ),
    "AZ": dict(
        url="https://www.arizonalottery.com/scratchers/#all",
        base="https://www.arizonalottery.com",
        mode="static",
        scroll=True,   # ticket images are lazy-loaded — scroll so they decode (see scrape_generic)
        # Verified live: sidebar links are "#1401 Set for Life" pointing to
        # /scratchers/1401-set-for-life/ — but some entries drop the '#'
        # (e.g. "1493 Ka-Pow"), so pull the number from the URL slug
        # instead of the visible text, which is more consistent.
        # FIX: the page also has an "Ended Games" <table> at the bottom
        # with the same URL pattern — these were inflating the count with
        # games that shouldn't be in the active list. Excluded via
        # exclude_ancestor_tag.
        card_selector="a[href*='/scratchers/']",
        href_pattern=r"/scratchers/\d+-[a-z0-9-]+/?$",
        exclude_ancestor_tag="table",
        number_regex=r"/scratchers/(\d+)-",
        name_strip_patterns=[
            r"^#?\d+\s+",   # strip leading "#1401 " or "1493 "
        ],
    ),
    # ── Confirmed JS-heavy — need your HTML dump before a config can
    #    be written (Playwright fetch alone returns an empty listing):
    #    GA, NY, FL, MA, NJ, KY, OH, VA, NH, OK, OR, RI, WV, KS
    # ── MD is structurally different — "detail pages" are JS modals
    #    (#ticket_815 anchors on the same page, not separate URLs) and
    #    only 4 "featured" games are server-rendered; the rest load via
    #    an AJAX-driven "Scratch-Off Finder" widget. Needs your dump too.
    # ── DE, SD: similarly need your dump (DE has no per-game URL at
    #    all — likely a JS modal system; SD's main listing is
    #    JS-rendered but individual /game/{slug}/ pages do exist).
    # ── ID moved to CUSTOM_PARSERS — its cards have no visible text in
    #    the real DOM, so it derives names from URL slugs instead.
    "IA": dict(
        url="https://ialottery.com/Pages/Games-Scratch/ScratchGamesListing.aspx",
        base="https://ialottery.com",
        mode="static",
        # Verified live: static ASP.NET, link text is " $PRICE NEW!Name"
        # (image alt is a separate attribute, not part of get_text()).
        # game_number is the URL's ?g= param.
        card_selector="a[href*='ScratchGamesDetail.aspx?g=']",
        number_regex=r"[?&]g=(\d+)",
        name_strip_patterns=[
            r"^\$\d+\s*",   # leading ticket price, e.g. "$30 "
            r"NEW!\s*",     # "NEW!" badge glued to the name
        ],
    ),
    "NE": dict(
        url="https://nelottery.com/homeapp/scratch/gamessummary",
        base="https://nelottery.com",
        mode="static",
        # Verified live: fully static, link text IS the clean name,
        # game_number is the first path segment after /scratch/.
        card_selector="a[href*='/homeapp/scratch/']",
        href_pattern=r"/scratch/\d+/\d+/gamedetail",
        number_regex=r"/scratch/(\d+)/",
        name_strip_patterns=[],
    ),
    "MI": dict(
        url="https://www.michiganlottery.com/games?GAME_TYPE=INSTANT",
        base="https://www.michiganlottery.com",
        mode="js",
        # From the user's HTML dump: cards are image-only links, but
        # a[aria-label="VIP Elite"] gives a clean name directly, and
        # the URL itself is /games/{GID}-{slug} — 388 unique games
        # found (some may be eInstant/online-only, which is fine for
        # mapping purposes since extras just won't find a match).
        # NOTE: MI's robots.txt disallows automated fetching — this
        # config exists because the user's own Selenium dump (which
        # doesn't enforce robots.txt) already captured the page; running
        # this scraper going forward carries the same consideration.
        card_selector="a[href^='/games/'][aria-label]",
        href_pattern=r"^/games/\d+-[a-z0-9-]+$",
        number_regex=r"/games/(\d+)-",
        name_attr="aria-label",
        name_strip_patterns=[],
    ),
    "NC": dict(
        url="https://nclottery.com/scratch-off",
        base="https://nclottery.com",
        mode="static",
        # Verified live: fully static, both active AND "Claims" (ended,
        # still claimable) games listed. URL is /scratch-off/{number}/
        # {slug} — number is right there. Link text is "[NEW/Claims]
        # $PRICE Name".
        card_selector="a[href*='/scratch-off/']",
        href_pattern=r"/scratch-off/\d+/[a-z0-9-]+/?$",
        number_regex=r"/scratch-off/(\d+)/",
        name_strip_patterns=[
            r"^(NEW|Claims)\s+",
            r"^\$\d+\s+",
        ],
    ),
    "SC": dict(
        url="https://www.sceducationlottery.com/Games/InstantGames",
        base="https://www.sceducationlottery.com",
        mode="static",
        # Verified live: fully static, link text is "{Name} Scratch-Off
        # Game Image {Name} (Game #NNNN)" (image alt + repeated name +
        # game number). game_number also in the URL's ?gameId= param.
        card_selector="a[href*='InstantGame?gameId=']",
        number_regex=r"gameId=(\d+)",
        name_strip_patterns=[
            r"^.*?Game Image\s*",
            r"\s*\(Game #\d+\)\s*$",
        ],
    ),
}


def scrape_generic(code, cfg):
    print(f"  [{code}] Loading {cfg['url']}")
    html = fetch(cfg["url"], js_mode=(cfg["mode"] == "js"), code=code, stage="listing_fetch")
    if not html:
        return []
    if cfg.get("scroll"):
        # lazy-loaded images: scroll until the number of REAL (non-placeholder, decoded) images stops growing
        sel = cfg["card_selector"] + " img"
        count = lambda: _page.eval_on_selector_all(
            sel, "els => els.filter(e => { const u = e.currentSrc || e.src || ''; "
                 "return u && !u.startsWith('data:') && e.naturalWidth > 2; }).length")
        html = scroll_until_stable(code, count, max_scrolls=25, stable_after=3, wait_ms=900) or html

    try:
        soup = BeautifulSoup(html, "html.parser")
        cards = soup.select(cfg["card_selector"])
    except Exception as e:
        log_issue(code, "listing_parse", f"BeautifulSoup/selector error: {e}", url=cfg["url"])
        return []

    if not cards:
        log_issue(code, "listing_parse",
                   f"selector '{cfg['card_selector']}' matched 0 elements — site structure "
                   f"may have changed", url=cfg["url"])
        return []

    href_pattern = cfg.get("href_pattern")
    results_by_url = {}
    images_by_url = {}        # url -> first real image found on any link to that game
    empty_name_urls = set()   # URLs seen but not yet resolved with a real name
    unresolved_context = {}   # url -> last raw_text seen, for the final log message

    for card in cards:
        try:
            href = card.get("href", "")
            if not href:
                continue
            if href_pattern and not re.search(href_pattern, href):
                continue
            exclude_ancestor = cfg.get("exclude_ancestor_tag")
            if exclude_ancestor and card.find_parent(exclude_ancestor):
                continue  # e.g. skip links that are inside an "Ended Games" <table>
            full_url = normalize_url(href, cfg["base"])
            img_here = extract_image(card, cfg["base"])      # ANY link to this game may carry the image
            if img_here and full_url not in images_by_url:
                images_by_url[full_url] = img_here
            if full_url in results_by_url:
                continue  # already have a good entry for this URL — skip duplicate

            name_attr = cfg.get("name_attr")
            raw_text = clean(card.get(name_attr, "")) if name_attr else \
                clean(card.get_text(separator=" "))

            m = re.search(cfg["number_regex"], f"{href} {raw_text}")
            number = m.group(1) if m else None
            # NOTE: number_extract logging happens below, only once this
            # candidate is confirmed as the winning (named) one for its URL
            # — since number comes from href, which is identical across
            # duplicate links, logging it per-candidate here would double
            # up the same warning for every duplicate.

            name = raw_text
            for pat in cfg.get("name_strip_patterns", []):
                name = re.sub(pat, "", name, flags=re.I)
            name = clean(name)

            if not name:
                # DON'T log yet, and don't mark this URL as "done" — a
                # badge/image-only link with no text can appear before the
                # real card for the same URL in DOM order. Only log if this
                # URL is STILL unresolved after all cards are processed
                # (see after the loop) — otherwise this is just the normal
                # empty-then-filled pattern most states use, not a real issue.
                empty_name_urls.add(full_url)
                unresolved_context[full_url] = raw_text[:120]
                continue

            empty_name_urls.discard(full_url)  # resolved — no longer a concern

            if not number:
                log_issue(code, "number_extract",
                          "number_regex found nothing in href+text",
                          url=full_url, context={"raw_text": raw_text[:120]})

            # Best-effort ticket image — most state sites put a thumbnail
            # inside the same card/link. No config needed; if there's no
            # <img> here, image_url is just None (never blocks the rest).
            image_url = extract_image(card, cfg["base"])

            results_by_url[full_url] = {
                "game_number": number, "name": name, "url": full_url,
                "image_url": image_url,
            }
        except Exception as e:
            log_issue(code, "card_parse", f"unexpected error: {type(e).__name__}: {e}",
                      context={"card_html": str(card)[:200]})
            continue

    # Only log for URLs that NEVER got a real name across all their
    # duplicate-link attempts — this is the actual, actionable failure.
    for url in empty_name_urls:
        log_issue(code, "card_parse", "name was empty in every candidate for this URL — "
                  "no duplicate link supplied a real name", url=url,
                  context={"last_raw_text": unresolved_context.get(url, "")})

    results = list(results_by_url.values())
    for r in results:                                   # image found on a different link to the same game
        if not r.get("image_url"):
            r["image_url"] = images_by_url.get(r["url"])
    print(f"  [{code}] Found {len(results)} entries")
    return results


# ══════════════════════════════════════════════════════════════════
# CUSTOM PARSERS — states whose structure doesn't fit one selector.
# ══════════════════════════════════════════════════════════════════
def get_page_image(soup, base):
    """Best-effort: og:image meta tag, falling back to the first <img>
    with a plausible ticket-image src. Used on detail pages that are
    already being fetched anyway (TX, IL) so this costs no extra
    requests. Never raises — returns None if nothing found."""
    try:
        og = soup.select_one('meta[property="og:image"]')
        if og and og.get("content"):
            src = og["content"]
            return src if src.startswith("http") else normalize_url(src, base)
        img = soup.find("img", src=re.compile(r"(ticket|scratch|game)", re.I))
        if img and img.get("src"):
            src = img["src"]
            return src if src.startswith("http") else normalize_url(src, base)
    except Exception:
        pass
    return None


DETAIL_IMAGE_STATES = set(os.environ.get("DETAIL_IMAGE_STATES", "IL").upper().split())
# States whose LISTING shows a logo / small tile but whose DETAIL page has the real ticket image.
# Add more via env, e.g. DETAIL_IMAGE_STATES="IL NE".


def _cached_image(code, number):
    d = Path("images")
    if not d.exists() or not number:
        return None
    return next(d.glob(f"{code.lower()}_{re.sub(r'[^A-Za-z0-9_-]', '', str(number))}.*"), None)


def _detail_page_image(soup, base, name):
    """Real ticket image on a game's detail page. Order: <img> whose alt shares words with the game
    name (logos/icons/sprites skipped) -> og:image -> get_page_image(). UNVERIFIED per state until a
    detail-page dump is checked; fill_detail_images() rejects an image that repeats across games."""
    try:
        words = {w for w in re.findall(r"[a-z0-9]+", (name or "").lower()) if len(w) > 2}
        for img in soup.find_all("img"):
            alt = (img.get("alt") or "").lower()
            src = img.get("data-src") or img.get("src") or ""
            if not src or _PLACEHOLDER_IMG.search(src) or re.search(r"logo|icon|sprite|banner|badge", src, re.I):
                continue
            if words and len(words & set(re.findall(r"[a-z0-9]+", alt))) >= max(1, len(words) // 2):
                return abs_url(src, base)
    except Exception:
        pass
    return get_page_image(soup, base)


def fill_detail_images(code, results, max_fetch=300):
    """For games whose image is NOT cached yet: open the detail page (polite gap in CI) and take the
    ticket image from there; also fills a missing game_number from the 'Game Number' table row.
    The listing image stays in `listing_image_url`. An image that shows up for 3+ different games is
    a site-wide default, not a ticket -> discarded and logged."""
    from collections import Counter
    from urllib.parse import urlsplit
    todo = [r for r in results if r.get("url") and not _cached_image(code, r.get("game_number"))][:max_fetch]
    if not todo:
        print(f"  [{code}] detail images: all cached, no detail pages needed")
        return
    print(f"  [{code}] detail images: opening {len(todo)} detail pages")
    found = {}
    for i, r in enumerate(todo, 1):
        html = fetch(r["url"], js_mode=False, code=code, stage="detail_fetch")
        if not html:
            continue
        try:
            soup = BeautifulSoup(html, "html.parser")
            u = urlsplit(r["url"])
            img = _detail_page_image(soup, f"{u.scheme}://{u.netloc}", r.get("name"))
            if img:
                found[r["url"]] = img
            if not r.get("game_number"):
                for row in soup.find_all("tr"):
                    t = [clean(c.get_text()) for c in row.find_all(["th", "td"])]
                    if len(t) >= 2 and t[0].lower() == "game number":
                        r["game_number"] = re.sub(r"\D", "", t[1]) or None
                        break
        except Exception as e:
            log_issue(code, "detail_parse", f"{type(e).__name__}: {e}", url=r["url"])
        if i % 20 == 0:
            print(f"    ...{i}/{len(todo)}")
    cnt = Counter(found.values())
    for r in todo:
        img = found.get(r["url"])
        if img and cnt[img] < 3:
            r["listing_image_url"] = r.get("image_url")
            r["image_url"] = img
        elif img:
            log_issue(code, "image_extract", "same image on 3+ games = site-wide default, not a ticket "
                      "— keeping the listing image", url=r["url"], context={"image": img})


def scrape_texas():
    code = "TX"
    LISTING_URL = "https://www.texaslottery.com/export/sites/lottery/Games/Scratch_Offs/index.html"
    BASE_URL = "https://www.texaslottery.com"

    print(f"  [{code}] Loading listing page")
    html = fetch(LISTING_URL, js_mode=False, code=code, stage="listing_fetch")
    if not html:
        return []

    try:
        soup = BeautifulSoup(html, "html.parser")
        detail_links = soup.find_all("a", href=re.compile(r"details\.html_\d+\.html"))
    except Exception as e:
        log_issue(code, "listing_parse", f"parse error: {e}", url=LISTING_URL)
        return []

    if not detail_links:
        log_issue(code, "listing_parse", "no detail links matched — site structure may have "
                  "changed", url=LISTING_URL)
        return []

    ticket_map = {}
    for link in detail_links:
        try:
            href = link.get("href", "")
            full_url = normalize_url(href, BASE_URL)
            if full_url in ticket_map:
                continue
            name = None
            img = link.find("img")
            if img:
                alt = img.get("alt", "")
                for prefix in ["View Ticket Details for ", "View Feature Details for ",
                               "View Details for "]:
                    if alt.startswith(prefix):
                        name = alt[len(prefix):].strip()
                        break
            listing_image = None
            if img and img.get("src"):
                src = img["src"]
                listing_image = src if src.startswith("http") else normalize_url(src, BASE_URL)
            ticket_map[full_url] = {"name": name, "image_url": listing_image}
        except Exception as e:
            log_issue(code, "listing_parse", f"error reading one link: {e}")
            continue

    print(f"  [{code}] Found {len(ticket_map)} listing entries, fetching game numbers...")
    results = []
    for i, (url, entry) in enumerate(ticket_map.items(), 1):
        listing_name = entry["name"]
        html = fetch(url, js_mode=False, code=code, stage="detail_fetch")
        if not html:
            continue
        try:
            soup = BeautifulSoup(html, "html.parser")
            h2 = soup.find("h2")
            game_no, detail_name = None, None
            if h2:
                m = re.match(r"Game\s+No\.\s*(\d+)\s*[-–]\s*(.+)", clean(h2.get_text()), re.I)
                if m:
                    game_no, detail_name = m.group(1), m.group(2)
            if not game_no:
                log_issue(code, "number_extract", "no 'Game No. X - Name' pattern in <h2>",
                          url=url, context={"h2_text": clean(h2.get_text())[:120] if h2 else None})
            image_url = get_page_image(soup, BASE_URL) or entry["image_url"]
            results.append({
                "game_number": game_no,
                "name": detail_name or listing_name or "UNKNOWN",
                "url": url,
                "image_url": image_url,
            })
        except Exception as e:
            log_issue(code, "detail_parse", f"unexpected error: {type(e).__name__}: {e}", url=url)
            continue
        if i % 20 == 0:
            print(f"    ...{i}/{len(ticket_map)}")
        time.sleep(0.8)

    return results


def _il_parse(html, base, listing_url, code):
    """IL — illinoislottery.com/games-hub/instant-tickets . VERIFIED on the user's real page dump
    (20 cards of "1 - 20 of 54"). Card markup:
      <div class="simple-game-card">
        <a href="/games-hub/instant-tickets/<slug>" aria-label="The Price is Right">
          <div class="simple-game-card__banner" style="background-image:url(/content/dam/.../IL-7685_Logo@2x.png)">
        .simple-game-card-prize__text  "$<strong>1,000,000</strong>"   (Win up to)
        .simple-game-card-prize__price "$<strong>5</strong>"  / ticket
    game_number = the number inside the logo filename (IL-7685_Logo) — it matches the detail page's
    "Game Number" row (7673 for $2,000,000 Multiplier Bonanza, verified earlier).
    The banner is only a LOGO -> kept as image_url fallback; the real ticket image is taken from the
    detail page (see fill_detail_images / DETAIL_IMAGE_STATES)."""
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for card in soup.select("div.simple-game-card"):
        try:
            a = card.find("a", href=re.compile(r"/games-hub/instant-tickets/[^/?#]+"))
            if not a:
                continue
            url = abs_url(a["href"].split("#")[0], base)
            name = clean(a.get("aria-label") or "")
            if not name:
                name = clean(a["href"].rstrip("/").split("/")[-1].replace("-", " ").title())
                log_issue(code, "name_extract", "no aria-label — name built from the URL slug", url=url)
            banner = card.select_one(".simple-game-card__banner")
            style = banner.get("style", "") if banner else ""
            um = re.search(r"url\(['\"]?([^'\")]+)", style)
            logo = abs_url(um.group(1), base) if um else None
            nm = re.search(r"IL-(\d{3,5})", um.group(1)) if um else None
            if not nm:
                log_issue(code, "number_extract", "no IL-#### in the logo filename (detail page "
                          "'Game Number' row will be tried)", url=url)

            def strong(sel):
                el = card.select_one(sel + " strong")
                return "$" + clean(el.get_text()) if el else None

            sub = [clean(x.get_text(" ")) for x in card.select(".simple-game-card-prize__subtext")]
            note = next((x for x in sub if x and "/ ticket" not in x), None)
            out.append({"game_number": nm.group(1) if nm else None, "name": name, "url": url,
                        "image_url": logo, "price": strong(".simple-game-card-prize__price"),
                        "top_prize": strong(".simple-game-card-prize__text"), "note": note})
        except Exception as e:
            log_issue(code, "card_parse", f"unexpected error: {type(e).__name__}: {e}",
                      context={"card_html": str(card)[:200]})
    return out


def scrape_illinois():
    """
    IL — https://www.illinoislottery.com/games-hub/instant-tickets  (54 games, 20 per page,
    pages = ?page=1, ?page=2 ...). One request per page; everything except the ticket IMAGE comes
    from the listing. The ticket image is fetched from each game's detail page (only for games whose
    image is not cached yet — see fill_detail_images). Prize-remaining data lives on
    /about-the-games/unpaid-instant-games-prizes (not parsed yet — needs a dump of that page).
    """
    code = "IL"
    BASE_URL = "https://www.illinoislottery.com"
    LISTING_BASE = f"{BASE_URL}/games-hub/instant-tickets"
    results, seen, total = [], set(), None
    for page in range(0, 12):
        url = LISTING_BASE if page == 0 else f"{LISTING_BASE}?page={page}"
        print(f"  [{code}] Loading listing page {page}")
        html = fetch(url, js_mode=False, code=code, stage="listing_fetch")
        if html and page == 0 and pause_if_challenge(code, url) == "solved":
            html = fetch(url, js_mode=False, code=code, stage="listing_fetch")
        if not html:
            break
        entries = _il_parse(html, BASE_URL, url, code)
        new = [e for e in entries if e["url"] not in seen]
        for e in new:
            seen.add(e["url"])
        results.extend(new)
        of_el = BeautifulSoup(html, "html.parser").select_one(".itg-container__pagination-of-text")
        tm = re.search(r"of\s+(\d+)", of_el.get_text()) if of_el else None
        total = int(tm.group(1)) if tm else total
        print(f"    page {page}: +{len(new)} (total {len(results)}" + (f" of {total}" if total else "") + ")")
        if not new or (total and len(results) >= total):
            break
    if not results:
        log_issue(code, "listing_parse", "no .simple-game-card found on any page", url=LISTING_BASE)
    elif total and len(results) != total:
        log_issue(code, "count_check", f"parsed {len(results)} games but the site says {total}",
                  url=LISTING_BASE)
    print(f"  [{code}] Found {len(results)} entries")
    return results


def scrape_louisiana():
    """
    LA: game_number comes straight from the URL slug (/game/1679-name/),
    confirmed reliable — no detail-page fetch needed for that. For the
    name, the listing page's link text turned out unreliable at scale,
    so this now fetches each detail page and reads <h1 class="page-title">
    (verified against real HTML the user provided), cross-checking
    against the "Game No. N" span if present.
    CAVEAT: a "Load More" button is present on the LISTING page. This
    fetch() only scrolls to trigger lazy-load, it does NOT click
    buttons — so if LA's list is longer than what loads on scroll
    alone, some games will be missed from the listing step. If your
    run's count looks low versus lottoedge's LA game count, this needs
    a click-loop added (see click_load_more_all() in the original
    lottoedge scrapers for the pattern to port over).
    """
    code = "LA"
    LISTING_URL = "https://louisianalottery.com/scratch-offs/"
    BASE_URL = "https://louisianalottery.com"

    print(f"  [{code}] Loading listing page")
    html = fetch(LISTING_URL, js_mode=True, code=code, stage="listing_fetch")
    if not html:
        return []

    try:
        soup = BeautifulSoup(html, "html.parser")
        links = soup.find_all("a", href=re.compile(r"/game/\d+-[a-z0-9-]+/?$"))
    except Exception as e:
        log_issue(code, "listing_parse", f"parse error: {e}", url=LISTING_URL)
        return []

    if not links:
        log_issue(code, "listing_parse", "no game links matched — site structure may have "
                  "changed", url=LISTING_URL)
        return []

    urls, seen = [], set()
    for link in links:
        href = link.get("href", "")
        full_url = normalize_url(href, BASE_URL)
        if full_url not in seen:
            seen.add(full_url)
            urls.append(full_url)

    print(f"  [{code}] Found {len(urls)} listing entries, fetching names...")
    results = []
    for i, url in enumerate(urls, 1):
        m_url = re.search(r'/game/(\d+)-', url)
        number = m_url.group(1) if m_url else None
        if not number:
            log_issue(code, "number_extract", "no leading digits in URL slug", url=url)

        html = fetch(url, js_mode=False, code=code, stage="detail_fetch")
        if not html:
            # still record what we have — url + number — even without a name
            results.append({"game_number": number, "name": None, "url": url,
                             "image_url": None})
            continue
        try:
            soup = BeautifulSoup(html, "html.parser")
            h1 = soup.find("h1", class_="page-title") or soup.find("h1")
            name = clean(h1.get_text()) if h1 else None
            if not name:
                log_issue(code, "name_extract", "no <h1 class='page-title'> found", url=url)

            serial = soup.find(class_="hero__game-serial")
            if serial and number:
                m_serial = re.search(r'(\d+)', serial.get_text())
                if m_serial and m_serial.group(1) != number:
                    log_issue(code, "number_extract",
                              f"URL number ({number}) and serial span "
                              f"({m_serial.group(1)}) disagree — kept URL value", url=url)

            image_url = get_page_image(soup, BASE_URL) or extract_image(soup, BASE_URL)
            results.append({"game_number": number, "name": name, "url": url,
                             "image_url": image_url})
        except Exception as e:
            log_issue(code, "detail_parse", f"unexpected error: {type(e).__name__}: {e}", url=url)
            results.append({"game_number": number, "name": None, "url": url,
                             "image_url": None})
        if i % 20 == 0:
            print(f"    ...{i}/{len(urls)}")
        time.sleep(0.8)

    print(f"  [{code}] Found {len(results)} entries")
    return results


def scrape_minnesota():
    """
    MN's listing is static but the game name lives in a sibling <h2>,
    NOT inside the anchor tag itself (each game has an image-link, then
    a bare <h2>Name</h2><h3>$Price</h3>, then a "Learn More" link — all
    pointing to the same URL). game_number isn't printed as text
    anywhere, but it's the leading digits of the ticket image filename
    (e.g. "2106-Platinum-Cash_Mini...png" -> 2106). Verified live.
    """
    code = "MN"
    LISTING_URL = "https://www.mnlottery.com/games/scratch"
    BASE_URL = "https://www.mnlottery.com"

    print(f"  [{code}] Loading listing page")
    html = fetch(LISTING_URL, js_mode=False, code=code, stage="listing_fetch")
    if not html:
        return []

    try:
        soup = BeautifulSoup(html, "html.parser")
        learn_more_links = soup.find_all("a", string=re.compile(r"^\s*Learn More\s*$"))
    except Exception as e:
        log_issue(code, "listing_parse", f"parse error: {e}", url=LISTING_URL)
        return []

    if not learn_more_links:
        log_issue(code, "listing_parse", "no 'Learn More' links found — site structure may "
                  "have changed", url=LISTING_URL)
        return []

    results, seen = [], set()
    for a in learn_more_links:
        try:
            href = a.get("href", "")
            if not href:
                continue
            full_url = normalize_url(href, BASE_URL)
            if full_url in seen:
                continue
            seen.add(full_url)

            h2 = a.find_previous("h2")
            name = clean(h2.get_text()) if h2 else None
            if not name:
                log_issue(code, "name_extract", "no preceding <h2> found", url=full_url)
                continue

            img = a.find_previous("img")
            number = None
            if img and img.get("src"):
                m = re.match(r'^(\d+)-', img["src"].split("/")[-1])
                if m:
                    number = m.group(1)
            if not number:
                log_issue(code, "number_extract",
                          "couldn't extract leading digits from ticket image filename",
                          url=full_url, context={"img_src": img.get("src") if img else None})
            image_url = None
            if img and img.get("src"):
                src = img["src"]
                image_url = src if src.startswith("http") else normalize_url(src, BASE_URL)

            results.append({"game_number": number, "name": name, "url": full_url,
                             "image_url": image_url})
        except Exception as e:
            log_issue(code, "card_parse", f"unexpected error: {type(e).__name__}: {e}")
            continue

    print(f"  [{code}] Found {len(results)} entries")
    return results


def scrape_indiana():
    """
    IN's listing is fully static (all games + odds + top prize even).
    Link text is "$TOPPRIZE TOP PRIZE $PRICE NAME Est. Overall Odds: ...
    [New!/Featured]" — occasionally NAME appears doubled back-to-back,
    handled defensively but not the common case. No numeric game_number
    anywhere on the site (only slugs, some with a "-(1)" suffix for
    reused names) — merge_state_urls.py's fuzzy-name fallback carries
    this one, same as ID.
    """
    code = "IN"
    LISTING_URL = "https://hoosierlottery.com/games/scratch-off/"
    BASE_URL = "https://hoosierlottery.com"

    print(f"  [{code}] Loading listing page")
    html = fetch(LISTING_URL, js_mode=False, code=code, stage="listing_fetch")
    if not html:
        return []

    try:
        soup = BeautifulSoup(html, "html.parser")
        links = soup.find_all("a", href=re.compile(r"/games/scratch-off/[a-z0-9-]+(\(\d+\))?/?$"))
    except Exception as e:
        log_issue(code, "listing_parse", f"parse error: {e}", url=LISTING_URL)
        return []

    if not links:
        log_issue(code, "listing_parse", "no game links matched — site structure may have "
                  "changed", url=LISTING_URL)
        return []

    results, seen = [], set()
    for link in links:
        try:
            href = link.get("href", "")
            full_url = normalize_url(href, BASE_URL)
            if full_url in seen:
                continue

            raw_text = clean(link.get_text(separator=" "))
            m = re.search(r'TOP PRIZE\s+\$[\d,]+\s+(.+?)\s+Est\.', raw_text)
            if not m:
                # skip silently — this selector also catches fast-play/scratch-off
                # stats links etc that don't match the card text pattern
                continue
            seen.add(full_url)

            mid = clean(m.group(1))
            # Verified live: the name is usually NOT duplicated (single
            # occurrence) — earlier testing against a hand-captured sample
            # showed doubling, but that doesn't hold at scale. Only dedupe
            # defensively if it turns out to be an exact even split; never
            # log this as an issue since a single occurrence is the normal
            # case, not an error.
            n = len(mid)
            if n % 2 == 0:
                half1, half2 = mid[:n // 2].strip(), mid[n // 2:].strip()
                if half1 and half1 == half2:
                    mid = half1
            name = mid

            results.append({"game_number": None, "name": name, "url": full_url,
                             "image_url": None})  # not available from this text-only extraction
        except Exception as e:
            log_issue(code, "card_parse", f"unexpected error: {type(e).__name__}: {e}")
            continue

    print(f"  [{code}] Found {len(results)} entries")
    return results


def scrape_colorado():
    """
    CO's listing is fully static (100+ games, odds/prizes too). Link
    text has the name duplicated around the price block:
    "NAME $PRIZE Top Prize $PRICE NAME Ticket Price: ...". game_number
    is the trailing digits in the URL slug. Verified live.
    """
    code = "CO"
    LISTING_URL = "https://www.coloradolottery.com/en/games/scratch/"
    BASE_URL = "https://www.coloradolottery.com"

    print(f"  [{code}] Loading listing page")
    html = fetch(LISTING_URL, js_mode=False, code=code, stage="listing_fetch")
    if not html:
        return []

    try:
        soup = BeautifulSoup(html, "html.parser")
        links = soup.find_all("a", href=re.compile(r"/games/scratch/game/[a-z0-9-]+-\d+/?$"))
    except Exception as e:
        log_issue(code, "listing_parse", f"parse error: {e}", url=LISTING_URL)
        return []

    if not links:
        log_issue(code, "listing_parse", "no game links matched — site structure may have "
                  "changed", url=LISTING_URL)
        return []

    results, seen = [], set()
    for link in links:
        try:
            href = link.get("href", "")
            full_url = normalize_url(href, BASE_URL)
            if full_url in seen:
                continue
            seen.add(full_url)

            m_num = re.search(r'/game/[a-z0-9-]+-(\d+)/?$', href)
            number = m_num.group(1) if m_num else None
            if not number:
                log_issue(code, "number_extract", "couldn't find trailing digits in URL slug",
                          url=full_url)

            raw_text = clean(link.get_text(separator=" "))
            m_name = re.match(r'^(.+?)\s+\$[\d,]+\s+Top Prize\s+\$\d+\s+\1\s+Ticket Price:', raw_text)
            name = m_name.group(1) if m_name else None
            if not name:
                log_issue(code, "name_extract", "name-duplication pattern didn't match",
                          url=full_url, context={"raw_text": raw_text[:150]})
                continue

            results.append({"game_number": number, "name": name, "url": full_url,
                             "image_url": None})  # not available from this text-only extraction
        except Exception as e:
            log_issue(code, "card_parse", f"unexpected error: {type(e).__name__}: {e}")
            continue

    print(f"  [{code}] Found {len(results)} entries")
    return results


def scrape_new_mexico():
    """
    NM's entire catalog (54+ games) is on ONE static page — full name,
    game number, ticket image, and prize table all embedded per game.
    BUT there is no separate URL per game (each game is a JS-toggled
    accordion section on this same page, not a distinct page/anchor).
    So every entry shares the listing URL — game_number is the
    reliable match key here, not the url.
    NOTE: an earlier version of this matched against markdown-style
    text ("![]()", "### Name") — that syntax only exists in this
    conversation's web_fetch tool output, NOT in BeautifulSoup's
    get_text() on real HTML. Rewritten to navigate the actual DOM:
    each game's ticket <img> is followed by a heading with the name,
    and "Game Number:" appears as real text somewhere after it.
    """
    code = "NM"
    LISTING_URL = "https://www.nmlottery.com/games/scratchers/"
    BASE_URL = "https://www.nmlottery.com"

    print(f"  [{code}] Loading listing page")
    html = fetch(LISTING_URL, js_mode=False, code=code, stage="listing_fetch")
    if not html:
        return []

    try:
        soup = BeautifulSoup(html, "html.parser")
        imgs = soup.find_all("img", src=re.compile(r"wp-content/uploads"))
    except Exception as e:
        log_issue(code, "listing_parse", f"parse error: {e}", url=LISTING_URL)
        return []

    if not imgs:
        log_issue(code, "listing_parse", "no ticket images found — site structure may "
                  "have changed", url=LISTING_URL)
        return []

    results, seen = [], set()
    for img in imgs:
        try:
            image_url = img.get("src")
            if image_url and not image_url.startswith("http"):
                image_url = normalize_url(image_url, BASE_URL)

            heading = img.find_next(["h1", "h2", "h3", "h4", "h5", "h6"])
            name = clean(heading.get_text()) if heading else None
            if not name:
                log_issue(code, "name_extract", "no heading found after ticket image",
                          context={"image_url": image_url})
                continue

            # Search a bounded window of following text for "Game Number:"
            # (real label text, not markdown) — walk forward through
            # siblings/descendants rather than assuming a fixed tag path.
            number = None
            node = heading
            for _ in range(60):  # bounded walk, avoid scanning the whole rest of page
                node = node.find_next(string=re.compile(r"Game Number", re.I))
                break
            if node:
                # number is the next bit of text after the label
                tail = node.parent.get_text() if node.parent else str(node)
                m_num = re.search(r"Game Number:?\s*(\d+)", tail, re.I)
                if not m_num:
                    # label and number may be in separate sibling elements
                    nxt = node.find_next(string=re.compile(r"\d+"))
                    m_num = re.search(r"(\d+)", nxt) if nxt else None
                if m_num:
                    number = m_num.group(1)
            if not number:
                log_issue(code, "number_extract", "no 'Game Number' text found after "
                          "heading", url=LISTING_URL, context={"name": name})
                continue

            if number in seen:
                continue
            seen.add(number)
            results.append({
                "game_number": number, "name": name, "url": LISTING_URL,
                "image_url": image_url,
            })
        except Exception as e:
            log_issue(code, "card_parse", f"unexpected error: {type(e).__name__}: {e}")
            continue

    print(f"  [{code}] Found {len(results)} entries")
    return results


def scrape_idaho():
    """
    ID: card links are image-only in the real DOM (no visible text —
    the "#1401 Set for Life" style text seen earlier was from a
    different nav element, not these cards). No game_number exists
    anywhere on the site either. So: derive an approximate name from
    the URL slug itself (zero extra requests) — imperfect (loses $
    signs, capitalization of things like "50X" vs "50x"), but the
    merge script's fuzzy-name fallback only needs a decent overlap,
    not an exact match.
    """
    code = "ID"
    LISTING_URL = "https://www.idaholottery.com/games/Scratch"
    BASE_URL = "https://www.idaholottery.com"
    HREF_PATTERN = re.compile(r"/games/scratch/(?!\d+/?$)([a-z0-9-]+)/?$")

    def slug_to_name(slug):
        s = re.sub(r'-\d{1,2}$', '', slug) if re.search(r'[a-z]-\d{1,2}$', slug) else slug
        name = s.replace("-", " ").title()
        name = re.sub(r'(\d)S\b', r'\1s', name)
        return clean(name)

    print(f"  [{code}] Loading listing page")
    html = fetch(LISTING_URL, js_mode=False, code=code, stage="listing_fetch")
    if not html:
        return []

    try:
        soup = BeautifulSoup(html, "html.parser")
        links = soup.find_all("a", href=HREF_PATTERN)
    except Exception as e:
        log_issue(code, "listing_parse", f"parse error: {e}", url=LISTING_URL)
        return []

    if not links:
        log_issue(code, "listing_parse", "no game links matched — site structure may have "
                  "changed", url=LISTING_URL)
        return []

    results, seen = [], set()
    for link in links:
        try:
            href = link.get("href", "")
            full_url = normalize_url(href, BASE_URL)
            if full_url in seen:
                continue
            seen.add(full_url)
            m = HREF_PATTERN.search(href)
            slug = m.group(1) if m else None
            if not slug:
                continue
            name = slug_to_name(slug)
            image_url = extract_image(link, BASE_URL)
            results.append({"game_number": None, "name": name, "url": full_url,
                             "image_url": image_url})
        except Exception as e:
            log_issue(code, "card_parse", f"unexpected error: {type(e).__name__}: {e}")
            continue

    print(f"  [{code}] Found {len(results)} entries (names derived from URL slugs — "
          f"no game_number exists on this site, rely on fuzzy name match)")
    return results


def _ar_parse(html, base, listing_url, code):
    """AR — Drupal 7 view, VERIFIED on the user's real page-1 dump (12 cards, 6 pages):
      <article class="node node-instant-game"> ... <a href="/games/200000-bonus-0"><img
         src=".../instant/front/ar-927-front.jpg" alt="$200,000 Bonus - Game No. 927"></a>
         <h2><a href="/games/200000-bonus-0">$200,000 Bonus</a></h2>
    game_number from alt "Game No. 927" (fallback: ar-927-front in the file name). The listing image
    is already the ticket front. No price/prizes on the listing (detail pages)."""
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for art in soup.select("article.node-instant-game"):
        try:
            a = art.select_one("h2 a[href*='/games/']")
            if not a:
                continue
            name = clean(a.get_text())
            url = normalize_url(a.get("href", ""), base)
            if not name:
                log_issue(code, "name_extract", "empty <h2> link text", url=url)
                continue
            img = art.find("img")
            src = (img.get("src") or "") if img else ""
            m = re.search(r"Game No\.?\s*(\d+)", (img.get("alt") or "") if img else "") or \
                re.search(r"/ar-(\d+)-front", src)
            if not m:
                log_issue(code, "number_extract", "no 'Game No.' in alt and no ar-###-front in the "
                          "image name", url=url, context={"img_src": src})
            out.append({"game_number": m.group(1) if m else None, "name": name, "url": url,
                        "image_url": img_of(art, base)})
        except Exception as e:
            log_issue(code, "card_parse", f"unexpected error: {type(e).__name__}: {e}",
                      context={"card_html": str(art)[:200]})
    return out


def scrape_arkansas():
    """
    AR — https://www.myarkansaslottery.com/games/instant?amount=All&page=N   (N = 0..5, 12 per page)
    The pager links carry `amount=All`; without it the view ignored ?page= and returned page 0 again
    (the old bug). If a page still comes back with only already-seen games the scraper falls back to
    clicking the real "next ›" link in the browser.
    """
    code = "AR"
    BASE_URL = "https://www.myarkansaslottery.com"
    FIRST = f"{BASE_URL}/games/instant?amount=All"
    MAX_PAGES = 15

    def click_next():
        for sel in ["li.pager-next a", "a[title='Go to next page']", "a:has-text('next ›')"]:
            try:
                btn = _page.locator(sel).first
                if btn.count() > 0 and btn.is_visible():
                    btn.scroll_into_view_if_needed()
                    time.sleep(0.5)
                    btn.click()
                    time.sleep(2.5)
                    return True
            except Exception:
                continue
        return False

    results, seen, use_click = [], set(), False
    for page in range(MAX_PAGES):
        url = FIRST if page == 0 else f"{FIRST}&page={page}"
        print(f"  [{code}] Loading page {page + 1}")
        if page == 0 or not use_click:
            html = fetch(url, js_mode=False, code=code, stage="listing_fetch")
        else:
            html = _page.content() if click_next() else None
        if html and page == 0 and pause_if_challenge(code, url) == "solved":
            html = fetch(url, js_mode=False, code=code, stage="listing_fetch")
        if not html:
            break
        entries = _ar_parse(html, BASE_URL, url, code)
        new = [e for e in entries if e["url"] not in seen]
        if page == 0 and not entries:
            log_issue(code, "listing_parse", "0 article.node-instant-game on the first page — site "
                      "structure may have changed", url=url)
            break
        if page >= 1 and not new and not use_click:
            log_issue(code, "listing_fetch", "?page= returned only already-seen games — switching "
                      "to clicking 'next ›'", url=url)
            use_click = True
            fetch(FIRST, js_mode=False, code=code, stage="listing_fetch")
            ok = all(click_next() for _ in range(page))
            html = _page.content() if ok else None
            entries = _ar_parse(html, BASE_URL, url, code) if html else []
            new = [e for e in entries if e["url"] not in seen]
        for e in new:
            seen.add(e["url"])
        results.extend(new)
        print(f"    page {page + 1}: +{len(new)} (total {len(results)})")
        has_next = bool(BeautifulSoup(html or "", "html.parser").select_one("li.pager-next"))
        if not new or not has_next:
            break
    else:
        log_issue(code, "listing_fetch", f"hit safety cap of {MAX_PAGES} pages")
    print(f"  [{code}] Found {len(results)} entries")
    return results


def scrape_california():
    """
    CA: adapted from a working scraper the user ran previously.
    Listing has no pagination — it lazy-loads on scroll (up to 20
    scrolls needed to get the full ~50+ game catalog, more than the
    default fetch() scroll depth). URL pattern is
    /scratchers/$PRICE/name-with-dashes-NNNN — game_number is the
    trailing digits, confirmed reliable. Detail pages are static HTML
    (unlike the listing), so this fetches each one for a clean name
    from <h1> (format "Name (NNNN)" — strip the trailing "(id)").
    """
    code = "CA"
    LISTING_URL = "https://www.calottery.com/en/scratchers"
    BASE_URL = "https://www.calottery.com"
    URL_PATTERN = re.compile(r'/(?:en/)?scratchers/\$\d+/[A-Za-z0-9\-]+-\d+')

    def count_links():
        try:
            hrefs = _page.eval_on_selector_all(
                "a", "els => els.map(e => e.getAttribute('href')).filter(h => h && h.includes('/scratchers/$'))"
            )
            return len(set(hrefs))
        except Exception:
            return 0

    print(f"  [{code}] Loading listing page")
    html = fetch(LISTING_URL, js_mode=False, code=code, stage="listing_fetch")
    if not html:
        return []

    print(f"  [{code}] Scrolling to load full catalog...")
    html = scroll_full_cycles(code, count_links, max_cycles=8, stable_after=3,
                               cycle_wait_s=4) or html

    urls, seen = [], set()
    for m in URL_PATTERN.finditer(html):
        full_url = normalize_url(m.group(0), BASE_URL)
        if full_url not in seen:
            seen.add(full_url)
            urls.append(full_url)

    if not urls:
        log_issue(code, "listing_parse", "regex matched 0 game URLs after scrolling — site "
                  "structure may have changed", url=LISTING_URL)
        return []

    print(f"  [{code}] Found {len(urls)} listing entries, fetching names...")
    results = []
    for i, url in enumerate(urls, 1):
        m_num = re.search(r'-(\d+)/?$', url)
        number = m_num.group(1) if m_num else None

        html = fetch(url, js_mode=False, code=code, stage="detail_fetch")
        if not html:
            # fall back to a slug-derived name rather than dropping the game
            m_slug = re.search(r'/\$\d+/([^/]+?)-\d+/?$', url)
            fallback_name = clean(m_slug.group(1).replace('-', ' ').title()) if m_slug else None
            results.append({"game_number": number, "name": fallback_name, "url": url,
                             "image_url": None})
            continue
        try:
            soup = BeautifulSoup(html, "html.parser")
            h1 = soup.find("h1")
            name = None
            if h1:
                name = clean(re.sub(r'\s*\(\d+\)\s*$', '', h1.get_text()))
            if not name:
                log_issue(code, "name_extract", "no usable <h1> on detail page", url=url)
            image_url = get_page_image(soup, BASE_URL)
            results.append({"game_number": number, "name": name, "url": url,
                             "image_url": image_url})
        except Exception as e:
            log_issue(code, "detail_parse", f"unexpected error: {type(e).__name__}: {e}", url=url)
            results.append({"game_number": number, "name": None, "url": url, "image_url": None})
        if i % 20 == 0:
            print(f"    ...{i}/{len(urls)}")
        time.sleep(0.8)

    print(f"  [{code}] Found {len(results)} entries")
    return results


def scrape_virginia():
    """
    VA: adapted from a working scraper the user ran previously. URL is
    just /scratchers/NNNN (the game number directly, no slug). Listing
    pagination is click-based (a "next" button), not URL-based, so this
    clicks through pages using the same _page Selenium/Playwright
    session. Name comes from each detail page: text right before
    "#NNNN" (e.g. "$1,000,000 GOLD RUSH #2309").
    """
    code = "VA"
    LISTING_URL = "https://www.valottery.com/scratcher-search"
    BASE_URL = "https://www.valottery.com"
    MAX_PAGES = 20

    print(f"  [{code}] Loading listing page")
    html = fetch(LISTING_URL, js_mode=True, code=code, stage="listing_fetch")
    if not html:
        return []

    urls, seen = set(), set()
    next_selectors = [
        "a[aria-label*='next' i]", "button[aria-label*='next' i]",
        "a.pagination-next", ".pagination .next", "li.next a",
        "a:has-text('›')", "a:has-text('»')",
    ]
    page_num = 1
    while page_num <= MAX_PAGES:
        try:
            current_html = _page.content()
        except Exception as e:
            log_issue(code, "listing_fetch", f"couldn't read page content on page "
                      f"{page_num}: {e}")
            break
        before = len(urls)
        for m in re.finditer(r'/scratchers/(\d{3,5})(?:["\'/?]|$)', current_html):
            urls.add(f"{BASE_URL}/scratchers/{m.group(1)}")
        print(f"    page {page_num}: +{len(urls) - before} (total {len(urls)})")

        clicked = False
        for sel in next_selectors:
            try:
                btn = _page.locator(sel).first
                if btn.count() > 0 and btn.is_visible():
                    disabled = (btn.get_attribute("disabled") is not None or
                                "disabled" in (btn.get_attribute("class") or "").lower())
                    if disabled:
                        break
                    btn.scroll_into_view_if_needed()
                    time.sleep(0.5)
                    btn.click()
                    time.sleep(3)
                    clicked = True
                    break
            except Exception:
                continue
        if not clicked:
            break
        page_num += 1

    if not urls:
        log_issue(code, "listing_parse", "0 game URLs found across all pages", url=LISTING_URL)
        return []

    urls = sorted(urls, key=lambda u: int(u.rstrip("/").split("/")[-1]))
    print(f"  [{code}] Found {len(urls)} listing entries, fetching names...")
    results = []
    for i, url in enumerate(urls, 1):
        m_num = re.search(r'/(\d+)/?$', url)
        number = m_num.group(1) if m_num else None

        html = fetch(url, js_mode=True, code=code, stage="detail_fetch")
        if not html:
            results.append({"game_number": number, "name": None, "url": url, "image_url": None})
            continue
        try:
            soup = BeautifulSoup(html, "html.parser")
            page_text = soup.get_text(separator=" ")
            name = None
            if number:
                m_name = re.search(rf'([\$\w\s,!\'\-&.]+?)\s*#\s*{number}\b', page_text)
                if m_name:
                    candidate = clean(m_name.group(1))
                    if 3 <= len(candidate) <= 100:
                        name = candidate
            if not name:
                log_issue(code, "name_extract", "no 'Name #NNNN' pattern found in page text",
                          url=url)
            image_url = get_page_image(soup, BASE_URL)
            results.append({"game_number": number, "name": name, "url": url,
                             "image_url": image_url})
        except Exception as e:
            log_issue(code, "detail_parse", f"unexpected error: {type(e).__name__}: {e}", url=url)
            results.append({"game_number": number, "name": None, "url": url, "image_url": None})
        if i % 20 == 0:
            print(f"    ...{i}/{len(urls)}")
        time.sleep(0.8)

    print(f"  [{code}] Found {len(results)} entries")
    return results


def scrape_ohio():
    """
    OH: adapted from a working scraper the user ran previously. Listing
    needs JS/scroll to reveal links (matches earlier finding that a
    plain fetch returns empty). Each detail page has RELIABLE metadata
    in hidden <input> fields: id="number" and id="name" — far more
    robust than parsing visible text, confirmed working in the user's
    prior script.
    """
    code = "OH"
    LISTING_URL = "https://www.ohiolottery.com/games/scratch-offs"
    BASE_URL = "https://www.ohiolottery.com"
    URL_PATTERN = re.compile(r'/games/scratch-offs/\$\d+-games?/[^"\'\s#?]+', re.I)

    print(f"  [{code}] Loading listing page")
    html = fetch(LISTING_URL, js_mode=True, code=code, stage="listing_fetch")
    if not html:
        return []
    status = pause_if_challenge(code, LISTING_URL)   # Cloudflare check → solve by hand
    if status == "blocked":
        return []
    if status == "solved":
        html = fetch(LISTING_URL, js_mode=True, code=code, stage="listing_fetch")
        if not html:
            return []

    urls, seen = [], set()
    for m in URL_PATTERN.finditer(html):
        full_url = normalize_url(m.group(0), BASE_URL)
        if full_url.rstrip("/") == LISTING_URL.rstrip("/") or full_url in seen:
            continue
        seen.add(full_url)
        urls.append(full_url)

    if not urls:
        log_issue(code, "listing_parse", "0 game URLs matched — site structure may have "
                  "changed", url=LISTING_URL)
        return []

    print(f"  [{code}] Found {len(urls)} listing entries, fetching hidden-input metadata...")
    results = []
    for i, url in enumerate(urls, 1):
        html = fetch(url, js_mode=True, code=code, stage="detail_fetch")
        if not html:
            results.append({"game_number": None, "name": None, "url": url, "image_url": None})
            continue
        try:
            soup = BeautifulSoup(html, "html.parser")

            def hidden_val(input_id):
                el = soup.find("input", id=input_id)
                v = el.get("value") if el else None
                return v.strip() if v else None

            number = hidden_val("number")
            name = hidden_val("name")
            if not number:
                log_issue(code, "number_extract", "no value in <input id='number'>", url=url)
            if not name:
                log_issue(code, "name_extract", "no value in <input id='name'>", url=url)
            image_url = get_page_image(soup, BASE_URL)
            results.append({"game_number": number, "name": name, "url": url,
                             "image_url": image_url})
        except Exception as e:
            log_issue(code, "detail_parse", f"unexpected error: {type(e).__name__}: {e}", url=url)
            results.append({"game_number": None, "name": None, "url": url, "image_url": None})
        if i % 20 == 0:
            print(f"    ...{i}/{len(urls)}")
        time.sleep(0.8)

    print(f"  [{code}] Found {len(results)} entries")
    return results


def scrape_washington():
    """
    WA: adapted from a working scraper the user ran previously. Games
    are listed across 7 price tabs (TopPrizesRemaining.aspx?price=$N),
    each JS-rendered. Every game has TWO Explorer.aspx?id=NNNN links —
    the first wraps an image (empty text), the second has the real
    game name as its text. Keeping the LAST occurrence per id gives
    the name reliably. No detail-page fetch needed for mapping
    purposes (odds/prizes aren't needed here).
    """
    code = "WA"
    BASE_URL = "https://walottery.com"
    PRIZES_BASE = "https://walottery.com/Scratch/TopPrizesRemaining.aspx"
    EXPLORER_BASE = "https://walottery.com/Scratch/Explorer.aspx"
    PRICE_TABS = ["$1", "$2", "$3", "$5", "$10", "$20", "$30"]

    results_by_id = {}
    for price_tab in PRICE_TABS:
        url = f"{PRIZES_BASE}?price={price_tab}"
        print(f"  [{code}] Loading {price_tab} tab")
        html = fetch(url, js_mode=True, code=code, stage="listing_fetch")
        if not html:
            continue
        try:
            soup = BeautifulSoup(html, "html.parser")
            id_to_link = {}
            for link in soup.find_all("a", href=re.compile(r"Explorer\.aspx\?id=\d+", re.I)):
                m = re.search(r"id=(\d+)", link.get("href", ""))
                if m:
                    id_to_link[m.group(1)] = link  # last occurrence wins = text link
        except Exception as e:
            log_issue(code, "listing_parse", f"parse error on {price_tab} tab: {e}", url=url)
            continue

        new_count = 0
        for gid, link in id_to_link.items():
            if gid in results_by_id:
                continue
            name = clean(link.get_text())
            if not name:
                img = link.find("img")
                if img:
                    name = clean(img.get("alt", ""))
            if not name:
                log_issue(code, "name_extract", "no text or img-alt name found for this id",
                          url=f"{EXPLORER_BASE}?id={gid}", context={"price_tab": price_tab})
            image_url = extract_image(link, BASE_URL)
            results_by_id[gid] = {
                "game_number": gid, "name": name or None,
                "url": f"{EXPLORER_BASE}?id={gid}", "image_url": image_url,
            }
            new_count += 1
        print(f"    +{new_count} new games (total {len(results_by_id)})")
        time.sleep(1)

    if not results_by_id:
        log_issue(code, "listing_parse", "0 games found across all 7 price tabs — site "
                  "structure may have changed")
        return []

    results = list(results_by_id.values())
    print(f"  [{code}] Found {len(results)} entries")
    return results


def scrape_georgia():
    """
    GA: active games are server-rendered inside #instantsGrid as
    <div class="catalog-item" data-game-id="1908" data-price="500">
    with an <a title="BULLDOG BUCKS"> and matching <h4>. Confirmed from
    the user's HTML dump. BUT there's no distinct URL per game — the
    link's href is "#" (a JS modal trigger, not real navigation), so
    every entry shares the listing page URL (same situation as NM).
    This is an Isotope.js-style masonry grid: only cards marked
    class="catalog-item initial-tile" are present on first load; the
    rest load progressively via infinite scroll. CONFIRMED LIVE by the
    user: one continuous scroll-down only ever loads ~18 more items
    then stops — the grid needs the page scrolled from the TOP down to
    the bottom again, repeated 2-3 times with a real multi-second pause
    at the bottom each time, not just scrolling further down from
    wherever it already is. Uses scroll_full_cycles() for this specific
    pattern instead of scroll_until_stable()'s plain continuous scroll.
    """
    code = "GA"
    LISTING_URL = "https://www.galottery.com/en-us/games/scratchers/active-games.html"

    def count_items():
        try:
            return _page.eval_on_selector_all(
                "#instantsGrid .catalog-item", "els => els.length"
            )
        except Exception:
            return 0

    print(f"  [{code}] Loading listing page")
    html = fetch(LISTING_URL, js_mode=False, code=code, stage="listing_fetch")
    if not html:
        return []

    print(f"  [{code}] Running repeated top→bottom scroll cycles...")
    html = scroll_full_cycles(code, count_items, max_cycles=10, stable_after=3,
                               cycle_wait_s=6) or html

    try:
        soup = BeautifulSoup(html, "html.parser")
        items = soup.select("#instantsGrid .catalog-item")
    except Exception as e:
        log_issue(code, "listing_parse", f"parse error: {e}", url=LISTING_URL)
        return []

    if not items:
        log_issue(code, "listing_parse", "0 .catalog-item elements found — site structure "
                  "may have changed", url=LISTING_URL)
        return []

    results, seen = [], set()
    for item in items:
        try:
            gid = item.get("data-game-id")
            if not gid or gid in seen:
                continue
            a = item.select_one("a[title]")
            name = clean(a.get("title")) if a else None
            if not name:
                h4 = item.select_one(".game-title h4")
                name = clean(h4.get_text()) if h4 else None
            if not name:
                log_issue(code, "name_extract", "no title attr or <h4> found", url=LISTING_URL,
                          context={"data_game_id": gid})
                continue
            seen.add(gid)
            image_url = extract_image(item, "https://www.galottery.com")
            results.append({"game_number": gid, "name": name, "url": LISTING_URL,
                             "image_url": image_url})
        except Exception as e:
            log_issue(code, "card_parse", f"unexpected error: {type(e).__name__}: {e}")
            continue

    print(f"  [{code}] Found {len(results)} entries")
    return results


def scrape_new_jersey():
    """
    NJ: from the user's HTML dump. Games render inside
    ".catalog-instants .catalog-item" divs with everything clean:
    <a href="...NNNNN.html" title="Black Opal 7's">, an <h4> with the
    same name, and <p class="game-number">Game #01991</p>. Verified
    live — no per-card text-munging needed, unlike most other states.
    """
    code = "NJ"
    LISTING_URL = "https://www.njlottery.com/en-us/scratch-offs.html"
    BASE_URL = "https://www.njlottery.com"

    print(f"  [{code}] Loading listing page")
    html = fetch(LISTING_URL, js_mode=True, code=code, stage="listing_fetch")
    if not html:
        return []

    try:
        soup = BeautifulSoup(html, "html.parser")
        items = soup.select(".catalog-instants .catalog-item")
    except Exception as e:
        log_issue(code, "listing_parse", f"parse error: {e}", url=LISTING_URL)
        return []

    if not items:
        log_issue(code, "listing_parse", "0 .catalog-item elements found — site structure "
                  "may have changed", url=LISTING_URL)
        return []

    results, seen = [], set()
    for item in items:
        try:
            a = item.select_one("a[title]")
            href = a.get("href") if a else None
            if not href:
                continue
            full_url = normalize_url(href, BASE_URL)
            if full_url in seen:
                continue
            seen.add(full_url)

            name = clean(a.get("title")) if a else None
            if not name:
                h4 = item.find("h4")
                name = clean(h4.get_text()) if h4 else None
            if not name:
                log_issue(code, "name_extract", "no title attr or <h4> found", url=full_url)
                continue

            gn = item.select_one(".game-number")
            number = None
            if gn:
                m = re.search(r'(\d+)', gn.get_text())
                number = m.group(1) if m else None
            if not number:
                log_issue(code, "number_extract", "no .game-number element/digits found",
                          url=full_url)

            image_url = extract_image(item, BASE_URL)
            results.append({"game_number": number, "name": name, "url": full_url,
                             "image_url": image_url})
        except Exception as e:
            log_issue(code, "card_parse", f"unexpected error: {type(e).__name__}: {e}")
            continue

    print(f"  [{code}] Found {len(results)} entries")
    return results


def scrape_new_hampshire():
    """
    NH: from the user's HTML dump. Cards render as
    <div class="game-tile__image-container" style="background-image:
    url('...NH-1706_SIX_FIGURES...')"><a class="game-tile__image-link"
    aria-label="View game details for Six Figures" href="/game/..."></a>
    Name comes from aria-label (reliable, 92/92 in the dump). Number
    comes from the background-image filename's "NH-NNNN_" prefix, but
    that's only present on some images — missing for others, so the
    merge script's fuzzy-name fallback will carry those.
    """
    code = "NH"
    LISTING_URL = "https://www.nhlottery.com/game-collection/in-store"
    BASE_URL = "https://www.nhlottery.com"

    print(f"  [{code}] Loading listing page")
    html = fetch(LISTING_URL, js_mode=True, code=code, stage="listing_fetch")
    if not html:
        return []

    try:
        soup = BeautifulSoup(html, "html.parser")
        links = soup.find_all("a", class_="game-tile__image-link")
    except Exception as e:
        log_issue(code, "listing_parse", f"parse error: {e}", url=LISTING_URL)
        return []

    if not links:
        log_issue(code, "listing_parse", "0 game-tile__image-link elements found — site "
                  "structure may have changed", url=LISTING_URL)
        return []

    results, seen = [], set()
    for link in links:
        try:
            href = link.get("href", "")
            if not href:
                continue
            full_url = normalize_url(href, BASE_URL)
            if full_url in seen:
                continue
            seen.add(full_url)

            aria = link.get("aria-label", "")
            m_name = re.match(r'View game details for (.+)', aria)
            name = clean(m_name.group(1)) if m_name else None
            if not name:
                log_issue(code, "name_extract", "no usable aria-label", url=full_url)
                continue

            number = None
            image_url = None
            container = link.parent
            style = container.get("style", "") if container else ""
            m_img = re.search(r"url\([\"']?(.*?)[\"']?\)", style)
            if m_img:
                image_url = m_img.group(1)
                # Verified against real data: filenames vary a lot —
                # "NH-1706_", "NH_1708_", "NH1673_" (no separator before
                # digits), "NH-_1668_" (double separator). Requiring a
                # separator AFTER the digits (but allowing zero-or-more
                # before) catches all of these while still avoiding
                # false positives like "NH-438x274" (an image dimension,
                # not a game number — no separator follows "438").
                m_num = re.search(r'NH[_-]*(\d{3,4})[_-]', image_url)
                number = m_num.group(1) if m_num else None
            if not number:
                log_issue(code, "number_extract", "no 'NH-NNNN_' pattern in background-image "
                          "filename", url=full_url, context={"image_url": image_url})

            results.append({"game_number": number, "name": name, "url": full_url,
                             "image_url": image_url})
        except Exception as e:
            log_issue(code, "card_parse", f"unexpected error: {type(e).__name__}: {e}")
            continue

    print(f"  [{code}] Found {len(results)} entries")
    return results


def scrape_west_virginia():
    """
    WV: React/MUI app, from the user's HTML dump. Each game is a
    <button class="MuiCard-root" aria-label="MOTHMAN FORTUNE"> with the
    game number in a nested <span class="MuiTypography-caption">.
    No per-game URL — cards are buttons that open a modal, so every
    entry shares the listing URL (same situation as GA/NM). Pagination
    is a MUI page-number control ("Page 1 of 17"), click-based —
    clicks "Next" through all pages using the shared _page session.
    """
    code = "WV"
    LISTING_URL = "https://wvlottery.com/games/scratch-offs"
    MAX_PAGES = 25

    print(f"  [{code}] Loading listing page")
    html = fetch(LISTING_URL, js_mode=True, code=code, stage="listing_fetch")
    if not html:
        return []

    results, seen = [], set()
    page_num = 1
    while page_num <= MAX_PAGES:
        try:
            current_html = _page.content()
            soup = BeautifulSoup(current_html, "html.parser")
            cards = soup.find_all("button", class_=re.compile(r'MuiCard-root'))
        except Exception as e:
            log_issue(code, "listing_parse", f"parse error on page {page_num}: {e}",
                      url=LISTING_URL)
            break

        new_count = 0
        for c in cards:
            try:
                name = clean(c.get("aria-label", ""))
                if not name:
                    continue
                num_span = c.select_one("span.MuiTypography-caption")
                number = clean(num_span.get_text()) if num_span else None
                if not number:
                    log_issue(code, "number_extract", "no .MuiTypography-caption span found",
                              context={"name": name})
                key = number or name
                if key in seen:
                    continue
                seen.add(key)
                image_url = extract_image(c, "https://wvlottery.com")
                results.append({"game_number": number, "name": name, "url": LISTING_URL,
                                 "image_url": image_url})
                new_count += 1
            except Exception as e:
                log_issue(code, "card_parse", f"unexpected error: {type(e).__name__}: {e}")
                continue
        print(f"    page {page_num}: +{new_count} (total {len(results)})")

        clicked = False
        for sel in ["a:has-text('Next')", "nav[aria-label='Pagination'] a"]:
            try:
                btn = _page.locator(sel).first
                if btn.count() > 0 and btn.is_visible():
                    # Confirmed live: WV's "Next" control is an <a> tag, not
                    # a <button> — the earlier button-only selectors never
                    # matched, so the click silently never happened and only
                    # page 1 (8 games) was ever scraped. aria-disabled="true"
                    # marks it unclickable (e.g. "Prev" on page 1).
                    aria_disabled = btn.get_attribute("aria-disabled")
                    if aria_disabled == "true":
                        break
                    btn.scroll_into_view_if_needed()
                    time.sleep(0.3)
                    btn.click()
                    time.sleep(2.5)
                    clicked = True
                    break
            except Exception:
                continue
        if not clicked:
            break
        page_num += 1

    if not results:
        log_issue(code, "listing_parse", "0 games found across all pages", url=LISTING_URL)

    print(f"  [{code}] Found {len(results)} entries")
    return results


def scrape_rhode_island():
    """
    RI: same IGT "catalog-item" pattern as GA/NJ. Cards have
    <img data-gameid="1501" data-game="NAME"> and <h4>NAME</h4>, but
    href is "javascript:void(0);" — a JS modal trigger, not a real
    URL. Every entry shares the listing page URL (same as GA).
    """
    code = "RI"
    LISTING_URL = "https://www.rilot.com/en-us/instantgames.html"
    BASE_URL = "https://www.rilot.com"

    print(f"  [{code}] Loading listing page")
    html = fetch(LISTING_URL, js_mode=True, code=code, stage="listing_fetch")
    if not html:
        return []

    try:
        soup = BeautifulSoup(html, "html.parser")
        items = soup.select(".catalog-instants .catalog-item")
    except Exception as e:
        log_issue(code, "listing_parse", f"parse error: {e}", url=LISTING_URL)
        return []

    if not items:
        log_issue(code, "listing_parse", "0 .catalog-item elements found — site structure "
                  "may have changed", url=LISTING_URL)
        return []

    results, seen = [], set()
    for item in items:
        try:
            img = item.find("img", attrs={"data-gameid": True})
            gid = img.get("data-gameid") if img else None
            if not gid or gid in seen:
                continue
            name = clean(img.get("data-game", "")) if img else None
            if not name:
                h4 = item.find("h4")
                name = clean(h4.get_text()) if h4 else None
            if not name:
                log_issue(code, "name_extract", "no data-game attr or <h4> found",
                          url=LISTING_URL, context={"data_gameid": gid})
                continue
            seen.add(gid)
            image_url = extract_image(item, BASE_URL)
            results.append({"game_number": gid, "name": name, "url": LISTING_URL,
                             "image_url": image_url})
        except Exception as e:
            log_issue(code, "card_parse", f"unexpected error: {type(e).__name__}: {e}")
            continue

    print(f"  [{code}] Found {len(results)} entries")
    return results


def scrape_delaware():
    """
    DE: from the user's HTML dump. Games sit in a "slick" carousel with
    cloned slides for infinite scroll. The real per-game element is the
    INNER <div data-toggle="modal" data-gamenumber="N" data-gamename="X">
    (the outer wrapper div also carries data-gamenumber, so selecting
    on data-gamenumber alone double-counts each game). FIX: 3 games
    (Price is Right / Press Your Luck / Family Feud) share the SAME
    data-gamenumber="528" — a themed 3-pack under one physical game
    number, confirmed by the user's real HTML — so dedup must be keyed
    on data-gamename, not game_number, or 2 of the 3 get silently
    dropped as "duplicates" of each other. No per-game URL — a JS
    modal — so every entry shares the listing URL.
    """
    code = "DE"
    LISTING_URL = "https://www.delottery.com/Instant-Games"

    print(f"  [{code}] Loading listing page")
    html = fetch(LISTING_URL, js_mode=True, code=code, stage="listing_fetch")
    if not html:
        return []

    try:
        soup = BeautifulSoup(html, "html.parser")
        divs = soup.find_all("div", attrs={"data-gamename": True})
    except Exception as e:
        log_issue(code, "listing_parse", f"parse error: {e}", url=LISTING_URL)
        return []

    if not divs:
        log_issue(code, "listing_parse", "0 [data-gamename] divs found — site structure "
                  "may have changed", url=LISTING_URL)
        return []

    results, seen = [], set()
    for d in divs:
        try:
            name = clean(d.get("data-gamename", ""))
            if not name or name in seen:
                continue
            number = d.get("data-gamenumber")
            img = d.find("img", alt=True)
            if not number:
                log_issue(code, "number_extract", "no data-gamenumber on this element",
                          context={"data_gamename": name})
            seen.add(name)
            image_url = None
            if img:
                srcset = img.get("data-srcset") or img.get("srcset") or ""
                first_src = srcset.split(",")[0].strip().split(" ")[0] if srcset else None
                if first_src:
                    image_url = normalize_url(first_src, "https://www.delottery.com")
            results.append({"game_number": number, "name": name, "url": LISTING_URL,
                             "image_url": image_url})
        except Exception as e:
            log_issue(code, "card_parse", f"unexpected error: {type(e).__name__}: {e}")
            continue

    print(f"  [{code}] Found {len(results)} entries")
    return results


def scrape_south_dakota():
    """
    SD: rewritten from the user's REAL card HTML (huge upgrade over
    guessing). Cards are:
        <div data-game-options="[...]" class="...scratchCard...">
          <div class="...image"><a href="{url}"><img src="{img}"></a></div>
          <div class="...scratchCardMiddle">
            <div class="...Title">Name</div>
            <div class="...SubTitle"></div>
          </div>
          ...
          <div class="...buttons"><a href="{url}"><span>Game Details</span></a></div>
        </div>
    Each card has a `data-game-options` attribute — the most reliable
    container selector (unlike class names, which are Next.js CSS-
    module hashes that could change on redeploy; `[class*='...']`
    substring matching on the STABLE part of the name is the fallback
    if data-game-options ever disappears).
    game_number isn't printed anywhere in the card — falls back to the
    image filename pattern (SD-NNNN_ or leading digits).
    Pagination is a "fakePager" — literal numbered <button> elements
    (not real links, "AJAX" in the sense that clicking re-renders via
    JS, no URL change) — clicked by POSITION (the Nth pager button),
    not by text, since text-matching risked colliding with any other
    single/double-digit numbers on the page (prize amounts, remaining
    counts).
    """
    code = "SD"
    LISTING_URL = "https://lottery.sd.gov/scratch-games/"
    BASE_URL = "https://lottery-admin.sd.gov"
    MAX_PAGES = 15

    def extract_cards(html):
        soup = BeautifulSoup(html, "html.parser")
        cards = soup.find_all(attrs={"data-game-options": True})
        if not cards:
            cards = [c for c in soup.select("[class*='__scratchCard']")
                     if "scratchCardMiddle" not in " ".join(c.get("class", []))]
        return cards

    print(f"  [{code}] Loading listing page")
    html = fetch(LISTING_URL, js_mode=True, code=code, stage="listing_fetch")
    if not html:
        return []

    results, seen = [], set()
    page_num = 1
    while page_num <= MAX_PAGES:
        try:
            current_html = _page.content()
            cards = extract_cards(current_html)
        except Exception as e:
            log_issue(code, "listing_parse", f"parse error on page {page_num}: {e}",
                      url=LISTING_URL)
            break

        if not cards:
            if page_num == 1:
                log_issue(code, "listing_parse", "0 cards matched (data-game-options and "
                          "class fallback both failed) — site structure may have changed",
                          url=LISTING_URL)
            break

        new_count = 0
        for card in cards:
            try:
                a = card.select_one("a[href*='/game/']")
                href = a.get("href") if a else None
                if not href or href in seen:
                    continue
                seen.add(href)

                title_el = card.select_one("[class*='Title']")
                # guard against accidentally grabbing an empty SubTitle if it
                # happens to be selected first
                name = clean(title_el.get_text()) if title_el else None
                if not name:
                    img = card.select_one("img")
                    name = clean(img.get("alt", "")) if img else None
                if not name:
                    log_issue(code, "name_extract",
                              "no [class*='Title'] text or usable <img alt> found", url=href)
                    continue

                img = card.select_one("img")
                number = None
                image_url = None
                if img and img.get("src"):
                    image_url = img["src"]
                    m_num = re.search(r'SD-(\d+)[_-]|/(\d+)-', image_url)
                    if m_num:
                        number = m_num.group(1) or m_num.group(2)
                if not number:
                    log_issue(code, "number_extract", "no 'SD-NNNN_' or leading-digit "
                              "pattern in image filename", url=href,
                              context={"image_url": image_url})

                results.append({"game_number": number, "name": name, "url": href,
                                 "image_url": image_url})
                new_count += 1
            except Exception as e:
                log_issue(code, "card_parse", f"unexpected error: {type(e).__name__}: {e}")
                continue

        print(f"    page {page_num}: +{new_count} (total {len(results)})")

        # Click the (page_num)-th fake-pager ball button (0-indexed) to
        # advance — by position, not text, to avoid any collision with
        # other on-page numbers.
        clicked = False
        try:
            pager_buttons = _page.locator("button[class*='fakePager'][class*='ball']")
            count = pager_buttons.count()
            if page_num < count:  # there's a button for the next page
                btn = pager_buttons.nth(page_num)
                btn.scroll_into_view_if_needed()
                time.sleep(0.3)
                btn.click()
                time.sleep(2)
                clicked = True
        except Exception as e:
            log_issue(code, "listing_fetch", f"pager click failed on page {page_num}: {e}")
        if not clicked:
            break
        page_num += 1

    if page_num > MAX_PAGES:
        log_issue(code, "listing_fetch", f"hit safety cap of {MAX_PAGES} pages")

    print(f"  [{code}] Found {len(results)} entries")
    return results


def scrape_kansas():
    """
    KS: from the user's REAL detail-page HTML — a huge upgrade over
    guessing from URL slugs. Each game's own page has a clean labeled
    field: <p>Game Number</p><p>490</p>, and <h1>Rivalry Riches</h1>
    for the name. Listing pagination confirmed live: a numbered-button
    nav with button[aria-label="Next"] (10 pages, ~12 games/page) —
    clicked through fully before the per-game detail-page step.
    """
    code = "KS"
    LISTING_URL = "https://playonkansas.com/games/scratch-and-pull-tabs"
    BASE_URL = "https://playonkansas.com"
    MAX_PAGES = 15

    print(f"  [{code}] Loading listing page")
    html = fetch(LISTING_URL, js_mode=True, code=code, stage="listing_fetch")
    if not html:
        return []

    # Confirmed live via real HTML: pagination is a numbered-button nav
    # (data-testid="scratch-and-pull-tabs-pagination") with a
    # button[aria-label="Next"] control — click through all pages here,
    # BEFORE moving to the per-game detail-page step below.
    urls, seen = [], set()
    page_num = 1
    while page_num <= MAX_PAGES:
        try:
            current_html = _page.content()
            soup = BeautifulSoup(current_html, "html.parser")
            links = soup.find_all("a", href=re.compile(r"/games/scratch-and-pull-tabs/[a-z0-9-]+$"))
        except Exception as e:
            log_issue(code, "listing_parse", f"parse error on page {page_num}: {e}",
                      url=LISTING_URL)
            break

        new_count = 0
        for link in links:
            href = link.get("href", "")
            full_url = normalize_url(href, BASE_URL)
            if full_url not in seen:
                seen.add(full_url)
                urls.append(full_url)
                new_count += 1
        print(f"    page {page_num}: +{new_count} (total {len(urls)})")

        clicked = False
        try:
            btn = _page.locator("button[aria-label='Next']").first
            if btn.count() > 0 and btn.is_visible():
                disabled = btn.get_attribute("disabled") is not None
                if not disabled:
                    btn.scroll_into_view_if_needed()
                    time.sleep(0.3)
                    btn.click()
                    time.sleep(2.5)
                    clicked = True
        except Exception as e:
            log_issue(code, "listing_fetch", f"pager click failed on page {page_num}: {e}")
        if not clicked:
            break
        page_num += 1

    if page_num > MAX_PAGES:
        log_issue(code, "listing_fetch", f"hit safety cap of {MAX_PAGES} pages")

    if not urls:
        log_issue(code, "listing_parse", "0 game links found — site structure may have "
                  "changed", url=LISTING_URL)
        return []

    print(f"  [{code}] Found {len(urls)} listing entries, fetching detail pages...")
    results = []
    for i, url in enumerate(urls, 1):
        html = fetch(url, js_mode=True, code=code, stage="detail_fetch")
        if not html:
            results.append({"game_number": None, "name": None, "url": url, "image_url": None})
            continue
        try:
            soup = BeautifulSoup(html, "html.parser")
            h1 = soup.find("h1")
            name = clean(h1.get_text()) if h1 else None
            if not name:
                log_issue(code, "name_extract", "no <h1> found on detail page", url=url)

            number = None
            for p in soup.find_all("p", string="Game Number"):
                sib = p.find_next_sibling("p")
                if sib:
                    number = clean(sib.get_text())
                    break
            if not number:
                log_issue(code, "number_extract", "no 'Game Number' label/value pair found",
                          url=url)

            image_url = get_page_image(soup, BASE_URL)
            results.append({"game_number": number, "name": name, "url": url,
                             "image_url": image_url})
        except Exception as e:
            log_issue(code, "detail_parse", f"unexpected error: {type(e).__name__}: {e}", url=url)
            results.append({"game_number": None, "name": None, "url": url, "image_url": None})
        time.sleep(0.8)

    print(f"  [{code}] Found {len(results)} entries")
    return results


def scrape_florida():
    """
    FL: from the user's real HTML — "Displaying 1-12 of 84 results"
    with a "View More" button (AJAX — clicking appends more cards to
    the SAME list rather than navigating). Each card has TWO links to
    the same URL (an accessibility-hidden image link with no text,
    and the real name link in the <h3>) — same dedup-by-URL logic as
    scrape_generic, applied here since this needs a click-loop that
    scrape_generic doesn't support.
    """
    code = "FL"
    LISTING_URL = "https://floridalottery.com/games/scratch-offs"
    BASE_URL = "https://floridalottery.com"
    CARD_HREF_RE = re.compile(r'/games/scratch-offs/view\?id=\d+')
    MAX_CLICKS = 20

    print(f"  [{code}] Loading listing page")
    html = fetch(LISTING_URL, js_mode=True, code=code, stage="listing_fetch")
    if not html:
        return []

    def extract_all(current_html):
        """Returns dict {url: {name, number}} — re-parses the WHOLE page
        each time (View More appends to the same list, doesn't replace
        it), so later calls naturally pick up everything seen so far
        plus whatever new cards just got appended."""
        soup = BeautifulSoup(current_html, "html.parser")
        by_url = {}
        empty_seen = set()
        for a in soup.find_all("a", href=CARD_HREF_RE):
            href = a.get("href", "")
            full_url = normalize_url(href, BASE_URL)
            if full_url in by_url:
                continue
            name = clean(a.get_text())
            if not name:
                empty_seen.add(full_url)
                continue
            m = re.search(r'id=(\d+)', href)
            number = m.group(1) if m else None
            by_url[full_url] = {"name": name, "number": number}
        return by_url, empty_seen

    target_total = None
    try:
        soup = BeautifulSoup(html, "html.parser")
        status = soup.find(attrs={"role": "status"})
        if status:
            m = re.search(r'of\s+([\d,]+)\s+results', status.get_text())
            if m:
                target_total = int(m.group(1).replace(",", ""))
                print(f"    site reports {target_total} total games")
    except Exception:
        pass

    clicks = 0
    while clicks < MAX_CLICKS:
        try:
            current_html = _page.content()
        except Exception as e:
            log_issue(code, "listing_fetch", f"couldn't read page content: {e}")
            break
        by_url, _ = extract_all(current_html)
        print(f"    after {clicks} click(s): {len(by_url)} games found"
              + (f" (target {target_total})" if target_total else ""))

        if target_total and len(by_url) >= target_total:
            break

        clicked = False
        try:
            btn = _page.get_by_text("View More", exact=True).first
            if btn.count() > 0 and btn.is_visible():
                btn.scroll_into_view_if_needed()
                time.sleep(0.3)
                btn.click()
                time.sleep(2.5)
                clicked = True
        except Exception as e:
            log_issue(code, "listing_fetch", f"'View More' click failed on attempt "
                      f"{clicks + 1}: {e}")
        if not clicked:
            break
        clicks += 1

    try:
        final_html = _page.content()
    except Exception:
        final_html = html
    by_url, empty_seen = extract_all(final_html)

    if target_total and len(by_url) < target_total:
        log_issue(code, "listing_fetch",
                  f"only found {len(by_url)}/{target_total} games after {clicks} 'View More' "
                  f"clicks (hit MAX_CLICKS={MAX_CLICKS} or button stopped working)",
                  url=LISTING_URL)

    for url in empty_seen:
        if url not in by_url:
            log_issue(code, "card_parse", "name was empty in every candidate link for this "
                      "URL", url=url)

    results = []
    for url, info in by_url.items():
        if not info["number"]:
            log_issue(code, "number_extract", "no id= found in URL", url=url)
        results.append({"game_number": info["number"], "name": info["name"], "url": url,
                         "image_url": None})

    print(f"  [{code}] Found {len(results)} entries")
    return results


def scrape_connecticut():
    """
    CT: from the user's real HTML — much cleaner than first assumed.
    Cards are <a class="...card" href="/games/scratch-games/1891">
    with <h3 class="...cardName">$10 MONOPOLY</h3> — no text-stripping
    needed at all, name comes straight from that element. Confirmed:
    the "?n=" URL-param trick from an earlier attempt did NOT work
    live (only returned 12) — this is a genuine AJAX "Load More"/"View
    More" button like FL, so uses the same click-loop + full-reparse
    pattern (each click appends to the same list rather than
    replacing it).
    """
    code = "CT"
    LISTING_URL = "https://ctlottery.com/games/scratch-games"
    BASE_URL = "https://ctlottery.com"
    CARD_HREF_RE = re.compile(r'/games/scratch-games/\d+/?$')
    # Confirmed live via a fresh ?n=84 fetch: the button's exact visible
    # text is "Load More Games" (not just "Load More") — that's why the
    # earlier exact=True match against "Load More" failed silently and
    # only page 1 (12 games) ever got scraped. Also confirmed the ?n=
    # param is CLIENT-SIDE only (fetching ?n=84 directly still returned
    # just 12 games) — genuine clicking is required, no URL shortcut.
    BUTTON_TEXTS = ["Load More Games", "Load More", "View More", "Show More"]
    MAX_CLICKS = 20

    print(f"  [{code}] Loading listing page")
    html = fetch(LISTING_URL, js_mode=True, code=code, stage="listing_fetch")
    if not html:
        return []

    def extract_all(current_html):
        soup = BeautifulSoup(current_html, "html.parser")
        by_url = {}
        for a in soup.find_all("a", href=CARD_HREF_RE):
            href = a.get("href", "")
            full_url = normalize_url(href, BASE_URL)
            if full_url in by_url:
                continue
            name_el = a.select_one("[class*='cardName']")
            name = clean(name_el.get_text()) if name_el else None
            if not name:
                continue
            m = re.search(r'/scratch-games/(\d+)', href)
            number = m.group(1) if m else None
            image_url = None
            img = a.select_one("img")
            if img and img.get("src"):
                image_url = img["src"] if img["src"].startswith("http") else \
                    normalize_url(img["src"], BASE_URL)
            by_url[full_url] = {"name": name, "number": number, "image_url": image_url}
        return by_url

    clicks = 0
    last_count = 0
    while clicks < MAX_CLICKS:
        try:
            current_html = _page.content()
        except Exception as e:
            log_issue(code, "listing_fetch", f"couldn't read page content: {e}")
            break
        by_url = extract_all(current_html)
        print(f"    after {clicks} click(s): {len(by_url)} games found")

        if len(by_url) == last_count and clicks > 0:
            break  # no new games appeared after the last click — done
        last_count = len(by_url)

        clicked = False
        for text in BUTTON_TEXTS:
            try:
                btn = _page.get_by_text(text, exact=True).first
                if btn.count() > 0 and btn.is_visible():
                    btn.scroll_into_view_if_needed()
                    time.sleep(0.3)
                    btn.click()
                    time.sleep(2.5)
                    clicked = True
                    break
            except Exception:
                continue
        if not clicked:
            # fallback: substring match, in case the real text has extra
            # whitespace/punctuation not caught by the exact-match list above
            for text in BUTTON_TEXTS:
                try:
                    btn = _page.get_by_text(text, exact=False).first
                    if btn.count() > 0 and btn.is_visible():
                        btn.scroll_into_view_if_needed()
                        time.sleep(0.3)
                        btn.click()
                        time.sleep(2.5)
                        clicked = True
                        break
                except Exception:
                    continue
        if not clicked:
            break
        clicks += 1

    # Extra settle time before the final read — the last click's newly
    # appended cards may still be mid-render (images/attrs not fully set)
    # when we grab content immediately, which was producing a truncated
    # last entry.
    time.sleep(1.5)
    try:
        final_html = _page.content()
    except Exception:
        final_html = html
    by_url = extract_all(final_html)
    # drop any entry that came through with a number but no real name (or
    # vice versa) — a genuinely incomplete/still-rendering card, not a
    # usable result
    by_url = {u: info for u, info in by_url.items() if info.get("name") and len(info["name"]) > 1}

    if not by_url:
        log_issue(code, "listing_parse", "0 games found — site structure may have changed",
                  url=LISTING_URL)

    results = []
    for url, info in by_url.items():
        if not info["number"]:
            log_issue(code, "number_extract", "no digits in URL", url=url)
        results.append({"game_number": info["number"], "name": info["name"], "url": url,
                         "image_url": info["image_url"]})

    print(f"  [{code}] Found {len(results)} entries")
    return results


def scrape_new_york():
    """
    NY: from the user's real HTML — the page has a "Filter by price"
    button group ($1, $2, $3, $5, $10, $20, $30) with NO "All" option,
    and the default view (confirmed: "$1" shown as aria-pressed=true)
    only shows the $1 tier's games. Full catalog requires clicking
    through all 7 price buttons and accumulating results across each.
    Card: <a href="/scratch-off-game?game=1711"><div class="...Title...">
    MONEY BAGS</div><div class="...Number...">Game # 1711</div></a> —
    clean name/number, no text-munging needed.
    """
    code = "NY"
    LISTING_URL = "https://nylottery.ny.gov/scratch-off-games"
    BASE_URL = "https://nylottery.ny.gov"
    CARD_HREF_RE = re.compile(r'/scratch-off-game\?game=\d+')
    PRICE_LABELS = ["$1", "$2", "$3", "$5", "$10", "$20", "$30"]

    print(f"  [{code}] Loading listing page")
    html = fetch(LISTING_URL, js_mode=True, code=code, stage="listing_fetch")
    if not html:
        return []

    def extract_current():
        try:
            current_html = _page.content()
        except Exception as e:
            log_issue(code, "listing_fetch", f"couldn't read page content: {e}")
            return {}
        soup = BeautifulSoup(current_html, "html.parser")
        by_url = {}
        for a in soup.find_all("a", href=CARD_HREF_RE):
            href = a.get("href", "")
            full_url = normalize_url(href, BASE_URL)
            title_el = a.select_one("[class*='Title']")
            name = clean(title_el.get_text()) if title_el else None
            if not name:
                continue
            num_el = a.select_one("[class*='Number']")
            number = None
            if num_el:
                m = re.search(r'(\d+)', num_el.get_text())
                number = m.group(1) if m else None
            if not number:
                m = re.search(r'game=(\d+)', href)
                number = m.group(1) if m else None
            image_url = None
            img = a.select_one("img")
            if img and img.get("src"):
                image_url = img["src"] if img["src"].startswith("http") else \
                    normalize_url(img["src"], BASE_URL)
            by_url[full_url] = {"name": name, "number": number, "image_url": image_url}
        return by_url

    all_games = {}
    for price in PRICE_LABELS:
        try:
            # Scoped to button.page-button (not any element with matching
            # text, to avoid a price figure inside a game card), AND an
            # anchored regex (not a plain substring) so "$1" doesn't also
            # match the "$10" button.
            exact_price_re = re.compile(r'^\$' + re.escape(price.lstrip('$')) + r'$')
            btn = _page.locator("button.page-button", has_text=exact_price_re).first
            if btn.count() > 0 and btn.is_visible():
                btn.scroll_into_view_if_needed()
                time.sleep(0.3)
                btn.click()
                time.sleep(2)
            else:
                log_issue(code, "listing_fetch", f"price filter button '{price}' not found "
                          "or not visible")
                continue
        except Exception as e:
            log_issue(code, "listing_fetch", f"couldn't click price filter '{price}': {e}")
            continue

        batch = extract_current()
        new_count = sum(1 for u in batch if u not in all_games)
        all_games.update(batch)
        print(f"    {price} tab: +{new_count} new (total {len(all_games)})")

    if not all_games:
        log_issue(code, "listing_parse", "0 games found across any price tab", url=LISTING_URL)
        return []

    results = []
    for url, info in all_games.items():
        if not info["number"]:
            log_issue(code, "number_extract", "no number found in card or URL", url=url)
        results.append({"game_number": info["number"], "name": info["name"], "url": url,
                         "image_url": info["image_url"]})

    print(f"  [{code}] Found {len(results)} entries")
    return results


def scrape_mississippi():
    """
    MS: from the user's real HTML — cards are image-only links
    (<div class="gamebox"><a href="/instantgames/{slug}/"><picture>...
    </picture></a></div>), no visible name or number text anywhere.
    Name is derived from the URL slug (same approach as ID/NH — the
    merge script's fuzzy-name fallback only needs a decent overlap,
    not exact). No game_number exists on this site at all.
    Confirmed the listing loads more cards on scroll ("on wheel scroll
    pr data load hota ha") — uses scroll_full_cycles() like GA since a
    single continuous scroll wasn't enough there either.
    """
    code = "MS"
    LISTING_URL = "https://www.mslottery.com/gamestatus/active/"
    BASE_URL = "https://www.mslottery.com"
    HREF_PATTERN = re.compile(r"/instantgames/([a-z0-9-]+)/?$")

    def slug_to_name(slug):
        name = slug.replace("-", " ").title()
        name = re.sub(r'(\d)S\b', r'\1s', name)
        return clean(name)

    def count_links():
        try:
            return _page.eval_on_selector_all(
                "a[href*='/instantgames/']", "els => els.length"
            )
        except Exception:
            return 0

    print(f"  [{code}] Loading listing page")
    html = fetch(LISTING_URL, js_mode=False, code=code, stage="listing_fetch")
    if not html:
        return []

    print(f"  [{code}] Scrolling to load full catalog...")
    html = scroll_full_cycles(code, count_links, max_cycles=8, stable_after=3,
                               cycle_wait_s=3) or html

    try:
        soup = BeautifulSoup(html, "html.parser")
        links = soup.select(".gamebox a[href*='/instantgames/']")
    except Exception as e:
        log_issue(code, "listing_parse", f"parse error: {e}", url=LISTING_URL)
        return []

    if not links:
        log_issue(code, "listing_parse", "0 .gamebox links found — site structure may have "
                  "changed", url=LISTING_URL)
        return []

    results, seen = [], set()
    for link in links:
        try:
            href = link.get("href", "")
            m = HREF_PATTERN.search(href)
            slug = m.group(1) if m else None
            if not slug:
                continue
            full_url = normalize_url(href, BASE_URL)
            if full_url in seen:
                continue
            seen.add(full_url)
            name = slug_to_name(slug)
            image_url = extract_image(link, BASE_URL)
            results.append({"game_number": None, "name": name, "url": full_url,
                             "image_url": image_url})
        except Exception as e:
            log_issue(code, "card_parse", f"unexpected error: {type(e).__name__}: {e}")
            continue

    print(f"  [{code}] Found {len(results)} entries (names derived from URL slugs — "
          f"no game_number exists on this site, rely on fuzzy name match)")
    return results


def scrape_oklahoma():
    """
    OK — https://www.lottery.ok.gov/scratchers   (STATE IS AN INFERENCE — see below)
    Built from the user's React/MUI ("engage") card dump:
        <a href="/games/scratchers/858-cash-flash"><p>Cash Flash</p>
           <p>TOP PRIZE</p><p>$100,000</p><p>PRICE:<span>$10</span></p><img ...>
    The game number is the leading digits of the URL slug (the detail page's
    "GAME NUMBER 858" confirms it) so NO detail fetches are needed. Name = the
    first <p> in the link; the site root is read from the live page URL.
    Why Oklahoma: the same "/games/scratchers/{number}-{slug}" pattern was seen
    on OK's homepage featured links earlier, and ctfassets images + engage
    classes match the vendor platform KS/WV also use. If this is another
    state, change LISTING_URL/code (nothing else is OK-specific).
    Caveats: (1) OK sits behind CloudFront that returned 403 to plain fetches —
    this runs in the same real-Chrome session, but if the page text says
    "403"/"Access Denied" it is logged and nothing is saved. (2) Pagination
    isn't visible in the dump: a "Next" button is tried after each page and
    duplicates stop the loop, but verify the count on the first run.
    """
    from urllib.parse import urlparse
    code = "OK"
    LISTING_URL = "https://www.lottery.ok.gov/scratchers"
    HREF_RE = re.compile(r"/games/scratchers/(\d+)-[a-z0-9-]+/?$", re.I)
    MAX_PAGES = 15

    print(f"  [{code}] Loading listing page")
    html = fetch(LISTING_URL, js_mode=True, code=code, stage="listing_fetch")
    if not html:
        return []
    if len(html) < 3000 and re.search(r"403|access denied|request blocked", html, re.I):
        log_issue(code, "listing_fetch", "looks like a CloudFront/WAF block page — nothing "
                  "to parse", url=LISTING_URL, context={"html_head": html[:200]})
        return []

    try:
        u = urlparse(_page.url)
        BASE_URL = f"{u.scheme}://{u.netloc}"
    except Exception:
        BASE_URL = "https://www.lottery.ok.gov"

    results_by_url = {}
    page_num = 1
    while page_num <= MAX_PAGES:
        try:
            soup = BeautifulSoup(_page.content(), "html.parser")
            links = soup.find_all("a", href=HREF_RE)
        except Exception as e:
            log_issue(code, "listing_parse", f"parse error on page {page_num}: {e}",
                      url=LISTING_URL)
            break

        new_count = 0
        for a in links:
            try:
                href = a.get("href", "")
                full_url = normalize_url(href, BASE_URL)
                if full_url in results_by_url:
                    continue
                first_p = a.find("p")
                name = clean(first_p.get_text()) if first_p else ""
                if not name:
                    continue  # image-only duplicate link; the text link may follow
                number = HREF_RE.search(href).group(1)
                results_by_url[full_url] = {
                    "game_number": number, "name": name, "url": full_url,
                    "image_url": extract_image(a, BASE_URL),
                }
                new_count += 1
            except Exception as e:
                log_issue(code, "card_parse", f"unexpected error: {type(e).__name__}: {e}",
                          context={"card_html": str(a)[:200]})
                continue
        print(f"    page {page_num}: +{new_count} (total {len(results_by_url)})")
        if new_count == 0:
            if page_num == 1:
                log_issue(code, "listing_parse", "0 game links matched on the first page — "
                          "site structure may have changed", url=LISTING_URL)
            break

        clicked = False
        for sel in ["button[aria-label='Next']", "a[aria-label='Next']",
                    "button[aria-label*='next' i]", "a[aria-label*='next' i]"]:
            try:
                btn = _page.locator(sel).first
                if btn.count() > 0 and btn.is_visible() and \
                        btn.get_attribute("disabled") is None and \
                        btn.get_attribute("aria-disabled") != "true":
                    btn.scroll_into_view_if_needed()
                    time.sleep(0.3)
                    btn.click()
                    time.sleep(2.5)
                    clicked = True
                    break
            except Exception:
                continue
        if not clicked:
            break
        page_num += 1

    if page_num > MAX_PAGES:
        log_issue(code, "listing_fetch", f"hit safety cap of {MAX_PAGES} pages")

    results = list(results_by_url.values())
    print(f"  [{code}] Found {len(results)} entries")
    return results


def scrape_dc():
    """
    DC — https://dclottery.com/dc-scratchers
    Verified from the user's real HTML dump (Drupal teaser cards):
      article.node--game-scratchers
        h3.teaser__title .field--name-title       -> name   (a.teaser__image -> href)
        .field_game_number .field__item            -> game number
        .field--name-field-price                   -> price
        .field--name-field-top-prize .field__item  -> top prize
        .new-banner / a.second-chance              -> is_new / second_chance flags
        .teaser__image-background style=url(...)   -> image
    "Load more" Drupal views pager: ?page=N only returns duplicates
    (user-confirmed) so the button is clicked via click_load_more() and the
    whole page re-parsed. Caveat: the button label is assumed to contain
    "Load more" (plus the standard Drupal js-pager selectors).
    """
    code = "DC"
    LISTING_URL = "https://dclottery.com/dc-scratchers"
    BASE_URL = "https://dclottery.com"
    STYLE_URL_RE = re.compile(r"url\(\s*['\"]?([^'\")]+?)['\"]?\s*\)")

    def count_cards():
        return _page.eval_on_selector_all("article.node--game-scratchers",
                                          "els => els.length")

    print(f"  [{code}] Loading listing page")
    html = fetch(LISTING_URL, js_mode=False, code=code, stage="listing_fetch")
    if not html:
        return []
    try:
        if count_cards() == 0:
            time.sleep(3)  # Drupal behaviours may still be attaching
    except Exception:
        pass

    click_load_more(
        code, count_cards,
        button_texts=["Load more"],
        button_selectors=["ul.js-pager__items a", "li.pager__item a[rel='next']",
                          "a[title*='more' i]"],
        max_clicks=20,
    )

    try:
        soup = BeautifulSoup(_page.content(), "html.parser")
        articles = soup.select("article.node--game-scratchers")
    except Exception as e:
        log_issue(code, "listing_parse", f"parse error: {e}", url=LISTING_URL)
        return []
    if not articles:
        log_issue(code, "listing_parse", "0 article.node--game-scratchers found — site "
                  "structure may have changed", url=LISTING_URL)
        return []

    def txt(art, sel):
        el = art.select_one(sel)
        return clean(el.get_text()) if el else None

    results, seen = [], set()
    for art in articles:
        try:
            title_a = art.select_one("h3.teaser__title a")
            img_a = art.select_one("a.teaser__image")
            href = (title_a.get("href") if title_a else None) or \
                   (img_a.get("href") if img_a else None)
            if not href:
                log_issue(code, "card_parse", "no href on title or image link",
                          context={"card_html": str(art)[:200]})
                continue
            full_url = normalize_url(href, BASE_URL)
            if full_url in seen:
                continue

            name = txt(art, "h3.teaser__title .field--name-title")
            if not name and title_a:
                name = clean(title_a.get_text())
            if not name and img_a:
                name = clean(img_a.get("title", ""))
            if not name:
                log_issue(code, "name_extract", "no title span / link text / title attr",
                          url=full_url)
                continue

            number = None
            num_el = art.select_one(".field_game_number .field__item")
            if num_el:
                m = re.search(r"\d+", num_el.get_text())
                number = m.group(0) if m else None
            if not number:
                log_issue(code, "number_extract", "no .field_game_number .field__item digits",
                          url=full_url, context={"name": name})

            image_url = None
            bg = art.select_one(".teaser__image-background")
            if bg:
                m_img = STYLE_URL_RE.search(bg.get("style", ""))
                if m_img:
                    image_url = abs_url(m_img.group(1), BASE_URL)
            image_url = image_url or img_of(art, BASE_URL)
            if not image_url:
                log_issue(code, "image_extract", "no background-image / <img> found",
                          url=full_url, context={"name": name})

            seen.add(full_url)
            results.append({
                "game_number": number, "name": name, "url": full_url, "image_url": image_url,
                "price": txt(art, ".field--name-field-price"),
                "top_prize": txt(art, ".field--name-field-top-prize .field__item"),
                "is_new": bool(art.select_one(".new-banner")),
                "second_chance": bool(art.select_one("a.second-chance")),
            })
        except Exception as e:
            log_issue(code, "card_parse", f"unexpected error: {type(e).__name__}: {e}",
                      context={"card_html": str(art)[:200]})
            continue

    print(f"  [{code}] Found {len(results)} entries")
    return results


def scrape_missouri():
    """
    MO — https://www.molottery.com/scratchers-list.do  (fallback: the
    www.winprizes.molottery.com mirror the user's Cloudflare-protected run used)
    Verified from the user's real HTML dump + working scraper. Per game:
      .scratchers-list__item
        .scratchers-list__num "# 568"             -> game number
        .scratchers-list__title span (else img alt) -> name
        .scratchers-list__image img               -> image
        .scratchers-list__top "Top Prize: $…"     -> top_prize
        .scratchers-list__feature  (subtitle/value pairs) -> price, start/end date,
                                                    total_won, total_unclaimed
        .scratchers-list__table tbody tr          -> prizes [{prize,total,unclaimed}]
    Per-game URL: the in-item "Game Details" link when present, else
    <live origin>/scratchers.do?method=d&game=NNN.
    Bot check: if a Cloudflare page appears, solve it in the open browser — it
    continues by itself (pause_if_challenge). The session cookie is kept in
    ./browser_profile for the next run.
    """
    code = "MO"
    LISTING_URLS = ["https://www.molottery.com/scratchers-list.do",
                    "https://www.winprizes.molottery.com/scratchers-list.do"]

    def parse(html):
        return BeautifulSoup(html, "html.parser").select(".scratchers-list__item")

    items, listing_url = [], None
    for lu in LISTING_URLS:
        print(f"  [{code}] Loading {lu}")
        html = fetch(lu, js_mode=False, code=code, stage="listing_fetch")
        if not html:
            continue
        status = pause_if_challenge(code, lu)
        if status == "blocked":
            continue
        if status == "solved":
            html = fetch(lu, js_mode=False, code=code, stage="listing_fetch") or html
        try:
            items = parse(html)
            if not items:
                log_issue(code, "listing_fetch", "0 items on static fetch — retrying with JS "
                          "mode", url=lu)
                html = fetch(lu, js_mode=True, code=code, stage="listing_fetch")
                items = parse(html) if html else []
        except Exception as e:
            log_issue(code, "listing_parse", f"parse error: {e}", url=lu)
            items = []
        if items:
            listing_url = lu
            break

    if not items:
        log_issue(code, "listing_parse", "0 .scratchers-list__item found on any listing URL — "
                  "site structure changed or bot check not passed", url=LISTING_URLS[0])
        return []

    from urllib.parse import urlparse
    try:
        u = urlparse(_page.url)
        ORIGIN = f"{u.scheme}://{u.netloc}"
    except Exception:
        ORIGIN = "https://www.molottery.com"

    FEATURE_KEYS = {"ticket price": "price", "start date": "start_date", "end date": "end_date",
                    "total won": "total_won", "total unclaimed": "total_unclaimed"}
    results, seen = [], set()
    for item in items:
        try:
            num_el = item.select_one(".scratchers-list__num")
            number = None
            if num_el:
                m = re.search(r"\d+", num_el.get_text())
                number = m.group(0) if m else None

            title_el = item.select_one(".scratchers-list__title span") or \
                       item.select_one(".scratchers-list__title")
            name = clean(title_el.get_text()) if title_el else None
            if not name:
                img = item.select_one(".scratchers-list__image img")
                name = clean(img.get("alt", "")) if img else None
            if not name:
                log_issue(code, "name_extract", "no .scratchers-list__title text or img alt",
                          url=listing_url, context={"number": number})
                continue
            if not number:
                log_issue(code, "number_extract", "no digits in .scratchers-list__num",
                          url=listing_url, context={"name": name})

            link = item.select_one("a[href*='game=']")
            if link:
                url = abs_url(link["href"], ORIGIN)
            elif number:
                url = f"{ORIGIN}/scratchers.do?method=d&game={number}"
            else:
                url = listing_url

            key = number or name
            if key in seen:
                continue
            seen.add(key)

            image_url = img_of(item.select_one(".scratchers-list__image") or item, ORIGIN)
            if not image_url:
                log_issue(code, "image_extract", "no <img> in .scratchers-list__image",
                          url=url, context={"name": name})

            entry = {"game_number": number, "name": name, "url": url, "image_url": image_url}
            top = item.select_one(".scratchers-list__top")
            entry["top_prize"] = clean(re.sub(r"Top Prize:?", "", top.get_text(),
                                              flags=re.I)) if top else None
            for f in item.select(".scratchers-list__feature"):
                label = f.select_one(".scratchers-list__subtitle")
                value = f.select_one(".scratchers-list__value")
                if not (label and value):
                    continue
                lab = clean(label.get_text()).rstrip(":").lower()
                for k, field in FEATURE_KEYS.items():
                    if k in lab:
                        entry[field] = clean(value.get_text())
            prizes = []
            for row in item.select(".scratchers-list__table tbody tr"):
                cells = [clean(c.get_text()) for c in row.find_all("td")]
                if len(cells) >= 3:
                    prizes.append({"prize": cells[0], "total": cells[1], "unclaimed": cells[2]})
            entry["prizes"] = prizes
            results.append(entry)
        except Exception as e:
            log_issue(code, "card_parse", f"unexpected error: {type(e).__name__}: {e}",
                      context={"card_html": str(item)[:200]})
            continue

    print(f"  [{code}] Found {len(results)} entries")
    return results


def _md_parse(html, base, listing_url, code="MD"):
    """Parse MD ticket <li>s (same markup on the page and on the AJAX endpoint —
    verified against the user's md.html: 91 tickets, all selectors present).
    Returns entries with name/number/image plus price, top prize (+remaining),
    odds, launch date and the per-game prize table."""
    soup = BeautifulSoup(html, "html.parser")
    lis = soup.select("ul.tickets li.ticket") or soup.select("li.ticket")
    out, seen = [], set()
    for li in lis:
        try:
            number = None
            gn = li.select_one(".gamenumber")
            if gn:
                mm = re.search(r"\d+", gn.get_text())
                number = mm.group(0) if mm else None
            if not number:
                mm = re.match(r"ticket_(\d+)", li.get("id", ""))
                number = mm.group(1) if mm else None
            if not number or number in seen:
                continue
            name_el = li.select_one(".header .name") or li.select_one(".name")
            name = clean(name_el.get_text()) if name_el else None
            if not name:
                log_issue(code, "name_extract", "no .name found", url=listing_url,
                          context={"ticket_id": li.get("id")})
                continue
            seen.add(number)

            def t(sel):
                el = li.select_one(sel)
                return clean(el.get_text()) if el else None

            image_url = img_of(li.select_one(".art"), base)
            if not image_url:
                a = li.select_one(".art a.magnific-img")
                image_url = abs_url(a.get("href"), base) if a and a.get("href") else None
            if not image_url:
                log_issue(code, "image_extract", "no .art img / magnific link", url=listing_url,
                          context={"number": number, "name": name})

            prizes = []
            for row in li.select(f"#prize_details_{number} table tbody tr"):
                cells = [clean(c.get_text()) for c in row.find_all("td")]
                if len(cells) >= 3:
                    prizes.append({"prize": cells[0], "start": cells[1], "remaining": cells[2]})

            out.append({
                "game_number": number, "name": name, "url": listing_url, "image_url": image_url,
                "price": t(".price"), "top_prize": t(".topprize"),
                "top_prize_remaining": t(".topremaining"), "overall_odds": t(".probability"),
                "launch_date": t(".launchdate"), "prizes": prizes,
            })
        except Exception as e:
            log_issue(code, "card_parse", f"unexpected error: {type(e).__name__}: {e}",
                      context={"card_html": str(li)[:200]})
    return out


def scrape_maryland():
    """
    MD — https://www.mdlottery.com/games/scratch-offs/
    Two paths, same parser (_md_parse):
    1) PRIMARY: the site's own AJAX endpoint
         /wp-admin/admin-ajax.php?action=jquery_shortcode&shortcode=scratch_offs
       (taken from the user's working scraper) returns EVERY ticket in one
       request, so no Load More clicking is needed. Uses `requests`.
    2) FALLBACK (endpoint blocked / `requests` missing / 0 tickets): open the
       page in the browser and click Load More via click_load_more().
    Markup verified on the user's md.html: ul.tickets li.ticket#ticket_NNN,
    .header .name, .price, .gamenumber, .topprize, .topremaining, .probability,
    .launchdate, .art img, #prize_details_NNN table (Prize/Start/Remaining).
    No per-game URL (JS lightbox) — every entry shares the listing URL.
    """
    code = "MD"
    LISTING_URL = "https://www.mdlottery.com/games/scratch-offs/"
    BASE_URL = "https://www.mdlottery.com"
    AJAX_URL = ("https://www.mdlottery.com/wp-admin/admin-ajax.php"
                "?action=jquery_shortcode&shortcode=scratch_offs")
    AJAX_HEADERS = {
        "User-Agent": CI_USER_AGENT if CI_MODE else ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.mdlottery.com/scratch-offs/",
        "X-Requested-With": "XMLHttpRequest",
    }

    results = []
    if requests is not None:
        print(f"  [{code}] Fetching AJAX endpoint (all tickets in one request)")
        try:
            r = requests.get(AJAX_URL, headers=AJAX_HEADERS, timeout=30)
            r.raise_for_status()
            results = _md_parse(r.text, BASE_URL, LISTING_URL, code)
            print(f"    AJAX endpoint: {len(results)} tickets")
        except Exception as e:
            log_issue(code, "listing_fetch", f"AJAX endpoint failed: {type(e).__name__}: {e} "
                      f"— falling back to the browser", url=AJAX_URL)
    else:
        print(f"  [{code}] `requests` not installed — using the browser path")

    if not results:
        def count_tickets():
            return _page.eval_on_selector_all("li.ticket", "els => els.length")

        print(f"  [{code}] Loading listing page in the browser")
        html = fetch(LISTING_URL, js_mode=True, code=code, stage="listing_fetch")
        if not html:
            return []
        click_load_more(
            code, count_tickets,
            button_texts=["Load More", "Show More", "View More"],
            button_selectors=["button.load-more", "a.load-more", ".load-more a",
                              ".load-more button"],
            max_clicks=20,
        )
        try:
            results = _md_parse(_page.content(), BASE_URL, LISTING_URL, code)
        except Exception as e:
            log_issue(code, "listing_parse", f"parse error: {e}", url=LISTING_URL)
            return []

    if not results:
        log_issue(code, "listing_parse", "0 <li class='ticket'> found — site structure may "
                  "have changed", url=LISTING_URL)
        return []
    if len(results) < 80:
        log_issue(code, "count_check",
                  f"only {len(results)} tickets parsed; the user's full dump had 91 "
                  f"(Oct 2026) — the list may be incomplete", url=LISTING_URL)
    print(f"  [{code}] Found {len(results)} entries")
    return results


def scrape_kentucky():
    """
    KY — https://www.kylottery.com/apps/scratch_offs/available_games.html
    URL taken from the user's working scraper (the earlier version here used
    a guessed /apps/scratch_offs URL — fixed). Fully static; the "accordion"
    panels are CSS-collapsed only. Verified on the user's real HTML dump, per
    div.panel.panel-info:
      h4.panel-title "Name - 848"          -> name + game number
      .panel-body <span>Label:</span><b>v</b> pairs -> price (Value), top prize,
          overall odds, start date, end date, last date to claim
      table.il24-table-custom rows         -> prizes [{prize, remaining}] and the
          "Prizes Remaining as of <date>" stamp
      .panel-body img                      -> image
    No distinct URL per game (accordion toggles via a local #gameN anchor) —
    every entry shares the listing URL.
    """
    code = "KY"
    LISTING_URL = "https://www.kylottery.com/apps/scratch_offs/available_games.html"
    BASE_URL = "https://www.kylottery.com"

    print(f"  [{code}] Loading listing page")
    html = fetch(LISTING_URL, js_mode=False, code=code, stage="listing_fetch")
    if not html:
        return []
    try:
        soup = BeautifulSoup(html, "html.parser")
        panels = soup.select("div.panel.panel-info")
    except Exception as e:
        log_issue(code, "listing_parse", f"parse error: {e}", url=LISTING_URL)
        return []
    if not panels:
        log_issue(code, "listing_parse", "0 div.panel.panel-info found — site structure may "
                  "have changed", url=LISTING_URL)
        return []

    results, seen = [], set()
    for panel in panels:
        try:
            h = panel.select_one("h4.panel-title")
            body = panel.select_one(".panel-body")
            if not h or not body:
                continue
            raw = clean(h.get_text())
            m = re.match(r"^(.+?)\s+-\s+(\d+)\s*$", raw)
            if not m:
                log_issue(code, "card_parse", "title didn't match 'Name - Number'",
                          url=LISTING_URL, context={"raw_text": raw[:120]})
                continue
            name, number = clean(m.group(1)), m.group(2)
            if number in seen:
                continue
            seen.add(number)

            fields = {}
            for span in body.select("span"):
                label = clean(span.get_text())
                if label.endswith(":"):
                    b = span.find_next_sibling("b")
                    if b and label.rstrip(":").strip() not in fields:
                        fields[label.rstrip(":").strip()] = clean(b.get_text())

            as_of = None
            for span in body.select("span"):
                if clean(span.get_text()).startswith("Prizes Remaining as of"):
                    b = span.find("b")
                    as_of = clean(b.get_text()) if b else None
                    break
            prizes = []
            table = body.select_one("table.il24-table-custom")
            if table:
                for row in table.select("tbody tr"):
                    cells = [clean(c.get_text()) for c in row.find_all("td")]
                    if len(cells) >= 2:
                        prizes.append({"prize": cells[0], "remaining": cells[1]})

            image_url = img_of(body, BASE_URL)
            if not image_url:
                log_issue(code, "image_extract", "no <img> in .panel-body", url=LISTING_URL,
                          context={"number": number, "name": name})

            results.append({
                "game_number": number, "name": name, "url": LISTING_URL,
                "image_url": image_url,
                "price": fields.get("Value"), "top_prize": fields.get("Top Prize"),
                "overall_odds": fields.get("Overall Odds"),
                "start_date": fields.get("Start Date"),
                "end_date": fields.get("Game End / Last Day to Purchase"),
                "last_claim_date": fields.get("Last Date to Claim"),
                "prizes_as_of": as_of, "prizes": prizes,
            })
        except Exception as e:
            log_issue(code, "card_parse", f"unexpected error: {type(e).__name__}: {e}")
            continue

    print(f"  [{code}] Found {len(results)} entries")
    return results


def _ma_parse_detail(soup, base):
    """Parse one MA game DETAIL page (selectors from the user's working
    scraper + the detail-page dump). Returns a dict; absent values are None."""
    d = {"name": None, "game_number": None, "price": None, "top_prize": None,
         "overall_odds": None, "launch_date": None, "image_url": None, "prizes": []}

    crumb = soup.select_one(".breadcrumb-current-page") or \
        soup.select_one(".game-prizes-remaining-game-name")
    d["name"] = clean(crumb.get_text()) if crumb else None

    for sec in soup.select(".instant-game-detail-card-info-banner__section"):
        lab = sec.select_one(".instant-game-detail-card-info-banner__label")
        val = sec.select_one(".instant-game-detail-card-info-banner__value")
        if not (lab and val):
            continue
        label, value = clean(lab.get_text()), clean(val.get_text())
        if "Top Prize" in label:
            d["top_prize"] = value
        elif "Price" in label:
            d["price"] = value
        elif "Overall Odds" in label:
            d["overall_odds"] = value
    banner = soup.select_one(".instant-game-detail-card-info-banner")
    if banner:  # fallback for the simpler "Top Prize: <span>$250</span>" markup
        bt = clean(banner.get_text(" "))
        for key, pat in (("top_prize", r"Top Prize:?\s*(\$[\d,\.]+)"),
                         ("price", r"Price:?\s*(\$[\d,\.]+)"),
                         ("overall_odds", r"Overall Odds:?\s*(1\s*in\s*[\d,\.]+)")):
            if not d[key]:
                m = re.search(pat, bt, re.I)
                d[key] = clean(m.group(1)) if m else None

    hdr = soup.select_one(".cms-content-section-collapsible-header-text")
    texts = [hdr.parent.get_text(" ")] if hdr and hdr.parent else []
    strong = soup.find("strong", string=re.compile(r"Game\s*#\s*\d+"))
    if strong:
        texts.append(strong.get_text())
    for t in texts:
        m = re.search(r"Game\s*#\s*(\d+)", t)
        if m:
            d["game_number"] = m.group(1)
            break

    note = soup.select_one(".game-notice-card__message")
    if note:
        m = re.search(r"launched\s+(.+)", note.get_text(" "), re.I)
        d["launch_date"] = clean(m.group(1)) if m else None

    def cell_txt(cell, sel, strip_word=None):
        el = cell.select_one(sel)
        if not el:
            return None
        t = clean(el.get_text())
        return clean(t.replace(strip_word, "")) if strip_word else t

    for row in soup.select(".game-prizes-remaining-table tbody tr"):
        cells = row.find_all("td")
        if len(cells) >= 2:
            d["prizes"].append({
                "prize": cell_txt(cells[0], ".game-prizes-remaining-prize-value"),
                "odds": cell_txt(cells[0], ".game-prizes-remaining-prize-odds"),
                "start": cell_txt(cells[1], ".game-prizes-remaining-start", "Start"),
                "claimed": cell_txt(cells[1], ".game-prizes-remaining-claimed", "Claimed"),
                "remaining": cell_txt(cells[1], ".game-prizes-remaining-remaining", "Remaining"),
            })

    d["image_url"] = img_of(soup.select_one(".instant-game-detail-card__image") or
                            soup.select_one(".instant-game-detail-card"), base)
    return d


def _ma_detail(url):
    """Open one MA game detail page and parse it. Waits for the card to render,
    opens the "How to Play" accordion if the game number isn't visible yet, and
    handles a mid-run bot check. Returns {} on failure (already logged)."""
    global _page
    base = "https://www.masslottery.com"
    html = fetch(url, js_mode=False, code="MA", stage="detail_fetch")
    if not html:
        return {}
    status = pause_if_challenge("MA", url)
    if status == "blocked":
        return {}
    if status == "solved":
        fetch(url, js_mode=False, code="MA", stage="detail_fetch")
    try:
        try:
            _page.wait_for_selector(
                ".instant-game-detail-card, .game-prizes-remaining-game-name", timeout=10000)
        except Exception:
            pass
        d = _ma_parse_detail(BeautifulSoup(_page.content(), "html.parser"), base)
        if not d["game_number"]:
            try:  # the number lives in an accordion that may need opening
                _page.get_by_text("How to Play", exact=False).first.click(timeout=3000)
                time.sleep(1)
            except Exception:
                pass
            d = _ma_parse_detail(BeautifulSoup(_page.content(), "html.parser"), base)
        return d
    except Exception as e:
        log_issue("MA", "detail_parse", f"{type(e).__name__}: {e}", url=url)
        return {}


def scrape_massachusetts():
    """
    MA — https://www.masslottery.com/games?lobby=scratch  (+ detail pages)
    Two steps, both verified from the user's real HTML dumps / working scraper:
    1) LISTING: the ?lobby=scratch URL opens the Scratch lobby directly (the
       "Scratch" tab is still clicked if it isn't the selected one). Cards are
       .curated-game-card-small -> name from the info-button aria-label "Go to
       Game Details for X", URL from its href, image from the card <img>, and
       the game number from "MA-NNN-" in the image filename when present.
    2) DETAIL pages (_ma_detail): game number ("Game #568" in the How-to-Play
       accordion), price, top prize, odds, launch date and the prizes-remaining
       table. Opened for every game that still has no number; with --details
       for EVERY game (1 page load each, ~100 games).
    Bot check: if one appears, solve it in the open browser — continues
    automatically; cookie kept in ./browser_profile.
    Caveat: if many detail pages log number_extract failures, send the
    accordion's HTML.
    """
    code = "MA"
    LISTING_URL = "https://www.masslottery.com/games?lobby=scratch"
    BASE_URL = "https://www.masslottery.com"
    MAX_DETAIL_FETCHES = 250

    print(f"  [{code}] Loading listing page")
    html = fetch(LISTING_URL, js_mode=True, code=code, stage="listing_fetch")
    if not html:
        return []
    status = pause_if_challenge(code, LISTING_URL)
    if status == "blocked":
        return []
    if status == "solved":
        html = fetch(LISTING_URL, js_mode=True, code=code, stage="listing_fetch")
        if not html:
            return []

    try:
        selected = _page.locator("button[aria-label='View Scratch Games Lobby']"
                                 ".curated-game-lobbies-page-selector__button--selected")
        if selected.count() == 0:
            btn = _page.locator("button[aria-label='View Scratch Games Lobby']").first
            if btn.count() > 0 and btn.is_visible():
                btn.scroll_into_view_if_needed()
                time.sleep(0.3)
                btn.click()
                time.sleep(2.5)
            else:
                log_issue(code, "listing_fetch", "'Scratch' tab button not found — results may "
                          "include non-scratch draw games", url=LISTING_URL)
    except Exception as e:
        log_issue(code, "listing_fetch", f"couldn't check/click 'Scratch' tab: {e}",
                  url=LISTING_URL)

    try:
        soup = BeautifulSoup(_page.content(), "html.parser")
        cards = soup.select(".curated-game-card-small")
    except Exception as e:
        log_issue(code, "listing_parse", f"parse error: {e}", url=LISTING_URL)
        return []
    if not cards:
        log_issue(code, "listing_parse", "0 .curated-game-card-small elements found — site "
                  "structure may have changed", url=LISTING_URL)
        return []

    results, seen = [], set()
    for card in cards:
        try:
            info_link = card.select_one("a[aria-label*='Game Details']")
            href = info_link.get("href") if info_link else None
            if not href:
                continue
            full_url = normalize_url(href, BASE_URL)
            if full_url in seen:
                continue
            seen.add(full_url)

            name = None
            m = re.match(r"^Go to Game Details for (.+)$", info_link.get("aria-label", ""))
            if m:
                name = clean(m.group(1))
            if not name:
                img = card.find("img")
                name = clean(img.get("alt", "")) if img else None
            if not name:
                log_issue(code, "name_extract", "no info-button aria-label or usable <img "
                          "alt> found", url=full_url)
                continue

            image_url = img_of(card, BASE_URL)
            number = None
            if image_url:
                m_num = re.search(r"MA-(\d+)-", image_url.split("/")[-1])
                number = m_num.group(1) if m_num else None
            results.append({"game_number": number, "name": name, "url": full_url,
                             "image_url": image_url})
        except Exception as e:
            log_issue(code, "card_parse", f"unexpected error: {type(e).__name__}: {e}")
            continue

    targets = results if DETAILS else [r for r in results if not r["game_number"]]
    print(f"  [{code}] {len(results)} games from listing; reading {len(targets)} detail "
          f"page(s)" + ("" if DETAILS else " (only those without a number — use --details "
                        "for prize tables on all)"))
    for i, r in enumerate(targets[:MAX_DETAIL_FETCHES], 1):
        d = _ma_detail(r["url"])
        if not any(d.get(k) for k in ("game_number", "price", "top_prize", "overall_odds",
                                      "prizes")):
            log_issue(code, "detail_parse", "detail page yielded no fields — markup may have "
                      "changed or the page was blocked", url=r["url"],
                      context={"name": r["name"]})
        if d.get("game_number") and not r["game_number"]:
            r["game_number"] = d["game_number"]
        if not r["game_number"]:
            log_issue(code, "number_extract", "no 'Game #NNN' found on detail page",
                      url=r["url"], context={"name": r["name"]})
        for k in ("price", "top_prize", "overall_odds", "launch_date", "prizes"):
            if d.get(k):
                r[k] = d[k]
        if not r.get("image_url") and d.get("image_url"):
            r["image_url"] = d["image_url"]
        if i % 20 == 0:
            print(f"    ...{i}/{len(targets)}")
        time.sleep(0.8)
    if len(targets) > MAX_DETAIL_FETCHES:
        log_issue(code, "number_extract", f"{len(targets) - MAX_DETAIL_FETCHES} games skipped "
                  f"— over MAX_DETAIL_FETCHES={MAX_DETAIL_FETCHES}")
    for r in results:
        if not r.get("image_url"):
            log_issue(code, "image_extract", "no image from listing or detail page",
                      url=r["url"], context={"name": r["name"]})

    print(f"  [{code}] Found {len(results)} entries")
    return results



def _neo_parse(html, base, listing_url, code):
    """Parser for the NE / MI "slider sections" site template (Next.js + Contentful).
    VERIFIED on a real "$2 Games" section dump (15 cards, all in the DOM even though the slider shows
    ~9) and a live CI run (103 MI games, all with direct links).
      <section><h2>$2 Games</h2> ... <ul role=list><li><article>
          <a aria-label="Freezin' Greetings" href="/games/0774-instore-instant-freezin-greetings">
             <img src="https://images.ctfassets.net/...webp"> ... "Win Up To $10,000"
    Price comes from the section heading ("$2 Games" -> $2). Per-game URL = the card link."""
    soup = BeautifulSoup(html, "html.parser")
    out, seen = [], set()
    for a in soup.select('a[href*="/games/"]'):
        href = a.get("href", "")
        m = re.search(r"/games/(\d{3,5})-(?:instore-)?(?:instants?-)?([a-z0-9-]+)", href)
        if not m or "instore" not in href:
            continue            # skips banner / online-game / retailer-finder links
        try:
            number = m.group(1)
            if number in seen:
                continue
            name = clean(a.get("aria-label") or "")
            if not name:
                h = a.find(["h3", "h4", "p", "span"])
                name = clean(h.get_text()) if h else None
            if not name:
                log_issue(code, "name_extract", "card link without aria-label/text", url=listing_url,
                          context={"href": href})
                continue
            seen.add(number)
            card = a.find_parent("article") or a
            txt = card.get_text(" ", strip=True)
            tp = re.search(r"Win Up To\s*(\$[\d,]+(?:\.\d+)?)", txt, re.I)
            sec = a.find_parent("section")
            h2 = sec.find("h2") if sec else None
            pm = re.match(r"\s*\$\s*(\d+(?:\.\d+)?)\s+Games", h2.get_text(" ", strip=True)) if h2 else None
            image_url = img_of(card, base)
            if image_url and "ctfassets.net" in image_url:
                image_url = re.sub(r"([?&])w=\d+", r"\g<1>w=640", image_url)   # site serves w=3840 (huge); 640 is plenty
            if not image_url:
                log_issue(code, "image_extract", "card has no usable <img>", url=listing_url,
                          context={"number": number, "name": name})
            out.append({
                "game_number": number, "name": name, "url": abs_url(href.split("?")[0], base),
                "image_url": image_url,
                "price": f"${pm.group(1)}" if pm else None,
                "top_prize": tp.group(1) if tp else None,
            })
        except Exception as e:
            log_issue(code, "card_parse", f"unexpected error: {type(e).__name__}: {e}",
                      context={"href": href})
    return out


def _neo_scrape(code, listing_url, base):
    print(f"  [{code}] Loading {listing_url}")
    html = fetch(listing_url, js_mode=True, code=code, stage="listing_fetch")
    if not html:
        return []
    if pause_if_challenge(code, listing_url) == "solved":
        html = fetch(listing_url, js_mode=True, code=code, stage="listing_fetch")
        if not html:
            return []
    count = lambda: _page.eval_on_selector_all('a[href*="instore-instant"]', "els => els.length")
    html = scroll_until_stable(code, count, max_scrolls=12, stable_after=2) or html
    results = _neo_parse(html, base, listing_url, code)
    if not results:
        log_issue(code, "listing_parse", "0 instore-instant game links — page structure may have "
                  "changed", url=listing_url)
    print(f"  [{code}] Found {len(results)} entries")
    return results


def _ne_parse(html, base, listing_url, code):
    """NE — nelottery.com/scratch is a static JOOMLA page (NOT the Next.js template MI uses).
    VERIFIED on the user's real page dump. One <div class="row"> per price tier:
        <div class="scratch_ball ..."><div>$5</div></div>          <- price of every card in the row
        <div class="card"><img src="/images/scratch/tiles/1367_tile.jpg#joomlaImage://...">
          <a class="stretched-link" href="/scratch-detail?gameid=1088"></a>
          <p class="card-text"><strong>Daily Crossword 5X</strong></p>   (+ <span>New!</span> sometimes)
    game_number = NE's own gameid (1088), per-game URL = the detail page. No top prize on the listing."""
    soup = BeautifulSoup(html, "html.parser")
    out, seen = [], set()
    for ball in soup.select(".scratch_ball"):
        row = ball.find_parent("div", class_="row")      # the NEAREST row = this price tier only
        pm = re.search(r"\$\s*(\d+(?:\.\d+)?)", ball.get_text(" ", strip=True))
        if row is None or not pm:
            continue
        for card in row.select("div.card"):
            a = card.select_one('a[href*="scratch-detail"]')
            if not a:
                continue
            try:
                gm = re.search(r"gameid=(\d+)", a.get("href", ""))
                if not gm or gm.group(1) in seen:
                    continue
                strong = card.select_one(".card-text strong") or card.select_one("strong")
                if strong is None:
                    log_issue(code, "name_extract", "card without <strong> name", url=listing_url,
                              context={"gameid": gm.group(1)})
                    continue
                for junk in strong.select("span"):      # the red "New!" badge
                    junk.decompose()
                name = clean(strong.get_text(" ", strip=True))
                if not name:
                    continue
                seen.add(gm.group(1))
                img = card.find("img")
                src = (img.get("src") or "").split("#")[0] if img else ""
                image_url = abs_url(src, base) if src else None
                if not image_url:
                    log_issue(code, "image_extract", "card has no <img>", url=listing_url,
                              context={"gameid": gm.group(1), "name": name})
                out.append({"game_number": gm.group(1), "name": name,
                            "url": abs_url(a["href"], base), "image_url": image_url,
                            "price": f"${pm.group(1)}"})
            except Exception as e:
                log_issue(code, "card_parse", f"unexpected error: {type(e).__name__}: {e}",
                          context={"card_html": str(card)[:200]})
    return out


def scrape_nebraska():
    """NE — https://nelottery.com/scratch  (static Joomla page, see _ne_parse)."""
    code, url, base = "NE", "https://nelottery.com/scratch", "https://nelottery.com"
    print(f"  [{code}] Loading {url}")
    html = fetch(url, js_mode=False, code=code, stage="listing_fetch")
    if not html:
        return []
    if pause_if_challenge(code, url) == "solved":
        html = fetch(url, js_mode=False, code=code, stage="listing_fetch")
        if not html:
            return []
    results = _ne_parse(html, base, url, code)
    if not results:
        log_issue(code, "listing_parse", "0 cards with a scratch-detail?gameid= link — structure "
                  "may have changed", url=url)
    print(f"  [{code}] Found {len(results)} entries")
    return results


def scrape_michigan():
    """MI — https://michiganlottery.com/instant-games  (slider sections; 103 games in the first CI run)."""
    return _neo_scrape("MI", "https://michiganlottery.com/instant-games", "https://michiganlottery.com")


CUSTOM_PARSERS = {
    "TX": scrape_texas,
    "IL": scrape_illinois,
    "LA": scrape_louisiana,
    "MO": scrape_missouri,
    "MN": scrape_minnesota,
    "IN": scrape_indiana,
    "CO": scrape_colorado,
    "NM": scrape_new_mexico,
    "DC": scrape_dc,
    "ID": scrape_idaho,
    "AR": scrape_arkansas,
    "CA": scrape_california,
    "VA": scrape_virginia,
    "OH": scrape_ohio,
    "WA": scrape_washington,
    "GA": scrape_georgia,
    "FL": scrape_florida,
    "CT": scrape_connecticut,
    "NY": scrape_new_york,
    "NJ": scrape_new_jersey,
    "NH": scrape_new_hampshire,
    "WV": scrape_west_virginia,
    "KS": scrape_kansas,
    "RI": scrape_rhode_island,
    "MD": scrape_maryland,
    "DE": scrape_delaware,
    "SD": scrape_south_dakota,
    "KY": scrape_kentucky,
    "MS": scrape_mississippi,
    "MA": scrape_massachusetts,
    "OK": scrape_oklahoma,
    "NE": scrape_nebraska,
    "MI": scrape_michigan,
}


# ══════════════════════════════════════════════════════════════════
# SAVE + SCRAPE + MAIN
# ══════════════════════════════════════════════════════════════════
def main():
    global DETAILS
    args = sys.argv[1:]
    flags = [a for a in args if a.startswith("--")]
    DETAILS = "--details" in flags
    unknown_flags = [f for f in flags if f != "--details"]
    if unknown_flags:
        print(f"  ⚠️  Unknown option(s) ignored: {unknown_flags}")
    requested = [a.upper() for a in args if not a.startswith("--")]
    available = set(STATE_CONFIGS) | set(CUSTOM_PARSERS)
    codes = requested if requested else sorted(available)

    unknown = [c for c in codes if c not in available]
    if unknown:
        print(f"  ⚠️  No config yet for: {unknown} — add to STATE_CONFIGS or CUSTOM_PARSERS")
    codes = [c for c in codes if c in available]
    if not codes:
        print("Nothing to scrape.")
        return

    init_browser(stealth=(not CI_MODE) and bool(set(codes) & STEALTH_STATES))
    summary = []
    try:
        for code in codes:
            clear_debug_log(code)
            print(f"\n{'─'*60}\n  {code}\n{'─'*60}")
            try:
                if code in CUSTOM_PARSERS:
                    results = CUSTOM_PARSERS[code]()
                else:
                    results = scrape_generic(code, STATE_CONFIGS[code])
            except Exception as e:
                # a state-level crash should NOT stop the rest of the batch
                log_issue(code, "state_run", f"unhandled exception: {type(e).__name__}: {e}")
                print(f"  ❌ [{code}] CRASHED — see traceback below, continuing to next state")
                traceback.print_exc()
                results = []

            if code in DETAIL_IMAGE_STATES and results:
                try:
                    fill_detail_images(code, results)
                except Exception as e:
                    log_issue(code, "detail_fetch", f"detail-image step failed: {type(e).__name__}: {e}")
            out = MAPPING_DIR / f"{code.lower()}_mapping.json"
            out.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
            no_num = sum(1 for r in results if not r.get("game_number"))
            no_img = sum(1 for r in results if not r.get("image_url"))
            issue_count = sum(1 for e in _debug_log if e["state"] == code)
            print(f"  [{code}] ✅ saved {len(results)} entries → {out.name}"
                  + (f"  (⚠️ {no_num} missing game_number)" if no_num else "")
                  + (f"  (⚠️ {no_img} missing image)" if no_img else ""))
            save_debug_log(code)
            summary.append((code, len(results), no_num, no_img, issue_count))
            time.sleep(1)
    finally:
        close_browser()

    print(f"\n{'='*60}\n  SUMMARY\n{'='*60}")
    for code, total, no_num, no_img, issues in summary:
        flag = " ⚠️" if (no_num or no_img or issues) else " ✅"
        print(f"  {code:3s} | {total:4d} entries | {no_num:3d} missing number | "
              f"{no_img:3d} missing image | {issues:3d} logged issues{flag}")


if __name__ == "__main__":
    main()
