"""Which Gemini models exist now, and does a tiny text call work on each candidate? No key is printed."""
import os
import time
import requests

KEY = os.environ["GEMINI_API_KEY"].strip()
B = "https://generativelanguage.googleapis.com/v1beta"
r = requests.get(f"{B}/models", params={"key": KEY, "pageSize": 1000}, timeout=30)
names = sorted(m["name"].split("/")[-1] for m in r.json().get("models", [])
               if "generateContent" in m.get("supportedGenerationMethods", []))
print("LISTED (flash):", ", ".join(n for n in names if "flash" in n))
for m in ["gemini-3-flash-preview", "gemini-3.5-flash", "gemini-3.5-flash-lite", "gemini-3.6-flash",
          "gemini-3.7-flash", "gemini-3.8-flash", "gemini-3.1-flash-lite", "gemini-flash-latest",
          "gemini-flash-lite-latest", "gemini-2.5-flash", "gemini-2.5-flash-lite"] * 2:
    t = time.time()
    try:
        x = requests.post(f"{B}/models/{m}:generateContent", params={"key": KEY}, timeout=60,
                          json={"contents": [{"parts": [{"text": "Reply with the word OK."}]}]})
        msg = "" if x.ok else " " + (x.json().get("error", {}).get("message", "")[:90])
        print(f"{m}: HTTP {x.status_code} in {time.time() - t:.1f}s{msg}")
    except Exception as e:  # noqa: BLE001
        print(f"{m}: {type(e).__name__} after {time.time() - t:.1f}s")
