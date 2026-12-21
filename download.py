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


def progress(text):
    log("PROGRESS:", text)
    try:
        update(progress=text)
    except Exception:  # noqa: BLE001
        pass


def fetch(url, kind, height, work: Path, audio_kbps):
    """Download with yt-dlp. Returns (file path, info dict)."""
    for f in work.glob("dl*"):
        f.unlink()
    out = str(work / "dl.%(ext)s")
    cmd = T.ytdlp_base(url) + ["--write-info-json", "-o", out]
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
        raise RuntimeError("download हुई file नहीं मिली")
    return files[0], info


def friendly(msg, platform):
    m = msg.lower()
    if "48 mb" in m or "नहीं मिली" in msg:
        return msg[-300:]
    if "429" in m or "too many requests" in m or "rate-limit" in m or "rate limit" in m:
        return "Site ने अभी रोक दिया (बहुत requests)। थोड़ी देर बाद 'दोबारा कोशिश' दबाएँ।"
    if "requested format is not available" in m:
        return "इस link पर download लायक file नहीं मिली।"
    return T.friendly_error(msg, platform)


def main():
    job = get_job()
    url, platform, kind = job["url"], job.get("platform") or "other", job["kind"]
    is_user = bool(job.get("user_id"))
    T.mask(url)
    log(f"Download {DOWNLOAD_ID}: {platform} {kind} user={is_user}")
    update(status="processing", error=None, progress="Download शुरू हो रहा है")
    M.cleanup_expired()

    with tempfile.TemporaryDirectory() as td:
        work = Path(td)
        heights = [720, 480, 360] if is_user else [1080]
        src, info = None, {}
        for h in heights:
            progress("Download हो रहा है" if h == heights[0] else f"File बड़ी है, {h}p में फिर से ले रहे हैं")
            src, info = fetch(url, kind, h, work, 128 if is_user else 192)
            size = src.stat().st_size
            log(f"got {kind} {h}p: {size / 1e6:.1f} MB")
            if size <= MAX_SUPABASE or not is_user or kind == "audio":
                break
        size = src.stat().st_size
        if is_user and size > MAX_SUPABASE:
            raise RuntimeError("File 48 MB से बड़ी है। छोटा video चुनें या सिर्फ़ Audio लें।")

        title = (info.get("title") or "").strip() or None
        if title:
            T.mask(title)
        dur = info.get("duration")
        ext = src.suffix.lstrip(".")
        mime = "audio/mpeg" if ext == "mp3" else "video/mp4"

        progress("Save हो रहा है")
        if size <= MAX_SUPABASE:
            path = f"{job.get('user_id') or 'admin'}/{DOWNLOAD_ID}.{ext}"
            M.storage_upload("downloads", path, src, mime)
            storage, file_path = "supabase", path
        else:
            storage = "github"
            file_path = M.gh_release_upload(src, title, name=f"download.{ext}", mime=mime,
                                            job_id=DOWNLOAD_ID, prefix="dl")
        update(status="done", progress=None, storage=storage, file_path=file_path, size_bytes=size,
               duration_sec=round(float(dur), 1) if dur else None, title=(title or "")[:300] or None)
        log(f"DONE {storage} {size / 1e6:.1f} MB")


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
        sys.exit(1)
