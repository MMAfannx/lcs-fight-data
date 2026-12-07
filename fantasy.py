"""LCS FIGHT fantasy: pick 5 fighters of a UFC card within 100 coins.

Firestore (all written by this bot except fantasyTeams):
  fantasy/{eventId}        prices {"<fightId>:a": 20, ...}, budget, size, lockAt,
                           opened, scored  (public read)
  fantasyTeams/{eventId}_{uid}  written by the app: eventId, uid, picks [keys],
                           captain (one of picks), savedAt (server time, rules:
                           only before lockAt). The bot adds `result`.
  fantasyScores/{uid}      points, events, months {YYYY-MM: {points, events}}, rank, players
  fantasyBoard/{eventId}   top list for one card (Android shows it)
  fantasyBoard/all, fantasyBoard/m_YYYY-MM   overall and monthly lists

Prices (coins): 12 / 16 / 20 / 24 / 28 from the fighter's chance to win.
The chance comes from betting odds (The Odds API, used here only; odds and
bookmakers are never saved or shown), else from fans' picks, else 50/50.
A fighter's price is set once, when the card opens (OPEN_BEFORE before the
event), and never changes, so a saved team never goes over budget.
"""

import os
import re
import unicodedata
from datetime import datetime, timedelta, timezone

import requests

BUDGET = 100
TEAM_SIZE = 5
OPEN_BEFORE = timedelta(days=7)        # fantasy opens this long before the main card
LOCK_BEFORE = timedelta(hours=4)       # teams lock this long before the main card (prelims)
BANDS = [(0.25, 12), (0.40, 16), (0.60, 20), (0.75, 24), (1.01, 28)]
UNDERDOG_MAX = 16                      # price at or under this = underdog bonus on a win

WIN, FINISH, ROUND1, UNDERDOG, DRAW = 10, 6, 4, 4, 3

ODDS_KEY = os.environ.get("ODDS_API_KEY", "").strip()
ODDS_EVERY = timedelta(hours=6)


def _now():
    return datetime.now(timezone.utc)


def _norm(name):
    s = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z ]", " ", s).split()


def _band(p):
    for top, price in BANDS:
        if p < top:
            return price
    return BANDS[-1][1]


# ------------------------------------------------------------------- odds

def odds_chances(db):
    """{frozenset(last names): {last name: chance}} for upcoming MMA fights.
    One API call at most every 6 hours (cached in meta/fantasyOdds)."""
    ref = db.collection("meta").document("fantasyOdds")
    cache = ref.get().to_dict() or {}
    at = cache.get("at")
    rows = cache.get("rows") or []
    if ODDS_KEY and (not isinstance(at, datetime) or _now() - at >= ODDS_EVERY):
        try:
            r = requests.get("https://api.the-odds-api.com/v4/sports/mma_mixed_martial_arts/odds",
                             params={"apiKey": ODDS_KEY, "regions": "eu,uk", "markets": "h2h",
                                     "oddsFormat": "decimal"}, timeout=30)
            r.raise_for_status()
            rows = []
            for ev in r.json():
                prices = {}
                for bk in ev.get("bookmakers") or []:
                    for mk in bk.get("markets") or []:
                        if mk.get("key") != "h2h":
                            continue
                        for o in mk.get("outcomes") or []:
                            if o.get("price"):
                                prices.setdefault(o["name"], []).append(1 / float(o["price"]))
                if len(prices) == 2:
                    (a, pa), (b, pb) = [(k, sum(v) / len(v)) for k, v in prices.items()]
                    total = pa + pb
                    rows.append({"a": a, "b": b, "pa": round(pa / total, 3)})
            ref.set({"at": _now(), "rows": rows})
            print(f"  fantasy: odds for {len(rows)} MMA fights")
        except Exception as e:
            print(f"  fantasy: odds unavailable ({type(e).__name__}), using fans' picks")
    return rows


def _odds_chance(rows, a, b):
    """Chance that fighter a beats b, from the odds rows, or None."""
    la, lb = _norm(a), _norm(b)
    if not la or not lb:
        return None
    for r in rows:
        ra, rb = _norm(r["a"]), _norm(r["b"])
        if ra and rb and ra[-1] == la[-1] and rb[-1] == lb[-1]:
            return r["pa"]
        if ra and rb and ra[-1] == lb[-1] and rb[-1] == la[-1]:
            return 1 - r["pa"]
    return None


# ----------------------------------------------------------------- prices

