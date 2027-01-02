"""Script -> video worker (runs in GitHub Actions).

Reads one row of the Supabase `videos` table (VIDEO_ID), makes the narration
(AI voice / own recording / cloned own voice), finds visuals for every scene
(Pixabay stock videos & photos, Pollinations AI images), adds Hindi subtitles
and soft background music, and stores the MP4:
  - up to 48 MB  -> Supabase Storage bucket "videos" (download from the app)
  - bigger       -> a GitHub Release in this private repo
Admin video files older than 3 days (users: 24 hours) are removed automatically at the start of each run.
"""

import asyncio
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import requests

os.environ.setdefault("JOB_ID", os.environ.get("VIDEO_ID", ""))
import transcribe as T  # noqa: E402  (reuses Gemini helpers)

SUPABASE_URL = os.environ["SUPABASE_URL"].rstrip("/")
SERVICE_KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"].strip()
VIDEO_ID = os.environ.get("VIDEO_ID", "")
PIXABAY_KEY = (os.environ.get("PIXABAY_API_KEY") or "").strip()
PEXELS_KEY = (os.environ.get("PEXELS_API_KEY") or "").strip()
UNSPLASH_KEY = (os.environ.get("UNSPLASH_ACCESS_KEY") or "").strip()
POLLINATIONS_KEY = (os.environ.get("POLLINATIONS_API_KEY") or "").strip()
FREESOUND_KEY = (os.environ.get("FREESOUND_API_KEY") or "").strip()
# Azure Speech (official Microsoft voices, same Madhur / Swara). The key is never logged.
AZURE_KEY = (os.environ.get("AZURE_SPEECH_KEY") or "").strip()
AZURE_REGION = (os.environ.get("AZURE_SPEECH_REGION") or "").strip()
# Big admin videos go to a separate PRIVATE repo (this worker repo is public)
GH_TOKEN = (os.environ.get("MEDIA_TOKEN") or "").strip()
GH_REPO = (os.environ.get("MEDIA_REPO") or "").strip()

KEEP_DAYS = 3            # admin's videos
USER_KEEP_HOURS = 24     # users' transcripts and videos
USER_MAX_SECONDS = 62    # users: reels up to 60 seconds
SUPABASE_MAX = 48 * 1024 * 1024
FPS = 30
VOICES = {"ai_male": "hi-IN-MadhurNeural", "ai_female": "hi-IN-SwaraNeural"}
FONT = "Noto Sans Devanagari"

# Video languages: Microsoft voices (male, female) and the subtitle font for that script
LANGS = {
    "hindi": ("hi-IN-MadhurNeural", "hi-IN-SwaraNeural", "Noto Sans Devanagari"),
    "english": ("en-IN-PrabhatNeural", "en-IN-NeerjaNeural", "Noto Sans"),
    "marathi": ("mr-IN-ManoharNeural", "mr-IN-AarohiNeural", "Noto Sans Devanagari"),
    "gujarati": ("gu-IN-NiranjanNeural", "gu-IN-DhwaniNeural", "Noto Sans Gujarati"),
    "bengali": ("bn-IN-BashkarNeural", "bn-IN-TanishaaNeural", "Noto Sans Bengali"),
    "tamil": ("ta-IN-ValluvarNeural", "ta-IN-PallaviNeural", "Noto Sans Tamil"),
    "telugu": ("te-IN-MohanNeural", "te-IN-ShrutiNeural", "Noto Sans Telugu"),
    "kannada": ("kn-IN-GaganNeural", "kn-IN-SapnaNeural", "Noto Sans Kannada"),
    "malayalam": ("ml-IN-MidhunNeural", "ml-IN-SobhanaNeural", "Noto Sans Malayalam"),
    "urdu": ("ur-IN-SalmanNeural", "ur-IN-GulNeural", "Noto Sans Arabic"),
}


def lang_of(job):
    return job.get("language") if job.get("language") in LANGS else "hindi"


def voice_name(job):
    male, female, _font = LANGS[lang_of(job)]
    return male if job["voice"] == "ai_male" else female


def speech_rate(job):
    sp = int(job.get("voice_speed") or 0)
    return f"{max(-30, min(30, sp)):+d}%"
UA = {"User-Agent": "video-maker/1.0"}

log = T.log


# ------------------------------------------------------------- Supabase --
def sb_headers(extra=None):
    h = {"apikey": SERVICE_KEY}
    if SERVICE_KEY.startswith("eyJ"):
        h["Authorization"] = f"Bearer {SERVICE_KEY}"
    if extra:
        h.update(extra)
    return h


def sb_get(table, row_id):
    r = requests.get(
        f"{SUPABASE_URL}/rest/v1/{table}",
        params={"id": f"eq.{row_id}", "select": "*"},
        headers=sb_headers(),
        timeout=30,
    )
    r.raise_for_status()
    rows = r.json()
    if not rows:
        raise SystemExit(f"{table} {row_id} not found")
    return rows[0]


def sb_update(row_id=None, **fields):
    fields["updated_at"] = datetime.now(timezone.utc).isoformat()
    r = requests.patch(
        f"{SUPABASE_URL}/rest/v1/videos",
        params={"id": f"eq.{row_id or VIDEO_ID}"},
        headers=sb_headers({"Content-Type": "application/json", "Prefer": "return=minimal"}),
        data=json.dumps(fields),
        timeout=30,
    )
    r.raise_for_status()


def progress(text, pct=None):
    log("PROGRESS:", text)
    try:
        sb_update(progress=text, **({"progress_pct": int(pct)} if pct is not None else {}))
    except Exception as e:  # noqa: BLE001
        log("progress update failed:", e)


def storage_download(bucket, path, dest: Path):
    r = requests.get(
        f"{SUPABASE_URL}/storage/v1/object/{bucket}/{quote(path)}", headers=sb_headers(), timeout=600
    )
    r.raise_for_status()
    dest.write_bytes(r.content)
    return dest


def storage_upload(bucket, path, src: Path, mime):
    with open(src, "rb") as fh:
        r = requests.post(
            f"{SUPABASE_URL}/storage/v1/object/{bucket}/{quote(path)}",
            headers=sb_headers({"Content-Type": mime, "x-upsert": "true"}),
            data=fh,
            timeout=900,
        )
    if r.status_code >= 300:
        raise RuntimeError(f"Supabase upload HTTP {r.status_code}: {r.text[:300]}")


def storage_list(bucket, prefix=""):
    r = requests.post(
        f"{SUPABASE_URL}/storage/v1/object/list/{bucket}",
        headers=sb_headers({"Content-Type": "application/json"}),
        data=json.dumps({"prefix": prefix, "limit": 1000}),
        timeout=30,
    )
    r.raise_for_status()
    return r.json()


def storage_remove(bucket, paths):
    if not paths:
        return
    requests.delete(
        f"{SUPABASE_URL}/storage/v1/object/{bucket}",
        headers=sb_headers({"Content-Type": "application/json"}),
        data=json.dumps({"prefixes": paths}),
        timeout=30,
    )


def save_thumb(video: Path, total: float, vid=None):
    """A small picture of the video (for the cards in 'My Videos'): videos/thumbs/<id>.jpg"""
    try:
        jpg = video.with_name("thumb.jpg")
        at = max(0.0, min(1.5, (total or 3) / 3))
        run(["ffmpeg", "-y", "-v", "error", "-ss", f"{at:.2f}", "-i", str(video), "-frames:v", "1",
             "-vf", "scale=360:-2", "-q:v", "6", str(jpg)])
        storage_upload("videos", f"thumbs/{vid or VIDEO_ID}.jpg", jpg, "image/jpeg")
    except Exception as e:  # noqa: BLE001
        log("thumb skipped:", type(e).__name__)


# --------------------------------------------------------------- GitHub --
def gh(method, url, **kw):
    headers = kw.pop("headers", {})
    headers.update({"Authorization": f"Bearer {GH_TOKEN}", "Accept": "application/vnd.github+json"})
    return requests.request(method, url, headers=headers, timeout=kw.pop("timeout", 60), **kw)


def gh_release_upload(src: Path, title, name="video.mp4", mime="video/mp4", job_id=None, prefix="vid"):
    if not (GH_TOKEN and GH_REPO):
        raise RuntimeError("File is larger than 48 MB, but MEDIA_REPO / MEDIA_TOKEN is not set")
    job_id = job_id or VIDEO_ID
    tag = f"{prefix}-{job_id[:8]}-{int(time.time())}"
    r = gh(
        "POST",
        f"https://api.github.com/repos/{GH_REPO}/releases",
        json={"tag_name": tag, "target_commitish": "main", "name": (title or "video")[:100],
              "body": f"{prefix} {job_id} (auto-deleted after {KEEP_DAYS} days)", "prerelease": True},
    )
    if r.status_code >= 300:
        raise RuntimeError(f"GitHub release HTTP {r.status_code}: {r.text[:300]}")
    rel = r.json()
    with open(src, "rb") as fh:
        a = gh(
            "POST",
            f"https://uploads.github.com/repos/{GH_REPO}/releases/{rel['id']}/assets",
            params={"name": name},
            headers={"Content-Type": mime},
            data=fh,
            timeout=1800,
        )
    if a.status_code >= 300:
        raise RuntimeError(f"GitHub asset upload HTTP {a.status_code}: {a.text[:300]}")
    return a.json()["browser_download_url"]


def gh_release_download_by_url(url, dest: Path):
    """Fetch a file that was put in a release of the private media repo."""
    m = re.search(r"/releases/download/([^/]+)/([^/?#]+)", url or "")
    if not m:
        raise RuntimeError("file link not understood")
    r = gh("GET", f"https://api.github.com/repos/{GH_REPO}/releases/tags/{m.group(1)}")
    r.raise_for_status()
    asset = next((x for x in r.json().get("assets", []) if x["name"] == m.group(2)), None)
    if not asset:
        raise RuntimeError("file not found on GitHub (it may have been deleted)")
    with gh("GET", asset["url"], headers={"Accept": "application/octet-stream"}, stream=True, timeout=1800) as d:
        d.raise_for_status()
        with open(dest, "wb") as fh:
            for chunk in d.iter_content(1 << 20):
                fh.write(chunk)
    return dest


def gh_release_delete_by_url(url):
    m = re.search(r"/releases/download/([^/]+)/", url or "")
    if not m:
        return
    tag = m.group(1)
    r = gh("GET", f"https://api.github.com/repos/{GH_REPO}/releases/tags/{tag}")
    if r.status_code == 200:
        gh("DELETE", f"https://api.github.com/repos/{GH_REPO}/releases/{r.json()['id']}")
    gh("DELETE", f"https://api.github.com/repos/{GH_REPO}/git/refs/tags/{tag}")


def sb_select(table, params):
    r = requests.get(f"{SUPABASE_URL}/rest/v1/{table}", params=params, headers=sb_headers(), timeout=30)
    r.raise_for_status()
    return r.json()


def sb_delete(table, row_id):
    requests.delete(f"{SUPABASE_URL}/rest/v1/{table}", params={"id": f"eq.{row_id}"},
                    headers=sb_headers(), timeout=30).raise_for_status()


def cleanup_expired():
    """Admin's videos: files removed after KEEP_DAYS (row kept as 'expired').
    Users' transcripts and videos: deleted completely after USER_KEEP_HOURS."""
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=KEEP_DAYS)).isoformat()
    user_cutoff = (now - timedelta(hours=USER_KEEP_HOURS)).isoformat()
    try:
        for v in sb_select("videos", {"select": "id,storage,video_path,recording_path", "status": "eq.done",
                                      "user_id": "is.null", "keep": "is.false", "created_at": f"lt.{cutoff}"}):
            if v["storage"] == "supabase" and v["video_path"]:
                storage_remove("videos", [v["video_path"]])
            elif v["storage"] == "github":
                gh_release_delete_by_url(v["video_path"])
            if v.get("recording_path"):
                storage_remove("recordings", [v["recording_path"]])
            remove_edit_kit(v["id"])
            storage_remove("videos", [f"thumbs/{v['id']}.jpg"])
            sb_update(v["id"], status="expired", video_path=None, progress=None, editable=False, scenes=None)
            log("expired", v["id"])

        for v in sb_select("videos", {"select": "id,storage,video_path,recording_path",
                                      "user_id": "not.is.null", "created_at": f"lt.{user_cutoff}"}):
            if v["storage"] == "supabase" and v["video_path"]:
                storage_remove("videos", [v["video_path"]])
            if v.get("recording_path"):
                storage_remove("recordings", [v["recording_path"]])
            remove_edit_kit(v["id"])
            storage_remove("videos", [f"thumbs/{v['id']}.jpg"])
            sb_delete("videos", v["id"])
            log("user video deleted", v["id"])
        for t in sb_select("transcripts", {"select": "id", "user_id": "not.is.null",
                                           "created_at": f"lt.{user_cutoff}"}):
            sb_delete("transcripts", t["id"])
            log("user transcript deleted", t["id"])

        # downloads: users' after 24 h (deleted), admin's files after KEEP_DAYS (row kept as 'expired')
        for d in sb_select("downloads", {"select": "id,storage,file_path",
                                         "user_id": "not.is.null", "created_at": f"lt.{user_cutoff}"}):
            if d["storage"] == "supabase" and d["file_path"]:
                storage_remove("downloads", [d["file_path"]])
            sb_delete("downloads", d["id"])
            log("user download deleted", d["id"])
        for d in sb_select("downloads", {"select": "id,storage,file_path", "status": "eq.done",
                                         "user_id": "is.null", "keep": "is.false", "created_at": f"lt.{cutoff}"}):
            if d["storage"] == "supabase" and d["file_path"]:
                storage_remove("downloads", [d["file_path"]])
            elif d["storage"] == "github":
                gh_release_delete_by_url(d["file_path"])
            requests.patch(f"{SUPABASE_URL}/rest/v1/downloads", params={"id": f"eq.{d['id']}"},
                           headers=sb_headers({"Content-Type": "application/json"}),
                           data=json.dumps({"status": "expired", "file_path": None}), timeout=30)
            log("download expired", d["id"])

        # admin's transcripts made after the 3-day rule started (older ones are left alone)
        st = sb_select("app_state", {"select": "value", "key": "eq.admin_transcript_expiry_from"})
        if st and st[0].get("value"):
            start = datetime.fromisoformat(st[0]["value"].replace(" ", "T").replace("+00", "+00:00")
                                           if st[0]["value"].endswith("+00") else st[0]["value"].replace(" ", "T"))
            for t in sb_select("transcripts", {"select": "id", "user_id": "is.null", "keep": "is.false",
                                               "and": f"(created_at.gte.{start.isoformat()},created_at.lt.{cutoff})"}):
                sb_delete("transcripts", t["id"])
                log("admin transcript deleted", t["id"])

        # leftover recordings: admin's (top level) after KEEP_DAYS, users' (in folders) after 24 h
        old = []
        for f in storage_list("recordings"):
            if f.get("id") is None:  # a user's folder
                old += [f"{f['name']}/{g['name']}" for g in storage_list("recordings", f["name"])
                        if g.get("id") and (g.get("created_at") or "") < user_cutoff]
            elif (f.get("created_at") or "") < cutoff:
                old.append(f["name"])
        storage_remove("recordings", old)
    except Exception as e:  # noqa: BLE001
        log("cleanup skipped:", str(e)[:300])


