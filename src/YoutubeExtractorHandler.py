import re
from typing import List, Optional
from pathlib import Path

import scrapetube
from yt_dlp import YoutubeDL


_AGE_DAYS = {"s": 1 / 86400, "mi": 1 / 1440, "h": 1 / 24, "d": 1, "w": 7, "mo": 30, "y": 365}


def _views(text: str) -> int:
    m = re.match(r"([\d.,]+)\s*([KMB]?)", text or "")
    if not m:
        return 0  # "No views"
    mult = {"": 1, "K": 1e3, "M": 1e6, "B": 1e9}[m.group(2)]
    return int(float(m.group(1).replace(",", "")) * mult)


def _seconds(text: str) -> int:
    """'1:02:03' -> 3723; 0 when missing (live streams have no length)."""
    total = 0
    for part in (text or "").split(":"):
        total = total * 60 + (int(part) if part.isdigit() else 0)
    return total


def _age_days(text: str) -> float:
    """'9mo ago', 'Streamed 2 years ago', '5m ago' -> days. Unknown counts as a year old."""
    m = re.search(r"(\d+)\s*([a-z]+)", text or "")
    if not m:
        return 365
    unit = "mi" if m.group(2) == "m" else m.group(2)
    return int(m.group(1)) * (_AGE_DAYS.get(unit[:2]) or _AGE_DAYS.get(unit[:1], 365))


def score(v: dict) -> float:
    """Views per day. Age is floored at a week so an hours-old upload can't win on a tiny sample."""
    return v["views"] / max(v["age_days"], 7)


# ponytail: hand-kept list of outlets without "news" in their name; add one here when it slips through
_NEWS = re.compile(
    r"news|\b(abc|nbc|cbs|cnn|cnbc|msnbc|bbc|cbc|ctv|itv|pbs|wsj|fox)\s?\d*\b|c-span|wall street journal|"
    r"new york times|washington post|associated press|\bafp\b|reuters|bloomberg|al jazeera|the guardian|"
    r"daily mail|the telegraph|the independent|the economist|financial times|usa today|inside edition|"
    r"france 24|trt world|\bcgtn\b|ruptly|\bwion\b|\bndtv\b|times of india|hindustan times|india today|"
    r"firstpost|south china morning post|^(the sun|the times|time|ap|dw|rt|vice)$", re.I)
# public footage, though YouTube files some of it under "News & Politics"
_OFFICIAL = re.compile(r"^(u\.?s\.? (navy|air force|army|marine|coast guard|space force)|nasa\b|dvids)", re.I)


def is_news(channel: str, categories: Optional[list] = None) -> bool:
    """News outlets claim copyright on their footage. YouTube often omits the category, so the name decides first."""
    channel = (channel or "").strip()
    return bool(_NEWS.search(channel)) or ("News & Politics" in (categories or []) and not _OFFICIAL.match(channel))


class YoutubeExtractorHandler:

    def search_videos(self, query: str, limit: int = 10, sort_by: str = "relevance", sleep: int = 1) -> List[dict]:
        """Search YouTube; returns [{video_id, title, channel, views, seconds, age_days}]."""
        results = []
        for v in scrapetube.get_search(query=query, limit=limit, sleep=sleep, sort_by=sort_by, results_type="video"):
            vid = v.get("videoId")
            if vid:
                runs = (v.get("title") or {}).get("runs") or [{}]
                text = lambda key: (v.get(key) or {}).get("simpleText", "")
                results.append({"video_id": vid, "title": runs[0].get("text", ""),
                                "channel": ((v.get("ownerText") or {}).get("runs") or [{}])[0].get("text", ""),
                                "views": _views(text("viewCountText")), "seconds": _seconds(text("lengthText")),
                                "age_days": _age_days(text("publishedTimeText"))})
        return results

    def check_video(self, video_id: str) -> dict:
        """{heatmap: has "most replayed" data, news: from a news outlet}. Metadata only, nothing is downloaded."""
        opts = {"quiet": True, "no_warnings": True, "noprogress": True, "ignore_no_formats_error": True}
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)
        return {"heatmap": bool(info.get("heatmap")), "news": is_news(info.get("channel"), info.get("categories"))}

    def download_video(self, url: str, output_path: str, max_height: int = 1080) -> dict:
        """Download to output_path. Returns {path, title, duration, heatmap}.

        heatmap is yt-dlp's "most replayed" data ([{start_time, end_time, value}]) or None.
        """
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        ydl_opts = {
            # H.264 + AAC first: decodes several times faster than AV1/VP9 and muxes cleanly into mp4
            "format": (f"bv*[height<={max_height}][vcodec^=avc1]+ba[ext=m4a]/"
                       f"bv*[height<={max_height}]+ba/b[height<={max_height}]/b"),
            "outtmpl": str(output_path),
            "merge_output_format": "mp4",
            "quiet": True,
            "noprogress": True,
        }
        with YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
        return {
            "path": str(output_path),
            "title": info.get("title") or "",
            "duration": info.get("duration"),
            "heatmap": info.get("heatmap") or None,
        }

    @staticmethod
    def video_id(url: str) -> Optional[str]:
        m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/)([\w-]{11})", url)
        return m.group(1) if m else None


if __name__ == "__main__":
    assert [_views(t) for t in ("5,718,438 views", "1.2M views", "No views", "")] == [5718438, 1200000, 0, 0]
    assert [_seconds(t) for t in ("3:01:06", "1:59", "")] == [10866, 119, 0]
    assert [_age_days(t) for t in ("4d ago", "9mo ago", "Streamed 2 years ago", "3 weeks ago", "")] == [4, 270, 730, 21, 365]
    assert _age_days("5m ago") == _age_days("5 minutes ago") and _age_days("5m ago") < 1
    assert score({"views": 5_700_000, "age_days": 1825}) > score({"views": 2880, "age_days": 1})
    for name in ("The Wall Street Journal", "NBC News", "CNN-News18", "CNBC-TV18", "ABC7", "FOX 5 Washington DC",
                 "BBC", "WION", "Al Jazeera English", "The Sun", "NEWS24"):
        assert is_news(name), name
    for name in ("U.S. Navy", "NASA Video", "SpaceX", "VideoFromSpace", "Timeless Machines", "Foxtrot Alpha",
                 "FIA World Rally Championship", "DutchCarContent", "The Sunday Drive", "Naval Aviation POV", ""):
        assert not is_news(name), name
    assert is_news("Some Outlet", ["News & Politics"]) and not is_news("U.S. Navy", ["News & Politics"])
    print("YoutubeExtractorHandler self-check OK")
