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
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests
from urllib.parse import urlparse

SUPABASE_URL = os.environ["SUPABASE_URL"].rstrip("/")
SERVICE_KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"].strip()
GEMINI_KEY = (os.environ.get("GEMINI_API_KEY") or "").strip()
JOB_ID = os.environ["JOB_ID"]
# "srt:<id>" = make a subtitle (SRT) file for a transcript that is already done
SRT_MODE = JOB_ID.startswith("srt:")
if SRT_MODE:
    JOB_ID = JOB_ID[4:]
YT_COOKIES_FILE = os.environ.get("YT_COOKIES_FILE") or None
IG_COOKIES_FILE = os.environ.get("IG_COOKIES_FILE") or os.environ.get("COOKIES_FILE") or None

# First one that works is used. Set repo variable GEMINI_MODEL to force a model.
MODEL_CANDIDATES = [
    m
    for m in [
        (os.environ.get("GEMINI_MODEL") or "").strip(),
        # order from measured speed (Dec 2026): flash-latest was often the slowest / busiest
        "gemini-3-flash-preview",
        "gemini-3.6-flash",
        "gemini-3.5-flash",   # gemini-2.5-flash was retired by Google (404 "no longer available", Jan 2027)
        "gemini-flash-latest",
    ]
    if m
]

CHUNK_SECONDS = 300  # 5-minute pieces, sent to Gemini side by side
PARALLEL = 6  # pieces processed at the same time
GEMINI_BASE = "https://generativelanguage.googleapis.com"

PROMPT = """Transcribe ALL speech in this media, from start to end, word for word.

Rules:
1. Output only in Hindi, written in Devanagari script.
2. If the speaker speaks Hindi, write exactly what is said. Keep English words that the speaker mixes in (Hinglish) as spoken, written in Devanagari (for example: "मार्केट", "क्वालिटी").
3. If the speaker speaks English or any other language, translate it faithfully into natural, simple Hindi. Do not shorten.
4. Do not summarize, do not skip anything, do not add your own words, headings, timestamps or notes.
5. Layout - first decide: is this ONE person speaking, or a CONVERSATION of two or more people (interview, podcast, talk show, call, discussion)?
   a) ONE person: write it as clean prose with proper punctuation (। ? ! ,). Start a new paragraph (one blank line) whenever the topic or idea changes, so that no paragraph is longer than about 5-6 lines. No speaker names.
   b) CONVERSATION: write it like a script. Every time the speaker changes, start a new paragraph with the speaker's label and a colon, then what they say, for example:
      पुरुष 1: ...
      स्त्री 1: ...
      The label is the person's real name ONLY if the media clearly says it (they introduce themselves, or someone calls them by name, or it is written on screen); otherwise use पुरुष 1, पुरुष 2 ... for men and स्त्री 1, स्त्री 2 ... for women (judge by voice). Keep exactly the same label for the same person all the way through. Leave one blank line between turns. A long turn may be split into paragraphs without repeating the label.
6. Write numbers as digits (for example 250, 10%).
7. If some words are not clear, write [अस्पष्ट] at that place.
{music_rule}
9. If there is no speech at all, output only: [कोई बोली नहीं]"""

MUSIC_RULE_SPEECH = "8. Ignore background music and song lyrics; transcribe only spoken words."
MUSIC_RULE_LYRICS = (
    "8. Also write the words of songs, bhajans, mantras and chants that are sung, exactly as sung, "
    "in Devanagari, line by line. Treat sung words like spoken words for rules 2 and 3."
)


# "original" (SQL 28): the words as spoken, in their own language and script, not translated
ORIGINAL_RULES = """1. Write the words in the SAME language in which they are spoken. Do NOT translate.
   Use that language's own script: Hindi, Marathi, Sanskrit in Devanagari; English in English letters;
   Gujarati, Bengali, Punjabi, Tamil, Telugu, Kannada, Malayalam, Odia in their own scripts; Urdu in
   Urdu script. If the speaker mixes languages (for example Hindi with English words), write each part
   exactly as spoken; in a Hindi sentence write the mixed-in English words in Devanagari.
2. The very first line of your answer must be only: LANGUAGE: <the main spoken language, in English>
   (for example LANGUAGE: English). Then a blank line, then the transcript.
3. Speaker labels (rule 5b) are in the spoken language too (for example Man 1:, Woman 1: in English)."""


