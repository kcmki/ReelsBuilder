"""How reels did after posting: pulls the numbers from Instagram and ranks them for the dashboard."""
import logging
import re
from collections import defaultdict
from datetime import datetime, timedelta
from statistics import median

logger = logging.getLogger("reels_manager")

REFRESH_DAYS = 30  # older reels have settled: loaded once, then left alone
SETTLE_HOURS = 48  # younger reels are still collecting views, so comparisons skip them
MIN_REELS, MIN_VIDEOS = 10, 3  # below this a ranking is mostly luck
SORTS = {"views": "Total views", "typical": "Typical views", "shares": "Shares", "saves": "Saves",
         "watch": "Watch time"}


# --- collecting ----------------------------------------------------------------------
def sync(m) -> int:
    """Refresh the numbers of every account's reels. Returns how many reels were updated."""
    if not m.stats_lock.acquire(blocking=False):
        return 0  # already running
    try:
        if not m.q("PRAGMA user_version", one=True)["user_version"]:
            logger.info("Linked %d past videos to their search phrase", backfill_queries(m, m.log_path))
            m.x("PRAGMA user_version=1")
        return sum(_sync_account(m, acc) for acc in m.list_accounts() if not acc["auth_failed"])
    finally:
        m.stats_lock.release()


def _sync_account(m, acc: dict) -> int:
    cutoff = (datetime.utcnow() - timedelta(days=REFRESH_DAYS)).isoformat()
    updated = 0
    try:
        for page in m.ig(acc).iter_media_stats():
            stamp = datetime.utcnow().isoformat()
            rows = []
            for d in page:
                ins = {i["name"]: i["values"][0]["value"] for i in d.get("insights", {}).get("data", [])}
                if "views" in ins:
                    rows.append((ins["views"], ins.get("reach"), d.get("like_count", 0), d.get("comments_count", 0),
                                 ins.get("shares", 0), ins.get("saved", 0), ins.get("ig_reels_avg_watch_time", 0),
                                 d.get("permalink"), stamp, d["id"]))
            with m.db_lock:
                updated += m.conn.executemany(
                    "UPDATE clips SET views=?, reach=?, likes=?, comments=?, shares=?, saves=?, watch_ms=?, "
                    "permalink=?, stats_at=? WHERE ig_media_id=?", rows).rowcount if rows else 0
                m.conn.commit()
            if acc["stats_loaded"] and page and page[-1]["timestamp"] < cutoff:
                break
        m.x("UPDATE accounts SET stats_loaded=1 WHERE id=?", (acc["id"],))
        logger.info("[%s] statistics updated for %d reels", acc["name"], updated)
    except Exception as e:
        logger.warning("[%s] statistics stopped after %d reels: %s", acc["name"], updated, str(e)[:300])
    return updated


