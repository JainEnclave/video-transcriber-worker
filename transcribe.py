"""Video link -> Hindi transcript worker (runs in GitHub Actions).

Reads one row from the Supabase `transcripts` table (by JOB_ID), fetches the
speech, asks Gemini for a Hindi (Devanagari) transcript, and writes it back.

- YouTube: the link is given to Gemini directly (no download). Long videos are
  sent in 10-minute clips. If that fails, falls back to downloading the audio.
- Facebook / Instagram / others: yt-dlp downloads the audio, ffmpeg cuts it into
  10-minute pieces, each piece goes to Gemini through the Files API.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import requests

SUPABASE_URL = os.environ["SUPABASE_URL"].rstrip("/")
SERVICE_KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"].strip()
GEMINI_KEY = os.environ["GEMINI_API_KEY"].strip()
JOB_ID = os.environ["JOB_ID"]
COOKIES_FILE = os.environ.get("COOKIES_FILE") or None

# First one that works is used. Set repo variable GEMINI_MODEL to force a model.
MODEL_CANDIDATES = [
    m
    for m in [
        (os.environ.get("GEMINI_MODEL") or "").strip(),
        "gemini-flash-latest",
        "gemini-3.6-flash",
        "gemini-3-flash-preview",
        "gemini-2.5-flash",
    ]
    if m
]

CHUNK_SECONDS = 600  # 10 minutes
GEMINI_BASE = "https://generativelanguage.googleapis.com"

PROMPT = """Transcribe ALL speech in this media, from start to end, word for word.