def build_prompt(include_lyrics: bool, original: bool = False) -> str:
    p = PROMPT.replace("{music_rule}", MUSIC_RULE_LYRICS if include_lyrics else MUSIC_RULE_SPEECH)
    if original:
        i, j = p.index("1. Output only in Hindi"), p.index("4. Do not summarize")
        p = p[:i] + ORIGINAL_RULES + "\n" + p[j:]
        p = p.replace("Treat sung words like spoken words for rules 2 and 3.", "Treat sung words like spoken words.")
        p = p.replace("[कोई बोली नहीं]", "[no speech]")
    return p


LANG_LINE = re.compile(r"^\s*LANGUAGE\s*:\s*([^\n]{1,40})\s*$", re.M | re.I)


def take_language(text):
    """the original transcript starts (each piece) with 'LANGUAGE: x'; returns (x, text without it)"""
    found = LANG_LINE.findall(text or "")
    lang = next((f.strip().strip(".") for f in found if f.strip()), None)
    return lang, LANG_LINE.sub("", text or "")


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
# The worker repo is public, so its run logs are public too.
# Logs keep only ids, numbers and status: links and Hindi text are hidden.
_LINK = re.compile(r"https?://\S+|www\.\S+")
_HINDI = re.compile(r"[\u0900-\u097F][\u0900-\u097F\s,.;:!?'\"()\-]*")


def private(text) -> str:
    text = _LINK.sub("<link>", str(text))
    return _HINDI.sub("<hindi>", text)


def mask(value):
    """Ask GitHub to hide this value everywhere in the log."""
    for line in str(value or "").splitlines():
        line = line.strip()
        if len(line) >= 4:
            print(f"::add-mask::{line}", flush=True)


def log(*a):
    print(private(" ".join(str(x) for x in a)), flush=True)


def run(cmd, timeout=1800):
    log("$", cmd[0] if cmd else "")
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or p.stdout or "command failed").strip()[-1500:])
    return p.stdout


def cookies_for(url):
    """The right cookies file for the link (YouTube / Instagram), if that secret is set."""
    host = (urlparse(url).hostname or "").lower() if url else ""
    if ("youtube.com" in host or host == "youtu.be") and YT_COOKIES_FILE:
        return YT_COOKIES_FILE
    if "instagram.com" in host and IG_COOKIES_FILE:
        return IG_COOKIES_FILE
    return None


def ytdlp_base(url=""):
    cmd = ["yt-dlp", "--no-playlist", "--no-warnings", "--quiet"]
    ck = cookies_for(url)
    if ck:
        cmd += ["--cookies", ck]
    return cmd


def get_info(url):
    """Title + duration (seconds) without downloading. Returns (None, None) on failure."""
    try:
        out = run(ytdlp_base(url) + ["--skip-download", "--dump-single-json", url], timeout=180)
        info = json.loads(out)
        dur = info.get("duration")
        return info.get("title"), (int(dur) if dur else None)
    except Exception as e:  # noqa: BLE001
        log("info failed:", str(e)[-300:])
        return None, None


def friendly_error(msg: str, platform: str) -> str:
    m = msg.lower()
    if platform == "instagram" and ("login" in m or "cookie" in m or "rate" in m):
        return "Instagram did not give the video (login/cookies needed). Renew the IG_COOKIES secret."
    if "sign in to confirm" in m or "not a bot" in m:
        return "YouTube blocked the server (cookies needed). Renew the YT_COOKIES secret."
    if platform == "facebook" and ("no video found" in m or "logged-in" in m or "cookies" in m):
        return ("Facebook shows this video only to people who are logged in (it may be for friends or a "
                "group only, age-limited, or removed), so it cannot be taken without a login.")
    if "private" in m or "unavailable" in m or "not available" in m:
        return "The video is private or has been removed."
    if "429" in m or "resource_exhausted" in m or "quota" in m:
        return "Gemini's free limit is used up for now. Press 'Retry' after a while."
    if "unsupported url" in m:
        return "This link is not supported."
    return "Error: " + msg[-300:]


# ------------------------------------------------------------------ Gemini --
def _gemini_headers():
    return {"x-goog-api-key": GEMINI_KEY}


