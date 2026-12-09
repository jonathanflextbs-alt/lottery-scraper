"""
merge_final.py — ONE final JSON per state:
    title / game number / link / image  <- the STATE lottery site   (data/{st}_lottery.json, from pipeline.py)
    prize tiers / odds / dates / price  <- LottoEdge                (output/{st}_lottoedge.json, from lottoedge_34states.py)

    py merge_final.py              # every state that has BOTH files
    py merge_final.py AR CA TX     # only these
    py merge_final.py --keep-lottoedge-only   # also keep LottoEdge games the state list doesn't have

Matching (same idea as merge_state_urls.py): 1) printed game number (leading zeros / non-digits ignored)
2) fuzzy name, >= 85. A state game is matched to at most ONE LottoEdge game.
Writes  final/{st}_final.json   and   final/{st}_review.json  (everything that did NOT match, both sides).

ROI (estimate, null if data is missing):  winners = sum(total_tickets), left = sum(remaining_tickets)
    tickets_total = winners x (1/odds_decimal);  tickets_left = tickets_total x left/winners
    roi_remaining = sum(prize x remaining) / (tickets_left x price)      (1.0 = break-even)
"""
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

try:
    from rapidfuzz import fuzz

    def similarity(a, b):
        return fuzz.token_sort_ratio(a, b)
except ImportError:                                     # works without rapidfuzz (slightly cruder)
    from difflib import SequenceMatcher

    def similarity(a, b):
        a, b = " ".join(sorted(a.split())), " ".join(sorted(b.split()))
        return 100 * SequenceMatcher(None, a, b).ratio()

STATE_DIR, LE_DIR, OUT_DIR = Path("data"), Path("output"), Path("final")
THRESHOLD = 85


def num(n):
    d = re.sub(r"\D", "", str(n or ""))
    return d.lstrip("0") or ("0" if d else None)


def norm_name(n):
    n = re.sub(r"[$,]", "", str(n or "").lower())
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", " ", n)).strip()


def money(v):
    m = re.search(r"([\d,]+(?:\.\d+)?)", str(v or "").replace("$", ""))
    return float(m.group(1).replace(",", "")) if m else None


def roi(tiers, price, odds_decimal):
    """see module docstring"""
    price = money(price)
    rows = [(money(t.get("prize")), t.get("total_tickets"), t.get("remaining_tickets")) for t in tiers or []]
    rows = [(p, tot, rem) for p, tot, rem in rows if p is not None and tot and rem is not None]
    if not (price and odds_decimal and rows):
        return None, None
    start, left = sum(r[1] for r in rows), sum(r[2] for r in rows)
    total_tickets = start * (1.0 / odds_decimal)
    tickets_left = total_tickets * left / start
    if not tickets_left:
        return None, None
    return (round(sum(p * rem for p, _, rem in rows) / (tickets_left * price), 4),
            round(sum(p * tot for p, tot, _ in rows) / (total_tickets * price), 4))


def best_match(sg, le_games, used):
    n = num(sg.get("game_id"))
    if n:
        for i, lg in enumerate(le_games):
            if i not in used and num(lg.get("game_number")) == n:
                return i, "number"
    name = sg.get("name_norm") or norm_name(sg.get("name"))
    best, score = None, 0
    for i, lg in enumerate(le_games):
        if i in used:
            continue
        sc = similarity(name, norm_name(lg.get("game_name")))
        if sc > score:
            best, score = i, sc
    return (best, f"fuzzy:{round(score)}") if best is not None and score >= THRESHOLD else (None, "no_match")