# --------------------------------------------------------------- helpers --
def run(cmd, timeout=3600):
    p = subprocess.run([str(c) for c in cmd], capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(f"{cmd[0]} failed: {(p.stderr or p.stdout)[-800:]}")
    return p.stdout


def run_bytes(cmd, timeout=3600):
    p = subprocess.run([str(c) for c in cmd], capture_output=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(f"{cmd[0]} failed: {p.stderr.decode(errors='replace')[-800:]}")
    return p.stdout


def probe_size(path):
    """(width, height) of a video, turned the way it is shown (phone videos can be rotated)."""
    out = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
               "stream=width,height:stream_side_data=rotation:stream_tags=rotate", "-of", "json", path])
    st = (json.loads(out).get("streams") or [{}])[0]
    w, h = int(st.get("width") or 1280), int(st.get("height") or 720)
    rot = str((st.get("tags") or {}).get("rotate") or "")
    for sd in st.get("side_data_list") or []:
        if "rotation" in sd:
            rot = str(sd["rotation"])
    return (h, w) if rot.strip("-") in ("90", "270") else (w, h)


def media_duration(path) -> float:
    out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path])
    return float(out.strip() or 0)


def parse_json(text):
    text = text.strip()
    text = re.sub(r"^```[a-z]*\s*|\s*```$", "", text)
    start = min([i for i in (text.find("{"), text.find("[")) if i >= 0], default=0)
    return json.loads(text[start:])


def download(url, dest: Path, headers=None, timeout=180):
    r = requests.get(url, headers={**UA, **(headers or {})}, timeout=timeout, stream=True)
    r.raise_for_status()
    with open(dest, "wb") as fh:
        for chunk in r.iter_content(1 << 16):
            fh.write(chunk)
    if dest.stat().st_size < 2000:
        raise RuntimeError("downloaded file too small")
    return dest


# ------------------------------------------------------- script -> scenes --
def split_sentences(script):
    script = re.sub(r"[ \t]+", " ", script.replace("\r", ""))
    parts = re.split(r"(?<=[।॥!?\.])\s+|\n+", script)
    return [p.strip() for p in parts if p and p.strip()]


# ---------------------------------------------------------- dialogue ----
# "नाम:" / "नाम (धीरे से):" at the start of a line = who speaks. The name is not spoken; the "(…)" with
# the name is removed. It is a conversation when at least 2 names are found and one of them starts at
# least 2 lines (so a single "निष्कर्ष:" stays a normal line). In the app every name can be set to a
# voice or to "story" (then that line is read as it is, e.g. "स्थान:"). Lines without a name are the story
# (the main voice). A name alone on its line: the next lines are in that voice until a blank line, a
# line of only - * _ ━, or the next name. "नाम: बात" on one line: only that line (or its open quote). Keep the same rules in the app (VideoMaker.tsx, dialogueSpeakers).
LABEL = re.compile(r"^\s*([^\s:：()（）\"“”'।॥.,!?\-*>0-9][^:：()（）\"“”'।॥.,!?\n]{0,30}?)\s*"
                   r"(?:[(（][^)）\n]{0,60}[)）])?\s*[:：]\s*(.*)$")
SEPARATOR = re.compile(r"^\s*[-*_━=~.]{3,}\s*$")
VOICE_KINDS = ("male", "male_deep", "female", "female_soft")


def _join_open_brackets(lines):
    """'महाकाल (नेत्र खोलते हुए, मंद मुस्कान' + 'के साथ):' -> one line."""
    out = []
    for ln in lines:
        if out and out[-1].count("(") > out[-1].count(")") and len(out[-1]) < 120:
            out[-1] = out[-1].rstrip() + " " + ln.strip()
        else:
            out.append(ln)
    return out


def dialogue_segments(script, chosen=None):
    """[(speaker or None, text)] in order, and the list of speakers (first-seen order)."""
    lines = _join_open_brackets(script.replace("\r", "").split("\n"))
    found = []
    for ln in lines:
        m = LABEL.match(ln)
        if m and len(m.group(1).split()) <= 3:
            found.append(m.group(1).strip())
    names = list(dict.fromkeys(found))
    if len(names) < 2 or max(found.count(n) for n in names) < 2:
        return [(None, script)], []
    if chosen:  # chosen in the app: "story" = not a speaker (the line is read as it is)
        speakers = [n for n in names if chosen.get(n) in VOICE_KINDS]
    else:
        speakers = names
    if len(speakers) < 2:
        return [(None, script)], []
    segs, cur, buf = [], None, []
    inline = False  # the name and the words on one line: only that line (or an open quote) is theirs

    def flush():
        if buf:
            segs.append((cur, "\n".join(buf)))
            buf.clear()

    def quote_open():
        t = "\n".join(buf)
        return t.count("“") > t.count("”") or t.count('"') % 2 == 1
    for ln in lines:
        m = LABEL.match(ln)
        name = m.group(1).strip() if m else None
        if name in speakers:
            flush()
            cur = name
            inline = bool(m.group(2).strip())
            if inline:
                buf.append(m.group(2).strip())
        elif not ln.strip() or SEPARATOR.match(ln):
            flush()
            cur = None
        else:
            if cur is not None and inline and not quote_open():
                flush()
                cur = None  # a story line after "नाम: बात"
            buf.append(ln)
    flush()
    return [(sp, t) for sp, t in segs if t.strip()], speakers


def speaker_voice(job, speaker, speakers):
    """(Microsoft voice, pitch) for one speaker. Chosen in the app, or: main voice, its deeper/softer
    copy, then the other voice and its copy."""
    male, female, _font = LANGS[lang_of(job)]
    main_male = job["voice"] != "ai_female"
    chosen = (job.get("speaker_voices") or {}).get(speaker) if speaker else None
    if chosen not in VOICE_KINDS:
        order = (["male", "male_deep", "female", "female_soft"] if main_male
                 else ["female", "female_soft", "male", "male_deep"])
        chosen = order[speakers.index(speaker) % 4] if speaker in speakers else order[0]
    return {"male": (male, "+0Hz"), "male_deep": (male, "-14Hz"),
            "female": (female, "+0Hz"), "female_soft": (female, "+10Hz")}[chosen]


def group_scenes(sentences, max_words):
    """Join whole sentences into groups of up to max_words. A sentence is never cut."""
    groups, cur, n = [], [], 0
    for sent in sentences:
        w = len(sent.split())
        if cur and n + w > max_words:
            groups.append(" ".join(cur))
            cur, n = [], 0
        cur.append(sent)
        n += w
    if cur:
        groups.append(" ".join(cur))
    return [g for g in groups if g.strip()]


def even_words(text, start, end):
    words = text.split()
    if not words:
        return []
    step = (end - start) / len(words)
    return [(start + i * step, start + (i + 1) * step, w) for i, w in enumerate(words)]


def cut_scenes(words, total, target):
    """Split the narration timeline into visual scenes, cutting at natural pauses."""
    if not words:
        return [""], [total]
    starts, texts, cur = [0.0], [], []
    for i, (st, en, w) in enumerate(words):
        cur.append(w)
        nxt = words[i + 1][0] if i + 1 < len(words) else None
        if nxt is None:
            break
        dur = en - starts[-1]
        pause = nxt - en
        if ((pause >= 0.4 and dur >= target * 0.5) or (pause >= 0.18 and dur >= target)
                or dur >= target * 2):
            texts.append(" ".join(cur))
            cur = []
            starts.append(nxt)
    texts.append(" ".join(cur))
    durs = [b - a for a, b in zip(starts, starts[1:] + [total])]
    # merge scenes shorter than 1.2 s into the previous one
    out_t, out_d = [], []
    for t, d in zip(texts, durs):
        if out_t and d < 1.2:
            out_t[-1] += " " + t
            out_d[-1] += d
        else:
            out_t.append(t)
            out_d.append(d)
    return out_t, out_d


def plan_visuals(texts):
    """Ask Gemini, with the WHOLE script in view, for the topic, stock-search words
    and an AI image prompt for every scene."""
    whole = " ".join(texts)
    numbered = "\n".join(f"{i + 1}. {t}" for i, t in enumerate(texts))
    prompt = (
        "You plan visuals for a Hindi social media video. First read the WHOLE script to understand "
        "its topic, setting and message. Then, for each numbered scene, think about what that line "
        "means in the context of the whole script (not on its own) and give:\n"
        '- "q": 3 English stock-footage search queries, 1-3 concrete, filmable words each, most '
        "specific first. Name the actual subject and setting of the topic (for example "
        '"indian temple aarti", "turmeric powder", "farmer wheat field"), never vague words like '
        '"energy", "success", "life", "concept".\n'
        '- "img": one English prompt for a photorealistic AI image that shows exactly this scene in '
        "the context of the topic (Indian people, places and culture where it fits; no text, no logos, "
        "no real famous people).\n"
        'Also give "topic": the topic of the whole video in one short English line, and '
        '"title": a catchy Hindi title for the whole video (max 60 characters).\n'
        f'Return only JSON: {{"topic": "...", "title": "...", "scenes": [{{"q": [...], "img": "..."}}]}} '
        f"with exactly {len(texts)} scene items in the same order.\n\n"
        f"WHOLE SCRIPT:\n{whole}\n\nSCENES:\n{numbered}"
    )
    data = parse_json(T.gemini_generate([{"text": prompt}], "[plan]", models=T.FAST_TEXT_MODELS, timeout=45))
    scenes = data.get("scenes") or []
    topic = str(data.get("topic") or "").strip()[:200]
    out = []
    for i in range(len(texts)):
        sc = scenes[i] if i < len(scenes) and isinstance(scenes[i], dict) else {}
        q = [x for x in (sc.get("q") or []) if isinstance(x, str) and x.strip()] or ["nature", "sky"]
        img = sc.get("img") or q[0]
        if topic and topic.lower() not in img.lower():
            img = f"{img} (topic: {topic})"
        out.append({"q": q[:3], "img": img, "topic": topic})
    return (data.get("title") or "").strip()[:80], out


def stock_candidates(plan, vertical):
    """Up to 7 stock items for one scene, in Pixabay's own best-match order, with their tags."""
    cands, seen = [], set()
    for q in plan["q"][:2]:
        for h in pixabay_videos(q, vertical)[:4]:
            cid = f"pv{h['id']}"
            if cid not in seen:
                seen.add(cid)
                cands.append({"id": cid, "kind": "video", "tags": h.get("tags", ""), "hit": h})
    for h in pixabay_images(plan["q"][0], vertical)[:3]:
        cid = f"pi{h['id']}"
        if cid not in seen:
            seen.add(cid)
            cands.append({"id": cid, "kind": "image", "tags": h.get("tags", ""), "hit": h})
    for h in unsplash_images(plan["q"][0], vertical)[:2]:
        cid = f"us{h['id']}"
        if cid not in seen:
            seen.add(cid)
            cands.append({"id": cid, "kind": "image", "tags": h.get("tags", ""), "hit": h})
    return cands[:9]


_STOP = {"a", "an", "the", "of", "and", "in", "on", "with", "for", "to", "at", "by", "from", "indian", "india"}


def _words(text):
    return {w for w in re.findall(r"[a-z]+", (text or "").lower()) if len(w) > 2 and w not in _STOP}