# Speed settings: low video resolution (we only need the sound) and minimal
# "thinking". If a model rejects a setting, it is dropped automatically.
SPEED_CONFIGS = [
    {"mediaResolution": "MEDIA_RESOLUTION_LOW", "thinkingConfig": {"thinkingLevel": "minimal"}},
    {"mediaResolution": "MEDIA_RESOLUTION_LOW", "thinkingConfig": {"thinkingBudget": 0}},
    {"mediaResolution": "MEDIA_RESOLUTION_LOW"},
    {},
]
_speed_idx = {}  # model -> index of the speed config that worked


def _extract_text(data):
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
    if not text:
        reason = cands[0].get("finishReason") or (data.get("promptFeedback") or {}).get("blockReason") or "?"
        raise EmptyText(reason)
    return text


class EmptyText(RuntimeError):
    """Gemini answered but gave no text (e.g. RECITATION for song lyrics, SAFETY, OTHER)."""

    def __init__(self, reason):
        super().__init__(f"Gemini returned empty text ({reason})")
        self.reason = reason


# Quick text-only jobs (planning visuals): light, fast models first
FAST_TEXT_MODELS = [
    m
    for m in [
        (os.environ.get("GEMINI_MODEL") or "").strip(),
        "gemini-flash-lite-latest",
        "gemini-3.5-flash-lite",    # the 2.5 models were retired by Google (Jan 2027)
        "gemini-3.1-flash-lite",
        "gemini-3-flash-preview",
        "gemini-flash-latest",
    ]
    if m
]


def gemini_generate(parts, label="", models=None, timeout=600, hedge=None):
    """generateContent, raced: the first model is asked; if it has not answered after `hedge`
    seconds, or it fails, the next model is asked too, side by side (at most 3 at once).
    The first good answer wins. This cuts the long waits of a slow or busy model."""
    models = list(models or MODEL_CANDIDATES)
    if hedge is None or len(models) < 2:
        return _gemini_sequential(parts, label, models, timeout)
    import queue as qu
    import threading

    last_err = None
    for round_no in range(3):
        if round_no:
            wait = 15 * round_no
            log(f"{label} all models failed, waiting {wait}s")
            time.sleep(wait)
        results = qu.Queue()
        todo = list(models)
        alive = 0

        def start(m):
            def work():
                try:
                    results.put((True, _gemini_sequential(parts, label, [m], timeout, 1)))
                except Exception as e:  # noqa: BLE001
                    results.put((False, str(e)))
            threading.Thread(target=work, daemon=True).start()  # daemon: a slow loser never blocks the exit

        start(todo.pop(0))
        alive = 1
        while alive:
            try:
                ok, val = results.get(timeout=hedge)
            except qu.Empty:
                if todo and alive < 3:
                    m = todo.pop(0)
                    log(f"{label} no answer after {hedge:.0f}s, also asking {m}")
                    start(m)
                    alive += 1
                continue
            alive -= 1
            if ok:
                return val
            last_err = val
            if todo and alive < 3:
                start(todo.pop(0))
                alive += 1
    raise RuntimeError(last_err or "No Gemini model worked")


