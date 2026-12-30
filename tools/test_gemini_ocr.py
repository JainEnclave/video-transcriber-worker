"""Check reading text from a picture with Gemini, the same way the app's "Photo / PDF" does."""
import base64, io, json, os, time
import requests
from PIL import Image, ImageDraw, ImageFont

img = Image.new("RGB", (900, 300), "white")
d = ImageDraw.Draw(img)
try:
    f = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 40)
except Exception:  # noqa: BLE001
    f = None
d.text((30, 60), "Hello, this is a test screenshot 12345", fill="black", font=f)
buf = io.BytesIO(); img.save(buf, "JPEG")
data = base64.b64encode(buf.getvalue()).decode()
key = os.environ["GEMINI_API_KEY"]
for model in ["gemini-3-flash-preview", "gemini-3.6-flash", "gemini-2.5-flash", "gemini-flash-latest"]:
    t = time.time()
    body = {"contents": [{"role": "user", "parts": [{"inline_data": {"mime_type": "image/jpeg", "data": data}},
                                                    {"text": "Read ALL the text in this picture, exactly as written."}]}],
            "generationConfig": {"temperature": 0.2, "maxOutputTokens": 16384, "thinkingConfig": {"thinkingBudget": 0}}}
    r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                      headers={"x-goog-api-key": key}, json=body, timeout=90)
    out = ""
    if r.ok:
        parts = r.json().get("candidates", [{}])[0].get("content", {}).get("parts", [])
        out = "".join(p.get("text", "") for p in parts if not p.get("thought"))
    print(model, r.status_code, f"{time.time() - t:.1f}s", repr(out[:80]) if r.ok else r.text[:200])
