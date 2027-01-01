"""Test: which pictures Pixabay gives for the profiles' kind of picture (digital art vs photo).
Makes one sheet (sheet_<n>.jpg) per search; nothing is saved to Supabase."""
import io, os, sys
import requests
from PIL import Image, ImageDraw

KEY = os.environ["PIXABAY_API_KEY"].strip()
for n, spec in enumerate(sys.argv[1:]):
    q, kind = (spec.split("|") + ["illustration"])[:2]
    r = requests.get("https://pixabay.com/api/", timeout=20, params={
        "key": KEY, "q": q, "image_type": kind, "safesearch": "true", "order": "popular",
        "per_page": 12, "min_width": 1000})
    hits = r.json().get("hits", []) if r.ok else []
    print(f"{spec}: {r.json().get('totalHits') if r.ok else r.status_code} found")
    sheet = Image.new("RGB", (4 * 300, 3 * 300 + 40), "white")
    ImageDraw.Draw(sheet).text((10, 10), spec, fill="black")
    for i, h in enumerate(hits[:12]):
        try:
            im = Image.open(io.BytesIO(requests.get(h["webformatURL"], timeout=20).content)).convert("RGB")
            im.thumbnail((296, 296))
            sheet.paste(im, (i % 4 * 300 + 2, 40 + i // 4 * 300 + 2))
        except Exception as e:  # noqa: BLE001
            print("  ", e)
    sheet.save(f"sheet_{n}.jpg", quality=80)
