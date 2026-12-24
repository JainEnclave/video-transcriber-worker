"""YouTube channel watch: every few hours, new videos of the watched channels get a transcript
(with a short summary) by themselves, and a notification is sent.

Runs from .github/workflows/watch.yml. Uses the channel's public RSS feed (no API key needed).
"""

import os
import re
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

import requests

SUPABASE_URL = os.environ["SUPABASE_URL"].rstrip("/")
KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"].strip()
GH_TOKEN = os.environ.get("GITHUB_TOKEN", "")
REPO = os.environ.get("GITHUB_REPOSITORY", "")
MAX_NEW = 3  # per channel per run, so a busy channel cannot use up the day's Gemini quota

H = {"apikey": KEY, "Authorization": f"Bearer {KEY}", "Content-Type": "application/json"}
NS = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}


def log(*a):
    print(*a, flush=True)


def feed(channel_id):
    r = requests.get("https://www.youtube.com/feeds/videos.xml", params={"channel_id": channel_id}, timeout=30)
    r.raise_for_status()
    root = ET.fromstring(r.content)
    out = []
    for e in root.findall("a:entry", NS):
        vid = e.findtext("yt:videoId", default="", namespaces=NS)
        title = e.findtext("a:title", default="", namespaces=NS)
        if vid:
            out.append((vid, title))
    return out  # newest first


def dispatch(job_id):
    r = requests.post(f"https://api.github.com/repos/{REPO}/actions/workflows/transcribe.yml/dispatches",
                      headers={"Authorization": f"Bearer {GH_TOKEN}", "Accept": "application/vnd.github+json"},
                      json={"ref": "main", "inputs": {"job_id": job_id}}, timeout=30)
    if r.status_code != 204:
        raise RuntimeError(f"could not start transcript (HTTP {r.status_code})")


def main():
    r = requests.get(f"{SUPABASE_URL}/rest/v1/watches", headers=H,
                     params={"active": "eq.true", "select": "*"}, timeout=30)
    if r.status_code == 404:
        log("watches table not found (run SQL 15)")
        return
    r.raise_for_status()
    for w in r.json():
        name = w.get("title") or w["channel_id"]
        try:
            items = feed(w["channel_id"])
        except Exception as e:  # noqa: BLE001
            log(f"{name}: feed failed: {type(e).__name__}")
            continue
        now = datetime.now(timezone.utc).isoformat()
        if not items:
            continue
        last = w.get("last_video_id")
        if not last:
            # first check: only remember the newest video, do not transcribe old ones
            new = []
        else:
            ids = [v for v, _ in items]
            new = items[: ids.index(last)] if last in ids else items[:1]
        new = new[:MAX_NEW]
        for vid, title in reversed(new):  # oldest first
            row = {"url": f"https://www.youtube.com/watch?v={vid}", "platform": "youtube", "title": title[:300],
                   "watch_id": w["id"]}
            ins = requests.post(f"{SUPABASE_URL}/rest/v1/transcripts", headers={**H, "Prefer": "return=representation"},
                                json=row, timeout=30)
            ins.raise_for_status()
            tid = ins.json()[0]["id"]
            try:
                dispatch(tid)
                log(f"{name}: new video -> transcript started")
            except Exception as e:  # noqa: BLE001
                requests.patch(f"{SUPABASE_URL}/rest/v1/transcripts", headers=H, params={"id": f"eq.{tid}"},
                               json={"status": "error", "error": str(e)}, timeout=30)
                log(f"{name}: {e}")
        requests.patch(f"{SUPABASE_URL}/rest/v1/watches", headers=H, params={"id": f"eq.{w['id']}"},
                       json={"last_video_id": items[0][0], "last_checked": now}, timeout=30)
        log(f"{name}: {len(new)} new")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        log("FAILED:", type(e).__name__, re.sub(r"https?://\S+", "<url>", str(e))[:300])
        sys.exit(1)