def _gemini_sequential(parts, label="", models=None, timeout=600, rounds=3):
    """Call generateContent. Busy/overloaded/slow model -> quickly try the next one."""
    last_err = None
    for round_no in range(rounds):  # whole model list, up to 3 rounds
        if round_no:
            wait = 20 * round_no
            log(f"{label} all models busy, waiting {wait}s")
            time.sleep(wait)
        for model in models or MODEL_CANDIDATES:
            idx = _speed_idx.get(model, 0)
            temp = 0.2
            while idx < len(SPEED_CONFIGS):
                cfg = {"temperature": temp, "maxOutputTokens": 32768, **SPEED_CONFIGS[idx]}
                body = {"contents": [{"role": "user", "parts": parts}], "generationConfig": cfg}
                t0 = time.time()
                try:
                    r = requests.post(
                        f"{GEMINI_BASE}/v1beta/models/{model}:generateContent",
                        headers={**_gemini_headers(), "Content-Type": "application/json"},
                        data=json.dumps(body),
                        timeout=timeout,
                    )
                except requests.Timeout:
                    last_err = f"{model}: no reply in {timeout}s"
                    log(label, last_err, "-> next model")
                    break
                except requests.RequestException as e:
                    last_err = f"{model}: {e}"
                    log(label, last_err)
                    break
                if r.status_code == 400 and idx < len(SPEED_CONFIGS) - 1 and (
                    "thinking" in r.text.lower() or "media_resolution" in r.text.lower()
                    or "mediaresolution" in r.text.lower() or "unknown name" in r.text.lower()
                ):
                    idx += 1  # drop a speed setting this model does not accept
                    continue
                if r.status_code == 404:
                    last_err = f"model {model} not found"
                    log(label, last_err)
                    break
                if r.status_code in (429, 500, 502, 503, 504):
                    last_err = f"{model}: HTTP {r.status_code}"
                    log(label, last_err, "-> next model")
                    break
                if r.status_code != 200:
                    raise RuntimeError(f"Gemini HTTP {r.status_code}: {r.text[:600]}")
                _speed_idx[model] = idx
                try:
                    text = _extract_text(r.json())
                except EmptyText as e:
                    last_err = str(e)
                    if temp < 0.5:  # an empty answer often comes out fine when asked once more, a bit freer
                        log(label, f"{model}: empty answer ({e.reason}), asking again")
                        temp = 0.8
                        continue
                    log(label, f"{model}: empty answer ({e.reason}) -> next model")
                    break
                except RuntimeError as e:
                    last_err = f"{model}: {e}"
                    log(label, f"{model}: no text -> next model")
                    break
                log(f"{label} {model} (speed cfg {idx}): {len(text)} chars in {time.time() - t0:.0f}s")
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
def youtube_page_info(url):
    """Title and duration from the public YouTube page (yt-dlp is often blocked on servers)."""
    try:
        r = requests.get(
            url,
            headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "en-US,en;q=0.9"},
            timeout=20,
        )
        html = r.text
        m = re.search(r'"lengthSeconds":"(\d+)"', html)
        t = re.search(r'<meta name="title" content="([^"]*)"', html) or re.search(
            r"<title>(.*?)</title>", html
        )
        title = None
        if t:
            import html as _h

            title = _h.unescape(t.group(1)).replace(" - YouTube", "").strip() or None
        return title, (int(m.group(1)) if m else None)
    except Exception as e:  # noqa: BLE001
        log("youtube page info failed:", str(e)[-200:])
        return None, None


_YT_ID = re.compile(r"(?:v=|youtu\.be/|shorts/|live/|embed/|/v/)([A-Za-z0-9_-]{11})")

# Public YouTube "player" clients. Each one is a different door into the same
# video details; if YouTube blocks one from servers, another usually answers.
_YT_CLIENTS = [
    ("ANDROID", "19.44.38", {"androidSdkVersion": 34, "osName": "Android", "osVersion": "14"},
     "com.google.android.youtube/19.44.38 (Linux; U; Android 14) gzip"),
    ("IOS", "19.45.4", {"deviceModel": "iPhone16,2", "osName": "iPhone", "osVersion": "18.1.0"},
     "com.google.ios.youtube/19.45.4 (iPhone16,2; U; CPU iOS 18_1_0 like Mac OS X)"),
    ("MWEB", "2.20241202.07.00", {}, "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Mobile Safari/537.36"),
    ("WEB", "2.20241202.07.00", {}, "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36"),
    ("TVHTML5_SIMPLY_EMBEDDED_PLAYER", "2.0", {}, "Mozilla/5.0"),
]


def _iso_seconds(iso):
    m = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", iso or "")
    if not m or not any(m.groups()):
        return None
    h, mi, se = (int(x or 0) for x in m.groups())
    return h * 3600 + mi * 60 + se


