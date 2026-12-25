"""ffmpeg-only reel editor: picks highlight windows and renders 9:16 reels."""
import json
import array
import logging
import re
import shutil
import subprocess
import tempfile
import textwrap
from pathlib import Path
from typing import List, Optional

log = logging.getLogger("reels_manager")
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

# Single source of truth for per-account editing options (the dashboard renders its form from this).
# (key, label, type, default, options/hint)
EDIT_FIELDS = [
    ("mode", "Reel type", "select", "single", ["single", "montage"]),
    ("layout", "Layout", "select", "blur", ["blur", "crop", "fit"]),
    ("clips_count", "Highlights per video", "int", 5, "single: reels per video · montage: segments in the reel"),
    ("clip_length", "Highlight length (s)", "float", 20, "montage: use 3-8s for punchy cuts"),
    ("max_duration", "Max reel length (s)", "float", 90, ""),
    ("transition", "Montage transition", "select", "fade",
     ["none", "fade", "fadeblack", "dissolve", "wipeleft", "slideleft", "slideup", "circleopen", "zoomin", "pixelize"]),
    ("transition_duration", "Transition length (s)", "float", 0.5, ""),
    ("zoom", "Foreground zoom", "float", 1.0, "blur layout: >1 fills more of the frame"),
    ("speed", "Playback speed", "float", 1.0, "0.5 - 2.0"),
    ("saturation", "Saturation", "float", 1.15, "1 = original"),
    ("contrast", "Contrast", "float", 1.05, "1 = original"),
    ("trim_right", "Trim right edge (%)", "float", 10, "hides channel watermarks"),
    ("trim_bottom", "Trim bottom edge (%)", "float", 10, ""),
    ("fade", "Fade out at the end", "bool", True, ""),
    ("snap", "Start on a scene cut", "bool", True, "moves each start to a nearby camera cut"),
    ("push_in", "Slow push-in", "bool", True, "the picture drifts closer through the clip"),
    ("punch", "Zoom punch at the peak", "bool", True, "quick zoom on the loudest moment"),
    ("hook", "Opening hook text", "text", "{title}", "animated, first 3 seconds; supports {title}; empty = none"),
    ("text", "Closing text", "text", "", "last 2 seconds, e.g. Follow for more; empty = none"),
    ("text_position", "Text position", "select", "top", ["top", "center", "bottom"]),
    ("logo_position", "Logo position", "select", "bottom", ["none", "top", "bottom"]),
]
EDIT_DEFAULTS = {k: d for k, _, _, d, _ in EDIT_FIELDS}
W, H, FPS = 1080, 1920, 30
HOOK_SECONDS, CLOSING_SECONDS = 3.0, 2.0


def coerce_edit(raw: Optional[dict]) -> dict:
    """Merge user values over defaults, casting to the declared type (input comes from the web form)."""
    out = dict(EDIT_DEFAULTS)
    for key, _, typ, default, opts in EDIT_FIELDS:
        if not raw or key not in raw or raw[key] is None:
            continue
        v = raw[key]
        try:
            if typ == "int":
                out[key] = int(float(v))
            elif typ == "float":
                out[key] = float(v)
            elif typ == "bool":
                out[key] = v if isinstance(v, bool) else str(v).lower() in ("1", "true", "on", "yes")
            elif typ == "select":
                out[key] = v if v in opts else default
            else:
                out[key] = str(v)
        except (TypeError, ValueError):
            pass
    out["speed"] = min(max(out["speed"], 0.5), 2.0)  # atempo range
    out["clips_count"] = max(out["clips_count"], 1)
    return out


def probe(path: str) -> dict:
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type",
         "-of", "json", str(path)],
        capture_output=True, text=True, check=True,
    )
    data = json.loads(r.stdout)
    return {
        "duration": float(data["format"]["duration"]),
        "has_audio": any(s.get("codec_type") == "audio" for s in data.get("streams", [])),
    }


def _has_video(path: str) -> bool:
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "stream=index",
                        "-of", "csv=p=0", str(path)], capture_output=True, text=True)
    return bool(r.stdout.strip())


def clean_title(title: str) -> str:
    """YouTube title -> short on-screen hook: no hashtags, emoji (the font has none) or '| channel' tails."""
    t = re.sub(r"#\w+", "", title or "")
    t = re.split(r"\s[|•]+\s?", t.strip(" |•"))[0]
    t = "".join(c for c in t if ord(c) < 0x2000 or c in "–—‘’“”…€")
    return textwrap.shorten(t.strip(" -–—,:"), 60, placeholder="…")


