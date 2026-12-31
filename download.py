"""
Downloader worker: saves the video (MP4) or audio (MP3) of a link.

Runs on GitHub Actions (.github/workflows/download.yml) for one row of the
`downloads` table (DOWNLOAD_ID). Users: video up to 720p and 48 MB, kept 24 hours.
Admin: video up to 1080p; files over 48 MB go to the private media repo.
"""

import json
import os
import sys
from pathlib import Path
import tempfile

DOWNLOAD_ID = os.environ.get("DOWNLOAD_ID", "")
os.environ.setdefault("JOB_ID", DOWNLOAD_ID)
os.environ.setdefault("VIDEO_ID", DOWNLOAD_ID)

import requests  # noqa: E402

import make_video as M  # noqa: E402
import transcribe as T  # noqa: E402

log = T.log
MAX_SUPABASE = 48 * 1024 * 1024


def get_job():
    r = requests.get(f"{M.SUPABASE_URL}/rest/v1/downloads", params={"id": f"eq.{DOWNLOAD_ID}", "select": "*"},
                     headers=M.sb_headers(), timeout=30)
    r.raise_for_status()
    rows = r.json()
    if not rows:
        raise RuntimeError("download row not found")
    return rows[0]


def update(**fields):
    from datetime import datetime, timezone

    fields["updated_at"] = datetime.now(timezone.utc).isoformat()
    requests.patch(f"{M.SUPABASE_URL}/rest/v1/downloads", params={"id": f"eq.{DOWNLOAD_ID}"},
                   headers=M.sb_headers({"Content-Type": "application/json", "Prefer": "return=minimal"}),
                   data=json.dumps(fields), timeout=30).raise_for_status()


def progress(text, pct=None):
    log("PROGRESS:", text)
    try:
        update(progress=text, **({"progress_pct": int(pct)} if pct is not None else {}))
    except Exception:  # noqa: BLE001
        pass


def fetch(url, kind, height, work: Path, audio_kbps, start=None, end=None):
    """Download with yt-dlp (only start..end seconds if given). Returns (file path, info dict)."""
    for f in work.glob("dl*"):
        f.unlink()
    out = str(work / "dl.%(ext)s")
    cmd = T.ytdlp_base(url) + ["--write-info-json", "-o", out]
    if start is not None or end is not None:
        a = f"{float(start or 0):.2f}"
        b = f"{float(end):.2f}" if end is not None else "inf"
        cmd += ["--download-sections", f"*{a}-{b}", "--force-keyframes-at-cuts"]
    if kind == "audio":
        cmd += ["-f", "ba/b", "-x", "--audio-format", "mp3", "--audio-quality", f"{audio_kbps}K"]
    else:
        cmd += ["-f", (f"bv*[height<={height}][ext=mp4]+ba[ext=m4a]/bv*[height<={height}]+ba/"
                       f"b[height<={height}]/b"),
                "--merge-output-format", "mp4", "--remux-video", "mp4"]
    T.run(cmd + [url], timeout=3000)
    info = {}
    info_file = work / "dl.info.json"
    if info_file.exists():
        try:
            info = json.loads(info_file.read_text())
        except Exception:  # noqa: BLE001
            pass
    want = ".mp3" if kind == "audio" else ".mp4"
    files = [f for f in work.glob("dl.*") if f.suffix == want] or \
            [f for f in work.glob("dl.*") if f.suffix not in (".json", ".part")]
    if not files:
        raise RuntimeError("Downloaded file not found")
    return files[0], info