def update_fantasy(db, event_id, doc, odds_rows):
    """Opens fantasy for a card OPEN_BEFORE before it and prices new fighters
    (replacements) until the lock. Prices already set never change."""
    start, fights = doc.get("start"), doc.get("fights") or []
    if not isinstance(start, datetime) or not fights:
        return
    now = _now()
    lock_at = start - LOCK_BEFORE
    if not (start - OPEN_BEFORE <= now < lock_at):
        return
    ref = db.collection("fantasy").document(event_id)
    old = ref.get().to_dict() or {}
    prices = dict(old.get("prices") or {})
    split = doc.get("pickSplit") or {}
    added = 0
    for f in fights:
        fid = f.get("id")
        a, b = f.get("fighterA", ""), f.get("fighterB", "")
        if not fid or not a or not b or (f"{fid}:a" in prices and f"{fid}:b" in prices):
            continue
        p = _odds_chance(odds_rows, a, b)
        if p is None:
            s = split.get(fid) or {}
            na, nb = int(s.get("a") or 0), int(s.get("b") or 0)
            p = (na + 1) / (na + nb + 2) if na + nb >= 20 else 0.5
        prices[f"{fid}:a"], prices[f"{fid}:b"] = _band(p), _band(1 - p)
        added += 1
    new = {"eventId": event_id, "prices": prices, "budget": BUDGET, "size": TEAM_SIZE,
           "lockAt": lock_at, "start": start}
    if added or any(old.get(k) != v for k, v in new.items()):
        if not old.get("opened"):
            new["opened"] = now
        ref.set(new, merge=True)
        print(f"  fantasy: {len(prices)} fighters priced ({added} new fights)")


# ---------------------------------------------------------------- scoring

def method_kind(method):
    low = (method or "").lower()
    first = low.split("·")[0].strip()
    kind = "ko" if re.search(r"\bt?ko\b", first) else "sub" if "submission" in first else \
        "dec" if "decision" in first else ""
    m = re.search(r"round (\d+)", low)
    return kind, int(m.group(1)) if m else 0


def pick_points(key, fights_by_id, prices):
    fid, _, side = key.rpartition(":")
    f = fights_by_id.get(fid)
    if not f or side not in ("a", "b"):
        return 0  # fight cancelled or changed
    name = f.get("fighterA") if side == "a" else f.get("fighterB")
    winner = f.get("winner") or ""
    if winner in ("Draw", "No contest"):
        return DRAW
    if winner != name:
        return 0
    pts = WIN
    kind, rnd = method_kind(f.get("method", ""))
    if kind in ("ko", "sub"):
        pts += FINISH
        if rnd == 1:
            pts += ROUND1
    if int(prices.get(key) or 0) <= UNDERDOG_MAX:
        pts += UNDERDOG
    return pts


def valid_team(team, prices, budget, size, lock_at):
    picks = team.get("picks")
    if not isinstance(picks, list) or not 1 <= len(picks) <= size or len(set(picks)) != len(picks):
        return False
    if any(p not in prices for p in picks):
        return False
    if len({p.rpartition(":")[0] for p in picks}) != len(picks):
        return False  # both fighters of one fight
    if sum(int(prices[p]) for p in picks) > budget:
        return False
    saved = team.get("savedAt")
    if isinstance(saved, datetime) and isinstance(lock_at, datetime) and saved >= lock_at:
        return False
    return True


