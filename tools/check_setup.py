"""Which SQL files have run, and how new the deployed edge function is (only read, nothing changed).
Prints only yes/no, counts and dates (the repo is public, so its logs are public too)."""
import json, os
import requests

URL = os.environ["SUPABASE_URL"].rstrip("/")
KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"].strip()
H = {"apikey": KEY}
if KEY.startswith("eyJ"):
    H["Authorization"] = f"Bearer {KEY}"


def get(path, params=None):
    return requests.get(f"{URL}/rest/v1/{path}", params=params, headers=H, timeout=30)


def has(kind, name, col):
    if kind == "table":
        return get(name, {"select": "*", "limit": "0"}).status_code == 200
    if kind == "col":
        return get(name, {"select": col, "limit": "0"}).status_code == 200
    if kind == "bucket":
        return requests.get(f"{URL}/storage/v1/bucket/{name}", headers=H, timeout=30).status_code == 200
    if kind == "fn":
        if name == "fail_stale_jobs":  # 10 million minutes: finds nothing, changes nothing
            r = requests.post(f"{URL}/rest/v1/rpc/fail_stale_jobs", headers={**H, "Content-Type": "application/json"},
                              json={"p_minutes": 10_000_000}, timeout=30)
            return r.status_code == 200
        if name == "ist_today_start":
            return requests.post(f"{URL}/rest/v1/rpc/ist_today_start", headers={**H, "Content-Type": "application/json"},
                                 json={}, timeout=30).status_code == 200
        return None  # other functions: checked through their file's tables / columns


checks = json.load(open(os.path.join(os.path.dirname(__file__), "setup_checks.json")))
print("=== SQL files ===")
for f, items in checks.items():
    res = [(k, n, c, has(k, n, c)) for k, n, c in items]
    miss = [f"{k}:{n}{'.' + c if c else ''}" for k, n, c, ok in res if ok is False]
    print(f"{f}: {'OK' if not miss else 'MISSING ' + ', '.join(miss)}")

print("\n=== SQL 20 / 21 (style examples, numbers) ===")
r = get("social_stats", {"select": "id", "source": "eq.style"})
print("style example rows:", len(r.json()) if r.ok else f"HTTP {r.status_code}")

print("\n=== edge function: last time each new action was used (from the activity log) ===")
for a, since in [("transcript_rename_speakers", "12-30 08:08"), ("translate", "12-30 17:44"),
                 ("social_from_transcript", "12-31 08:19"), ("transcript_from_download", "12-31 08:19")]:
    r = get("activity", {"select": "created_at", "action": f"eq.{a}", "order": "created_at.desc", "limit": "1"})
    rows = r.json() if r.ok else []
    print(f"{a} (edge code of {since} UTC): {rows[0]['created_at'][:16] if rows else 'never used'}")
for t, key, since in [("photo_reel", "music_file", "12-31 16:51"), ("edit", "music_mode", "12-31 16:54")]:
    r = get("downloads", {"select": "created_at,tool", "tool->>type": f"eq.{t}", "order": "created_at.desc", "limit": "5"})
    rows = r.json() if r.ok else []
    new = [x["created_at"][:16] for x in rows if key in (x.get("tool") or {})]
    old = [x["created_at"][:16] for x in rows if key not in (x.get("tool") or {})]
    print(f"{t} tool jobs (edge code of {since} UTC): with new field {new or '-'}; without {old or '-'}")
r = get("videos", {"select": "created_at", "speaker_voices": "not.is.null", "order": "created_at.desc", "limit": "1"})
print("video with speaker voices (edge 12-30 05:27):", (r.json()[0]["created_at"][:16] if r.ok and r.json() else "none"))
r = get("social_drafts", {"select": "created_at", "source_transcript_id": "not.is.null", "order": "created_at.desc", "limit": "1"})
print("post from a transcript:", (r.json()[0]["created_at"][:16] if r.ok and r.json() else "none"))

print("\n=== private SQL files (only counts) ===")
for name, pat in [("16b base data", "base:*"), ("19b शिव-महाकाल examples", "shiv:*"), ("21 अनहद numbers", "fb:anahad:2026-12-27:*")]:
    r = get("social_stats", {"select": "id", "key": f"like.{pat}"})
    print(f"{name}: {len(r.json()) if r.ok else 'HTTP ' + str(r.status_code)} rows")
r = get("social_accounts", {"select": "id"})
print("profiles:", len(r.json()) if r.ok else r.status_code)
r = get("social_cron", {"select": "*", "limit": "1"})
print("social_cron table readable:", r.ok)