def fetch_saved(url, kind, work: Path, is_user, start=None, end=None):
    """saved://videos/<id> or saved://downloads/<id>: a part of a file already made in the app."""
    table, row_id = url[len("saved://"):].split("/", 1)
    rows = M.sb_select(table, {"id": f"eq.{row_id}", "select": "*"})
    if not rows or rows[0].get("status") != "done":
        raise RuntimeError("The original file was not found (it may have been deleted or expired).")
    row = rows[0]
    path = row.get("video_path") if table == "videos" else row.get("file_path")
    if not path:
        raise RuntimeError("The original file was not found (it may have been deleted or expired).")
    ext = Path(path.split("?")[0]).suffix or ".mp4"
    src = work / f"orig{ext}"
    progress("Getting the file", 20)
    if row.get("storage") == "github":
        M.gh_release_download_by_url(path, src)
    else:
        M.storage_download("videos" if table == "videos" else "downloads", path, src)
    total = M.media_duration(src)
    a = max(0.0, float(start or 0))
    b = min(total, float(end)) if end is not None else total
    if b - a < 0.5:
        raise RuntimeError(f"The file is only {total:.0f} seconds long. Check the From / To times.")
    progress("Cutting the part", 50)
    audio = kind == "audio" or ext == ".mp3"
    out = work / ("part.mp3" if audio else "part.mp4")
    codec = (["-vn", "-c:a", "libmp3lame", "-b:a", "192k"] if audio else
             ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23" if is_user else "20",
              "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart"])
    M.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{a:.2f}", "-i", src, "-t", f"{b - a:.2f}", *codec, out],
          timeout=3000)
    return out, {"title": row.get("title")}


def parse_srt(text):
    """SRT text -> [(start, end, words)]"""
    caps = []
    for block in text.replace("\ufeff", "").replace("\r", "").split("\n\n"):
        lines = [x for x in block.strip().split("\n") if x.strip()]
        for k, ln in enumerate(lines):
            if "-->" in ln:
                a, b = [x.strip() for x in ln.split("-->", 1)]
                words = " ".join(lines[k + 1:]).strip()
                if words:
                    caps.append((T._secs(*T._TS.search(a).groups()), T._secs(*T._TS.search(b).groups()), words))
                break
    return caps


def ensure_fonts():
    """Hindi fonts for burnt-in subtitles (the download runner does not have them)."""
    import subprocess

    if subprocess.run("fc-list | grep -qi 'Noto Sans Devanagari'", shell=True).returncode == 0:
        return
    cmd = "sudo apt-get install -y -qq --no-install-recommends fonts-noto-core"
    if subprocess.run(cmd, shell=True).returncode != 0:
        subprocess.run("sudo apt-get update -qq && " + cmd, shell=True, check=True)


def burn_subtitles(job, work: Path, is_user):
    """subs://<transcript id>: the video of that link with its SRT printed on the picture."""
    tid = job["url"][len("subs://"):]
    rows = M.sb_select("transcripts", {"id": f"eq.{tid}", "select": "url,title,srt,srt_status"})
    if not rows or not rows[0].get("srt"):
        raise RuntimeError("The SRT of this transcript was not found. Make the SRT first.")
    t = rows[0]
    link = t["url"]
    T.mask(link)
    caps = parse_srt(t["srt"])
    if not caps:
        raise RuntimeError("The SRT is empty. Press 'Make SRT again' on the transcript.")
    progress("Getting the fonts", 8)
    ensure_fonts()
    src, info = None, {}
    for h in ([720, 480] if is_user else [1080]):
        progress("Downloading the video", 20)
        src, info = fetch(link, "video", h, work, 128)
        progress("Printing the subtitles on the video", 55)
        w, hgt = M.probe_size(src)
        ass = work / "subs.ass"
        M.write_ass(caps, w, hgt, ass, style="box" if hgt > w else "classic")
        out = work / "with_subs.mp4"
        rate = ["-maxrate", "1500k", "-bufsize", "3000k"] if is_user else []
        M.run(["ffmpeg", "-y", "-v", "error", "-i", src, "-vf", f"ass={ass}", "-c:v", "libx264",
               "-preset", "veryfast", "-crf", "23" if is_user else "21", *rate, "-pix_fmt", "yuv420p",
               "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", out], timeout=5400)
        if not is_user or out.stat().st_size <= MAX_SUPABASE:
            break
    info = {**info, "title": t.get("title") or info.get("title")}
    return out, info