def scene_cuts(source: str, start: float, length: float) -> List[float]:
    """Absolute times of camera cuts inside [start, start+length]."""
    r = subprocess.run(["ffmpeg", "-hide_banner", "-ss", f"{start:.2f}", "-t", f"{length:.2f}", "-i", source, "-an",
                        "-vf", "scale=320:-2,select='gt(scene,0.3)',showinfo", "-f", "null", "-"],
                       capture_output=True, text=True, errors="replace")
    return [start + float(t) for t in re.findall(r"pts_time:([\d.]+)", r.stderr)]


def snap_windows(windows: List[tuple], cuts_in, duration: float) -> List[tuple]:
    """Move each start to the closest camera cut (at most 2.5s away) unless that would overlap another window."""
    out = list(windows)
    for i, (start, length) in enumerate(out):
        reach = min(2.5, length / 4)
        lo = max(0.0, start - reach)
        for cut in sorted(cuts_in(lo, start + reach - lo), key=lambda c: abs(c - start)):
            s = round(cut + 0.02, 2)  # land just after the cut, never on the last frame of the old shot
            if s + length <= duration and all(abs(s - o) >= length for j, (o, _) in enumerate(out) if j != i):
                out[i] = (s, length)
                break
    return out


def loudest_moment(source: str, start: float, length: float) -> Optional[float]:
    """Seconds into the window of its loudest 0.1s, or None if it's silent or too near an edge to animate."""
    r = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(start), "-t", str(length), "-i", source, "-vn",
                        "-ac", "1", "-ar", "8000", "-f", "s16le", "-"], capture_output=True)
    pcm = array.array("h", r.stdout[:len(r.stdout) // 2 * 2])
    # skip the edges: a punch in the first second would fight the hook, one at the very end is cut off
    levels = [(sum(x * x for x in pcm[i:i + 800]), i / 8000)
              for i in range(8000, len(pcm) - 8000, 800)]
    level, at = max(levels, default=(0, 0.0))
    return at if level else None


def pick_windows(heatmap: Optional[list], duration: float, count: int, length: float) -> List[tuple]:
    """Return up to `count` non-overlapping (start, length) windows, strongest first.

    heatmap: yt-dlp "most replayed" list [{start_time, end_time, value}]. Its peaks are taken first
    (opened slightly early so the moment has context); evenly spaced windows fill whatever is left.
    """
    length = min(length, duration)
    step = duration / (count + 1)
    # every heatmap spikes at 0:00 because everyone starts there; that's the intro, not a highlight
    heatmap = [m for m in heatmap or [] if float(m["start_time"]) >= duration * 0.03]
    candidates = [float(m["start_time"]) - length * 0.3
                  for m in sorted(heatmap, key=lambda m: m.get("value", 0), reverse=True)]
    candidates += [step * (i + 1) - length / 2 for i in range(count)]
    starts = []
    for s in candidates:
        s = max(0.0, min(s, duration - length))
        if all(abs(s - o) >= length for o in starts):
            starts.append(s)
        if len(starts) == count:
            break
    return [(round(s, 2), length) for s in starts]


def _run(cmd: list):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {r.stderr[-1500:]}")


ENC = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", "-r", str(FPS),
       "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2"]


class ClipBuilder:
    def __init__(self, edit: Optional[dict] = None, logo_path: Optional[str] = None):
        self.e = coerce_edit(edit)
        self.logo = Path(logo_path) if logo_path and Path(logo_path).exists() else None

    # --- one highlight -> normalized 1080x1920 segment --------------------------------
    def _motion(self, length: float, peak: Optional[float]) -> str:
        """Sub-pixel zoom (perspective interpolates, so slow moves don't jitter like zoompan/crop)."""
        zoom = "1"
        if self.e["push_in"]:
            zoom += f"+0.06*min(on/{max(length * FPS, 1):.0f},1)"
        if self.e["punch"] and peak is not None:
            p = int(peak * FPS)  # 3 frames in, 18 frames easing back out
            zoom += (f"+0.12*if(between(on,{p},{p + 3}),(on-{p})/3,"
                     f"if(between(on,{p + 3},{p + 21}),pow(1-(on-{p + 3})/18,2),0))")
        if zoom == "1":
            return ""
        near = f"(0.5-0.5/({zoom}))"
        x, y, xx, yy = f"W*{near}", f"H*{near}", f"W*(1-{near})", f"H*(1-{near})"
        return (f",perspective=x0='{x}':y0='{y}':x1='{xx}':y1='{y}':x2='{x}':y2='{yy}':x3='{xx}':y3='{yy}'"
                f":eval=frame")

    def _video_chain(self, length: float, peak: Optional[float]) -> str:
        """length and peak are in output seconds (after speed)."""
        e = self.e
        trim = f"crop=iw*{1 - e['trim_right'] / 100:.4f}:ih*{1 - e['trim_bottom'] / 100:.4f}:0:0"
        look = f"eq=saturation={e['saturation']}:contrast={e['contrast']},setpts=PTS/{e['speed']}"
        if e["layout"] == "crop":
            body = f"[0:v]{trim},{look},scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H}[v]"
        elif e["layout"] == "fit":
            body = (f"[0:v]{trim},{look},scale={W}:{H}:force_original_aspect_ratio=decrease,"
                    f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:black[v]")
        else:  # blur: blurred fill behind a centered foreground
            fw, fh = int(W * e["zoom"]) // 2 * 2, int(H * e["zoom"]) // 2 * 2
            body = (f"[0:v]{trim},{look},split[a][b];"
                    f"[a]scale={W // 4}:{H // 4}:force_original_aspect_ratio=increase,crop={W // 4}:{H // 4},"
                    f"boxblur=10:2,scale={W}:{H}[bg];"
                    f"[b]scale={fw}:{fh}:force_original_aspect_ratio=decrease[fg];"
                    f"[bg][fg]overlay=(W-w)/2:(H-h)/2[v]")
        return body + f";[v]setsar=1,fps={FPS},format=yuv420p{self._motion(length, peak)}[vout]"

    def render_segment(self, source: str, start: float, length: float, out: str, has_audio: bool):
        cmd = ["ffmpeg", "-y", "-ss", str(start), "-t", str(length), "-i", source]
        peak = loudest_moment(source, start, length) if has_audio and self.e["punch"] else None
        chain = self._video_chain(length / self.e["speed"], None if peak is None else peak / self.e["speed"])
        if has_audio:
            achain = f"[0:a]atempo={self.e['speed']},aresample=48000[aout]"
        else:
            cmd += ["-f", "lavfi", "-t", str(length / self.e["speed"]), "-i", "anullsrc=r=48000:cl=stereo"]
            achain = "[1:a]anull[aout]"
        cmd += ["-filter_complex", f"{chain};{achain}", "-map", "[vout]", "-map", "[aout]",
                *ENC, out]
        _run(cmd)

    # --- segments -> one clip with transitions ---------------------------------------
    def join(self, segments: List[str], out: str):
        if len(segments) == 1:
            shutil.copy(segments[0], out)
            return
        t = self.e["transition_duration"]
        if self.e["transition"] == "none" or t <= 0:
            lst = Path(out).with_suffix(".txt")
            lst.write_text("".join(f"file '{Path(s).resolve().as_posix()}'\n" for s in segments))
            _run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", out])
            lst.unlink()
            return
        durs = [probe(s)["duration"] for s in segments]
        t = min(t, min(durs) / 2)
        parts, v, a, offset = [], "[0:v]", "[0:a]", 0.0
        for i in range(1, len(segments)):
            offset += durs[i - 1] - t
            parts.append(f"{v}[{i}:v]xfade=transition={self.e['transition']}:duration={t}:offset={offset:.3f}[v{i}]")
            parts.append(f"{a}[{i}:a]acrossfade=d={t}[a{i}]")
            v, a = f"[v{i}]", f"[a{i}]"
        cmd = ["ffmpeg", "-y"]
        for s in segments:
            cmd += ["-i", s]
        _run(cmd + ["-filter_complex", ";".join(parts), "-map", v, "-map", a, *ENC, out])

    # --- logo, text, fades, length cap -----------------------------------------------
    def _drawtext(self, text: str, file: Path, start: float, end: float) -> str:
        """Text that slides up while fading in, holds, then fades out between start and end."""
        file.write_text("\n".join(textwrap.wrap(text, 20)[:4]), encoding="utf-8", newline="\n")
        y = {"top": "h*0.12", "center": "(h-text_h)/2", "bottom": "h*0.78-text_h"}[self.e["text_position"]]
        # ':' and '\' are drawtext separators; use forward slashes and escape the drive colon on Windows
        path = file.resolve().as_posix().replace(":", "\\:")
        enter = f"min((t-{start:.2f})/0.35,1)"
        return (f"drawtext=textfile='{path}':expansion=none:fontfile='{FONT if Path(FONT).exists() else ''}'"
                f":fontsize={int(H * 0.035)}:fontcolor=white:borderw=5:bordercolor=black:line_spacing=12"
                f":text_align=C:x=(w-text_w)/2:y='{y}+90*pow(1-{enter},3)'"
                f":alpha='max(0,min({enter},({end:.2f}-t)/0.25))':enable='between(t,{start:.2f},{end:.2f})'")

    def finish(self, src: str, out: str, title: str = ""):
        e = self.e
        dur = min(probe(src)["duration"], e["max_duration"])
        cmd = ["ffmpeg", "-y", "-i", src]
        chain, v = [], "[0:v]"
        if self.logo and e["logo_position"] != "none":
            cmd += ["-i", str(self.logo)]
            y = int(H * 0.04) if e["logo_position"] == "top" else f"H-h-{int(H * 0.04)}"
            chain.append(f"[1:v]scale=-1:{int(H * 0.06)}[lg];{v}[lg]overlay=(W-w)/2:{y}[vl]")
            v = "[vl]"
        hook, closing = (e[k].replace("{title}", clean_title(title)).strip() for k in ("hook", "text"))
        hook_end = min(HOOK_SECONDS, dur / 2)
        filters, files = [], []
        for text, start, end in ((hook, 0.0, hook_end), (closing, max(hook_end, dur - CLOSING_SECONDS), dur)):
            if text:
                files.append(Path(out).with_suffix(f".{len(files)}.txt"))
                filters.append(self._drawtext(text, files[-1], start, end))
        afilter = "anull"
        # no fade-in: the first frame is what stops the scroll
        if e["fade"] and dur > 2:
            filters.append(f"fade=t=out:st={dur - 0.3:.2f}:d=0.3")
            afilter = f"afade=t=out:st={dur - 0.3:.2f}:d=0.3"
        chain.append(f"{v}{','.join(filters) or 'null'}[vout]")
        chain.append(f"[0:a]{afilter}[aout]")
        cmd += ["-t", f"{dur:.2f}", "-filter_complex", ";".join(chain), "-map", "[vout]", "-map", "[aout]",
                *ENC, "-movflags", "+faststart", out]
        try:
            _run(cmd)
        finally:
            for f in files:
                f.unlink(missing_ok=True)

    # --- full pipeline ---------------------------------------------------------------
    def build(self, source: str, heatmap: Optional[list], out_dir: str, title: str = "") -> List[str]:
        """Render reels for one downloaded video. Returns output paths, strongest moment first."""
        e = self.e
        info = probe(source)
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        windows = pick_windows(heatmap, info["duration"], e["clips_count"], e["clip_length"] * e["speed"])
        if e["snap"]:
            windows = snap_windows(windows, lambda at, span: scene_cuts(source, at, span), info["duration"])
        if e["mode"] == "montage":  # open on the strongest moment, then tell the rest in order
            windows = windows[:1] + sorted(windows[1:])
        outputs = []
        with tempfile.TemporaryDirectory(dir=out_dir) as tmp:
            segs = []
            for i, (start, length) in enumerate(windows):
                seg = f"{tmp}/seg_{i}.mp4"
                try:
                    self.render_segment(source, start, length, seg, info["has_audio"])
                    if probe(seg)["duration"] < 1:
                        raise RuntimeError("segment came out empty")
                    if not _has_video(seg):
                        raise RuntimeError("segment has no video frames")
                except Exception as err:
                    # one bad window (corrupt stretch of the source) shouldn't sink the whole video
                    log.warning("skipping window %s@%.1fs: %s", i, start, str(err)[-300:])
                    continue
                segs.append(seg)
            if not segs:
                raise RuntimeError(f"no usable segments out of {len(windows)} windows")
            groups = [segs] if e["mode"] == "montage" else [[s] for s in segs]
            for i, group in enumerate(groups):
                joined = f"{tmp}/joined_{i}.mp4"
                self.join(group, joined)
                out = out_dir / f"reel_{i + 1}.mp4"
                self.finish(joined, str(out), title)
                outputs.append(str(out))
        return outputs


if __name__ == "__main__":
    # self-check: window picking + a real render of both modes from a synthetic source
    from concurrent.futures import ThreadPoolExecutor

    hm = [{"start_time": t, "end_time": t + 1, "value": v}
          for t, v in [(0, 1.0), (10, 0.9), (11, 0.8), (50, 0.95), (90, 0.5)]]
    w = pick_windows(hm, 100, 3, 10)
    assert w == [(47.0, 10), (7.0, 10), (87.0, 10)], w  # strongest first; 0s intro spike and overlapping 11s skipped
    assert pick_windows(None, 100, 3, 10) == [(20.0, 10), (45.0, 10), (70.0, 10)]
    assert pick_windows(hm, 5, 2, 10) == [(0.0, 5)]  # short video clamps
    # sparse heatmap: the peak is kept, evenly spaced windows top it up
    assert pick_windows([{"start_time": 25, "value": 1}], 40, 4, 5) == [(23.5, 5), (5.5, 5), (13.5, 5), (29.5, 5)]
    # snapping: nearest cut wins, but never into a neighbouring window or past the end
    assert snap_windows([(20, 10)], lambda *_: [18.0, 21.0], 100) == [(21.02, 10)]
    assert snap_windows([(20, 10), (30, 10)], lambda *_: [21.0], 100)[0] == (20, 10)
    assert snap_windows([(90, 10)], lambda *_: [91.0], 100) == [(90, 10)]
    assert coerce_edit({"speed": "9", "mode": "evil", "fade": "on"})["speed"] == 2.0
    assert coerce_edit({"mode": "evil"})["mode"] == "single"
    assert clean_title("TRY NOT TO LAUGH \U0001f923 Best Videos | Funny TV #shorts") == "TRY NOT TO LAUGH Best Videos"
    assert clean_title("\U0001f923 #lol") == ""

    import sys
    with tempfile.TemporaryDirectory() as d:
        src, broken = f"{d}/src.mp4", f"{d}/broken.mp4"
        # red -> test pattern camera cut at 6s, one loud beep at 9s
        _run(["ffmpeg", "-y", "-f", "lavfi", "-i", "color=red:s=1280x720:r=30:d=6", "-f", "lavfi",
              "-i", "testsrc2=s=1280x720:d=12", "-f", "lavfi", "-i", "sine=d=18", "-filter_complex",
              "[0:v][1:v]concat=n=2:v=1[v];[2:a]volume='if(between(t,9,9.2),1,0.1)':eval=frame[a]",
              "-map", "[v]", "-map", "[a]", *ENC, src])
        cuts = scene_cuts(src, 4, 5)
        assert len(cuts) == 1 and abs(cuts[0] - 6) < 0.1, cuts
        assert abs(loudest_moment(src, 5, 8) - 4) < 0.25, loudest_moment(src, 5, 8)
        # video stream ends at 10s but audio runs to 30s (the production failure): bad windows are skipped
        _run(["ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc2=s=1280x720:d=10", "-f", "lavfi", "-i", "sine=d=30",
              *ENC, broken])

        def case(c):
            name, source, edit, expected = c
            outs = ClipBuilder({"clips_count": 3, "clip_length": 4, **edit}).build(
                source, None, f"{d}/{name}", title="100% self: check's title, long enough to wrap")
            assert len(outs) == expected, (name, outs)
            assert not list(Path(f"{d}/{name}").glob("*.txt")), "text files left behind"
            p = probe(outs[0])
            assert p["has_audio"], p
            print(name, [round(probe(o)["duration"], 1) for o in outs])

        with ThreadPoolExecutor(4) as pool:
            list(pool.map(case, [
                ("single", src, {"text": "Follow for more"}, 3),
                ("montage", src, {"mode": "montage", "transition": "slideleft"}, 1),
                ("plain", src, {"push_in": False, "punch": False, "snap": False, "hook": "", "clips_count": 1}, 1),
                ("broken", broken, {}, 1),
            ]))
        if "--keep" in sys.argv:
            shutil.copytree(d, sys.argv[-1], dirs_exist_ok=True)
    print("ClipBuilder self-check OK")