def score_fantasy(db, event_id, doc, season):
    """Scores every team once the card is over (called with the predictions
    scoring, 12 h after the main card)."""
    from firebase_admin import firestore
    ref = db.collection("fantasy").document(event_id)
    fdoc = ref.get().to_dict() or {}
    if not fdoc or fdoc.get("scored"):
        return False
    prices = fdoc.get("prices") or {}
    budget, size, lock_at = int(fdoc.get("budget") or BUDGET), int(fdoc.get("size") or TEAM_SIZE), fdoc.get("lockAt")
    fights_by_id = {f.get("id"): f for f in doc.get("fights") or []}
    try:
        from google.cloud.firestore_v1.base_query import FieldFilter
        query = db.collection("fantasyTeams").where(filter=FieldFilter("eventId", "==", event_id))
    except ImportError:
        query = db.collection("fantasyTeams").where("eventId", "==", event_id)
    batch, count, teams = db.batch(), 0, []
    for snap in query.stream():
        team = snap.to_dict() or {}
        uid = team.get("uid")
        if not uid or not snap.id.endswith(uid):
            continue
        if not valid_team(team, prices, budget, size, lock_at):
            batch.set(snap.reference, {"result": {"points": 0, "invalid": True}}, merge=True)
            count += 1
            continue
        per = {p: pick_points(p, fights_by_id, prices) for p in team["picks"]}
        cap = team.get("captain")
        if cap in per:
            per[cap] *= 2
        total = sum(per.values())
        teams.append((uid, total, snap.reference))
        batch.set(snap.reference, {"result": {"points": total, "perPick": per,
                                              "captainHit": 1 if cap in per and per[cap] > 0 else 0}}, merge=True)
        batch.set(db.collection("fantasyScores").document(uid), {
            "points": firestore.Increment(total), "events": firestore.Increment(1),
            "months": {season: {"points": firestore.Increment(total), "events": firestore.Increment(1)}},
        }, merge=True)
        count += 2
        if count >= 400:
            batch.commit()
            batch, count = db.batch(), 0
    # Place of each team on this card.
    teams.sort(key=lambda t: -t[1])
    rank, prev = 0, None
    for i, (uid, total, tref) in enumerate(teams):
        if total != prev:
            rank, prev = i + 1, total
        batch.set(tref, {"result": {"rank": rank, "players": len(teams)}}, merge=True)
        count += 1
        if count >= 400:
            batch.commit()
            batch, count = db.batch(), 0
    batch.set(ref, {"scored": True, "players": len(teams)}, merge=True)
    batch.commit()
    print(f"  fantasy scored: {len(teams)} teams")
    return True


# ---------------------------------------------------------------- boards

def build_fantasy_boards(db, clean_nickname, clean_fan_flag, event_ids=()):
    """Public lists: one per scored card (fantasyBoard/{eventId}), overall
    (all) and monthly (m_YYYY-MM). Names = leaderboard nicknames."""
    profiles = {s.id: (s.to_dict() or {}) for s in db.collection("profiles").stream()}

    def row_list(rows):
        out, used, rank, prev = [], set(), 0, None
        for i, (uid, pts, extra) in enumerate(rows):
            if pts != prev:
                rank, prev = len(out) + 1, pts
            nick = clean_nickname((profiles.get(uid) or {}).get("nickname", ""))
            if nick and nick.lower() not in used and len(out) < 1000:
                used.add(nick.lower())
                out.append({"rank": rank, "nickname": nick, "points": pts,
                            "flag": clean_fan_flag((profiles.get(uid) or {}).get("flag")), **extra})
        return out

    now = _now()
    batch = db.batch()
    for eid in event_ids:
        try:
            from google.cloud.firestore_v1.base_query import FieldFilter
            q = db.collection("fantasyTeams").where(filter=FieldFilter("eventId", "==", eid))
        except ImportError:
            q = db.collection("fantasyTeams").where("eventId", "==", eid)
        rows = []
        for s in q.stream():
            d = s.to_dict() or {}
            res = d.get("result") or {}
            if d.get("uid") and "points" in res and not res.get("invalid"):
                rows.append((d["uid"], int(res["points"]), {}))
        rows.sort(key=lambda r: -r[1])
        batch.set(db.collection("fantasyBoard").document(eid),
                  {"top": row_list(rows), "players": len(rows), "updated": now})
    scores = {s.id: (s.to_dict() or {}) for s in db.collection("fantasyScores").stream()}
    rows = sorted(((u, int(sc.get("points") or 0), {"events": int(sc.get("events") or 0)})
                   for u, sc in scores.items()), key=lambda r: -r[1])
    batch.set(db.collection("fantasyBoard").document("all"),
              {"top": row_list(rows), "players": len(rows), "updated": now})
    rank, prev, count = 0, None, len(event_ids) + 1
    for i, (uid, pts, _) in enumerate(rows):
        if pts != prev:
            rank, prev = i + 1, pts
        sc = scores[uid]
        if sc.get("rank") != rank or sc.get("players") != len(rows):
            batch.set(db.collection("fantasyScores").document(uid), {"rank": rank, "players": len(rows)}, merge=True)
            count += 1
            if count >= 400:
                batch.commit()
                batch, count = db.batch(), 0
    months = sorted({m for sc in scores.values() for m in (sc.get("months") or {})}, reverse=True)
    for m in months[:3]:
        mrows = sorted(((u, int(((sc.get("months") or {}).get(m) or {}).get("points") or 0), {})
                        for u, sc in scores.items() if m in (sc.get("months") or {})), key=lambda r: -r[1])
        batch.set(db.collection("fantasyBoard").document(f"m_{m}"),
                  {"top": row_list(mrows), "players": len(mrows), "month": m, "updated": now})
    batch.commit()
    print(f"  fantasy boards: {len(rows)} players overall")