def youtube_duration(url):
    """Video length in seconds without yt-dlp. Tries several public routes;
    the log says which route worked (no link or title is logged)."""
    m = _YT_ID.search(url)
    if not m:
        return None
    vid = m.group(1)
    for name, ver, extra, ua in _YT_CLIENTS:
        try:
            ctx = {"clientName": name, "clientVersion": ver, "hl": "en", "gl": "IN", **extra}
            r = requests.post(
                "https://www.youtube.com/youtubei/v1/player?prettyPrint=false",
                json={"videoId": vid, "context": {"client": ctx},
                      "contentCheckOk": True, "racyCheckOk": True},
                headers={"User-Agent": ua, "Content-Type": "application/json",
                         "Origin": "https://www.youtube.com"},
                timeout=15,
            )
            d = r.json() if r.ok else {}
            secs = (d.get("videoDetails") or {}).get("lengthSeconds") or (
                ((d.get("microformat") or {}).get("playerMicroformatRenderer") or {}).get("lengthSeconds"))
            if secs and int(secs) > 0:
                log(f"duration via player/{name}")
                return int(secs)
            log(f"player/{name}: HTTP {r.status_code}, no length")
        except Exception as e:  # noqa: BLE001
            log(f"player/{name} failed:", str(e)[:120])
    pages = [f"https://www.youtube.com/watch?v={vid}&hl=en&bpctr=9999999999&has_verified=1",
             f"https://www.youtube.com/embed/{vid}", f"https://m.youtube.com/watch?v={vid}"]
    for i, page in enumerate(pages):
        try:
            r = requests.get(page, timeout=15, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36",
                "Accept-Language": "en-US,en;q=0.9",
                "Cookie": "CONSENT=YES+cb; SOCS=CAI"})
            h = r.text
            m2 = re.search(r'"lengthSeconds":"?(\d+)', h) or re.search(r'"approxDurationMs":"(\d+)"', h)
            if m2:
                v = int(m2.group(1))
                log(f"duration via page{i}")
                return v // 1000 if "approxDurationMs" in m2.group(0) else v
            m3 = re.search(r'itemprop="duration" content="([^"]+)"', h)
            if m3 and _iso_seconds(m3.group(1)):
                log(f"duration via page{i} meta")
                return _iso_seconds(m3.group(1))
            log(f"page{i}: HTTP {r.status_code}, no length")
        except Exception as e:  # noqa: BLE001
            log(f"page{i} failed:", str(e)[:120])
    return None


def youtube_oembed_title(url):
    """YouTube's public oEmbed endpoint usually answers even when the page is blocked."""
    try:
        r = requests.get(
            "https://www.youtube.com/oembed", params={"url": url, "format": "json"}, timeout=15
        )
        if r.status_code == 200:
            return (r.json().get("title") or "").strip() or None
        log("oembed HTTP", r.status_code)
    except Exception as e:  # noqa: BLE001
        log("oembed failed:", str(e)[-200:])
    return None


def hedge_for(seconds):
    """how long to wait for one model before also asking the next: a 5-minute piece
    normally comes back in 20-60 s, so after ~75 s the first model is probably stuck"""
    return max(45.0, min(120.0, 30 + 0.15 * float(seconds or 0)))


def _keep_going(fn, n):
    """With several pieces, one piece that fails gives a note instead of failing the whole transcript."""
    if n <= 1:
        return fn

    def run_piece(arg):
        try:
            return fn(arg)
        except Exception as e:  # noqa: BLE001
            log("piece failed:", str(e)[:200])
            return None

    return run_piece


def _check_pieces(texts):
    if all(t is None for t in texts):
        raise RuntimeError("Gemini could not write any part of this video. Please try again later.")
    for k, t in enumerate(texts):
        if t is None:
            texts[k] = f"[इस हिस्से (भाग {k + 1} / {len(texts)}) का transcript नहीं बन पाया]"


def transcribe_youtube_link(url, duration, prompt, pieces=False):
    if not duration or duration <= CHUNK_SECONDS * 1.4:
        text = gemini_generate([{"file_data": {"file_uri": url}}, {"text": prompt}], "[full]",
                               hedge=hedge_for(duration or CHUNK_SECONDS))
        return [(0, text)] if pieces else text
    clips = []
    start = 0
    while start < duration:
        end = min(start + CHUNK_SECONDS, duration)
        clips.append((start, end))
        start = end
    log(f"YouTube: {len(clips)} clips, {PARALLEL} at a time")

    def one(se):
        st, en = se
        return gemini_generate(
            [
                {
                    "file_data": {"file_uri": url},
                    "video_metadata": {"start_offset": f"{st}s", "end_offset": f"{en}s"},
                },
                {"text": prompt},
            ],
            f"[{st // 60}-{en // 60} min]",
            hedge=hedge_for(en - st),
        )

    with ThreadPoolExecutor(max_workers=PARALLEL) as ex:
        texts = list(ex.map(_keep_going(one, len(clips)), clips))
    _check_pieces(texts)
    if pieces:
        return [(st, t) for (st, _), t in zip(clips, texts)]
    return "\n\n".join(texts)