def choose_stock(texts, plans, vertical):
    """Pick, for every scene, the stock item whose tags share the most words with that scene's
    own search words (Pixabay's best-match order breaks ties). No good overlap -> None, and the
    scene gets an AI image made for it. Instant: no extra Gemini call."""
    with ThreadPoolExecutor(max_workers=4) as ex:
        all_c = list(ex.map(lambda p: stock_candidates(p, vertical), plans))
    for i, cands in enumerate(all_c):
        _alts[i] = [{"id": c["id"], "kind": c["kind"], "url": hit_url(c["kind"], c["hit"], 720),
                     "url_hd": hit_url(c["kind"], c["hit"], 1080), "thumb": hit_thumb(c["kind"], c["hit"]),
                     "tags": c["tags"]} for c in cands]
    picks, used = [], set()
    for plan, cands in zip(plans, all_c):
        main = _words(plan["q"][0]) if plan["q"] else set()
        allq = set().union(*(_words(q) for q in plan["q"])) if plan["q"] else set()
        best, best_score = None, 0.0
        for rank, c in enumerate(cands):
            if c["id"] in used:
                continue
            tags = _words(c["tags"])
            score = 2 * len(main & tags) + len(allq & tags) - 0.1 * rank
            if c["kind"] == "video":
                score += 0.3
            if score > best_score:
                best, best_score = c, score
        # needs at least one word of the most specific query in the tags
        if best and main & _words(best["tags"]):
            picks.append(best)
            used.add(best["id"])
        else:
            picks.append(None)
    _used.update(used)
    log(f"stock matches: {sum(1 for p in picks if p)}/{len(texts)} (others get AI images)")
    return picks


# Where each scene's picture came from, so the scene can be kept or changed later ("Edit scenes")
_src = {}      # str(local file) -> {"type": "url", "url": ..., "thumb": ...} | {"type": "ai"}
_alts = {}     # scene index -> other stock items the user can pick instead


def hit_url(kind, h, quality):
    if kind == "video":
        want = "large" if quality >= 1080 else "medium"
        v = h["videos"].get(want) or h["videos"].get("medium") or h["videos"].get("small")
        return (v or {}).get("url")
    return h.get("largeImageURL") or h.get("webformatURL")


def hit_thumb(kind, h):
    if kind == "video":
        for size in ("tiny", "small", "medium"):
            t = (h.get("videos", {}).get(size) or {}).get("thumbnail")
            if t:
                return t
        return None
    return h.get("webformatURL") or h.get("previewURL")


def download_candidate(c, quality, base):
    h = c["hit"]
    url = hit_url(c["kind"], h, quality)
    if not url:
        return None
    dest = base.with_suffix(".mp4" if c["kind"] == "video" else ".jpg")
    download(url, dest)
    if h.get("_dl") and UNSPLASH_KEY:  # Unsplash asks to be told when one of its photos is used
        try:
            requests.get(h["_dl"], headers={"Authorization": f"Client-ID {UNSPLASH_KEY}"}, timeout=15)
        except requests.RequestException:
            pass
    _used.add(c["id"])
    _src[str(dest)] = {"type": "url", "url": url, "thumb": hit_thumb(c["kind"], h)}
    return c["kind"], dest


# ------------------------------------------------------------- narration --
async def _edge_tts(text, voice, out_path, rate="+0%", pitch="+0Hz"):
    import edge_tts

    words = []
    com = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch, boundary="WordBoundary")
    with open(out_path, "wb") as fh:
        async for ch in com.stream():
            if ch["type"] == "audio":
                fh.write(ch["data"])
            elif ch["type"] == "WordBoundary":
                words.append((ch["offset"] / 1e7, (ch["offset"] + ch["duration"]) / 1e7, ch["text"]))
    return words


# ------------------------------------------------------------ Azure voice --
class AzureVoiceError(RuntimeError):
    """Azure could not make the voice. The video stops with this message; there is NO silent switch
    to the old voice (the app offers a button "make with the old voice" instead)."""


AZURE_PER_MIN = 18            # Free F0: 20 requests per 60 s (not adjustable); stay a little under
AZURE_BATCH_SENTENCES = 12    # sentences in one request (Free F0: up to 10 min audio, 50 voice tags)
AZURE_BATCH_CHARS = 2500
AZURE_COMMA_MS = 350          # stop at a comma inside a sentence
# stop after a sentence (Azure): full stop / ? / ! -> 0.65 s, comma or no sign -> 0.35 s, paragraph -> 1.0 s
AZURE_PAUSE = {0.45: 0.65, 0.3: 0.35, 0.8: 1.0}
_azure_calls = []
_azure_lock = threading.Lock()
AZURE_STATS = {"chars": 0, "requests": 0, "seconds": 0.0}


def voice_engine(job):
    """"azure" for Hindi AI voices once the key is there; "edge" (the old voice) otherwise, or when
    the user chose "make with the old voice" (videos.voice_engine = 'edge')."""
    if job.get("voice_engine") == "edge":
        return "edge"
    if AZURE_KEY and AZURE_REGION and lang_of(job) == "hindi" and job.get("voice") in ("ai_male", "ai_female"):
        return "azure"
    return "edge"


def _azure_wait():
    while True:
        with _azure_lock:
            now = time.time()
            while _azure_calls and now - _azure_calls[0] > 60:
                _azure_calls.pop(0)
            if len(_azure_calls) < AZURE_PER_MIN:
                _azure_calls.append(now)
                return
            wait = 60.5 - (now - _azure_calls[0])
        time.sleep(max(0.5, wait))


def _xml(t):
    return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _azure_say(items, out_path):
    """items: [(text, voice, rate, pitch)]. One request. Returns (marks, words): the audio offset (s)
    of each item's start, and [(start, end, text)] of every spoken word."""
    import azure.cognitiveservices.speech as speechsdk

    parts = []
    for i, (text, voice, rate, pitch) in enumerate(items):
        # a short stop at every comma / semicolon inside the sentence (Azure runs on without it;
        # its own "Comma-exact" setting does not work together with word timing)
        spoken = re.sub(r"([,،;:])\s+", rf'\1<break time="{AZURE_COMMA_MS}ms"/> ', _xml(text))
        parts.append(f'<voice name="{voice}"><prosody rate="{rate}" pitch="{pitch}">'
                     f'<bookmark mark="s{i}"/>{spoken}</prosody></voice>')
    ssml = ('<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" xml:lang="hi-IN">'
            + "".join(parts) + "</speak>")
    last = ""
    for attempt in range(4):
        _azure_wait()
        cfg = speechsdk.SpeechConfig(subscription=AZURE_KEY, region=AZURE_REGION)
        cfg.set_speech_synthesis_output_format(speechsdk.SpeechSynthesisOutputFormat.Riff24Khz16BitMonoPcm)
        syn = speechsdk.SpeechSynthesizer(speech_config=cfg,
                                          audio_config=speechsdk.audio.AudioOutputConfig(filename=str(out_path)))
        marks, words = {}, []
        syn.bookmark_reached.connect(lambda e: marks.__setitem__(e.text, e.audio_offset / 1e7))
        syn.synthesis_word_boundary.connect(lambda e: words.append(
            (e.audio_offset / 1e7, e.audio_offset / 1e7 + e.duration.total_seconds(), e.text))
            if str(e.boundary_type).endswith("Word") else None)
        r = syn.speak_ssml_async(ssml).get()
        del syn
        if r.reason == speechsdk.ResultReason.SynthesizingAudioCompleted:
            with AZURE_STATS_LOCK:
                AZURE_STATS["chars"] += sum(len(t) for t, *_ in items)
                AZURE_STATS["requests"] += 1
            return [marks.get(f"s{i}", 0.0) for i in range(len(items))], words
        d = r.cancellation_details
        detail = (d.error_details or "").replace(AZURE_KEY, "***")
        code = str(getattr(d, "error_code", ""))
        last = f"{code} {detail}".strip()[:200]
        log(f"Azure voice attempt {attempt + 1} failed: {last}")
        low = last.lower()
        if "401" in low or "authentication" in low or "forbidden" in low or "403" in low:
            raise AzureVoiceError("Azure voice: the key or region is not right (AZURE_SPEECH_KEY / "
                                  "AZURE_SPEECH_REGION). Use 'Make with the old voice' or fix the key.")
        if "quota" in low or ("exceeded" in low and "month" in low):
            raise AzureVoiceError("Azure voice: this month's free limit (5 lakh letters) is used up. "
                                  "Use 'Make with the old voice'.")
        time.sleep(20 if ("429" in low or "too many" in low) else 3 * (attempt + 1))
    raise AzureVoiceError(f"Azure voice could not be made ({last or 'no answer'}). "
                          "Press Retry, or use 'Make with the old voice'.")


AZURE_STATS_LOCK = threading.Lock()


def azure_sentences(items, work):
    """All the video's sentences in a few requests. items: [(text, voice, rate, pitch)].
    Returns [(wav of that sentence, [(start, end, word)] from the sentence's start)]."""
    batches, cur, chars = [], [], 0
    for i, it in enumerate(items):
        if cur and (len(cur) >= AZURE_BATCH_SENTENCES or chars + len(it[0]) > AZURE_BATCH_CHARS):
            batches.append(cur)
            cur, chars = [], 0
        cur.append(i)
        chars += len(it[0])
    if cur:
        batches.append(cur)
    out = [None] * len(items)
    t0 = time.time()
    for b_no, idx in enumerate(batches):
        whole = work / f"az_{b_no:03d}.wav"
        marks, words = _azure_say([items[i] for i in idx], whole)
        total = media_duration(whole)
        for k, i in enumerate(idx):
            a = marks[k]
            b = marks[k + 1] if k + 1 < len(idx) else total
            seg = work / f"az_{i:04d}.wav"
            run(["ffmpeg", "-y", "-v", "error", "-i", whole, "-ss", f"{a:.3f}", "-to", f"{b:.3f}",
                 "-c:a", "pcm_s16le", seg])
            out[i] = (seg, [(s0 - a, e0 - a, w) for s0, e0, w in words if a - 0.01 <= s0 < b])
        progress(f"Making the voice ({sum(1 for x in out if x)}/{len(items)})",
                 5 + 30 * sum(1 for x in out if x) / max(1, len(items)))
    with AZURE_STATS_LOCK:
        AZURE_STATS["seconds"] += time.time() - t0
    # a sentence that came back with too few words: once more on its own
    for i, (text, *_rest) in enumerate(items):
        seg, ws = out[i]
        if len(ws) < 0.85 * len(text.split()):
            log(f"sentence {i + 1}: Azure gave {len(ws)}/{len(text.split())} words, asking again on its own")
            again = work / f"az_one_{i:04d}.wav"
            _m, ws2 = _azure_say([items[i]], again)
            if len(ws2) > len(ws):
                out[i] = (again, ws2)
    return out


def tts_ai(text, voice, out_path, rate="+0%", pitch="+0Hz"):
    last = None
    for attempt in range(4):
        try:
            return asyncio.run(_edge_tts(text, voice, out_path, rate, pitch))
        except Exception as e:  # noqa: BLE001
            last = e
            log(f"edge-tts retry {attempt + 1}: {e}")
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"Could not make the AI voice (Microsoft TTS): {last}")



def spoken_whole(text, voice, out_path, rate, idx=0, pitch="+0Hz"):
    """Microsoft's voice sometimes comes back cut short when it is busy, and then words go missing
    in the video. Check every sentence: each word should have been spoken and the audio should
    last until the last word ends. If not, ask again (up to 4 times) and keep the most complete one."""
    n_words = len(text.split())
    best = None
    for attempt in range(4):
        words = tts_ai(text, voice, out_path, rate, pitch)
        try:
            dur = media_duration(out_path)
        except Exception:  # noqa: BLE001
            dur = 0.0
        spoken = len(words)
        ends_ok = not words or dur + 0.15 >= words[-1][1]
        long_enough = dur >= 0.18 * n_words
        complete = (spoken >= n_words * 0.85 or not words) and ends_ok and long_enough
        score = (spoken if words else n_words) + (dur / 100.0)
        if best is None or score > best[0]:
            best = (score, words, out_path.read_bytes())
        if complete:
            return words
        log(f"sentence {idx + 1}: voice came back incomplete ({spoken}/{n_words} words, {dur:.1f}s); "
            f"asking again ({attempt + 1})")
        time.sleep(2 + 2 * attempt)
    out_path.write_bytes(best[2])
    return best[1]


def _tts_clean(text):
    """Stage directions in brackets, emoji and odd symbols out; words and normal punctuation stay."""
    t = re.sub(r"[(（\[][^)）\]]*[)）\]]", " ", text)
    t = re.sub(r"[^\w\s\u0600-\u06FF\u0900-\u0DFF.,!?;:'\"“”‘’।॥—–\-]", " ", t)  # Indic/Urdu matras stay
    return re.sub(r"\s+", " ", t).strip()


def _split_two(text):
    """Two halves, cut at the comma (or space) nearest the middle."""
    mid = len(text) // 2
    cuts = [m.end() for m in re.finditer(r"[,،;:।]\s*", text)] or [m.start() for m in re.finditer(r"\s", text)]
    if not cuts:
        return None
    c = min(cuts, key=lambda x: abs(x - mid))
    a, b = text[:c].strip(), text[c:].strip()
    return (a, b) if a and b else None