def shrink_to_fit(src: Path, work: Path):
    """Re-encode a video so that it fits in 48 MB (lower bitrate / height as needed)."""
    dur = M.media_duration(src) or 0
    if dur <= 0:
        return src
    kbps = int(44 * 8 * 1024 / dur) - 96  # video kbit/s that keeps the file near 44 MB
    if kbps < 150:
        log(f"too long to fit in 48 MB ({dur:.0f}s)")
        return src
    h = 720 if kbps >= 1200 else 480 if kbps >= 550 else 360
    progress(f"File is large, making it smaller ({h}p)", 60)
    out = work / "small.mp4"
    M.run(["ffmpeg", "-y", "-v", "error", "-i", src, "-vf", f"scale=-2:'min({h},ih)'",
           "-c:v", "libx264", "-preset", "veryfast", "-b:v", f"{kbps}k", "-maxrate", f"{int(kbps * 1.3)}k",
           "-bufsize", f"{kbps * 2}k", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k",
           "-movflags", "+faststart", out], timeout=5400)
    log(f"made smaller: {out.stat().st_size / 1e6:.1f} MB at {h}p, {kbps} kbit/s")
    return out


# ------------------------------------------------------------- dubbing --
# job["dub"] = {"language": "hindi" | "hinglish" | "english" | ..., "voice": "auto"|"male"|"female",
#               "original": "low"|"off", "subtitles": bool}
LANG_TEXT = {
    "hindi": "Hindi, in Devanagari script",
    "hinglish": ("Hinglish: everyday spoken Hindi mixed with the common English words people really use, "
                 "written in Devanagari script (English words too), so a Hindi voice can read it"),
    "english": "simple Indian English",
    "marathi": "Marathi", "gujarati": "Gujarati", "bengali": "Bengali", "tamil": "Tamil",
    "telugu": "Telugu", "kannada": "Kannada", "malayalam": "Malayalam", "urdu": "Urdu, in Urdu script",
}

DUB_PROMPT = """You are dubbing this media into {lang}.
Listen to ALL the speech from start to end and split it into short segments: one sentence or phrase each,
2 to 10 seconds long, following the natural pauses. For every segment give:
- "s": the start time and "e": the end time of the original speech (MM:SS.s, from the start of this media)
- "g": the speaker's voice, "M" for a man or "F" for a woman
- "t": the meaning of what is said, translated into {lang}. Speak it the way a native speaker would say it,
  natural and simple. It must be possible to say it in about the same time as the original, so keep it short.
  If the speech is already in this language, write it as it is.
Ignore music and singing unless they carry important words. Do not add anything that is not said.
Answer ONLY with a JSON array like:
[{{"s": "00:01.2", "e": "00:04.8", "g": "M", "t": "..."}}]"""

DUB_CHUNK = 600  # seconds of audio per Gemini call


def _dub_segments(src: Path, work: Path, language):
    """[(start, end, gender, text)] for the whole media, translated."""
    total = M.media_duration(src)
    audio = work / "dub_audio.mp3"
    M.run(["ffmpeg", "-y", "-v", "error", "-i", src, "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k", audio])
    prompt = DUB_PROMPT.format(lang=LANG_TEXT.get(language, language))
    starts = list(range(0, int(total) + 1, DUB_CHUNK)) if total > DUB_CHUNK * 1.3 else [0]
    segs = []
    for k, off in enumerate(starts):
        part = audio
        if len(starts) > 1:
            part = work / f"dub_part{k}.mp3"
            M.run(["ffmpeg", "-y", "-v", "error", "-ss", str(off), "-t", str(DUB_CHUNK), "-i", audio, "-c", "copy", part])
        progress(f"Translating the speech ({k + 1} of {len(starts)})", 30 + int(25 * k / len(starts)))
        f = T.gemini_upload(part, "audio/mpeg")
        try:
            raw = T.gemini_generate([{"file_data": {"mime_type": "audio/mpeg", "file_uri": f["uri"]}},
                                     {"text": prompt}], f"[dub {k + 1}]", hedge=T.hedge_for(DUB_CHUNK))
        finally:
            T.gemini_delete(f["name"])
        items = M.parse_json(raw)
        if isinstance(items, dict):
            items = items.get("segments") or []
        for it in items or []:
            try:
                a = T._secs(*T._TS.search(str(it["s"])).groups()) + off
                b = T._secs(*T._TS.search(str(it["e"])).groups()) + off
            except Exception:  # noqa: BLE001
                continue
            text = str(it.get("t") or "").strip()
            if text and b > a:
                segs.append((a, b, "F" if str(it.get("g", "M")).upper().startswith("F") else "M", text))
    segs.sort(key=lambda x: x[0])
    if not segs:
        raise RuntimeError("No speech was found to translate in this video.")
    log(f"dub: {len(segs)} segments")
    return segs