def merge_state(code, keep_le_only=False):
    sf, lf_ = STATE_DIR / f"{code.lower()}_lottery.json", LE_DIR / f"{code.lower()}_lottoedge.json"
    if not (sf.exists() and lf_.exists()):
        print(f"  [{code}] skip — need {sf} AND {lf_}")
        return None
    state = json.loads(sf.read_text(encoding="utf-8"))
    le = json.loads(lf_.read_text(encoding="utf-8"))
    le_games = le.get("games", [])
    used, final, review = set(), [], {"state_only": [], "lottoedge_only": []}
    stats = {"number": 0, "fuzzy": 0, "state_only": 0}
    for sg in state.get("games", []):
        i, how = best_match(sg, le_games, used)
        lg = le_games[i] if i is not None else {}
        if i is not None:
            used.add(i)
            stats["number" if how == "number" else "fuzzy"] += 1
        else:
            stats["state_only"] += 1
            review["state_only"].append({"game_id": sg.get("game_id"), "name": sg.get("name"), "url": sg.get("url")})
        price = lg.get("ticket_price") or sg.get("price")
        r_rem, r_orig = roi(lg.get("prize_tiers"), price, lg.get("odds_decimal"))
        final.append({
            "state_code": code,
            # ── from the STATE site ──
            "game_number": sg.get("game_id"), "game_name": sg.get("name"), "url": sg.get("url"),
            "link_type": sg.get("link_type"), "image_url": sg.get("image_url"), "image_path": sg.get("image_path"),
            # ── from LottoEdge (None when unmatched) ──
            "ticket_price": price, "top_prize": lg.get("top_prize") or sg.get("top_prize"),
            "overall_odds": lg.get("overall_odds"), "odds_decimal": lg.get("odds_decimal"),
            "start_date": lg.get("start_date"), "end_date": lg.get("end_date"),
            "prize_tiers": lg.get("prize_tiers"),
            "roi_remaining": r_rem, "roi_original": r_orig,
            # ── bookkeeping ──
            "lottoedge_game_number": lg.get("game_number"), "lottoedge_game_name": lg.get("game_name"),
            "match_method": how,
        })
    for i, lg in enumerate(le_games):
        if i in used:
            continue
        review["lottoedge_only"].append({"game_number": lg.get("game_number"), "game_name": lg.get("game_name")})
        if keep_le_only:
            r_rem, r_orig = roi(lg.get("prize_tiers"), lg.get("ticket_price"), lg.get("odds_decimal"))
            final.append({"state_code": code, "game_number": lg.get("game_number"), "game_name": lg.get("game_name"),
                          "url": None, "image_url": lg.get("image_url"), "image_path": None,
                          "ticket_price": lg.get("ticket_price"), "top_prize": lg.get("top_prize"),
                          "overall_odds": lg.get("overall_odds"), "odds_decimal": lg.get("odds_decimal"),
                          "start_date": lg.get("start_date"), "end_date": lg.get("end_date"),
                          "prize_tiers": lg.get("prize_tiers"), "roi_remaining": r_rem, "roi_original": r_orig,
                          "match_method": "lottoedge_only"})
    OUT_DIR.mkdir(exist_ok=True)
    out = {"state_code": code, "merged_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "state_data_updated_at": state.get("updated_at"), "lottoedge_scraped_at": le.get("scraped_at"),
           "match_stats": stats, "count": len(final), "games": final}
    (OUT_DIR / f"{code.lower()}_final.json").write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
    if review["state_only"] or review["lottoedge_only"]:
        (OUT_DIR / f"{code.lower()}_review.json").write_text(json.dumps(review, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"  [{code}] {len(final)} games — number:{stats['number']} fuzzy:{stats['fuzzy']} "
          f"state-only:{stats['state_only']} lottoedge-only:{len(review['lottoedge_only'])}")
    return out


def main(argv):
    keep = "--keep-lottoedge-only" in argv
    codes = [a.upper() for a in argv if not a.startswith("--")] or sorted(
        {p.name.split("_")[0].upper() for p in STATE_DIR.glob("*_lottery.json")})
    for c in codes:
        merge_state(c, keep)


if __name__ == "__main__":
    main(sys.argv[1:])
