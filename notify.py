"""Phone notifications (Web Push) when a transcript, video or download is finished.

The keys are made once by the edge function and kept in the locked app_state table.
Only devices that switched notifications on in the app (push_subs) get them.
Nothing here can stop a job: every error is only logged.
"""

import json
import os

import requests

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SERVICE_KEY = (os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or "").strip()


def _headers(extra=None):
    h = {"apikey": SERVICE_KEY}
    if SERVICE_KEY.startswith("eyJ"):
        h["Authorization"] = f"Bearer {SERVICE_KEY}"
    if extra:
        h.update(extra)
    return h


def _get(table, params):
    r = requests.get(f"{SUPABASE_URL}/rest/v1/{table}", params=params, headers=_headers(), timeout=20)
    r.raise_for_status()
    return r.json()


def notify(user_id, title, body, url="/"):
    """Send to every device of this owner (user_id None = admin)."""
    try:
        from py_vapid import Vapid
        from pywebpush import WebPushException, webpush
    except ImportError:
        print("notify: pywebpush not installed", flush=True)
        return
    try:
        key = _get("app_state", {"select": "value", "key": "eq.vapid_private"})
        if not key:
            return  # nobody has switched notifications on yet
        vapid = Vapid.from_raw(key[0]["value"].encode())
        owner = {"user_id": f"eq.{user_id}"} if user_id else {"user_id": "is.null"}
        subs = _get("push_subs", {"select": "id,endpoint,p256dh,auth", **owner})
        sent = 0
        for s in subs:
            try:
                webpush(
                    subscription_info={"endpoint": s["endpoint"], "keys": {"p256dh": s["p256dh"], "auth": s["auth"]}},
                    data=json.dumps({"title": title, "body": body, "url": url}),
                    vapid_private_key=vapid,
                    vapid_claims={"sub": "mailto:notifications@mediora.app"},
                    ttl=3600,
                    timeout=15,
                )
                sent += 1
            except WebPushException as e:
                code = getattr(e.response, "status_code", None)
                if code in (404, 410):  # device switched off / app removed: forget it
                    requests.delete(f"{SUPABASE_URL}/rest/v1/push_subs", params={"id": f"eq.{s['id']}"},
                                    headers=_headers(), timeout=20)
                else:
                    print(f"notify: push HTTP {code}", flush=True)
            except Exception as e:  # noqa: BLE001
                print("notify: push failed", type(e).__name__, flush=True)
        print(f"notify: sent to {sent}/{len(subs)} device(s)", flush=True)
    except Exception as e:  # noqa: BLE001
        print("notify skipped:", type(e).__name__, flush=True)
