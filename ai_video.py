"""AI video clips from Pollinations (gen.pollinations.ai/video), with the key already in GitHub secrets.

python ai_video.py            -> test: shows the prices of the video models, the balance, and makes one
                                 short clip with the cheapest model (TEST_MODEL / TEST_PROMPT can change it)
"""

import json
import os
import sys
import time
from urllib.parse import quote

import requests

KEY = (os.environ.get("POLLINATIONS_API_KEY") or "").strip()
BASE = "https://gen.pollinations.ai"
H = {"Authorization": f"Bearer {KEY}"} if KEY else {}


def log(*a):
    print(*a, flush=True)


def balance():
    try:
        r = requests.get(f"{BASE}/account/balance", headers=H, timeout=20)
        return r.json() if r.ok else f"HTTP {r.status_code}: {r.text[:150]}"
    except requests.RequestException as e:
        return str(e)


def video_models():
    r = requests.get(f"{BASE}/video/models", headers=H, timeout=30)
    r.raise_for_status()
    data = r.json()
    return data.get("data", data) if isinstance(data, dict) else data


def make_clip(prompt, dest, model, duration=4, aspect="9:16", resolution=None, timeout=600):
    """one clip; waits for it (async job) and saves the MP4. Returns (path, cost headers)."""
    params = {"model": model, "duration": duration, "aspectRatio": aspect, "audio": "false"}
    if resolution:
        params["resolution"] = resolution
    r = requests.get(f"{BASE}/video/{quote(prompt)}", headers={**H, "Prefer": "respond-async"},
                     params=params, timeout=120)
    usage = {k: v for k, v in r.headers.items() if k.lower().startswith("x-usage") or "cost" in k.lower()}
    if r.status_code == 202:
        job = r.json()
        url = job.get("status_url") or r.headers.get("Location")
        if url and url.startswith("/"):
            url = BASE + url
        end = time.time() + timeout
        while time.time() < end:
            time.sleep(int(r.headers.get("Retry-After") or 5))
            s = requests.get(url, headers=H, timeout=60)
            ctype = s.headers.get("content-type", "")
            if ctype.startswith("video/"):
                usage.update({k: v for k, v in s.headers.items() if k.lower().startswith("x-usage")})
                open(dest, "wb").write(s.content)
                return dest, usage
            st = s.json() if "json" in ctype else {}
            if st.get("status") in ("failed", "error"):
                raise RuntimeError(f"clip failed: {json.dumps(st)[:300]}")
            if st.get("url") or st.get("result_url"):
                v = requests.get(st.get("url") or st.get("result_url"), timeout=300)
                usage.update({k: v2 for k, v2 in s.headers.items() if k.lower().startswith("x-usage")})
                open(dest, "wb").write(v.content)
                return dest, usage
        raise RuntimeError("clip took too long")
    if not r.ok:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:300]}")
    open(dest, "wb").write(r.content)
    return dest, usage


def main():
    if not KEY:
        log("POLLINATIONS_API_KEY secret not found")
        return 1
    log("balance before:", balance())
    try:
        r = requests.get(f"{BASE}/video/models", headers=H, params={"free": "true"}, timeout=30)
        log("FREE video models:", r.status_code, r.text[:600])
    except requests.RequestException as e:
        log("free list failed:", e)
    try:
        models = video_models()
        if models and isinstance(models, list):
            log("first model entry:", json.dumps(models[0])[:700])
        for m in models if isinstance(models, list) else []:
            name = m.get("name") or m.get("id")
            if not any(x in str(name) for x in ("seedance", "wan", "ltx", "veo", "kling", "minimax", "p-video")):
                continue
            log("MODEL", name, "| price:", json.dumps(m.get("pricing") or m.get("price") or {})[:220],
                "| paid_only:", m.get("paid_only"))
    except Exception as e:  # noqa: BLE001
        log("model list failed:", e)
    model = os.environ.get("TEST_MODEL") or "bytedance/seedance-2.0-mini"
    prompt = os.environ.get("TEST_PROMPT") or ("Slow cinematic shot of an oil lamp diya glowing in an old Indian "
                                               "stone temple at dusk, soft warm light, gentle smoke")
    log("making a 4 s test clip with", model)
    t = time.time()
    try:
        path, usage = make_clip(prompt, "test_clip.mp4", model)
        log(f"clip ready in {time.time() - t:.0f} s, {os.path.getsize(path) // 1024} KB, usage headers: {usage}")
    except Exception as e:  # noqa: BLE001
        log("clip failed:", e)
    log("balance after:", balance())
    return 0


if __name__ == "__main__":
    sys.exit(main())
