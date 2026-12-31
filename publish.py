"""Post videos / pictures to your Facebook Page and Instagram (Meta Graph API).

Runs from .github/workflows/publish.yml: every 15 minutes (posts whose time has come) and at once
for "Post now". Needs these GitHub repo secrets (made once, see the app's instructions):
  META_PAGE_TOKEN  - a Page access token (long-lived) with pages_manage_posts, pages_read_engagement,
                     instagram_basic, instagram_content_publish
  META_PAGE_ID     - the Facebook Page id
  META_IG_ID       - the Instagram business account id linked to the Page (only for Instagram)
"""

import os
import sys
import time
from datetime import datetime, timezone

import requests

SUPABASE_URL = os.environ["SUPABASE_URL"].rstrip("/")
KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"].strip()
TOKEN = (os.environ.get("META_PAGE_TOKEN") or "").strip()
PAGE = (os.environ.get("META_PAGE_ID") or "").strip()
IG = (os.environ.get("META_IG_ID") or "").strip()
VER = (os.environ.get("META_GRAPH_VERSION") or "v23.0").strip()
ONLY = (os.environ.get("POST_ID") or "").strip()
G = f"https://graph.facebook.com/{VER}"
GV = f"https://graph-video.facebook.com/{VER}"

H = {"apikey": KEY, "Authorization": f"Bearer {KEY}", "Content-Type": "application/json"}


def log(*a):
    print(*a, flush=True)


def sb(method, table, params=None, body=None):
    r = requests.request(method, f"{SUPABASE_URL}/rest/v1/{table}", headers={**H, "Prefer": "return=representation"},
                         params=params, json=body, timeout=30)
    r.raise_for_status()
    return r.json() if r.text else []


def update(pid, **f):
    f["updated_at"] = datetime.now(timezone.utc).isoformat()
    sb("PATCH", "posts", {"id": f"eq.{pid}"}, f)


def signed_url(bucket, path):
    r = requests.post(f"{SUPABASE_URL}/storage/v1/object/sign/{bucket}/{path}", headers=H,
                      json={"expiresIn": 6 * 3600}, timeout=30)
    r.raise_for_status()
    return f"{SUPABASE_URL}/storage/v1{r.json()['signedURL']}"


def graph(method, url, **kw):
    r = requests.request(method, url, timeout=300, **kw)
    try:
        data = r.json()
    except ValueError:
        data = {}
    if not r.ok or "error" in data:
        err = (data.get("error") or {}).get("message") or r.text[:200]
        raise RuntimeError(err)
    return data


def media(post):
    """(public URL valid for some hours, kind: video|image, vertical?)"""
    table = post["media_table"]
    rows = sb("GET", table, {"id": f"eq.{post['media_id']}", "select": "*"})
    if not rows or rows[0].get("status") != "done":
        raise RuntimeError("The file is no longer there (deleted or expired).")
    row = rows[0]
    if row.get("storage") == "github":
        raise RuntimeError("This file is over 48 MB (kept on GitHub) and cannot be posted. "
                           "Make it smaller first (Tools > WhatsApp size 64 MB).")
    path = row.get("video_path") if table == "videos" else row.get("file_path")
    kind = "image" if row.get("kind") == "image" else "video"
    vertical = row.get("format") == "reel" if table == "videos" else True
    return signed_url(table, path), kind, vertical, path


def fb_post(url, kind, vertical, caption):
    if kind == "image":
        d = graph("POST", f"{G}/{PAGE}/photos", data={"url": url, "caption": caption, "access_token": TOKEN})
        return d.get("post_id") or d.get("id")
    if vertical:
        # Facebook Reels: start, give the file's URL, then publish
        start = graph("POST", f"{G}/{PAGE}/video_reels", data={"upload_phase": "start", "access_token": TOKEN})
        vid = start["video_id"]
        graph("POST", f"https://rupload.facebook.com/video-upload/{VER}/{vid}",
              headers={"Authorization": f"OAuth {TOKEN}", "file_url": url})
        graph("POST", f"{G}/{PAGE}/video_reels", data={"upload_phase": "finish", "video_id": vid,
                                                       "video_state": "PUBLISHED", "description": caption,
                                                       "access_token": TOKEN})
        return vid
    d = graph("POST", f"{GV}/{PAGE}/videos", data={"file_url": url, "description": caption, "access_token": TOKEN})
    return d.get("id")