# A file the user uploaded in the app: url looks like upload://<bucket>/<path>
def is_upload(url):
    return url.startswith("upload://")


def _upload_parts(url):
    bucket, _, path = url[len("upload://"):].partition("/")
    return bucket, path


def storage_get(url, dest: Path):
    bucket, path = _upload_parts(url)
    h = {k: v for k, v in _sb_headers().items() if k != "Content-Type"}
    with requests.get(f"{SUPABASE_URL}/storage/v1/object/{bucket}/{path}", headers=h, stream=True, timeout=300) as r:
        if r.status_code == 404:
            raise RuntimeError("The uploaded file was not found (it may have been deleted)")
        r.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)


def storage_delete(url):
    try:
        bucket, path = _upload_parts(url)
        requests.delete(f"{SUPABASE_URL}/storage/v1/object/{bucket}", headers=_sb_headers(),
                        data=json.dumps({"prefixes": [path]}), timeout=60)
    except Exception as e:  # noqa: BLE001
        log("could not delete uploaded file:", type(e).__name__)


def transcribe_by_download(url, prompt, pieces=False):
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        if is_upload(url):
            storage_get(url, td / ("src" + (Path(url).suffix or ".bin")))
        else:
            run(ytdlp_base(url) + ["-f", "bestaudio/best", "-o", str(td / "src.%(ext)s"), url], timeout=1800)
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
        log(f"{len(parts)} audio pieces, {PARALLEL} at a time")

        def one(ip):
            i, p = ip
            label = f"[piece {i}/{len(parts)}]"
            f = gemini_upload(p, "audio/mpeg")
            try:
                return gemini_generate(
                    [{"file_data": {"mime_type": "audio/mpeg", "file_uri": f["uri"]}}, {"text": prompt}],
                    label,
                    hedge=hedge_for(CHUNK_SECONDS),
                )
            finally:
                gemini_delete(f["name"])

        with ThreadPoolExecutor(max_workers=PARALLEL) as ex:
            texts = list(ex.map(_keep_going(one, len(parts)), enumerate(parts, 1)))
        _check_pieces(texts)
        if pieces:
            return [(i * CHUNK_SECONDS, t) for i, t in enumerate(texts)]
        return "\n\n".join(texts)


def clean(text: str) -> str:
    text = re.sub(r"^```[a-z]*\s*|\s*```$", "", text.strip())
    return re.sub(r"\n{3,}", "\n\n", text).strip()


# --------------------------------------------------------------------- SRT --
SRT_PROMPT = """Make subtitles for ALL speech in this media, from start to end.

Output one subtitle per line, exactly in this form and nothing else:
[MM:SS.s --> MM:SS.s] subtitle text

Rules:
1. Text only in Hindi, in Devanagari script. Keep English words the speaker mixes in, written in Devanagari. If the speaker speaks another language, translate faithfully into simple Hindi.
2. Each subtitle: 3 to 10 words and at most about 5 seconds; follow the natural pauses.
3. Times are from the start of this media and must match when the words are actually spoken.
4. Do not skip, summarize or add anything. No headings, notes or speaker names.
{music_rule}
If there is no speech at all, output nothing."""



def _secs(h, m, s):
    return int(h or 0) * 3600 + int(m) * 60 + float(str(s).replace(",", "."))


_TS = re.compile(r"(?<![\d:])(?:(\d{1,2}):)?(\d{1,2}):(\d{1,2}(?:[.,]\d{1,3})?)(?![\d])")


def parse_cues(text, offset):
    """Subtitle lines from Gemini, in whatever shape it chose:
    "[00:01.2 --> 00:03.5] text", "00:01 - 00:03 text", or real SRT blocks
    (number line, "00:00:01,200 --> 00:00:03,500", text on the next lines)."""
    cues, cur = [], None
    for raw in clean(text).replace("\r", "").splitlines():
        line = raw.strip().strip("`").strip()
        if not line or re.fullmatch(r"\d{1,5}", line):
            continue
        stamps = list(_TS.finditer(line))
        if len(stamps) >= 2 and stamps[0].start() <= 3:
            a = _secs(*stamps[0].groups())
            b = _secs(*stamps[1].groups())
            words = line[stamps[1].end():].strip(" ]:-–>|\t\"").strip()
            cur = [a + offset, max(b, a + 0.6) + offset, words]
            cues.append(cur)
        elif cur is not None and not line.startswith(("```", "#")):
            cur[2] = (cur[2] + " " + line).strip() if cur[2] else line
    return [c for c in cues if c[2]]


