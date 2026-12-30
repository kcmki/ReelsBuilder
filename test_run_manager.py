"""Video choice and queue order, with YouTube and Instagram stubbed out. Run: python test_run_manager.py"""
import configparser
import os
import tempfile

d = tempfile.mkdtemp()
os.environ.update(DB_PATH=f"{d}/t.db", LOG_PATH=f"{d}/t.log", SETTINGS_PATH=f"{d}/none.ini")
for k in ("LONG_TIME_ACCESS_TOKEN", "USER_TOKEN"):
    os.environ.pop(k, None)
import run_manager as r  # noqa: E402


def vid(i, views, age=100, seconds=600, channel="c"):
    return {"video_id": i, "title": i, "views": views, "seconds": seconds, "age_days": age,
            "channel": channel}


rm = r.ReelsManager(configparser.ConfigParser())
found, heat, news = [], set(), set()
rm.extractor.search_videos = lambda q, limit, sort_by: found[:limit]
rm.extractor.check_video = lambda v: {"heatmap": v in heat, "news": v in news}

found[:] = [vid("dull", 900), vid("hit", 9_000_000), vid("good", 1_000_000), vid("short", 10**9, seconds=20),
            vid("long", 10**9, seconds=99999), vid("live", 10**9, seconds=0), vid("wsj", 10**9, channel="The Wall Street Journal")]
assert rm.find_new_video("q")["video_id"] == "hit"
heat.add("good")
assert rm.find_new_video("q")["video_id"] == "good"  # replay data beats raw popularity
news.add("good")
assert rm.find_new_video("q")["video_id"] == "hit"  # labelled as news by YouTube: skipped despite replay data
news.update(("hit", "dull"))
assert rm.find_new_video("q") is None  # only news left: post nothing from it
news.clear()
rm.extractor.check_video = lambda v: 1 / 0
assert rm.find_new_video("q")["video_id"] == "hit"  # check blocked: still picks the best
rm.x("INSERT INTO videos (video_id) VALUES ('hit'), ('good')")
assert rm.find_new_video("q")["video_id"] == "dull"  # popular ones used up: fall back, don't go idle
found.clear()
assert rm.find_new_video("q") is None

acc_id = rm.save_account(None, {"name": "t", "ig_business_id": "1", "access_token": "x", "queries": "q"})

# Instagram's temporary upload refusal is retried within the run; anything else is not
r.UPLOAD_RETRY_WAITS = (0, 0)
REFUSED = '400 {"debug_info":{"type":"ProcessingFailedError"}}'


def publish_with(*results, during_wait=None):
    """Publish one clip against scripted Instagram results -> (success, calls made, attempts recorded)."""
    left, calls = list(results), []
    reel = os.path.join(d, "reel.mp4")
    open(reel, "w").close()
    cid = rm.x("INSERT INTO clips (video_id, account_id, reel_path, published) VALUES ('v',?,?,0)",
               (acc_id, reel)).lastrowid

    class IG:
        def publish_reel(self, *a, **k):
            calls.append(1)
            if during_wait:
                rm.x(during_wait, (cid,))
            res = left.pop(0)
            if res != "ok":
                raise RuntimeError(res)
            return "media"

    rm.ig = lambda acc: IG()
    ok = rm.publish_clip(rm.get_account(acc_id), rm.q("SELECT * FROM clips WHERE id=?", (cid,), one=True))
    attempts = rm.q("SELECT attempts FROM clips WHERE id=?", (cid,), one=True)["attempts"]
    rm.x("DELETE FROM clips WHERE id=?", (cid,))
    return ok, len(calls), attempts


assert publish_with(REFUSED, REFUSED, "ok") == (True, 3, 0)
assert publish_with(REFUSED, REFUSED, REFUSED) == (False, 3, 1)  # still refused: one attempt used, next run retries
assert publish_with("Container not ready after 5 min", "ok") == (False, 1, 1)  # may have posted: never retried here
assert publish_with(REFUSED, "ok", during_wait="UPDATE clips SET published=1 WHERE id=?") == (False, 1, 0)  # no double post

posted, sources = [], iter("ABC")


def fake_process(acc, video_id, title="", force=False, query=None):
    for _ in range(3):
        rm.x("INSERT INTO clips (video_id, account_id, reel_path, published) VALUES (?,?,'x',0)", (video_id, acc["id"]))
    return [1]


def fake_publish(acc, clip):
    posted.append(clip["video_id"])
    rm.x("UPDATE clips SET published=1, published_at=? WHERE id=?", (f"{len(posted):03}", clip["id"]))
    return True


rm.find_new_video = lambda q: next(({"video_id": s, "title": s} for s in sources), None)
rm.process_video, rm.publish_clip = fake_process, fake_publish
for _ in range(10):
    rm.run_account(acc_id)
assert len(posted) == 9 and sorted(posted) == list("AAABBBCCC"), posted
assert posted[0] != posted[1] and posted[1] != posted[2], posted  # alternates while there is a choice
assert rm.get_account(acc_id)["last_outcome"] == "idle"

# catch-up after downtime (times in the machine's own zone, as the cron is)
def at(day, hour, minute=0):
    return r.datetime(2026, 12, day, hour, minute).astimezone()


def missed(last, back, **over):
    acc = {"enabled": 1, "cron": "0 9,13,17,21 * * *",
           "last_run_at": last and last.astimezone(r.timezone.utc).replace(tzinfo=None).isoformat(), **over}
    return rm.missed_run(acc, back)


assert missed(at(27, 17, 3), at(28, 0, 12))  # 21:00 passed while off
assert missed(at(23, 17), at(24, 23, 50))  # off for a day
assert not missed(at(27, 17, 3), at(27, 20, 30))  # restarted between two posts
assert not missed(at(27, 17, 3), at(28, 8, 15))  # 9:00 is about to post anyway
assert missed(at(27, 17, 3), at(28, 7, 45))
assert not missed(at(27, 21, 1), at(28, 0, 12))  # nothing missed
assert not missed(at(27, 17), at(28, 0, 12), enabled=0) and not missed(None, at(28, 0, 12))  # paused, brand new

ids = [acc_id] + [rm.save_account(None, {"name": n, "ig_business_id": n, "access_token": "x", "queries": "q"})
                  for n in ("u", "off", "fresh")]
# posts every 4 hours, next one 2 hours from now, so the result doesn't depend on when the test runs
hours = ",".join(str(h) for h in sorted((r.datetime.now().hour + 2 + 4 * i) % 24 for i in range(6)))
rm.x("UPDATE accounts SET cron=?, last_run_at='2026-12-01T00:00:00', enabled=1", (f"59 {hours} * * *",))
rm.x("UPDATE accounts SET enabled=0 WHERE id=?", (ids[2],))
rm.x("UPDATE accounts SET last_run_at=NULL WHERE id=?", (ids[3],))
ran, real_run = [], rm.run_account


def counted(account_id):
    ran.append(account_id)
    if len(ran) == 1:
        raise RuntimeError("one account failing must not cost the next its post")
    real_run(account_id)


rm.run_account = counted
rm.catch_up()
assert ran == ids[:2], ran  # weeks missed: still one each; paused and new accounts left alone
rm.catch_up()
assert ran == ids[:2] + ids[:1], ran  # restarting again posts nothing more for the one that succeeded
print("run_manager self-check OK", "".join(posted))