def ig_post(url, kind, path, caption):
    if kind == "image":
        if not path.lower().endswith((".jpg", ".jpeg")):
            raise RuntimeError("Instagram takes only JPG pictures (choose a coloured background, not 'No background').")
        c = graph("POST", f"{G}/{IG}/media", data={"image_url": url, "caption": caption, "access_token": TOKEN})
    else:
        c = graph("POST", f"{G}/{IG}/media", data={"media_type": "REELS", "video_url": url, "caption": caption,
                                                   "share_to_feed": "true", "access_token": TOKEN})
    cid = c["id"]
    for _ in range(60):  # Instagram prepares the video first (up to ~10 minutes)
        st = graph("GET", f"{G}/{cid}", params={"fields": "status_code,status", "access_token": TOKEN})
        code = st.get("status_code")
        if code == "FINISHED":
            break
        if code in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram could not take the file ({st.get('status') or code}).")
        time.sleep(10)
    else:
        raise RuntimeError("Instagram took too long to prepare the video.")
    d = graph("POST", f"{G}/{IG}/media_publish", data={"creation_id": cid, "access_token": TOKEN})
    return d.get("id")


def notify(title, body):
    try:
        from notify import notify as n

        n(None, title, body)
    except Exception as e:  # noqa: BLE001
        log("notify skipped:", type(e).__name__)


def run(post):
    pid = post["id"]
    update(pid, status="posting", error=None)
    if not TOKEN or not PAGE:
        raise RuntimeError("Facebook is not connected yet: the META_PAGE_TOKEN and META_PAGE_ID secrets are not set.")
    url, kind, vertical, path = media(post)
    caption = post.get("caption") or ""
    results, errors = dict(post.get("results") or {}), []
    for target in post["targets"]:
        if results.get(target, {}).get("id"):
            continue  # already posted there (a retry)
        try:
            if target == "facebook":
                results[target] = {"id": fb_post(url, kind, vertical, caption)}
            elif target == "instagram":
                if not IG:
                    raise RuntimeError("the META_IG_ID secret is not set")
                results[target] = {"id": ig_post(url, kind, path, caption)}
            log(f"posted to {target}")
        except Exception as e:  # noqa: BLE001
            errors.append(f"{target.capitalize()}: {e}")
            results[target] = {"error": str(e)[:300]}
            log(f"{target} failed")
    if errors:
        update(pid, status="error", error=" | ".join(errors)[:900], results=results)
        notify("Post failed", errors[0][:150])
    else:
        update(pid, status="done", results=results)
        notify("Posted", " and ".join(t.capitalize() for t in post["targets"]))


def main():
    now = datetime.now(timezone.utc).isoformat()
    params = {"id": f"eq.{ONLY}", "select": "*"} if ONLY else \
        {"status": "eq.pending", "scheduled_at": f"lte.{now}", "select": "*", "order": "scheduled_at", "limit": "10"}
    try:
        posts = sb("GET", "posts", params)
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code == 404:
            log("posts table not found (run SQL 15)")
            return
        raise
    log(f"{len(posts)} post(s) due")
    import heartbeat
    heartbeat.start("posts", {"status": "eq.posting"})
    for p in posts:
        if p["status"] not in ("pending", "error") or (ONLY and p["scheduled_at"] > now):
            continue
        try:
            run(p)
        except Exception as e:  # noqa: BLE001
            update(p["id"], status="error", error=str(e)[:900])
            notify("Post failed", str(e)[:150])
            log("FAILED:", type(e).__name__)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        log("FAILED:", type(e).__name__)
        sys.exit(1)
