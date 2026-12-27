"""Phrase recovery, Instagram sync and ranking, with Instagram stubbed out. Run: python test_stats.py"""
import configparser
import os
import tempfile
from datetime import datetime, timedelta

d = tempfile.mkdtemp()
os.environ.update(DB_PATH=f"{d}/t.db", LOG_PATH=f"{d}/t.log", SETTINGS_PATH=f"{d}/none.ini")
for k in ("LONG_TIME_ACCESS_TOKEN", "USER_TOKEN"):
    os.environ.pop(k, None)
import run_manager as r  # noqa: E402
from src import stats  # noqa: E402

rm = r.ReelsManager(configparser.ConfigParser())
a, b = (rm.save_account(None, {"name": n, "ig_business_id": n, "access_token": "x"}) for n in "ab")

# --- phrases from the log: a and b overlap on the third run
log = [
    "Searching 'old' (limit=1)", "Processing new video OLD",
    "[a] run started", "Searching 'cars' (limit=5)", "[a] downloading A1", "[a] run completed outcome=published",
    "[b] run started", "Searching 'it's sport' (limit=5)", "[b] downloading B1", "[b] run completed outcome=idle",
    "[a] run started", "[b] run started", "Searching 'cars' (limit=5)", "Searching 'it's sport' (limit=5)",
    "[a] downloading A2", "[b] downloading B2", "[a] run completed outcome=x", "[b] run completed outcome=x"]
with open(f"{d}/t.log", "w", encoding="utf-8") as f:
    f.writelines(f"2026-12-01 00:00:00,000 INFO {line}\n" for line in log)
for v in ("OLD", "A1", "A2", "B1", "B2"):
    rm.x("INSERT INTO videos (video_id, title) VALUES (?,?)", (v, v))


def reel(account, video, i, views, days_ago, **extra):
    when = datetime.utcnow() - timedelta(days=days_ago)
    rm.x("INSERT INTO clips (video_id, account_id, duration, published, published_at, ig_media_id) "
         "VALUES (?,?,12,1,?,?)", (video, account, when.isoformat(), i))
    return {"id": i, "timestamp": when.strftime("%Y-%m-%dT%H:%M:%S+0000"), "like_count": 1, "permalink": f"/{i}",
            "insights": {"data": [{"name": k, "values": [{"value": v}]} for k, v in
                                  {"views": views, "ig_reels_avg_watch_time": 4000, **extra}.items()]}}


pages = {"a": [[reel(a, "A1", "1", 100, 5, shares=2), reel(a, "A2", "2", 300, 6)],
               [reel(a, "A1", "3", 5000, 90), {"id": "x", "timestamp": "2026-01-01"}]],  # x: posted by hand, no insights
         "b": [[reel(b, "B1", "4", 0, 5), reel(b, "B2", "5", 999, 0)]]}
reads = []


class FakeIG:
    def __init__(self, name):
        self.name = name

    def iter_media_stats(self):
        for n, page in enumerate(pages[self.name]):
            reads.append((self.name, n))
            yield page


rm.ig = lambda acc: FakeIG(acc["name"])
assert stats.sync(rm) == 5
found = {v["video_id"]: v["query"] for v in rm.q("SELECT video_id, query FROM videos")}
assert found == {"OLD": "old", "A1": "cars", "A2": "cars", "B1": "it's sport", "B2": "it's sport"}, found
pages["a"].append([])  # history is loaded: the refresh stops at the first page that is entirely old
reads.clear()
stats.sync(rm)
assert reads == [("a", 0), ("a", 1), ("b", 0)], reads

rep = stats.report(rm, days=30)
assert rep["total"]["views"] == 1399 and rep["total"]["shares"] == 2 and rep["total"]["watch"] == 4.0
assert [(p["query"], p["typical"], p["reels"]) for p in rep["phrases"]] == [("cars", 200, 2), ("it's sport", 0, 1)]
assert not rep["phrases"][0]["enough"]  # two reels prove nothing
assert [v["video_id"] for v in rep["videos"]] == ["B2", "A2", "A1", "B1"]
assert stats.report(rm, sort="shares")["videos"][0]["video_id"] == "A1"
assert stats.report(rm, sort="evil; drop")["sort"] == "views"
assert [x["day"] for x in rep["trend"]] == sorted(x["day"] for x in rep["trend"]) and len(rep["trend"]) == 7
assert stats.report(rm, account_id=a, days=0)["total"]["views"] == 5400
assert stats.report(rm, account_id=77)["trend"] == []  # nothing yet: must not crash

for i in range(60):
    reel(b, "B1", f"w{i}", 0, i)
rm.x("UPDATE clips SET views=7 WHERE ig_media_id LIKE 'w%'")
weekly = stats.report(rm, account_id=b, days=0)
assert weekly["weekly"] and sum(w["reels"] for w in weekly["trend"]) == 62 and len(weekly["trend"]) in (9, 10)
assert all(datetime.fromisoformat(w["day"]).weekday() == 0 for w in weekly["trend"])
rm.x("DELETE FROM clips WHERE ig_media_id LIKE 'w%'")

rm.ig = lambda acc: 1 / 0  # Instagram down: keep what we have
assert stats.sync(rm) == 0 and stats.report(rm)["total"]["views"] == 1399
print("stats self-check OK")
