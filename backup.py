"""Google Drive backup of the admin's kept (⭐) items: transcripts as .txt (+ .srt), videos, downloads and
pictures as files, in a "Mediora" folder (with sub-folders for the app's folders).

Runs from .github/workflows/backup.yml once a day and on "Back up now". Needs these GitHub repo secrets:
  GDRIVE_CLIENT_ID, GDRIVE_CLIENT_SECRET, GDRIVE_REFRESH_TOKEN  (Google OAuth, scope drive.file)
Each item is uploaded once (backed_up_at is set).
"""

import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import requests

SUPABASE_URL = os.environ["SUPABASE_URL"].rstrip("/")
KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"].strip()
CID = (os.environ.get("GDRIVE_CLIENT_ID") or "").strip()
CSECRET = (os.environ.get("GDRIVE_CLIENT_SECRET") or "").strip()
REFRESH = (os.environ.get("GDRIVE_REFRESH_TOKEN") or "").strip()
ROOT_NAME = "Mediora"

H = {"apikey": KEY, "Authorization": f"Bearer {KEY}", "Content-Type": "application/json"}
D = "https://www.googleapis.com/drive/v3"
DU = "https://www.googleapis.com/upload/drive/v3/files"


def log(*a):
    print(*a, flush=True)


def sb_get(table, params):
    r = requests.get(f"{SUPABASE_URL}/rest/v1/{table}", headers=H, params=params, timeout=60)
    r.raise_for_status()
    return r.json()


def sb_mark(table, rid):
    requests.patch(f"{SUPABASE_URL}/rest/v1/{table}", headers=H, params={"id": f"eq.{rid}"},
                   json={"backed_up_at": datetime.now(timezone.utc).isoformat()}, timeout=30).raise_for_status()


def safe(name, fallback):
    n = re.sub(r'[\\/:*?"<>|\n\r\t]+', " ", name or "").strip()[:80]
    return n or fallback


class Drive:
    def __init__(self):
        r = requests.post("https://oauth2.googleapis.com/token", data={
            "client_id": CID, "client_secret": CSECRET, "refresh_token": REFRESH, "grant_type": "refresh_token"},
            timeout=30)
        if not r.ok:
            raise RuntimeError("Google did not accept the Drive sign-in (refresh token wrong or expired).")
        self.h = {"Authorization": f"Bearer {r.json()['access_token']}"}
        self.folders = {}

    def folder(self, name, parent=None):
        key = (name, parent)
        if key in self.folders:
            return self.folders[key]
        q = f"name = '{name.replace(chr(39), ' ')}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
        if parent:
            q += f" and '{parent}' in parents"
        r = requests.get(f"{D}/files", headers=self.h, params={"q": q, "fields": "files(id)"}, timeout=30)
        r.raise_for_status()
        files = r.json().get("files", [])
        if files:
            fid = files[0]["id"]
        else:
            meta = {"name": name, "mimeType": "application/vnd.google-apps.folder"}
            if parent:
                meta["parents"] = [parent]
            r = requests.post(f"{D}/files", headers=self.h, json=meta, params={"fields": "id"}, timeout=30)
            r.raise_for_status()
            fid = r.json()["id"]
        self.folders[key] = fid
        return fid

    def upload(self, path: Path, name, mime, parent):
        """resumable upload (works for big files too), 8 MB pieces"""
        size = path.stat().st_size
        r = requests.post(f"{DU}?uploadType=resumable", headers={**self.h, "X-Upload-Content-Type": mime,
                                                                  "X-Upload-Content-Length": str(size)},
                          json={"name": name, "parents": [parent]}, timeout=60)
        r.raise_for_status()
        url = r.headers["Location"]
        chunk = 8 * 1024 * 1024
        with open(path, "rb") as f:
            pos = 0
            while True:
                data = f.read(chunk)
                end = pos + len(data) - 1
                rr = requests.put(url, data=data, timeout=600,
                                  headers={"Content-Range": f"bytes {pos}-{end}/{size}" if data else f"bytes */{size}"})
                if rr.status_code in (200, 201):
                    return
                if rr.status_code != 308:
                    raise RuntimeError(f"Drive upload failed (HTTP {rr.status_code})")
                pos = end + 1


def fetch_file(table, row, dest: Path):
    path = row.get("video_path") if table == "videos" else row.get("file_path")
    if row.get("storage") == "github":
        import make_video as M

        M.gh_release_download_by_url(path, dest)
        return Path(path.split("?")[0]).suffix or ".mp4"
    else:
        url = f"{SUPABASE_URL}/storage/v1/object/{table}/{path}"
        h = {"apikey": KEY, "Authorization": f"Bearer {KEY}"}
    with requests.get(url, headers=h, stream=True, timeout=600) as r:
        r.raise_for_status()
        with open(dest, "wb") as f:
            for c in r.iter_content(1 << 20):
                f.write(c)
    return Path(path.split("?")[0]).suffix or ".mp4"


def main():
    if not (CID and CSECRET and REFRESH):
        log("Google Drive is not connected yet: GDRIVE_CLIENT_ID / GDRIVE_CLIENT_SECRET / GDRIVE_REFRESH_TOKEN not set")
        return
    drive = Drive()
    root = drive.folder(ROOT_NAME)
    done = failed = 0
    with tempfile.TemporaryDirectory() as td:
        work = Path(td)
        for table, sub in (("transcripts", "Transcripts"), ("videos", "Videos"), ("downloads", "Downloads")):
            try:
                rows = sb_get(table, {"keep": "eq.true", "backed_up_at": "is.null", "status": "eq.done",
                                      "user_id": "is.null", "select": "*", "limit": "50"})
            except requests.HTTPError:
                log(f"{table}: backed_up_at column missing (run SQL 15)")
                continue
            for row in rows:
                try:
                    parent = drive.folder(sub, root)
                    if row.get("folder"):
                        parent = drive.folder(safe(row["folder"], "Folder"), parent)
                    name = safe(row.get("title"), row["id"][:8])
                    if table == "transcripts":
                        txt = work / "t.txt"
                        txt.write_text(f"{row.get('title') or ''}\n{row.get('url') or ''}\n\n{row.get('transcript') or ''}",
                                       encoding="utf-8")
                        drive.upload(txt, f"{name}.txt", "text/plain", parent)
                        if row.get("srt"):
                            srt = work / "t.srt"
                            srt.write_text(row["srt"], encoding="utf-8")
                            drive.upload(srt, f"{name}.srt", "application/x-subrip", parent)
                        if row.get("summary"):
                            s = work / "s.txt"
                            sm = row["summary"] if isinstance(row["summary"], dict) else json.loads(row["summary"])
                            s.write_text(sm.get("summary", "") + "\n\n" + "\n".join(f"• {k}" for k in sm.get("key_points", [])),
                                         encoding="utf-8")
                            drive.upload(s, f"{name} (summary).txt", "text/plain", parent)
                    else:
                        f = work / "media"
                        ext = fetch_file(table, row, f)
                        mime = {".mp3": "audio/mpeg", ".png": "image/png", ".jpg": "image/jpeg"}.get(ext, "video/mp4")
                        drive.upload(f, f"{name}{ext}", mime, parent)
                        f.unlink(missing_ok=True)
                    sb_mark(table, row["id"])
                    done += 1
                except Exception as e:  # noqa: BLE001
                    failed += 1
                    log(f"{table} item failed: {type(e).__name__}")
    log(f"backed up {done}, failed {failed}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        log("FAILED:", type(e).__name__, str(e)[:200])
        sys.exit(1)
