"""Keeps a running job "alive": every 5 minutes its row's updated_at is set to now.

The edge function / SQL 25 (fail_stale_jobs) marks a job as failed when its row has not
changed for 30 minutes, so a job killed by GitHub (timeout, cancel, runner lost) does not
stay "processing" for ever. Only updated_at is written, and only on rows that still match
the filter (e.g. status=in.(pending,processing)), so a finished row is never touched.
"""

import os
import threading
from datetime import datetime, timezone

import requests

EVERY = 300  # seconds


def _headers():
    key = os.environ["SUPABASE_SERVICE_ROLE_KEY"].strip()
    h = {"apikey": key, "Content-Type": "application/json", "Prefer": "return=minimal"}
    if key.startswith("eyJ"):
        h["Authorization"] = f"Bearer {key}"
    return h


def start(table, params):
    """params: PostgREST filters, e.g. {"id": "eq.<id>", "status": "in.(pending,processing)"}"""
    url = os.environ["SUPABASE_URL"].rstrip("/") + f"/rest/v1/{table}"
    stop = threading.Event()

    def beat():
        while not stop.wait(EVERY):
            try:
                requests.patch(url, params=params, headers=_headers(), timeout=20,
                               json={"updated_at": datetime.now(timezone.utc).isoformat()})
            except Exception as e:  # noqa: BLE001
                print("heartbeat failed:", e, flush=True)

    threading.Thread(target=beat, daemon=True).start()
    return stop