def backfill_queries(m, log_path) -> int:
    """Recover which search phrase found each past video from the log (videos.query is recorded since).

    Two accounts often run at the same minute, so their lines interleave. A phrase belongs to one account: learn
    whose from the runs that had the log to themselves, then use the account's own latest search.
    """
    search = re.compile(r"INFO Searching '(.*)' \(limit")
    grab = re.compile(r"INFO (?:\[(.+?)\] downloading|Processing new video) (\S+)")
    run = re.compile(r"INFO \[(.+?)\] run (started|completed)")
    votes, events, running = defaultdict(lambda: defaultdict(int)), [], set()
    with open(log_path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if " INFO " not in line[:40]:
                continue
            if hit := search.search(line):
                events.append((None, hit[1]))
                if len(running) == 1:
                    votes[hit[1]][next(iter(running))] += 1
            elif hit := grab.search(line):
                events.append((hit[1] or "", hit[2]))  # "" = log from before accounts had names
            elif hit := run.search(line):
                (running.add if hit[2] == "started" else running.discard)(hit[1])
    owner = {phrase: max(v, key=v.get) for phrase, v in votes.items()}
    latest, found = {}, {}
    for account, value in events:
        if account is None:
            latest[owner.get(value)] = latest[""] = value
        elif phrase := latest.get(account):
            found.setdefault(value, phrase)
    with m.db_lock:
        n = m.conn.executemany("UPDATE videos SET query=? WHERE video_id=? AND query IS NULL",
                               [(p, v) for v, p in found.items()]).rowcount if found else 0
        m.conn.commit()
    return n


# --- reporting -----------------------------------------------------------------------
def _summary(rows: list) -> dict:
    """Typical views = median, so one lucky reel can't make a group look good."""
    views = [r["views"] for r in rows]
    total, n = sum(views), len(rows)
    videos = len({r["video_id"] for r in rows})
    return {
        "reels": n, "videos": videos, "views": total,
        "typical": round(median(views)) if n else 0, "average": round(total / n) if n else 0,
        **{k: sum(r[k] or 0 for r in rows) for k in ("likes", "comments", "shares", "saves")},
        # weighted by views: a reel nobody saw says nothing about watch time
        "watch": round(sum((r["watch_ms"] or 0) * r["views"] for r in rows) / total / 1000, 1) if total else 0,
        "zero_pct": round(100 * views.count(0) / n) if n else 0,
        "enough": n >= MIN_REELS and videos >= MIN_VIDEOS,
    }


def _group(rows: list, key) -> dict:
    groups = defaultdict(list)
    for r in rows:
        groups[key(r)].append(r)
    return groups


def _monday(day: str) -> str:
    d = datetime.fromisoformat(day)
    return (d - timedelta(days=d.weekday())).strftime("%Y-%m-%d")


def _length(r: dict) -> str:
    s = r["duration"] or 0
    return "Under 15 s" if s < 15 else "15–30 s" if s < 30 else "30–60 s" if s < 60 else "Over 60 s"


def report(m, account_id: int = 0, days: int = 30, sort: str = "views", top: int = 20) -> dict:
    """Everything the Statistics page shows. days=0 means all time."""
    sort = sort if sort in SORTS else "views"
    now = datetime.utcnow()
    rows = m.q(
        "SELECT c.id, c.video_id, COALESCE(NULLIF(v.title, ''), c.title, c.video_id) AS title, c.duration, "
        "c.published_at, c.permalink, c.views, c.likes, c.comments, c.shares, c.saves, c.watch_ms, "
        "c.account_id, a.name AS account, COALESCE(v.query, '') AS query "
        "FROM clips c JOIN accounts a ON a.id = c.account_id LEFT JOIN videos v ON v.video_id = c.video_id "
        "WHERE c.published=1 AND c.views IS NOT NULL AND c.published_at >= ? AND (? = 0 OR c.account_id = ?)",
        ((now - timedelta(days=days)).isoformat() if days else "", account_id, account_id))
    settled = [r for r in rows if r["published_at"] < (now - timedelta(hours=SETTLE_HOURS)).isoformat()]

    phrases = [{"query": q, "account": acc, **_summary(g)}
               for (acc, q), g in _group(settled, lambda r: (r["account"], r["query"])).items()]
    phrases.sort(key=lambda p: (p["enough"], p["typical"], p["average"]), reverse=True)

    videos = []
    for (acc, vid), g in _group(rows, lambda r: (r["account"], r["video_id"])).items():
        best = max(g, key=lambda r: r["views"])
        videos.append({"video_id": vid, "account": acc, "title": g[0]["title"], "query": g[0]["query"],
                       "link": best["permalink"], "best": best["views"], **_summary(g)})
    videos.sort(key=lambda v: (v[sort], v["views"]), reverse=True)

    by_day = _group(rows, lambda r: r["published_at"][:10])
    if len(by_day) > 45:  # too many bars to read: one per week (named after its Monday)
        by_day = _group(rows, lambda r: _monday(r["published_at"][:10]))
        step = 7
    else:
        step = 1
    trend = []
    if by_day:
        d, end = datetime.fromisoformat(min(by_day)), datetime.fromisoformat(max(by_day))
        while d <= end:  # keep days without posts, or gaps would look like steady posting
            key = d.strftime("%Y-%m-%d")
            trend.append({"day": key, **_summary(by_day.get(key, []))})
            d += timedelta(days=step)

    hours = _group(settled, lambda r: int(r["published_at"][11:13]))
    lengths = _group(settled, _length)
    synced = m.q("SELECT MAX(stats_at) AS t FROM clips", one=True)["t"]
    return {
        "total": _summary(rows), "phrases": phrases, "videos": videos[:top], "video_count": len(videos),
        "trend": trend, "weekly": step == 7,
        "hours": [{"hour": h, **_summary(hours.get(h, []))} for h in range(24)] if hours else [],
        "lengths": [{"label": k, **_summary(lengths[k])}
                    for k in ("Under 15 s", "15–30 s", "30–60 s", "Over 60 s") if k in lengths],
        "accounts": [{"account": k, **_summary(g)} for k, g in sorted(_group(rows, lambda r: r["account"]).items())],
        "synced_at": synced, "syncing": m.stats_lock.locked(), "sort": sort, "days": days, "account_id": account_id,
        "sorts": SORTS, "min_reels": MIN_REELS, "min_videos": MIN_VIDEOS, "settle_hours": SETTLE_HOURS,
    }