def _pcm(path: Path, rate=24000):
    """any audio file -> raw 16-bit mono samples"""
    return M.run_bytes(["ffmpeg", "-v", "error", "-i", path, "-f", "s16le", "-ac", "1", "-ar", str(rate), "-"])


def _speak_fit(text, voice, slot, work: Path, i):
    """the sentence as speech that fits in `slot` seconds (faster voice if needed)"""
    mp3 = work / f"d{i}.mp3"
    M.tts_ai(text, voice, mp3)
    dur = M.media_duration(mp3)
    if dur > slot * 1.05:
        rate = min(60, int((dur / slot - 1) * 100) + 5)
        M.tts_ai(text, voice, mp3, f"+{rate}%")
        dur = M.media_duration(mp3)
    pcm = _pcm(mp3)
    if dur > slot * 1.05:  # still long: squeeze a little more (at most 1.25x)
        tempo = min(1.25, dur / slot)
        out = work / f"d{i}_t.wav"
        M.run(["ffmpeg", "-y", "-v", "error", "-i", mp3, "-filter:a", f"atempo={tempo:.3f}", "-ac", "1", "-ar", "24000", out])
        pcm = _pcm(out)
    return pcm


def dub_media(src: Path, kind, dub, work: Path, is_user):
    """The video / audio with the speech replaced by an AI voice in the chosen language."""
    import wave

    language = dub.get("language") or "hindi"
    voices = M.LANGS.get("hindi" if language == "hinglish" else language) or M.LANGS["hindi"]
    total = M.media_duration(src)
    limit = 10 * 60 if is_user else 60 * 60
    if total > limit:
        raise RuntimeError(f"For a translated video, up to {limit // 60} minutes. Use 'Only a part'.")
    segs = _dub_segments(src, work, language)

    rate = 24000
    canvas = bytearray(int((total + 2) * rate) * 2)
    cursor = 0  # sample where the last piece ended (pieces never overlap)
    caps = []
    for i, (a, b, g, text) in enumerate(segs):
        if i % 5 == 0:
            progress(f"Making the new voice ({i + 1} of {len(segs)})", 55 + int(30 * i / len(segs)))
        nxt = segs[i + 1][0] if i + 1 < len(segs) else total
        slot = max(0.6, max(b, nxt - 0.1) - a)  # it may use the pause before the next sentence
        choice = dub.get("voice") or "auto"
        gender = g if choice == "auto" else ("F" if choice == "female" else "M")
        voice = voices[1] if gender == "F" else voices[0]
        try:
            pcm = _speak_fit(text, voice, slot, work, i)
        except Exception as e:  # noqa: BLE001
            log(f"dub: sentence {i + 1} skipped ({type(e).__name__})")
            continue
        start = max(int(a * rate) * 2, cursor)
        end = min(len(canvas), start + len(pcm))
        canvas[start:end] = pcm[: end - start]
        cursor = end
        caps.append((start / 2 / rate, end / 2 / rate, text))
    voice_wav = work / "dub_voice.wav"
    with wave.open(str(voice_wav), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(canvas))

    progress("Putting the new voice on the video", 88)
    bg = 0.0 if dub.get("original") == "off" else 0.12
    has_audio = bool(M.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
                            "-of", "csv=p=0", src]).strip())
    if bg > 0 and has_audio:
        mix = f"[0:a]volume={bg}[o];[1:a]volume=1.0[v];[o][v]amix=inputs=2:duration=longest:normalize=0[a]"
    else:
        mix = "[1:a]anull[a]"
    if kind == "audio":
        out = work / "dubbed.mp3"
        M.run(["ffmpeg", "-y", "-v", "error", "-i", src, "-i", voice_wav, "-filter_complex", mix, "-map", "[a]",
               "-t", f"{total:.2f}", "-c:a", "libmp3lame", "-b:a", "128k" if is_user else "192k", out], timeout=3600)
        return out
    out = work / "dubbed.mp4"
    vcodec = ["-c:v", "copy"]
    vf = []
    if dub.get("subtitles") and caps:
        ensure_fonts()
        w, h = M.probe_size(src)
        ass = work / "dub.ass"
        font = (M.LANGS.get("hindi" if language == "hinglish" else language) or M.LANGS["hindi"])[2]
        M.write_ass([(a, b, " ".join(t.split())) for a, b, t in _short_caps(caps)], w, h, ass,
                    style="box" if h > w else "classic", font=font)
        vf = ["-vf", f"ass={ass}"]
        vcodec = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23" if is_user else "21", "-pix_fmt", "yuv420p"]
    M.run(["ffmpeg", "-y", "-v", "error", "-i", src, "-i", voice_wav, "-filter_complex", mix,
           "-map", "0:v:0", "-map", "[a]", *vf, *vcodec, "-c:a", "aac", "-b:a", "128k",
           "-t", f"{total:.2f}", "-movflags", "+faststart", out], timeout=5400)
    return out