def spoken_safe(text, voice, out_path, rate, idx=0, pitch="+0Hz", alt_voice=None):
    """Like spoken_whole, but when Microsoft keeps refusing one sentence the whole video does not
    fail: try it without symbols / bracket notes, then in two halves, then in the other voice.
    Only if all of that fails is it an error (with the sentence in the log)."""
    try:
        return spoken_whole(text, voice, out_path, rate, idx, pitch)
    except RuntimeError as e:
        log(f"sentence {idx + 1} refused by the voice service: {text[:160]!r} ({str(e)[:120]})")
        last = e
    clean = _tts_clean(text)
    if not re.search(r"\w", clean):  # only a stage note / symbols: nothing to say
        log(f"sentence {idx + 1}: nothing to speak after cleaning, short silence instead")
        run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono", "-t", "0.3",
             "-c:a", "libmp3lame", out_path])
        return []
    if clean != text.strip():
        try:
            log(f"sentence {idx + 1}: trying without symbols / bracket notes")
            return spoken_whole(clean, voice, out_path, rate, idx, pitch)
        except RuntimeError as e:
            last = e
    halves = _split_two(clean)
    if halves:
        try:
            log(f"sentence {idx + 1}: trying in two halves")
            pa, pb = out_path.with_name(out_path.stem + "_h1.mp3"), out_path.with_name(out_path.stem + "_h2.mp3")
            wa = spoken_whole(halves[0], voice, pa, rate, idx, pitch)
            wb = spoken_whole(halves[1], voice, pb, rate, idx, pitch)
            da = media_duration(pa)
            run(["ffmpeg", "-y", "-v", "error", "-i", pa, "-i", pb, "-filter_complex",
                 "[0:a][1:a]concat=n=2:v=0:a=1", "-c:a", "libmp3lame", "-q:a", "2", out_path])
            return list(wa) + [(s0 + da, e0 + da, w) for s0, e0, w in wb]
        except RuntimeError as e:
            last = e
    if alt_voice and alt_voice != voice:
        try:
            log(f"sentence {idx + 1}: trying in the other voice ({alt_voice})")
            return spoken_whole(clean, alt_voice, out_path, rate, idx, "+0Hz")
        except RuntimeError as e:
            last = e
    raise RuntimeError(f"Could not make the AI voice for sentence {idx + 1} "
                       f"(\"{text[:80]}\"): {last}")


# ------------------------------------------------- sentence-exact timing --
PHRASE_SPLIT = re.compile(r"(?<=[,،;:।॥۔!?\.])\s+")


def trim_silence(src, dst):
    """Remove leading/trailing silence so sentence timing is exact."""
    af = ("silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.02,"
          "areverse,silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.05,areverse")
    run(["ffmpeg", "-y", "-v", "error", "-i", src, "-af", af, "-ac", "1", "-ar", "24000",
         "-c:a", "pcm_s16le", dst])


def pause_after(sentence):
    if sentence.endswith("\n\n"):
        return 0.8
    end = sentence.rstrip()[-1:] if sentence.strip() else ""
    return 0.45 if end in "।॥.!?" else 0.3


def phrase_captions(sentence, start, end, max_words):
    """Caption chunks for one sentence, split at its own punctuation, timed by length."""
    chunks = []
    for ph in PHRASE_SPLIT.split(sentence.strip()):
        words = ph.split()
        while words:
            n = len(words)
            take = n if n <= max_words else (max_words if n - max_words >= 2 else n - 2)
            chunks.append(" ".join(words[:take]))
            words = words[take:]
    weights = [len(re.sub(r"\s", "", c)) + 2 for c in chunks]
    total_w = sum(weights) or 1
    caps, t = [], start
    for c, w in zip(chunks, weights):
        d = (end - start) * w / total_w
        caps.append((t, t + d, c))
        t += d
    return caps


_clone = {}


def tts_clone(text, sample: Path, out_path):
    if "model" not in _clone:
        progress("Installing your voice model")
        run([sys.executable, "-m", "pip", "install", "-q", "pocket-tts", "scipy",
             "--extra-index-url", "https://download.pytorch.org/whl/cpu"], timeout=1800)
    import scipy.io.wavfile
    from pocket_tts import TTSModel

    if "model" not in _clone:
        progress("Loading your voice model")
        m = TTSModel.load_model(config="hf://saryps-labs/pocket-tts-hindi/config.yaml")
        _clone["model"] = m
        _clone["state"] = m.get_state_for_audio_prompt(str(sample), truncate=True)
    m = _clone["model"]
    audio = m.generate_audio(_clone["state"], text)
    scipy.io.wavfile.write(str(out_path), m.sample_rate, audio.numpy())
    return []  # no word timings: subtitles are spread evenly


def to_wav(src, dst, pad_to=None):
    af = ["-af", f"apad=whole_dur={pad_to:.3f}"] if pad_to else []
    run(["ffmpeg", "-y", "-v", "error", "-i", src, *af, "-ac", "1", "-ar", "24000", "-c:a", "pcm_s16le", dst])


XFADE = 0.4          # seconds of each soft change from one scene to the next
TRANSITIONS = ["fade", "fade", "fade", "dissolve", "smoothleft", "smoothright", "smoothup", "circleopen"]


def overlap(durs, i):
    """extra seconds clip i needs at its end for the change into the next scene"""
    if i >= len(durs) - 1:
        return 0.0
    return round(min(XFADE, 0.35 * durs[i], 0.35 * durs[i + 1]), 3)


def join_clips(clips, durs, dst, batch=12):
    """Scenes joined with soft changes (crossfade, slide ...). Each clip was made a little longer
    (overlap) so every scene still starts exactly at its time and the voice stays in sync.
    Done in groups of `batch` so long videos stay light; groups meet with a plain cut."""
    dst = Path(dst)
    parts = []
    for b in range(0, len(clips), batch):
        idx = list(range(b, min(b + batch, len(clips))))
        part = dst.with_name(f"join{b:04d}.mp4")
        length = sum(durs[i] for i in idx)
        if len(idx) == 1:
            run(["ffmpeg", "-y", "-v", "error", "-i", clips[idx[0]], "-t", f"{length:.3f}", "-an",
                 "-c:v", "libx264", "-preset", "ultrafast", "-crf", "17", "-pix_fmt", "yuv420p", part])
            parts.append(part)
            continue
        inputs, fc = [], []
        for k, i in enumerate(idx):
            inputs += ["-i", clips[i]]
            fc.append(f"[{k}:v]settb=AVTB,setpts=PTS-STARTPTS,fps={FPS},format=yuv420p[s{k}]")
        last, t = "s0", 0.0
        for k in range(1, len(idx)):
            t += durs[idx[k - 1]]
            x = max(0.05, overlap(durs, idx[k - 1]))
            name = f"x{k}"
            # the change starts where scene k begins, so every scene keeps its own start time
            fc.append(f"[{last}][s{k}]xfade=transition={random.choice(TRANSITIONS)}:duration={x:.3f}"
                      f":offset={t:.3f}[{name}]")
            last = name
        run(["ffmpeg", "-y", "-v", "error", *inputs, "-filter_complex", ";".join(fc), "-map", f"[{last}]",
             "-t", f"{length:.3f}", "-an", "-r", str(FPS), "-c:v", "libx264", "-preset", "ultrafast",
             "-crf", "17", "-pix_fmt", "yuv420p", part])
        parts.append(part)
    if len(parts) == 1:
        Path(parts[0]).replace(dst)
    else:
        concat_files(parts, dst, list_name="jlist.txt")


def concat_files(files, dst, copy=True, list_name="list.txt"):
    lst = Path(dst).with_name(list_name)
    lst.write_text("".join(f"file '{Path(f).resolve()}'\n" for f in files))
    run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", lst,
         *(["-c", "copy"] if copy else []), dst])


def captions_from_words(words, offset, max_words):
    caps, cur = [], []
    for i, (st, en, w) in enumerate(words):
        cur.append((st, en, w))
        nxt = words[i + 1][0] if i + 1 < len(words) else en
        if len(cur) >= max_words or re.search(r"[।॥!?,\.]$", w) or nxt - en >= 0.25:
            caps.append((offset + cur[0][0], offset + cur[-1][1], " ".join(x[2] for x in cur)))
            cur = []
    if cur:
        caps.append((offset + cur[0][0], offset + cur[-1][1], " ".join(x[2] for x in cur)))
    return caps


def captions_even(text, start, end, max_words):
    words = text.split()
    if not words:
        return []
    chunks = [words[i:i + max_words] for i in range(0, len(words), max_words)]
    total = sum(len(c) for c in chunks)
    caps, t = [], start
    for c in chunks:
        d = (end - start) * len(c) / total
        caps.append((t, t + d, " ".join(c)))
        t += d
    return caps


def transcribe_recording(path: Path):
    """Gemini: speech segments with start/end seconds."""
    progress("Reading your recording")
    f = T.gemini_upload(path, "audio/mpeg")
    try:
        prompt = (
            "Transcribe this Hindi speech recording into segments of one sentence or phrase each "
            "(2 to 8 seconds). Write the words exactly as spoken in Devanagari. Return only JSON: "
            '[{"start": seconds, "end": seconds, "text": "..."}] covering the whole recording in order.'
        )
        segs = parse_json(T.gemini_generate(
            [{"file_data": {"mime_type": "audio/mpeg", "file_uri": f["uri"]}}, {"text": prompt}], "[rec]"))
    finally:
        T.gemini_delete(f["name"])
    out = []
    for s in segs:
        try:
            a, b, t = float(s["start"]), float(s["end"]), str(s["text"]).strip()
        except (KeyError, TypeError, ValueError):
            continue
        if t and b > a:
            out.append((a, b, t))
    if not out:
        raise RuntimeError("No speech found in the recording")
    return sorted(out)


# --------------------------------------------------------------- visuals --
_cache, _used = {}, set()


def pixabay_videos(q, vertical):
    if not PIXABAY_KEY:
        return []
    key = ("pv", q)
    if key not in _cache:
        r = requests.get("https://pixabay.com/api/videos/", params={
            "key": PIXABAY_KEY, "q": q[:100], "safesearch": "true", "per_page": 20}, timeout=30)
        _cache[key] = r.json().get("hits", []) if r.ok else []
    return _cache[key]  # Pixabay's own best-match order (the picture is cropped to fit)


def pixabay_images(q, vertical):
    if not PIXABAY_KEY:
        return []
    key = ("pi", q, vertical)
    if key not in _cache:
        r = requests.get("https://pixabay.com/api/", params={
            "key": PIXABAY_KEY, "q": q[:100], "image_type": "photo", "safesearch": "true",
            "orientation": "vertical" if vertical else "horizontal", "per_page": 20}, timeout=30)
        _cache[key] = r.json().get("hits", []) if r.ok else []
    return _cache[key]


def unsplash_images(q, vertical):
    """Unsplash photos in the same shape as Pixabay's (so the rest of the code needs no change)."""
    if not UNSPLASH_KEY:
        return []
    try:
        h = {"Authorization": f"Client-ID {UNSPLASH_KEY}", "Accept-Version": "v1"}
        r = requests.get("https://api.unsplash.com/search/photos", headers=h, timeout=20, params={
            "query": q, "per_page": 3, "content_filter": "high",
            "orientation": "portrait" if vertical else "landscape"})
        if not r.ok:
            log("unsplash", r.status_code)
            return []
        out = []
        for p in r.json().get("results", []):
            u = p.get("urls") or {}
            tags = " ".join([p.get("alt_description") or "", p.get("description") or "",
                             *[t.get("title", "") for t in p.get("tags") or [] if isinstance(t, dict)]])
            out.append({"id": p["id"], "tags": tags, "webformatURL": u.get("small"),
                        "largeImageURL": (u.get("raw") + "&w=1920&q=85") if u.get("raw") else u.get("regular"),
                        "_dl": (p.get("links") or {}).get("download_location")})
        return out
    except Exception as e:  # noqa: BLE001
        log("unsplash failed", e)
        return []


def pexels_videos(q, vertical):
    if not PEXELS_KEY:
        return []
    key = ("xv", q)
    if key not in _cache:
        r = requests.get("https://api.pexels.com/videos/search", headers={"Authorization": PEXELS_KEY},
                         params={"query": q, "per_page": 15,
                                 "orientation": "portrait" if vertical else "landscape"}, timeout=30)
        _cache[key] = r.json().get("videos", []) if r.ok else []
    return _cache[key]


def pick_stock_video(queries, vertical, quality, dest):
    want = "large" if quality >= 1080 else "medium"
    for q in queries:
        for h in pixabay_videos(q, vertical)[:8]:
            vid = f"pv{h['id']}"
            if vid in _used:
                continue
            v = h["videos"].get(want) or h["videos"].get("medium") or h["videos"].get("small")
            if not v or not v.get("url"):
                continue
            try:
                download(v["url"], dest)
                _used.add(vid)
                _src[str(dest)] = {"type": "url", "url": v["url"], "thumb": hit_thumb("video", h)}
                return "video"
            except Exception as e:  # noqa: BLE001
                log("pixabay video dl failed", e)
        for h in pexels_videos(q, vertical)[:6]:
            vid = f"xv{h['id']}"
            if vid in _used:
                continue
            files = sorted(h.get("video_files", []), key=lambda f: abs((f.get("height") or 0) - quality))
            if not files:
                continue
            try:
                download(files[0]["link"], dest)
                _used.add(vid)
                _src[str(dest)] = {"type": "url", "url": files[0]["link"], "thumb": h.get("image")}
                return "video"
            except Exception as e:  # noqa: BLE001
                log("pexels dl failed", e)
    return None


