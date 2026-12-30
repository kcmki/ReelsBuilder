# ReelsBuilder

Finds YouTube videos, cuts their most-replayed moments into vertical reels, and publishes them to one or more Instagram accounts on a schedule. Everything is managed from the web dashboard at https://reels.mekki.tech.

## How it works

Each **account** (Accounts page) has its own Instagram token, cron schedule, YouTube search queries, caption and edit style. On every scheduled run an account:

1. tops up its queue when fewer than two source videos are left in it: compares search results no account has used yet, takes the one with the most views per day (preferring videos with "most replayed" data, skipping news channels), downloads it and renders reels with its edit style,
2. publishes one queued reel, alternating between source videos. If Instagram refuses the upload with its temporary "processing failed" error, it tries up to four more times over about an hour.

If the app was off at a scheduled time, each account that missed a post sends **one** about five minutes after startup, however many it missed. It is skipped when the next scheduled post is less than an hour away.

One reel per run, so the cron sets the posting rate (`0 9,13,19 * * *` = 3 per day).

### Edit styles (rendered by ffmpeg)

- **single**: every highlight becomes its own reel; **montage**: highlights are joined with transitions (`fade`, `slideleft`, `zoomin`, …) into one reel
- **blur** (video over a blurred fill), **crop** (fill the frame) or **fit** (black bars), output 1080×1920 @ 30fps
- starts on a camera cut, slow push-in, zoom punch on the loudest moment, animated opening hook and closing text (each can be switched off)
- zoom, speed, saturation/contrast, edge trim (hides watermarks), fade-out, per-account logo

Highlights come from YouTube's "most replayed" heatmap (via yt-dlp), ignoring the spike every video has at 0:00. Evenly spaced picks fill in when a video has no or few peaks. The strongest moment is posted first.

### Dashboard

- **Accounts**: add/edit/pause accounts, upload a logo, test the connection, run now, **render from a specific YouTube URL**
- **Reels**: preview queued reels in the browser, publish one immediately, or drop it
- **Statistics**: views, shares, saves and watch time from Instagram (refreshed every 6 hours), ranking search phrases and source videos
- **Jobs / Settings / Logs / Executions / Instagram**: scheduler control, global settings, live logs, history

## Layout

- `run_manager.py`: scheduler, accounts, pipeline, DB (SQLite)
- `src/ClipBuilder.py`: ffmpeg editor plus the `EDIT_FIELDS` list that drives the dashboard form
- `src/InstagramHandler.py`: Graph API (resumable reel upload)
- `src/YoutubeExtractorHandler.py`: search (scrapetube) and download (yt-dlp)
- `src/stats.py`: pulls reel numbers from Instagram and builds the Statistics page's rankings
- `src/api.py`: internal API on :8080 used by the dashboard (Docker network only)
- `dashboard/`: FastAPI + Jinja + htmx web UI on :8000
- `settings.ini`: global defaults; the edited copy is persisted at `/app/data/settings.ini`

## Deploy

Pushing to `main` deploys via ZimaPaaS (`platform.yaml`, compose strategy). On first boot after the multi-account upgrade, the old `LONG_TIME_ACCESS_TOKEN` / `INSTAGRAM_BUISINESS_ACCOUNT` / `FB_PAGE_ID` env vars are turned into an account named `default`. After that, accounts are managed in the dashboard and the env vars are no longer read.

## Checks

```bash
python src/ClipBuilder.py                # window picking + real single/montage renders (needs ffmpeg)
python src/YoutubeExtractorHandler.py   # search result parsing and scoring
python test_run_manager.py              # video choice, source mixing (no network)
python test_stats.py                    # phrase recovery, Instagram sync, ranking (no network)
```