Rules:
1. Output only in Hindi, written in Devanagari script.
2. If the speaker speaks Hindi, write exactly what is said. Keep English words that the speaker mixes in (Hinglish) as spoken, written in Devanagari (for example: "मार्केट", "क्वालिटी").
3. If the speaker speaks English or any other language, translate it faithfully into natural, simple Hindi. Do not shorten.
4. Do not summarize, do not skip anything, do not add your own words, headings, timestamps, speaker names or notes.
5. Start a new paragraph when the topic or speaker changes.
6. Write numbers as digits (for example 250, 10%).
7. If some words are not clear, write [अस्पष्ट] at that place.
{music_rule}
9. If there is no speech at all, output only: [कोई बोली नहीं]"""

MUSIC_RULE_SPEECH = "8. Ignore background music and song lyrics; transcribe only spoken words."
MUSIC_RULE_LYRICS = (
    "8. Also write the words of songs, bhajans, mantras and chants that are sung, exactly as sung, "
    "in Devanagari, line by line. Treat sung words like spoken words for rules 2 and 3."
)


def build_prompt(include_lyrics: bool) -> str:
    return PROMPT.replace("{music_rule}", MUSIC_RULE_LYRICS if include_lyrics else MUSIC_RULE_SPEECH)


# ---------------------------------------------------------------- Supabase --
def _sb_headers():
    h = {"apikey": SERVICE_KEY, "Content-Type": "application/json"}
    # Legacy service_role keys are JWTs (start with "eyJ") and also go in Authorization.
    if SERVICE_KEY.startswith("eyJ"):
        h["Authorization"] = f"Bearer {SERVICE_KEY}"
    return h


def sb_get_job():
    r = requests.get(
        f"{SUPABASE_URL}/rest/v1/transcripts",
        params={"id": f"eq.{JOB_ID}", "select": "*"},
        headers=_sb_headers(),
        timeout=30,
    )
    if r.status_code in (401, 403):
        kind = (
            "secret key (sb_secret_)" if SERVICE_KEY.startswith("sb_secret_")
            else "PUBLISHABLE key (sb_publishable_) - wrong key!" if SERVICE_KEY.startswith("sb_publishable_")
            else "legacy JWT key" if SERVICE_KEY.startswith("eyJ")
            else "unknown key format"
        )
        raise SystemExit(
            f"Supabase rejected the key (HTTP {r.status_code}). Secret SUPABASE_SERVICE_ROLE_KEY looks like: {kind}. "
            f"Response: {r.text[:300]}"
        )
    r.raise_for_status()
    rows = r.json()
    if not rows:
        raise SystemExit(f"Job {JOB_ID} not found")
    return rows[0]


def sb_update(**fields):
    fields["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    r = requests.patch(
        f"{SUPABASE_URL}/rest/v1/transcripts",
        params={"id": f"eq.{JOB_ID}"},
        headers={**_sb_headers(), "Prefer": "return=minimal"},
        data=json.dumps(fields),
        timeout=30,
    )
    r.raise_for_status()


# ----------------------------------------------------------------- helpers --
def log(*a):
    print(*a, flush=True)


def run(cmd, timeout=1800):
    log("$", " ".join(str(c) for c in cmd))
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or p.stdout or "command failed").strip()[-1500:])
    return p.stdout


def ytdlp_base():
    cmd = ["yt-dlp", "--no-playlist", "--no-warnings", "--quiet"]
    if COOKIES_FILE:
        cmd += ["--cookies", COOKIES_FILE]
    return cmd


def get_info(url):
    """Title + duration (seconds) without downloading. Returns (None, None) on failure."""
    try:
        out = run(ytdlp_base() + ["--skip-download", "--dump-single-json", url], timeout=180)
        info = json.loads(out)
        dur = info.get("duration")
        return info.get("title"), (int(dur) if dur else None)
    except Exception as e:  # noqa: BLE001
        log("info failed:", str(e)[-300:])
        return None, None


def friendly_error(msg: str, platform: str) -> str:
    m = msg.lower()
    if platform == "instagram" and ("login" in m or "cookie" in m or "rate" in m):
        return "Instagram ने video नहीं दिया (login/cookies की ज़रूरत)। IG_COOKIES secret नया करें।"
    if "private" in m or "unavailable" in m or "not available" in m:
        return "Video private है या हटाया जा चुका है।"
    if "429" in m or "resource_exhausted" in m or "quota" in m:
        return "Gemini की free सीमा अभी भर गई है। थोड़ी देर बाद 'दोबारा कोशिश' दबाएँ।"
    if "unsupported url" in m:
        return "यह link समर्थित नहीं है।"
    return "गड़बड़ी: " + msg[-300:]


# ------------------------------------------------------------------ Gemini --
def _gemini_headers():
    return {"x-goog-api-key": GEMINI_KEY}


def gemini_generate(parts):
    """Call generateContent, trying candidate models; retries on rate limits."""
    body = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": 32768},
    }
    last_err = None
    for model in MODEL_CANDIDATES:
        for attempt in range(4):
            r = requests.post(
                f"{GEMINI_BASE}/v1beta/models/{model}:generateContent",
                headers={**_gemini_headers(), "Content-Type": "application/json"},
                data=json.dumps(body),
                timeout=900,
            )
            if r.status_code == 404:
                last_err = f"model {model} not found"
                log(last_err)
                break  # try next model
            if r.status_code in (429, 500, 503) and attempt < 3:
                wait = 30 * (attempt + 1)
                log(f"{model}: HTTP {r.status_code}, waiting {wait}s")
                time.sleep(wait)
                continue
            if r.status_code != 200:
                raise RuntimeError(f"Gemini HTTP {r.status_code}: {r.text[:600]}")
            data = r.json()
            cands = data.get("candidates") or []
            if not cands:
                raise RuntimeError(f"Gemini returned no text: {json.dumps(data)[:600]}")
            text = "".join(
                p.get("text", "")
                for p in (cands[0].get("content") or {}).get("parts", [])
                if not p.get("thought")
            ).strip()
            if cands[0].get("finishReason") == "MAX_TOKENS":
                text += "\n[यहाँ transcript कट गया]"
            log(f"model {model}: {len(text)} chars")
            if not text:
                raise RuntimeError("Gemini returned empty text")
            return text
    raise RuntimeError(last_err or "No Gemini model worked")


def gemini_upload(path: Path, mime: str):
    size = path.stat().st_size
    start = requests.post(
        f"{GEMINI_BASE}/upload/v1beta/files",
        headers={
            **_gemini_headers(),
            "X-Goog-Upload-Protocol": "resumable",
            "X-Goog-Upload-Command": "start",
            "X-Goog-Upload-Header-Content-Length": str(size),
            "X-Goog-Upload-Header-Content-Type": mime,
            "Content-Type": "application/json",
        },
        data=json.dumps({"file": {"display_name": path.name}}),
        timeout=60,
    )
    start.raise_for_status()
    upload_url = start.headers.get("x-goog-upload-url") or start.headers.get("X-Goog-Upload-URL")
    with open(path, "rb") as fh:
        up = requests.post(
            upload_url,
            headers={
                "Content-Length": str(size),
                "X-Goog-Upload-Offset": "0",
                "X-Goog-Upload-Command": "upload, finalize",
            },
            data=fh,
            timeout=600,
        )
    up.raise_for_status()
    f = up.json()["file"]
    for _ in range(60):
        if f.get("state") in (None, "ACTIVE"):
            break
        if f.get("state") == "FAILED":
            raise RuntimeError("Gemini could not process the audio file")
        time.sleep(5)
        f = requests.get(f"{GEMINI_BASE}/v1beta/{f['name']}", headers=_gemini_headers(), timeout=30).json()
    return f


def gemini_delete(name):
    try:
        requests.delete(f"{GEMINI_BASE}/v1beta/{name}", headers=_gemini_headers(), timeout=30)
    except Exception:  # noqa: BLE001
        pass


# ------------------------------------------------------------- strategies --
def transcribe_youtube_link(url, duration, prompt):
    if not duration or duration <= CHUNK_SECONDS * 1.5:
        return gemini_generate([{"file_data": {"file_uri": url}}, {"text": prompt}])
    pieces = []
    start = 0
    while start < duration:
        end = min(start + CHUNK_SECONDS, duration)
        log(f"YouTube clip {start}-{end}s")
        pieces.append(
            gemini_generate(
                [
                    {
                        "file_data": {"file_uri": url},
                        "video_metadata": {"start_offset": f"{start}s", "end_offset": f"{end}s"},
                    },
                    {"text": prompt},
                ]
            )
        )
        start = end
    return "\n\n".join(pieces)


def transcribe_by_download(url, prompt):
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        run(ytdlp_base() + ["-f", "bestaudio/best", "-o", str(td / "src.%(ext)s"), url], timeout=1800)
        src = next(td.glob("src.*"), None)
        if not src:
            raise RuntimeError("audio download failed")
        # mono 16 kHz 48 kbps mp3, cut into 10-minute pieces
        run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(src),
                "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k",
                "-f", "segment", "-segment_time", str(CHUNK_SECONDS), "-reset_timestamps", "1",
                str(td / "part_%03d.mp3"),
            ],
            timeout=1800,
        )
        parts = sorted(td.glob("part_*.mp3"))
        if not parts:
            raise RuntimeError("audio conversion failed")
        texts = []
        for i, p in enumerate(parts, 1):
            log(f"piece {i}/{len(parts)} ({p.stat().st_size // 1024} KB)")
            f = gemini_upload(p, "audio/mpeg")
            try:
                texts.append(
                    gemini_generate(
                        [{"file_data": {"mime_type": "audio/mpeg", "file_uri": f["uri"]}}, {"text": prompt}]
                    )
                )
            finally:
                gemini_delete(f["name"])
        return "\n\n".join(texts)


def clean(text: str) -> str:
    text = re.sub(r"^```[a-z]*\s*|\s*```$", "", text.strip())
    return re.sub(r"\n{3,}", "\n\n", text).strip()


# -------------------------------------------------------------------- main --
def main():
    job = sb_get_job()
    url, platform = job["url"], job.get("platform") or "other"
    log(f"Job {JOB_ID}: {platform} {url}")
    sb_update(status="processing", error=None)

    try:
        title, duration = get_info(url)
        if title:
            sb_update(title=title[:300])
        log(f"title={title!r} duration={duration}")

        include_lyrics = bool(job.get("include_lyrics"))
        prompt = build_prompt(include_lyrics)
        log(f"include_lyrics={include_lyrics}")

        if platform == "youtube":
            try:
                text = transcribe_youtube_link(url, duration, prompt)
            except Exception as e:  # noqa: BLE001
                log("YouTube link mode failed, trying download:", str(e)[-300:])
                text = transcribe_by_download(url, prompt)
        else:
            text = transcribe_by_download(url, prompt)

        text = clean(text)
        sb_update(status="done", transcript=text, error=None)
        log("DONE")
    except Exception as e:  # noqa: BLE001
        msg = str(e)
        log("FAILED:", msg)
        sb_update(status="error", error=friendly_error(msg, platform))
        sys.exit(1)


if __name__ == "__main__":
    main()