def pick_stock_image(queries, vertical, dest):
    for q in queries:
        for h in pixabay_images(q, vertical)[:8]:
            iid = f"pi{h['id']}"
            if iid in _used:
                continue
            try:
                download(h.get("largeImageURL") or h["webformatURL"], dest)
                _used.add(iid)
                _src[str(dest)] = {"type": "url", "url": h.get("largeImageURL") or h["webformatURL"],
                                   "thumb": hit_thumb("image", h)}
                return "image"
            except Exception as e:  # noqa: BLE001
                log("pixabay image dl failed", e)
    return None


import threading

_poll_lock = threading.Lock()  # Pollinations allows few requests at a time: go one by one


def ai_image(prompt, W, H, dest):
    scale = 1024 / max(W, H)
    w, h = int(W * scale) // 8 * 8, int(H * scale) // 8 * 8
    full = f"{prompt}, photorealistic, cinematic light, high detail, no text, no watermark"
    params = {"width": w, "height": h, "model": "flux", "nologo": "true", "seed": random.randint(1, 10**6)}
    urls = []
    if POLLINATIONS_KEY:
        urls.append(("https://gen.pollinations.ai/image/" + quote(full),
                     {"Authorization": f"Bearer {POLLINATIONS_KEY}"}, 2))
    urls.append(("https://image.pollinations.ai/prompt/" + quote(full), {}, 16))
    with _poll_lock:
        for url, headers, gap in urls:
            for attempt in range(4):
                try:
                    r = requests.get(url, params=params, headers={**UA, **headers}, timeout=180)
                    if r.ok and r.headers.get("content-type", "").startswith("image") and len(r.content) > 5000:
                        dest.write_bytes(r.content)
                        _src[str(dest)] = {"type": "ai"}
                        time.sleep(gap)
                        return "image"
                    log(f"pollinations HTTP {r.status_code}")
                    if r.status_code in (401, 402, 403):
                        break  # key problem / no credit: try the next route
                except Exception as e:  # noqa: BLE001
                    log("pollinations failed", e)
                time.sleep(gap + 10 * (attempt + 1))
    return None


def get_visual(i, plan, job, W, H, work, pick=None):
    vertical = H > W
    base = work / f"m{i:04d}"
    use_ai_first = job["ai_images"] and i % 3 == 1
    if pick and not use_ai_first:
        try:
            got = download_candidate(pick, job["quality"], base)
            if got:
                return got
        except Exception as e:  # noqa: BLE001
            log(f"scene {i} pick download failed: {e}")
    # no good stock match: AI image made for this exact scene, stock only as a last resort
    order = ["ai", "video", "image"]
    for kind in order:
        try:
            if kind == "video":
                k = pick_stock_video(plan["q"], vertical, job["quality"], base.with_suffix(".mp4"))
                if k:
                    return k, base.with_suffix(".mp4")
            elif kind == "image":
                k = pick_stock_image(plan["q"], vertical, base.with_suffix(".jpg"))
                if k:
                    return k, base.with_suffix(".jpg")
            else:
                k = ai_image(plan["img"], W, H, base.with_suffix(".jpg"))
                if k:
                    return k, base.with_suffix(".jpg")
        except Exception as e:  # noqa: BLE001
            log(f"scene {i} {kind} failed: {e}")
    return "color", None


# ------------------------------------------------------------- rendering --
def get_logo(job, work):
    """The owner's logo (uploaded once in the app), if 'Add my logo' is on."""
    if not job.get("add_logo"):
        return None
    folder = job.get("user_id") or ""
    try:
        names = [f["name"] for f in storage_list("voice", folder) if f["name"].startswith("logo.")]
        if not names:
            log("logo: none uploaded")
            return None
        src = storage_download("voice", f"{folder}/{names[0]}" if folder else names[0], work / names[0])
        png = work / "logo_ready.png"
        run(["ffmpeg", "-y", "-v", "error", "-i", src, "-frames:v", "1", png])
        return png
    except Exception as e:  # noqa: BLE001
        log("logo skipped:", type(e).__name__)
        return None


LOGO_POSITIONS = ("top_right", "top_left", "bottom_right", "bottom_left", "center", "moving")