def _stamp(t):
    ms = int(round(max(0.0, t) * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def split_long(cues, max_words=9, max_secs=5.5):
    """A cue that is too long to read is cut into parts, timed by their length."""
    out = []
    for a, b, words in cues:
        ws = words.split()
        parts = max(-(-len(ws) // max_words), int((b - a) // max_secs) + (1 if (b - a) % max_secs > 1 else 0), 1)
        parts = min(parts, len(ws))
        if parts <= 1:
            out.append([a, b, words])
            continue
        size = -(-len(ws) // parts)
        chunks = [" ".join(ws[k:k + size]) for k in range(0, len(ws), size)]
        weights = [len(c) + 2 for c in chunks]
        total, t = sum(weights), a
        for c, w in zip(chunks, weights):
            d = (b - a) * w / total
            out.append([t, t + d, c])
            t += d
    return out


def build_srt(cues):
    cues = split_long(cues)
    cues.sort(key=lambda c: c[0])
    out = []
    for i, (a, b, words) in enumerate(cues):
        if i + 1 < len(cues):
            b = min(b, cues[i + 1][0] - 0.05)
        b = max(b, a + 0.5)
        out.append(f"{len(out) + 1}\n{_stamp(a)} --> {_stamp(b)}\n{words}\n")
    return "\n".join(out)


STRICT = """

IMPORTANT: one subtitle per line, the times and the text on the SAME line, like:
[00:00.0 --> 00:03.2] पहली पंक्ति
[00:03.2 --> 00:06.0] दूसरी पंक्ति"""


def duration_hint(pieces):
    """rough length of the media: the start of the last piece + one chunk"""
    return (pieces[-1][0] + 1) if pieces and pieces[-1][0] else 0


def srt_main():
    job = sb_get_job()
    url, platform = job["url"], job.get("platform") or "other"
    mask(url)
    log(f"SRT for job {JOB_ID}: {platform}")
    sb_update(srt_status="processing")
    try:
        if is_upload(url):
            raise RuntimeError("The file is no longer kept, so an SRT cannot be made for it.")
        prompt = SRT_PROMPT
        if job.get("srt_language") == "original":  # SQL 28: subtitles in the spoken language
            prompt = prompt.replace(
                "1. Text only in Hindi, in Devanagari script. Keep English words the speaker mixes in, written in "
                "Devanagari. If the speaker speaks another language, translate faithfully into simple Hindi.",
                "1. Text in the SAME language in which it is spoken, in that language's own script (English in "
                "English letters, Hindi in Devanagari, and so on). Do NOT translate. Mixed languages: as spoken.")
        prompt = prompt.replace(
            "{music_rule}",
            "5. Also subtitle sung words (songs, bhajans, mantras)."
            if job.get("include_lyrics")
            else "5. Ignore background music and song lyrics.",
        )
        if platform == "youtube":
            duration = youtube_page_info(url)[1] or youtube_duration(url) or get_info(url)[1]
            try:
                pieces = transcribe_youtube_link(url, duration, prompt, pieces=True)
            except Exception as e:  # noqa: BLE001
                log("YouTube link mode failed, trying download:", str(e)[-300:])
                pieces = transcribe_by_download(url, prompt, pieces=True)
        else:
            pieces = transcribe_by_download(url, prompt, pieces=True)
        cues = [c for off, text in pieces for c in parse_cues(text, off)]
        log(f"{len(cues)} subtitles")
        span = max((c[1] for c in cues), default=0)
        if len(cues) < 3 or (duration_hint(pieces) and span < 0.5 * duration_hint(pieces)):
            # the answer was not in a shape we could read; once more, asking for plain lines
            log("subtitles look incomplete, asking again")
            if platform == "youtube":
                try:
                    pieces2 = transcribe_youtube_link(url, duration, prompt + STRICT, pieces=True)
                except Exception:  # noqa: BLE001
                    pieces2 = transcribe_by_download(url, prompt + STRICT, pieces=True)
            else:
                pieces2 = transcribe_by_download(url, prompt + STRICT, pieces=True)
            cues2 = [c for off, text in pieces2 for c in parse_cues(text, off)]
            log(f"{len(cues2)} subtitles on the second try")
            if len(cues2) > len(cues):
                cues = cues2
        if not cues:
            raise RuntimeError("No speech with timings was found for the SRT.")
        sb_update(srt=build_srt(cues), srt_status="done")
        log("DONE")
        _notify(job, "SRT file ready", job.get("title") or "Your subtitle file is ready.")
    except Exception as e:  # noqa: BLE001
        log("FAILED:", str(e))
        sb_update(srt_status="error")
        sys.exit(1)


# -------------------------------------------------------------------- main --
def main():
    import heartbeat
    heartbeat.start("transcripts", {"id": f"eq.{JOB_ID}", "srt_status": "in.(pending,processing)"} if SRT_MODE
                    else {"id": f"eq.{JOB_ID}", "status": "in.(pending,processing)"})
    if SRT_MODE:
        return srt_main()
    job = sb_get_job()
    url, platform = job["url"], job.get("platform") or "other"
    mask(url)
    log(f"Job {JOB_ID}: {platform}")
    sb_update(status="processing", error=None)

    try:
        if is_upload(url):
            title, duration = job.get("title"), None  # the file's own name, set by the app
        elif platform == "youtube":
            title, duration = youtube_page_info(url)
            if not duration:
                duration = youtube_duration(url)
            if not duration:
                title2, duration = get_info(url)
                title = title or title2
            title = title or youtube_oembed_title(url)
        else:
            title, duration = get_info(url)
        if title:
            mask(title)
            sb_update(title=title[:300])
        log(f"title found={bool(title)} duration={duration}")

        include_lyrics = bool(job.get("include_lyrics"))
        original = job.get("language") == "original"
        prompt = build_prompt(include_lyrics, original)
        log(f"include_lyrics={include_lyrics} original={original}")

        if platform == "youtube":
            try:
                text = transcribe_youtube_link(url, duration, prompt)
            except Exception as e:  # noqa: BLE001
                log("YouTube link mode failed, trying download:", str(e)[-300:])
                text = transcribe_by_download(url, prompt)
        else:
            text = transcribe_by_download(url, prompt)

        lang = None
        if original:
            lang, text = take_language(text)
        text = clean(text)
        sb_update(status="done", transcript=text, error=None, **({"source_lang": lang[:40]} if lang else {}))
        log("DONE")
        if is_upload(url) and _upload_parts(url)[0] == "recordings":
            storage_delete(url)  # the uploaded file is not needed any more (a downloaded file stays)
        if job.get("watch_id"):
            # a new video of a watched channel: add a short summary and say what it is about
            gist = watch_summary(text)
            _notify(job, "New video: " + (title or "YouTube")[:60], (gist or "Transcript ready.")[:160])
        else:
            _notify(job, "Transcript ready", title or ("Your transcript is ready." if original
                                                       else "Your Hindi transcript is ready."))
    except Exception as e:  # noqa: BLE001
        msg = str(e)
        log("FAILED:", msg)
        sb_update(status="error", error=friendly_error(msg, platform))
        _notify(job, "Transcript failed", friendly_error(msg, platform)[:120])
        sys.exit(1)


def watch_summary(text):
    """Short summary + key points, saved with the transcript (for channel-watch videos)."""
    try:
        prompt = ("Summarise this video transcript in Hindi (Devanagari). Use only what is said. Return only JSON: "
                  '{"summary": "the gist in 3-5 sentences", "key_points": [4 to 8 short key points]}\n\n'
                  f"TRANSCRIPT:\n{text[:100000]}")
        raw = gemini_generate([{"text": prompt}], "[summary]", timeout=180)
        raw = re.sub(r"^```[a-z]*\s*|\s*```$", "", raw.strip())
        data = json.loads(raw[raw.index("{"): raw.rindex("}") + 1])
        summary = {"summary": str(data.get("summary", "")).strip(),
                   "key_points": [str(x).strip() for x in data.get("key_points", []) if str(x).strip()][:10]}
        sb_update(summary=summary)
        return summary["summary"]
    except Exception as e:  # noqa: BLE001
        log("summary skipped:", type(e).__name__)
        return ""


def _notify(job, title, body):
    try:
        from notify import notify

        notify(job.get("user_id"), title, body)
    except Exception as e:  # noqa: BLE001
        log("notify skipped:", type(e).__name__)


if __name__ == "__main__":
    main()