def _short_caps(caps, max_words=7):
    out = []
    for a, b, t in caps:
        ws = t.split()
        n = max(1, -(-len(ws) // max_words))
        size = -(-len(ws) // n)
        chunks = [" ".join(ws[k:k + size]) for k in range(0, len(ws), size)]
        weights = [len(c) + 2 for c in chunks]
        tot, x = sum(weights), a
        for c, wgt in zip(chunks, weights):
            d = (b - a) * wgt / tot
            out.append((x, x + d, c))
            x += d
    return out


def friendly(msg, platform):
    m = msg.lower()
    if "48 mb" in m or "not found" in m:
        return msg[-300:]
    if "429" in m or "too many requests" in m or "rate-limit" in m or "rate limit" in m:
        return "The site blocked us for now (too many requests). Press 'Retry' after a while."
    if "requested format is not available" in m:
        return "No downloadable file was found at this link."
    return T.friendly_error(msg, platform)


def main():
    import heartbeat
    heartbeat.start("downloads", {"id": f"eq.{DOWNLOAD_ID}", "status": "in.(pending,processing)"})
    job = get_job()
    url, platform, kind = job["url"], job.get("platform") or "other", job["kind"]
    is_user = bool(job.get("user_id"))
    T.mask(url)
    log(f"Download {DOWNLOAD_ID}: {platform} {kind} user={is_user}")
    _owner["user_id"] = job.get("user_id")
    update(status="processing", error=None, progress="Starting download", progress_pct=5)
    M.cleanup_expired()

    with tempfile.TemporaryDirectory() as td:
        work = Path(td)
        # big files go to GitHub only when the media repo is set up; without it, try smaller sizes
        big_ok = not is_user and bool(M.GH_TOKEN and M.GH_REPO)
        if not is_user and not big_ok:
            log("MEDIA_TOKEN not set: files over 48 MB cannot go to GitHub, so smaller sizes will be tried")
        heights = [1080] if big_ok else ([1080, 720, 480, 360] if not is_user else [720, 480, 360])
        src, info = None, {}
        saved = url.startswith("saved://")
        subs = url.startswith("subs://")
        tool = bool(job.get("tool"))
        if tool:
            import tools

            src, info = tools.run(job, work, progress, is_user)
        elif subs:
            src, info = burn_subtitles(job, work, is_user)
        for h in ([] if subs or tool else heights[:1] if saved else heights):
            if saved:
                src, info = fetch_saved(url, kind, work, is_user, job.get("start_sec"), job.get("end_sec"))
                break
            progress("Downloading" if h == heights[0] else f"File is large, trying again at {h}p",
                     20 if h == heights[0] else 50)
            src, info = fetch(url, kind, h, work, 128 if is_user else 192,
                              job.get("start_sec"), job.get("end_sec"))
            size = src.stat().st_size
            log(f"got {kind} {h}p: {size / 1e6:.1f} MB")
            if size <= MAX_SUPABASE or big_ok or kind == "audio":
                break
        if job.get("dub") and not subs and not tool:
            src = dub_media(src, kind, job["dub"], work, is_user)
            log(f"dubbed: {src.stat().st_size / 1e6:.1f} MB")
        size = src.stat().st_size
        if not big_ok and size > MAX_SUPABASE and kind == "video" and not tool:
            # some sites (Facebook) give the same big file for every quality: make it smaller ourselves
            src = shrink_to_fit(src, work)
            size = src.stat().st_size
        if not big_ok and size > MAX_SUPABASE:
            raise RuntimeError("File is larger than 48 MB even at a small size. Choose a shorter part "
                               "(Only a part) or take audio only." if is_user else
                               "File is larger than 48 MB even at 360p, and big files cannot be kept because "
                               "the MEDIA_TOKEN secret is not set in GitHub. Use 'Only a part' or set MEDIA_TOKEN.")

        title = (info.get("title") or "").strip() or None
        if saved or tool:
            title = job.get("title") or (f"(Part) {title}" if title else "(Part)")
        if subs:
            title = f"(Subtitles) {title or 'Video'}"
        if title:
            T.mask(title)
        dur = None if kind == "image" else M.media_duration(src) if (subs or saved or tool or job.get("start_sec") is not None
                                        or job.get("end_sec") is not None) else info.get("duration")
        ext = src.suffix.lstrip(".")
        mime = {"mp3": "audio/mpeg", "png": "image/png", "jpg": "image/jpeg"}.get(ext, "video/mp4")

        progress("Saving", 85)
        if size <= MAX_SUPABASE:
            path = f"{job.get('user_id') or 'admin'}/{DOWNLOAD_ID}.{ext}"
            M.storage_upload("downloads", path, src, mime)
            storage, file_path = "supabase", path
        else:
            storage = "github"
            file_path = M.gh_release_upload(src, title, name=f"download.{ext}", mime=mime,
                                            job_id=DOWNLOAD_ID, prefix="dl")
        update(status="done", progress=None, progress_pct=100, storage=storage, file_path=file_path, size_bytes=size,
               duration_sec=round(float(dur), 1) if dur else None, title=(title or "")[:300] or None)
        log(f"DONE {storage} {size / 1e6:.1f} MB")
        _notify("File ready" if tool else "Download ready", (title or "Your file is ready.")[:120])


_owner = {"user_id": None}


def _notify(title, body):
    try:
        from notify import notify

        notify(_owner["user_id"], title, body)
    except Exception as e:  # noqa: BLE001
        log("notify skipped:", type(e).__name__)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        msg = str(e)
        log("FAILED:", msg[-500:])
        try:
            job_platform = get_job().get("platform") or "other"
        except Exception:  # noqa: BLE001
            job_platform = "other"
        try:
            update(status="error", progress=None, error=friendly(msg, job_platform))
        except Exception as e2:  # noqa: BLE001
            log("could not save error:", e2)
        _notify("Download failed", "Open the app to see the reason and retry.")
        sys.exit(1)