def logo_overlay(pos, W, bottom_gap=0.04):
    """overlay x:y for the logo. 'moving' floats slowly around the picture and bounces off the edges."""
    m = int(W * 0.04)
    pos = pos if pos in LOGO_POSITIONS else "top_right"
    if pos == "top_left":
        return f"overlay={m}:{m}"
    if pos == "bottom_left":
        return f"overlay={m}:H-h-{int(W * bottom_gap) + m}"
    if pos == "bottom_right":
        return f"overlay=W-w-{m}:H-h-{int(W * bottom_gap) + m}"
    if pos == "center":
        return "overlay=(W-w)/2:(H-h)/2"
    if pos == "moving":
        # x and y run back and forth at different speeds -> a slow, never-repeating float
        sx, sy = max(30, W // 18), max(24, W // 24)
        return (f"overlay=x='{m}+abs(mod(t*{sx},2*(W-w-{2 * m}))-(W-w-{2 * m}))'"
                f":y='{m}+abs(mod(t*{sy},2*(H-h-{2 * m}))-(H-h-{2 * m}))':eval=frame")
    return f"overlay=W-w-{m}:{m}"


def final_mix(silent, narration, music, subs, total, vertical, is_user, out, logo=None, W=None,
              logo_pos="top_right", photo_look=True):
    """Pictures + narration + soft music (+ burnt-in subtitles, + logo in the corner) -> the final mp4.
    photo_look=False for graphics scenes: their colours are already exact (no extra contrast / dark corners)."""
    # a light, even look: a little more contrast and colour, soft dark corners, a touch of sharpness
    look = ("eq=contrast=1.05:saturation=1.12:gamma=0.98,vignette=angle=0.45,unsharp=5:5:0.35:5:5:0"
            if photo_look else "null")
    vf = f"{look},ass={subs}" if subs else look
    logo_in, logo_fc = [], ""
    if logo and W:
        lw = int(W * (0.18 if vertical else 0.12)) // 2 * 2
        logo_in = ["-i", str(logo)]
        logo_fc = (f"[3:v]scale={lw}:-2,format=rgba,colorchannelmixer=aa=0.85[lg];"
                   f"[vs][lg]{logo_overlay(logo_pos, W)}[v];")
    crf = "23" if vertical else "26"
    # users' reels are kept small (about 5 MB for 60 s) to save Supabase download quota
    rate = ["-maxrate", "520k", "-bufsize", "1040k"] if is_user else []
    abr = "96k" if is_user else "128k"
    fade = max(0.0, total - 2.5)
    run(["ffmpeg", "-y", "-v", "error", "-i", silent, "-i", narration, "-stream_loop", "-1", "-i", music,
         *logo_in,
         "-filter_complex",
         (f"[0:v]{vf}[vs];{logo_fc}" if logo_fc else f"[0:v]{vf}[v];") +
         # the music goes down by itself while the voice speaks (and comes back in the pauses);
         # then the whole sound is made evenly loud, as social media apps expect
         f"[2:a]aresample=44100,aformat=channel_layouts=stereo,volume=0.22,"
         f"afade=t=in:d=1.5,afade=t=out:st={fade:.2f}:d=2.5[m0];"
         "[1:a]aresample=44100,aformat=channel_layouts=stereo,asplit=2[n][nk];"
         "[m0][nk]sidechaincompress=threshold=0.02:ratio=8:attack=20:release=400[m];"
         "[n][m]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
         "loudnorm=I=-14:TP=-1.5:LRA=11[a]",
         "-map", "[v]", "-map", "[a]", "-t", f"{total:.3f}",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", crf, *rate, "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", abr, "-movflags", "+faststart", out], timeout=5400)


def starts_of(durs):
    out, t = [], 0.0
    for d in durs:
        out.append(round(t, 3))
        t += d
    return out


def edit_dir(video_id):
    return f"edit/{video_id}"


def remove_edit_kit(video_id):
    d = edit_dir(video_id)
    try:
        names = [f"{d}/{f['name']}" for f in storage_list("videos", d) if f.get("id")]
        if names:
            storage_remove("videos", names)
    except Exception as e:  # noqa: BLE001
        log("edit kit not removed:", type(e).__name__)


def save_edit_kit(job, work, texts, starts, durs, visuals, plans, narration, music, subs, W, H, total):
    """Keep what is needed to re-make this video with other pictures: voice, music, subtitles,
    AI pictures, and for each scene where its picture came from (+ other stock choices)."""
    d = edit_dir(job["id"])
    nar = work / "edit_narration.m4a"
    run(["ffmpeg", "-y", "-v", "error", "-i", narration, "-ac", "1", "-c:a", "aac", "-b:a", "64k", nar])
    storage_upload("videos", f"{d}/narration.m4a", nar, "audio/mp4")
    mus = work / "edit_music.m4a"
    run(["ffmpeg", "-y", "-v", "error", "-i", music, "-t", f"{total + 1:.2f}", "-c:a", "aac", "-b:a", "64k", mus])
    storage_upload("videos", f"{d}/music.m4a", mus, "audio/mp4")
    if subs:
        storage_upload("videos", f"{d}/subs.ass", subs, "text/plain")
    scenes = []
    for i, (text, st, du, (kind, path)) in enumerate(zip(texts, starts, durs, visuals)):
        src = _src.get(str(path)) if path else None
        if kind == "color" or not path:
            src = {"type": "color"}
        elif not src or src.get("type") == "ai":
            # AI (or unknown) picture: keep the file itself
            sp = f"{d}/scene_{i:03d}{Path(path).suffix}"
            storage_upload("videos", sp, Path(path), "image/jpeg" if kind == "image" else "video/mp4")
            src = {"type": "storage", "path": sp, "ai": bool(src)}
        scenes.append({"text": text, "start": st, "dur": round(du, 3), "kind": kind, "src": src,
                       "img": plans[i].get("img", "") if i < len(plans) else "",
                       "alts": [a for a in _alts.get(i, []) if a["url"]][:6]})
    manifest = {"W": W, "H": H, "total": round(total, 3), "subs": bool(subs), "scenes": scenes}
    sb_update(scenes=manifest, editable=True)
    log(f"edit kit saved: {len(scenes)} scenes")
def render_clip(kind, src, dur, W, H, dst):
    # in-between clip: encoded again in the final mix, so the fastest setting (and a bit higher quality)
    common = ["-t", f"{dur:.3f}", "-an", "-r", str(FPS), "-c:v", "libx264", "-preset", "ultrafast",
              "-crf", "17", "-pix_fmt", "yuv420p", dst]
    if kind == "video":
        vf = f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1,fps={FPS}"
        run(["ffmpeg", "-y", "-v", "error", "-stream_loop", "-1", "-i", src, "-vf", vf, *common])
    elif kind == "image":
        frames = max(1, int(dur * FPS) + 1)
        bw, bh = int(W * 1.25) // 2 * 2, int(H * 1.25) // 2 * 2
        f = frames
        # a different, smooth camera move for every picture (eased so it starts and ends softly)
        e = f"(0.5-0.5*cos(PI*on/{f}))"
        moves = {
            "zoom_in": (f"1+0.14*{e}", "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"),
            "zoom_out": (f"1.14-0.14*{e}", "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"),
            "pan_right": ("1.12", f"(iw-iw/zoom)*{e}", "ih/2-(ih/zoom/2)"),
            "pan_left": ("1.12", f"(iw-iw/zoom)*(1-{e})", "ih/2-(ih/zoom/2)"),
            "pan_up": ("1.12", "iw/2-(iw/zoom/2)", f"(ih-ih/zoom)*(1-{e})"),
            "zoom_in_corner": (f"1+0.18*{e}", f"(iw-iw/zoom)*0.3*{e}", f"(ih-ih/zoom)*0.3*{e}"),
        }
        z, x, y = moves[random.choice(list(moves))]
        vf = (f"scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},"
              f"zoompan=z='{z}':x='{x}':y='{y}'"
              f":d={frames}:s={W}x{H}:fps={FPS},setsar=1")
        run(["ffmpeg", "-y", "-v", "error", "-loop", "1", "-framerate", "1", "-t", "1", "-i", src,
             "-vf", vf, *common])
    else:
        run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"color=c=0x1d2b3a:s={W}x{H}:r={FPS}",
             "-vf", "setsar=1", *common])


def make_music(total, work: Path, non_commercial: bool):
    """Freesound CC0 music (admin only: its API is free for own, non-commercial use) or a generated drone."""
    if non_commercial and FREESOUND_KEY:
        try:
            r = requests.get("https://freesound.org/apiv2/search/text/", params={
                "query": random.choice(["calm ambient music", "meditation music", "soft piano ambient",
                                        "peaceful background music"]),
                "filter": 'license:"Creative Commons 0" duration:[60 TO 900]',
                "fields": "id,name,previews,license", "page_size": 15, "token": FREESOUND_KEY,
            }, timeout=30)
            res = r.json().get("results", []) if r.ok else []
            # avoid tracks with singing / speech, they clash with the narration
            res = [x for x in res if not re.search(r"vocal|voice|sing|choir|speech|talk|chant",
                                                   x.get("name", ""), re.I)]
            if res:
                pick = random.choice(res[:10])
                dst = download(pick["previews"]["preview-hq-mp3"], work / "music_src.mp3")
                log("music: freesound", pick["id"])
                return dst
        except Exception as e:  # noqa: BLE001
            log("freesound failed, using generated music:", e)
    # generated tanpura-like drone (Sa - Pa - Sa'), slowly breathing
    dst = work / "music_src.wav"
    d = f"{total + 2:.1f}"
    freqs = [(130.81, 0.5), (196.0, 0.32), (261.63, 0.25), (392.0, 0.08), (523.25, 0.05)]
    inputs, labels = [], []
    for i, (f, v) in enumerate(freqs):
        inputs += ["-f", "lavfi", "-i", f"sine=f={f}:d={d}:sample_rate=44100"]
        labels.append(f"[{i}]volume={v},vibrato=f=4.5:d=0.02[s{i}]")
    mix = ";".join(labels) + ";" + "".join(f"[s{i}]" for i in range(len(freqs))) + (
        f"amix=inputs={len(freqs)}:normalize=0,tremolo=f=0.2:d=0.35,lowpass=f=1800,"
        "aecho=0.8:0.6:300|600:0.3|0.2,afade=t=in:d=3")
    run(["ffmpeg", "-y", "-v", "error", *inputs, "-filter_complex", mix, "-ac", "2", dst])
    log("music: generated drone")
    return dst


def ass_time(t):
    t = max(0.0, t)
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


# Caption looks: (base colour, highlight colour, size factor, outline factor, box?, bottom margin)
# Colours are ASS &HAABBGGRR.
CAPTION_STYLES = {
    "classic": ("&H00FFFFFF", "&H0000D7FF", 1.00, 0.08, False, 0.22),
    "box": ("&H00FFFFFF", "&H0000D7FF", 1.00, 0.25, True, 0.22),
    "bold": ("&H0000D7FF", "&H00FFFFFF", 1.22, 0.13, False, 0.30),
    "minimal": ("&H00FFFFFF", "&H0080E0A0", 0.85, 0.04, False, 0.12),
}


def esc_ass(t):
    return t.replace("\n", " ").replace("{", "(").replace("}", ")").replace("\\", "/")


def write_ass(caps, W, H, path: Path, style="classic", highlight=False, font=FONT, end_text=None, total=None):
    vertical = H > W
    base, hl, size_f, out_f, box, mv_f = CAPTION_STYLES.get(style, CAPTION_STYLES["classic"])
    fs = int(H * (0.042 if vertical else 0.055) * size_f)
    mv = int(H * (mv_f if vertical else min(mv_f, 0.08)))
    out = int(max(2, fs * out_f))
    # karaoke (\k): words start in SecondaryColour (base) and turn PrimaryColour (highlight) when spoken
    primary, secondary = (hl, base) if highlight else (base, base)
    border, outline_col, shadow = (3, "&H78000000", 0) if box else (1, "&H00000000", 1 if style != "minimal" else 0)
    efs = int(H * (0.05 if vertical else 0.06))
    lines = [
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {W}", f"PlayResY: {H}", "WrapStyle: 0", "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Default,{font},{fs},{primary},{secondary},{outline_col},&H80000000,-1,0,0,0,100,100,0,0,"
        f"{border},{out},{shadow},2,{int(W * 0.06)},{int(W * 0.06)},{mv},1",
        f"Style: End,{font},{efs},&H00FFFFFF,&H00FFFFFF,&H78000000,&H80000000,-1,0,0,0,100,100,0,0,"
        f"3,{int(efs * 0.35)},0,5,{int(W * 0.08)},{int(W * 0.08)},0,1",
        "", "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    caps = sorted(caps)
    # close tiny gaps so captions don't flicker between phrases
    caps = [(st, (caps[i + 1][0] if i + 1 < len(caps) and 0 < caps[i + 1][0] - en < 0.6 else en), t)
            for i, (st, en, t) in enumerate(caps)]
    for st, en, text in caps:
        en = max(en, st + 0.4)
        text = esc_ass(text)
        if highlight:
            words = text.split()
            weights = [max(1, len(w)) for w in words]
            span = max(0.1, en - st) * 100 * 0.92  # finish slightly before the line ends
            ks = [max(1, int(span * w / sum(weights))) for w in weights]
            text = " ".join(f"{{\\k{k}}}{w}" for k, w in zip(ks, words))
        lines.append(f"Dialogue: 0,{ass_time(st)},{ass_time(en)},Default,,0,0,0,,{text}")
    if end_text and total:
        st = max(0.0, total - 3.0)
        lines.append(f"Dialogue: 1,{ass_time(st)},{ass_time(total)},End,,0,0,0,,{{\\fad(300,0)}}{esc_ass(end_text)}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")



def ass_colour(hex_rgb, alpha="00"):
    """#RRGGBB -> ASS &HAABBGGRR."""
    h = hex_rgb.lstrip("#")
    return f"&H{alpha}{h[4:6]}{h[2:4]}{h[0:2]}".upper()


def word_groups(words, offset, max_words):
    """Like captions_from_words, but keeps each word's own time: [[(start, end, word)], ...]."""
    groups, cur = [], []
    for i, (st, en, w) in enumerate(words):
        cur.append((offset + st, offset + en, w))
        nxt = words[i + 1][0] if i + 1 < len(words) else en
        if len(cur) >= max_words or re.search(r"[।॥!?,\.]$", w) or nxt - en >= 0.25:
            groups.append(cur)
            cur = []
    if cur:
        groups.append(cur)
    return groups


def write_ass_wordbox(groups, W, H, path: Path, text="#FFFFFF", box="#F08A24", active="#FFFFFF",
                      outline=True, font=FONT, bottom=0.14):
    """New caption look: the line stays on screen and a coloured box sits behind the word being spoken.
    Layer 0 = the whole line; layer 1 = the same line with only the spoken word (and its box) visible,
    so both layers line up exactly."""
    vertical = H > W
    fs = int(H * (0.040 if vertical else 0.052))
    mv = int(H * (bottom if vertical else 0.07))
    pad = max(4, int(fs * 0.16))
    tc, bc, ac = ass_colour(text), ass_colour(box), ass_colour(active)
    ol = max(2, int(fs * 0.07)) if outline else 0
    lines = [
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {W}", f"PlayResY: {H}", "WrapStyle: 0", "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Line,{font},{fs},{tc},{tc},&H00000000,&H80000000,-1,0,0,0,100,100,0,0,"
        f"1,{ol},0,2,{int(W * 0.08)},{int(W * 0.08)},{mv},1",
        f"Style: Box,{font},{fs},{ac},{ac},{bc},&HFF000000,-1,0,0,0,100,100,0,0,"
        f"3,{pad},0,2,{int(W * 0.08)},{int(W * 0.08)},{mv},1",
        "", "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    hide, show = "{\\1a&HFF&\\3a&HFF&}", "{\\1a&H00&\\3a&H00&}"
    for gi, g in enumerate(groups):
        g_end = g[-1][1]
        nxt = groups[gi + 1][0][0] if gi + 1 < len(groups) else None
        if nxt is not None and 0 < nxt - g_end < 0.6:
            g_end = nxt                      # no flicker between lines
        g_end = max(g_end, g[0][0] + 0.4)
        ws = [esc_ass(w) for _, _, w in g]
        lines.append(f"Dialogue: 0,{ass_time(g[0][0])},{ass_time(g_end)},Line,,0,0,0,,{' '.join(ws)}")
        for k, (st, en, _w) in enumerate(g):
            e = g[k + 1][0] if k + 1 < len(g) else g_end
            txt = " ".join((show if j == k else hide) + w for j, w in enumerate(ws))
            lines.append(f"Dialogue: 1,{ass_time(st)},{ass_time(max(e, st + 0.08))},Box,,0,0,0,,{txt}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")

# ------------------------------------------------------ video -> reel(s) --
# job["clip"] = {"source": link or upload://recordings/<path>, "mode": "best"|"part", "count": 1-5,
#                "start": s, "end": s, "layout": "blur"|"crop", "captions": bool}
CLIP_PROMPT = """You are an expert short-video editor. This media is about {mins} minutes long.
Pick the {n} best moments to post as separate short vertical reels.

Each moment must:
- be one complete, self-contained idea that is interesting on its own (a strong point, story, tip or punch line);
- be {lo} to {hi} seconds long;
- start at the beginning of a sentence and end at the end of a sentence;
- not overlap with another moment.

Return ONLY a JSON array, best moment first, like:
[{{"start": "MM:SS", "end": "MM:SS", "title": "short catchy title in Hindi (Devanagari)"}}]"""


def _ts(v):
    if isinstance(v, (int, float)):
        return float(v)
    parts = [float(x) for x in str(v).strip().replace(",", ".").split(":")]
    t = 0.0
    for x in parts:
        t = t * 60 + x
    return t


def clip_fetch(src, work: Path, height, start=None, end=None):
    """The source video: a link (yt-dlp, only start..end if given) or the user's uploaded file."""
    if T.is_upload(src):
        dest = work / ("src" + (Path(src).suffix or ".mp4"))
        T.storage_get(src, dest)
        return dest
    cmd = T.ytdlp_base(src) + ["-o", str(work / "src.%(ext)s"),
                               "-f", (f"bv*[height<={height}][ext=mp4]+ba[ext=m4a]/bv*[height<={height}]+ba/"
                                      f"b[height<={height}]/b"),
                               "--merge-output-format", "mp4"]
    if start is not None or end is not None:
        cmd += ["--download-sections", f"*{float(start or 0):.2f}-{f'{float(end):.2f}' if end else 'inf'}",
                "--force-keyframes-at-cuts"]
    T.run(cmd + [src], timeout=3000)
    got = [f for f in work.glob("src.*") if f.suffix in (".mp4", ".mkv", ".webm", ".mov")]
    if not got:
        raise RuntimeError("The video could not be downloaded")
    return got[0]


def _audio_part(src, work: Path, name, start=0.0, dur=None):
    mp3 = work / f"{name}.mp3"
    run(["ffmpeg", "-y", "-v", "error", "-ss", f"{start:.2f}", "-i", src,
         *(["-t", f"{dur:.2f}"] if dur else []), "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k", mp3])
    return mp3


def _ask_audio(mp3: Path, prompt, label):
    f = T.gemini_upload(mp3, "audio/mpeg")
    try:
        return T.gemini_generate([{"file_data": {"mime_type": "audio/mpeg", "file_uri": f["uri"]}},
                                  {"text": prompt}], label, hedge=60)
    finally:
        T.gemini_delete(f["name"])


def find_moments(src, work: Path, total, n, lo, hi):
    progress("Finding the best moments", 25)
    mp3 = _audio_part(src, work, "all")
    raw = _ask_audio(mp3, CLIP_PROMPT.format(mins=max(1, round(total / 60)), n=n, lo=lo, hi=hi), "[moments]")
    items = parse_json(raw)
    if isinstance(items, dict):
        items = items.get("moments") or items.get("clips") or []
    out = []
    for it in items:
        try:
            a, b = _ts(it["start"]), _ts(it["end"])
        except Exception:  # noqa: BLE001
            continue
        a = max(0.0, min(a, total - 3))
        b = min(total, b, a + hi + 5)
        if b - a < 8 or any(a < y and b > x for x, y, _ in out):
            continue
        out.append((a, b, str(it.get("title") or "").strip()[:120]))
        if len(out) >= n:
            break
    if not out:
        raise RuntimeError("Gemini did not find good moments in this video")
    log(f"moments: {[(round(a), round(b)) for a, b, _ in out]}")
    return out


def clip_captions(src, work: Path, i, a, dur):
    mp3 = _audio_part(src, work, f"c{i}", a, dur)
    prompt = T.SRT_PROMPT.replace("{music_rule}", "5. Ignore background music.")
    cues = T.parse_cues(_ask_audio(mp3, prompt, f"[captions {i + 1}]"), 0)
    caps = []
    for st, en, words in cues:
        if st >= dur:
            continue
        ws = words.split()
        # long cues -> shorter lines of up to 5 words
        step = max(1, -(-len(ws) // 5))
        k = -(-len(ws) // step)
        for j in range(step):
            part = ws[j * k:(j + 1) * k]
            if part:
                t0 = st + (en - st) * j / step
                caps.append((t0, min(dur, st + (en - st) * (j + 1) / step), " ".join(part)))
    return caps


def render_reel(src, a, dur, W, H, layout, subs, logo, out: Path, is_user, logo_pos="top_right"):
    core = (f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H}" if layout == "crop" else
            f"split[a][b];[a]scale={W // 4}:{H // 4}:force_original_aspect_ratio=increase,crop={W // 4}:{H // 4},"
            f"boxblur=10:2,scale={W}:{H}[bg];[b]scale={W}:{H}:force_original_aspect_ratio=decrease[fg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2")
    fc = f"[0:v]{core},fps={FPS},format=yuv420p[v0];"
    last = "v0"
    if subs:
        fc += f"[{last}]ass={subs}[v1];"
        last = "v1"
    inputs = ["-ss", f"{a:.2f}", "-t", f"{dur:.2f}", "-i", str(src)]
    if logo:
        lw = int(W * 0.18)
        inputs += ["-i", str(logo)]
        fc += (f"[1:v]scale={lw}:-2,format=rgba,colorchannelmixer=aa=0.85[lg];"
               f"[{last}][lg]{logo_overlay(logo_pos, W)}[v2];")
        last = "v2"
    run(["ffmpeg", "-y", "-v", "error", *inputs, "-filter_complex", fc.rstrip(";"),
         "-map", f"[{last}]", "-map", "0:a:0?", "-c:v", "libx264", "-preset", "veryfast",
         "-crf", "26" if is_user else "22", "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
         "-movflags", "+faststart", out], timeout=3600)


def sb_insert_video(row):
    r = requests.post(f"{SUPABASE_URL}/rest/v1/videos",
                      headers=sb_headers({"Content-Type": "application/json", "Prefer": "return=minimal"}),
                      data=json.dumps(row), timeout=30)
    r.raise_for_status()


def clip_main(job):
    c = job.get("clip") or {}
    src_url = c.get("source") or ""
    T.mask(src_url)
    is_user = bool(job.get("user_id"))
    q = int(job["quality"])
    W, H = (1080, 1920) if q >= 1080 else (720, 1280)
    mode = "best" if c.get("mode") == "best" else "part"
    n = 1 if is_user else max(1, min(5, int(c.get("count") or 1)))
    hi = 60 if is_user else max(20, min(90, int(c.get("max_len") or 60)))
    log(f"Clip {VIDEO_ID}: mode={mode} count={n} layout={c.get('layout')} captions={c.get('captions')}")
    with tempfile.TemporaryDirectory() as td:
        work = Path(td)
        progress("Getting the video", 8)
        if mode == "part":
            a0 = float(c.get("start") or 0)
            b0 = c.get("end")
            b0 = float(b0) if b0 not in (None, "") else None
            if b0 is None:
                b0 = a0 + hi
            src = clip_fetch(src_url, work, 1080 if q >= 1080 else 720,
                             None if T.is_upload(src_url) else a0, None if T.is_upload(src_url) else b0)
            total = media_duration(src)
            if T.is_upload(src_url):
                moments = [(min(a0, max(0, total - 1)), min(total, b0), "")]
            else:
                moments = [(0.0, total, "")]  # yt-dlp already cut start..end
            a, b, _ = moments[0]
            if b - a > hi + 1:
                moments = [(a, a + hi, "")]
        else:
            src = clip_fetch(src_url, work, 1080 if q >= 1080 else 720)
            total = media_duration(src)
            if total > (30 if is_user else 120) * 60:
                raise RuntimeError(f"The video is {total / 60:.0f} minutes long; up to "
                                   f"{30 if is_user else 120} minutes is allowed for 'best moments'")
            if total < 25:
                raise RuntimeError("The video is too short to find moments in it")
            moments = find_moments(src, work, total, n, min(20, hi), hi)

        logo = get_logo(job, work)
        style = job.get("caption_style") or "classic"
        done = 0
        for i, (a, b, title) in enumerate(moments):
            dur = max(1.0, b - a)
            base_pct = 35 + int(55 * i / len(moments))
            subs = None
            if c.get("captions"):
                progress(f"Captions for reel {i + 1} of {len(moments)}", base_pct)
                try:
                    caps = clip_captions(src, work, i, a, dur)
                    if caps:
                        subs = work / f"s{i}.ass"
                        write_ass(caps, W, H, subs, style=style, highlight=bool(job.get("highlight")),
                                  end_text=(job.get("end_text") or "").strip() or None, total=dur)
                except Exception as e:  # noqa: BLE001
                    log("captions skipped:", type(e).__name__, str(e)[:200])
            elif (job.get("end_text") or "").strip():
                subs = work / f"s{i}.ass"
                write_ass([], W, H, subs, end_text=job["end_text"].strip(), total=dur)
            progress(f"Making reel {i + 1} of {len(moments)}", base_pct + 5)
            out = work / f"reel{i}.mp4"
            render_reel(src, a, dur, W, H, c.get("layout") or "blur", subs, logo, out, is_user,
                        job.get("logo_pos") or "top_right")
            size = out.stat().st_size
            vid = VIDEO_ID if i == 0 else str(uuid.uuid4())
            save_thumb(out, dur, vid)
            if size <= SUPABASE_MAX:
                path = f"{vid}.mp4"
                storage_upload("videos", path, out, "video/mp4")
                storage, video_path = "supabase", path
            else:
                storage, video_path = "github", gh_release_upload(out, title or job.get("title"))
            name = title or job.get("title") or "Reel from a video"
            if len(moments) > 1:
                name = f"{name} ({i + 1}/{len(moments)})" if not title else title
            fields = dict(status="done", progress=None, progress_pct=100, error=None, storage=storage,
                          video_path=video_path, size_bytes=size, duration_sec=round(dur, 1), title=name[:300])
            if i == 0:
                sb_update(**fields)
            else:
                sb_insert_video({"id": vid, "user_id": job.get("user_id"), "format": "reel", "quality": q,
                                 "voice": "clip", "subtitles": bool(c.get("captions")), "clip": c,
                                 "caption_style": style, "script": "", **fields})
            done += 1
        if T.is_upload(src_url):
            T.storage_delete(src_url)
    log("DONE", done)
    _notify("Reels ready" if done > 1 else "Reel ready",
            f"{done} reels are ready." if done > 1 else (job.get("title") or "Your reel is ready.")[:120])


# ------------------------------------------------------------------ main --
def remake(job):
    """Re-make a finished video with some scenes changed. Voice, music and subtitles stay the same.
    On any problem the old video stays as it is (status goes back to 'done' with a note)."""
    man = job.get("scenes") or {}
    changes = job.get("scene_changes") or {}
    scenes = man.get("scenes") or []
    if not scenes:
        raise RuntimeError("This video cannot be edited (no scene data)")
    W, H, total = int(man["W"]), int(man["H"]), float(man["total"])
    vertical = H > W
    is_user = bool(job.get("user_id"))
    d = edit_dir(job["id"])
    log(f"Re-make {VIDEO_ID}: {len(changes)} of {len(scenes)} scenes changed")
    with tempfile.TemporaryDirectory() as td:
        work = Path(td)
        progress("Getting the voice and music", 10)
        narration = storage_download("videos", f"{d}/narration.m4a", work / "narration.m4a")
        music = storage_download("videos", f"{d}/music.m4a", work / "music.m4a")
        subs = storage_download("videos", f"{d}/subs.ass", work / "subs.ass") if man.get("subs") else None

        def visual(i):
            sc = scenes[i]
            ch = changes.get(str(i))
            base = work / f"m{i:04d}"
            try:
                if ch and ch.get("type") == "alt":
                    a = next((x for x in sc.get("alts", []) if x["id"] == ch.get("alt_id")), None)
                    if not a:
                        raise RuntimeError("choice not found")
                    url = a.get("url_hd") if int(job["quality"]) >= 1080 and a.get("url_hd") else a["url"]
                    dest = base.with_suffix(".mp4" if a["kind"] == "video" else ".jpg")
                    download(url, dest)
                    return a["kind"], dest, {"type": "url", "url": url, "thumb": a.get("thumb")}
                if ch and ch.get("type") == "ai":
                    prompt = (ch.get("prompt") or "").strip()
                    if prompt and re.search(r"[^\x00-\x7f]", prompt):
                        # Hindi wish -> short English picture description
                        prompt = T.gemini_generate([{"text": "Turn this into a short English description "
                                                     "of a photo (one line, no quotes): " + prompt}],
                                                   "[img]", models=T.FAST_TEXT_MODELS, timeout=40).strip()
                    prompt = prompt or sc.get("img") or sc["text"]
                    dest = base.with_suffix(".jpg")
                    if ai_image(prompt, W, H, dest):
                        sp = f"{d}/scene_{i:03d}.jpg"
                        storage_upload("videos", sp, dest, "image/jpeg")
                        return "image", dest, {"type": "storage", "path": sp, "ai": True}
                    raise RuntimeError("AI picture could not be made")
                if ch and ch.get("type") == "upload":
                    path = ch["path"]
                    ext = Path(path).suffix.lower()
                    kind = "image" if ext in (".jpg", ".jpeg", ".png", ".webp", ".heic") else "video"
                    raw = storage_download("recordings", path, base.with_suffix(ext or ".bin"))
                    if kind == "image" and ext not in (".jpg", ".jpeg"):
                        jpg = base.with_suffix(".jpg")
                        run(["ffmpeg", "-y", "-v", "error", "-i", raw, jpg])
                        raw = jpg
                    sp = f"{d}/scene_{i:03d}{Path(raw).suffix}"
                    storage_upload("videos", sp, Path(raw), "image/jpeg" if kind == "image" else "video/mp4")
                    storage_remove("recordings", [path])
                    return kind, Path(raw), {"type": "storage", "path": sp}
                # unchanged scene: the same picture as before
                src = sc.get("src") or {"type": "color"}
                if src["type"] == "url":
                    dest = base.with_suffix(".mp4" if sc["kind"] == "video" else ".jpg")
                    download(src["url"], dest)
                    return sc["kind"], dest, src
                if src["type"] == "storage":
                    dest = storage_download("videos", src["path"], base.with_suffix(Path(src["path"]).suffix))
                    return sc["kind"], dest, src
            except Exception as e:  # noqa: BLE001
                log(f"scene {i}: {type(e).__name__} {str(e)[:150]}")
                if ch:
                    raise RuntimeError(f"Scene {i + 1} could not be changed ({str(e)[:80]})") from e
            return "color", None, {"type": "color"}

        progress("Getting the pictures", 25)
        with ThreadPoolExecutor(max_workers=4) as ex:
            got = list(ex.map(visual, range(len(scenes))))

        progress("Joining the video", 50)
        clips = [work / f"c{i:04d}.mp4" for i in range(len(scenes))]

        sdurs = [sc["dur"] for sc in scenes]

        def mk(i):
            kind, src, _ = got[i]
            d = sdurs[i] + overlap(sdurs, i)
            try:
                render_clip(kind, src, d, W, H, clips[i])
            except Exception as e:  # noqa: BLE001
                log(f"clip {i} failed ({e}); plain background")
                render_clip("color", None, d, W, H, clips[i])

        with ThreadPoolExecutor(max_workers=os.cpu_count() or 2) as ex:
            list(ex.map(mk, range(len(clips))))
        silent = work / "silent.mp4"
        join_clips(clips, sdurs, silent)

        progress("Making the final video", 85)
        out = work / "final.mp4"
        final_mix(silent, narration, music, subs, total, vertical, is_user, out, logo=get_logo(job, work), W=W,
                  logo_pos=job.get("logo_pos") or "top_right")
        size = out.stat().st_size
        progress("Saving the video", 96)
        save_thumb(out, sum(sc["dur"] for sc in scenes))
        if size <= SUPABASE_MAX:
            path = f"{VIDEO_ID}.mp4"
            storage_upload("videos", path, out, "video/mp4")
            storage, video_path = "supabase", path
        else:
            storage, video_path = "github", gh_release_upload(out, job.get("title"))
        if job.get("storage") == "github" and job.get("video_path") and job["video_path"] != video_path:
            gh_release_delete_by_url(job["video_path"])
        for i, (kind, _p, src) in enumerate(got):
            scenes[i]["kind"], scenes[i]["src"] = kind, src
        man["scenes"] = scenes
        sb_update(status="done", progress=None, progress_pct=100, error=None, storage=storage,
                  video_path=video_path, size_bytes=size, scenes=man, scene_changes=None, remake=False)
        log("RE-MADE", storage)
        _notify("Video re-made", (job.get("title") or "Your edited video is ready.")[:120])


def main():
    import heartbeat
    heartbeat.start("videos", {"id": f"eq.{VIDEO_ID}", "status": "in.(pending,processing)"})
    job = sb_get("videos", VIDEO_ID)
    if job.get("remake"):
        _owner["user_id"] = job.get("user_id")
        sb_update(status="processing", error=None, progress="Starting the re-make", progress_pct=2)
        try:
            remake(job)
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            log("RE-MAKE FAILED:", msg[-400:])
            # keep the old video: back to 'done' with a note (no refund trigger, nothing lost)
            sb_update(status="done", progress=None, progress_pct=None, remake=False,
                      error="Re-make failed, the old video is kept: " + msg[-200:])
            _notify("Re-make failed", "The old video is kept. Open the app to try again.")
        return
    if job.get("clip"):
        _owner["user_id"] = job.get("user_id")
        sb_update(status="processing", error=None, progress="Starting", progress_pct=2)
        return clip_main(job)
    log(f"Video {VIDEO_ID}: format={job['format']} quality={job['quality']} voice={job['voice']} "
        f"ai_images={job['ai_images']} subtitles={job['subtitles']} non_commercial={job['non_commercial']}")
    _owner["user_id"] = job.get("user_id")
    sb_update(status="processing", error=None, progress="Starting", progress_pct=2)
    cleanup_expired()
    is_user = bool(job.get("user_id"))

    q = int(job["quality"])
    if job["format"] == "reel":
        W, H = (1080, 1920) if q >= 1080 else (720, 1280)
    else:
        W, H = (1920, 1080) if q >= 1080 else (1280, 720)
    vertical = H > W
    cap_words = 4 if vertical else 7       # words per subtitle line

    with tempfile.TemporaryDirectory() as td:
        work = Path(td)
        captions, scene_durs, narration = [], [], work / "narration.wav"

        if job["voice"] == "own_recording":
            rec = storage_download("recordings", job["recording_path"], work / "rec_src")
            mp3 = work / "rec.mp3"
            run(["ffmpeg", "-y", "-v", "error", "-i", rec, "-vn", "-ac", "1", "-ar", "24000", "-b:a", "64k", mp3])
            to_wav(mp3, narration)
            total = media_duration(narration)
            if is_user and total > USER_MAX_SECONDS:
                raise RuntimeError(f"The recording is {total:.0f} seconds long; only up to 60 seconds is allowed")
            segs = transcribe_recording(mp3)
            # group segments into scenes of ~5 s (reel) / ~10 s (long)
            target = 5.0 if vertical else 10.0
            groups, cur = [], []
            for s in segs:
                cur.append(s)
                if cur[-1][1] - cur[0][0] >= target:
                    groups.append(cur)
                    cur = []
            if cur:
                groups.append(cur)
            texts = [" ".join(s[2] for s in g) for g in groups]
            starts = [0.0] + [g[0][0] for g in groups[1:]]
            ends = starts[1:] + [total]
            scene_durs = [max(0.8, e - s) for s, e in zip(starts, ends)]
            for a, b, t in segs:
                captions += captions_even(t, a, b, cap_words)
            if not job.get("script"):
                sb_update(script="\n".join(s[2] for s in segs))
        else:
            # a conversation: every speaker in own voice, the names not spoken
            segs, speakers = dialogue_segments(job["script"], job.get("speaker_voices") or None)
            sentences, sent_speaker = [], []
            for sp, seg_text in segs:
                for sent in split_sentences(seg_text):
                    sentences.append(sent)
                    sent_speaker.append(sp)
            if speakers:
                log("conversation:", ", ".join(f"{n}={speaker_voice(job, n, speakers)}" for n in speakers))
            if not sentences:
                raise RuntimeError("The script is empty")
            sample = None
            if job["voice"] == "own_clone":
                folder = job["user_id"] or ""     # users: own folder; admin: top level
                vs = [f["name"] for f in storage_list("voice", folder) if f["name"].startswith("sample.")]
                if not vs:
                    raise RuntimeError("Your voice sample was not found")
                src_path = f"{folder}/{vs[0]}" if folder else vs[0]
                sample_src = storage_download("voice", src_path, work / vs[0])
                sample = work / "sample.wav"
                run(["ffmpeg", "-y", "-v", "error", "-i", sample_src, "-ac", "1", "-ar", "24000", "-t", "30", sample])

            # one TTS call per sentence: exact sentence timing, natural tone inside the sentence
            done_n = [0]

            def edge_speak(i):
                t = sentences[i]
                raw = work / f"a{i:04d}.{'mp3' if sample is None else 'wav'}"
                male_v, female_v, _f = LANGS[lang_of(job)]
                if sample is None and speakers:
                    v, pitch = speaker_voice(job, sent_speaker[i], speakers)
                    words = spoken_safe(t, v, raw, speech_rate(job), i, pitch,
                                        alt_voice=female_v if v == male_v else male_v)
                elif sample is None:
                    v = voice_name(job)
                    words = spoken_safe(t, v, raw, speech_rate(job), i,
                                        alt_voice=female_v if v == male_v else male_v)
                else:
                    words = tts_clone(t, sample, raw)
                w = work / f"a{i:04d}_t.wav"
                trim_silence(raw, w)
                done_n[0] += 1
                if done_n[0] % 5 == 0:
                    progress(f"Making the voice ({done_n[0]}/{len(sentences)})",
                             5 + 30 * done_n[0] / max(1, len(sentences)))
                return w, words

            engine = voice_engine(job) if sample is None else "edge"
            log(f"voice engine: {engine}")
            azure_out = None
            if engine == "azure":
                items = []
                for i, t in enumerate(sentences):
                    if speakers:
                        v, pitch = speaker_voice(job, sent_speaker[i], speakers)
                    else:
                        v, pitch = voice_name(job), "+0Hz"
                    items.append((t, v, speech_rate(job), pitch))
                azure_out = azure_sentences(items, work)
                log(f"Azure: {AZURE_STATS['requests']} requests, {AZURE_STATS['chars']} letters, "
                    f"{AZURE_STATS['seconds']:.1f} s")

                def azure_speak(i):  # the Azure sentences are already made
                    seg, words = azure_out[i]
                    w = work / f"a{i:04d}_t.wav"
                    trim_silence(seg, w)
                    return w, words
            progress(f"Making the voice (0/{len(sentences)})", 5)
            workers = 1 if sample is not None else 3
            speak = azure_speak if azure_out is not None else edge_speak
            with ThreadPoolExecutor(max_workers=workers) as ex:
                spoken = list(ex.map(speak, range(len(sentences))))
            sent_wavs = [x[0] for x in spoken]
            sent_words = [x[1] for x in spoken]

            raw_lines = [ln for ln in job["script"].replace("\r", "").split("\n")]
            para_ends = set()
            # sentences that end a paragraph get a longer pause
            joined = "\n".join(raw_lines)
            for i, sent in enumerate(sentences):
                pos = joined.find(sent)
                if pos >= 0 and joined[pos + len(sent):pos + len(sent) + 2] == "\n\n":
                    para_ends.add(i)

            pieces, timeline, offset = [], [], 0.0
            pauses = {}
            for i, (sent, w) in enumerate(zip(sentences, sent_wavs)):
                d = media_duration(w)
                timeline.append((offset, offset + d))
                pieces.append(w)
                offset += d
                if i < len(sentences) - 1:
                    pd = 0.8 if i in para_ends else pause_after(sent)
                    if engine == "azure":
                        pd = AZURE_PAUSE.get(pd, pd)
                    if speakers and sent_speaker[i] != sent_speaker[i + 1]:
                        pd = max(pd, 0.55)  # the other one starts speaking
                    if pd not in pauses:
                        pauses[pd] = work / f"pause_{int(pd * 100)}.wav"
                        run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono",
                             "-t", f"{pd:.2f}", "-c:a", "pcm_s16le", pauses[pd]])
                    pieces.append(pauses[pd])
                    offset += media_duration(pauses[pd])
            concat_files(pieces, narration, list_name="alist.txt")
            total = media_duration(narration)
            log(f"{len(sentences)} sentences, {total:.1f} s")

            # captions: each sentence split at its own commas / खड़ी पाई, timed inside the sentence
            exact = 0
            for sent, (st, en), words in zip(sentences, timeline, sent_words):
                caps = phrase_captions(sent, st, en, cap_words)
                # if Microsoft gave one timing per word, use the real word times
                if words and len(words) == len(sent.split()):
                    lead = words[0][0]
                    k, timed = 0, []
                    for _a, _b, txt in caps:
                        n = len(txt.split())
                        a = st + max(0.0, words[k][0] - lead)
                        b = st + max(0.0, words[k + n - 1][1] - lead)
                        timed.append((a, min(b, en), txt))
                        k += n
                    caps = timed
                    exact += 1
                captions += caps
            log(f"captions: exact word timing for {exact}/{len(sentences)} sentences")

            # scenes: whole sentences; a very long sentence is split by phrases (picture only)
            target = 4.0 if vertical else 8.0
            texts, starts = [], []
            cur_t, cur_s = [], None
            for sent, (st, en) in zip(sentences, timeline):
                if en - st > target * 2:
                    if cur_t:
                        texts.append(" ".join(cur_t))
                        starts.append(cur_s)
                        cur_t, cur_s = [], None
                    for c_st, _c_en, c_txt in phrase_captions(sent, st, en, 40):
                        if starts and c_st - starts[-1] < target and texts:
                            texts[-1] += " " + c_txt
                        else:
                            texts.append(c_txt)
                            starts.append(c_st)
                    continue
                if cur_s is None:
                    cur_s = st
                cur_t.append(sent)
                if en - cur_s >= target * 0.7:
                    texts.append(" ".join(cur_t))
                    starts.append(cur_s)
                    cur_t, cur_s = [], None
            if cur_t:
                texts.append(" ".join(cur_t))
                starts.append(cur_s)
            starts[0] = 0.0
            scene_durs = [b2 - a2 for a2, b2 in zip(starts, starts[1:] + [total])]

        log(f"{len(texts)} scenes, {total:.1f} s")
        progress(f"Finding visuals ({len(texts)} scenes)", 38)
        title, plans = plan_visuals(texts)
        if title and not job.get("title"):
            T.mask(title)
            sb_update(title=title)

        # visuals (network bound -> parallel), then clips (cpu bound)
        picks = choose_stock(texts, plans, H > W)
        progress("Preparing visuals", 48)
        with ThreadPoolExecutor(max_workers=8) as ex:
            visuals = list(ex.map(lambda i: get_visual(i, plans[i], job, W, H, work, picks[i]),
                                  range(len(texts))))
        kinds = [k for k, _ in visuals]
        log("visuals:", {k: kinds.count(k) for k in set(kinds)})

        progress("Joining the video", 58)
        # the music is looked up on the internet while the clips are being made
        music_pool = ThreadPoolExecutor(max_workers=1)
        # Freesound's API is free only for own, non-commercial use: the admin's videos only
        music_job = music_pool.submit(make_music, total, work,
                                      bool(job["non_commercial"]) and not job.get("user_id"))
        clips = [work / f"c{i:04d}.mp4" for i in range(len(texts))]
        done = [0]

        def mk(i):
            kind, src = visuals[i]
            d = scene_durs[i] + overlap(scene_durs, i)
            try:
                render_clip(kind, src, d, W, H, clips[i])
            except Exception as e:  # noqa: BLE001
                log(f"clip {i} failed ({e}); using plain background")
                render_clip("color", None, d, W, H, clips[i])
            done[0] += 1
            if done[0] % 10 == 0:
                progress(f"Joining the video ({done[0]}/{len(clips)})", 58 + 30 * done[0] / max(1, len(clips)))

        with ThreadPoolExecutor(max_workers=os.cpu_count() or 2) as ex:
            list(ex.map(mk, range(len(clips))))
        silent = work / "silent.mp4"
        join_clips(clips, scene_durs, silent)

        music = music_job.result()
        music_pool.shutdown()
        subs = work / "subs.ass"
        end_text = (job.get("end_text") or "").strip() or None
        has_subs = bool((job["subtitles"] and captions) or end_text)
        if has_subs:
            write_ass(captions if job["subtitles"] else [], W, H, subs, style=job.get("caption_style") or "classic",
                      highlight=bool(job.get("highlight")), font=LANGS[lang_of(job)][2],
                      end_text=(job.get("end_text") or "").strip() or None, total=total)

        progress("Making the final video", 90)
        out = work / "final.mp4"
        logo = get_logo(job, work)
        final_mix(silent, narration, music, subs if has_subs else None, total, vertical, is_user, out,
                  logo=logo, W=W, logo_pos=job.get("logo_pos") or "top_right")

        size = out.stat().st_size
        log(f"final: {size / 1e6:.1f} MB, {total:.1f} s")
        progress("Saving the video", 96)
        save_thumb(out, total)
        if size <= SUPABASE_MAX:
            path = f"{VIDEO_ID}.mp4"
            storage_upload("videos", path, out, "video/mp4")
            storage, video_path = "supabase", path
        else:
            storage, video_path = "github", gh_release_upload(out, title or job.get("title"))
        sb_update(status="done", progress=None, progress_pct=100, storage=storage, video_path=video_path,
                  size_bytes=size, duration_sec=round(total, 1))
        save_metrics(job, total)
        log("DONE", storage)
        _notify("Video ready", (title or job.get("title") or "Your video is ready.")[:120])
        # the kit for "Edit scenes" is saved after the video is ready, so the user does not wait for it
        try:
            save_edit_kit(job, work, texts, starts_of(scene_durs), scene_durs, visuals, plans,
                          narration, music, subs if has_subs else None, W, H, total)
        except Exception as e:  # noqa: BLE001
            log("edit kit not saved:", type(e).__name__, str(e)[:200])


_owner = {"user_id": None}
_started = time.time()


def save_metrics(job, total=None, failed=None, engine=None):
    """What the video cost and how long it took (SQL 29, job_metrics). Never stops the video."""
    try:
        requests.post(f"{SUPABASE_URL}/rest/v1/job_metrics", headers=sb_headers({"Prefer": "return=minimal"}),
                      timeout=20, json={
                          "kind": "video", "job_id": VIDEO_ID, "user_id": job.get("user_id"),
                          "engine": engine or (voice_engine(job) if job.get("voice") in ("ai_male", "ai_female")
                                               else job.get("voice")),
                          "chars": AZURE_STATS["chars"], "requests": AZURE_STATS["requests"],
                          "seconds": round(time.time() - _started, 1),
                          "detail": {"voice_seconds": round(AZURE_STATS["seconds"], 1),
                                     "video_seconds": round(total, 1) if total else None,
                                     "format": job.get("format"), "failed": failed}})
    except Exception as e:  # noqa: BLE001
        log("metrics not saved:", type(e).__name__)


def _notify(title, body):
    try:
        from notify import notify

        notify(_owner["user_id"], title, body)
    except Exception as e:  # noqa: BLE001
        log("notify skipped:", type(e).__name__)


if __name__ == "__main__":
    if sys.argv[1:] == ["cleanup"]:
        cleanup_expired()
        sys.exit(0)
    try:
        main()
    except Exception as e:  # noqa: BLE001
        msg = str(e)
        log("FAILED:", msg)
        try:
            # Azure's own message, so the app can offer "Make with the old voice"
            sb_update(status="error", progress=None,
                      error=(msg[-400:] if isinstance(e, AzureVoiceError) else "Error: " + msg[-400:]))
            if AZURE_STATS["requests"] or isinstance(e, AzureVoiceError):
                save_metrics({"user_id": _owner["user_id"]}, None, msg[-120:], engine="azure")
        except Exception:  # noqa: BLE001
            pass
        _notify("Video failed", "Open the app to see the reason and retry.")
        sys.exit(1)
