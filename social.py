"""Posts tab: 2 new posts a day for each of your Facebook profiles, written by Gemini in the style
of that profile's 10 most-viewed posts. You approve them in the app and copy-paste them.

Runs from .github/workflows/social.yml:
  every day at about 9:00 (India)  -> today's missing posts of all active profiles
  JOB_ID "date:YYYY-MM-DD"         -> the missing posts of that day ("Write the day's posts")
  JOB_ID "draft:<id>"              -> this one post written again ("Write again")
  JOB_ID "drafts:<id>,<id>"        -> posts from a video's transcript (one per chosen profile)
  JOB_ID "test_photos:<words>"     -> only shows which photos would be found
"""

import json
import os
import re
import sys
import io
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import requests

from notify import notify

SUPABASE_URL = os.environ["SUPABASE_URL"].rstrip("/")
KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"].strip()
GEMINI_KEY = (os.environ.get("GEMINI_API_KEY") or "").strip()
PEXELS_KEY = (os.environ.get("PEXELS_API_KEY") or "").strip()
PIXABAY_KEY = (os.environ.get("PIXABAY_API_KEY") or "").strip()
UNSPLASH_KEY = (os.environ.get("UNSPLASH_ACCESS_KEY") or "").strip()
BUCKET = "social"
PHOTOS_TOTAL = 6         # photos for one post, shared between the sites
KEEP_PHOTO_DAYS = 7
JOB = (os.environ.get("JOB_ID") or "").strip()
H = {"apikey": KEY, "Authorization": f"Bearer {KEY}", "Content-Type": "application/json"}
IST = timezone(timedelta(hours=5, minutes=30))
SLOTS = (1, 2)
MODELS = [
    m
    for m in [
        (os.environ.get("GEMINI_MODEL") or "").strip(),
        "gemini-3-flash-preview",
        "gemini-3.6-flash",
        "gemini-3.5-flash",   # gemini-2.5-flash was retired by Google (404 "no longer available", Jan 2027)
        "gemini-flash-latest",
    ]
    if m
]


def log(*a):
    print(*a, flush=True)


def sb(method, table, params=None, body=None, prefer="return=representation"):
    r = requests.request(method, f"{SUPABASE_URL}/rest/v1/{table}", headers={**H, "Prefer": prefer},
                         params=params, json=body, timeout=30)
    if r.status_code == 400 and isinstance(body, dict) and "photo_more" in body and "photo_more" in r.text:
        # SQL 22 not run yet: save without the 2nd/3rd photo column
        return sb(method, table, params, {k: v for k, v in body.items() if k != "photo_more"}, prefer)
    r.raise_for_status()
    return r.json() if r.text else []


def now():
    return datetime.now(timezone.utc).isoformat()


# ------------------------------------------------------------------ hashtag --
_LOOSE = str.maketrans("", "", "ंँ़_ ")


def _loose(tag):
    return tag.lstrip("#").translate(_LOOSE)


def _is_emoji(ch):
    o = ord(ch)
    return o >= 0x1F000 or 0x2600 <= o <= 0x27BF or o in (0xFE0F, 0x200D, 0x20E3) or 0x2190 <= o <= 0x21FF


def place_hashtag(body, tag, pos):
    """The profile's own hashtag, always with its exact spelling and in its own place:
    start = first line; end = last, just before the closing 🙏 (then any topic hashtags)."""
    body = (body or "").replace("**", "").strip()
    tag = (tag or "").strip()
    if not tag or pos == "none":
        return body
    if not tag.startswith("#"):
        tag = "#" + tag
    key = _loose(tag)
    # remove the tag wherever Gemini put it, also a slightly wrong spelling of it
    # a line that is only this tag goes away whole (no empty line is left), then the tag anywhere else
    body = re.sub(r"^[ \t]*(#[^\s#]+)[ \t]*\n", lambda m: "" if _loose(m.group(1)) == key else m.group(0),
                  body, flags=re.M)
    body = re.sub(r"#[^\s#]+", lambda m: "" if _loose(m.group(0)) == key else m.group(0), body)
    body = re.sub(r"[ \t]{2,}", " ", body)
    body = re.sub(r"[ \t]+\n", "\n", body).strip()
    if pos == "start":
        return f"{tag}\n{body}"
    # end: the last words that are only emojis or hashtags make the closing part
    tokens = re.split(r"(\s+)", body)
    i = len(tokens)
    while i > 0:
        t = tokens[i - 1]
        if not t.strip() or t.startswith("#") or all(_is_emoji(c) for c in t):
            i -= 1
        else:
            break
    main = "".join(tokens[:i]).rstrip()
    tail = "".join(tokens[i:]).split()
    tags = [t for t in tail if t.startswith("#")]
    emojis = "".join(t for t in tail if not t.startswith("#")) or "🙏🏻🙏🏻"
    return f"{main}\n\n{' '.join([tag, *tags])} {emojis}".strip()


# ------------------------------------------------------------------ Gemini --
def gemini_json(prompt):
    if not GEMINI_KEY:
        raise RuntimeError("GEMINI_API_KEY secret not found in GitHub")
    last = ""
    for round_no in range(3):
        if round_no:
            time.sleep(20 * round_no)
        for model in MODELS:
            for think in (True, False):
                cfg = {"temperature": 0.9, "maxOutputTokens": 16384, "responseMimeType": "application/json"}
                if think:
                    cfg["thinkingConfig"] = {"thinkingBudget": 0}
                try:
                    r = requests.post(
                        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                        headers={"x-goog-api-key": GEMINI_KEY, "Content-Type": "application/json"},
                        json={"contents": [{"role": "user", "parts": [{"text": prompt}]}], "generationConfig": cfg},
                        timeout=180,
                    )
                except requests.RequestException as e:
                    last = f"{model}: {e}"
                    break
                if r.status_code == 400 and think:
                    continue  # this model does not take the thinking setting: ask again without it
                if r.status_code in (404, 429) or r.status_code >= 500:
                    last = f"{model}: HTTP {r.status_code}"
                    break
                if not r.ok:
                    raise RuntimeError(f"Gemini HTTP {r.status_code}: {r.text[:300]}")
                data = r.json()
                parts = ((data.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
                text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
                text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
                try:
                    return json.loads(text)
                except ValueError:
                    last = f"{model}: the answer was not complete"
                    break
    raise RuntimeError("Gemini is busy or its free limit is used up for now (" + last + "). Try 'Write again' later.")


def trends():
    try:
        r = requests.get("https://trends.google.com/trending/rss?geo=IN", timeout=20,
                         headers={"User-Agent": "Mozilla/5.0"})
        return re.findall(r"<item>\s*<title>([^<]+)</title>", r.text)[:20] if r.ok else []
    except requests.RequestException:
        return []


# ------------------------------------------------------------------ length --
# A short post in one slot of a profile (Maadhav, 29 Dec 2026: अनहद प्रणव's post of about 1,250 characters
# got 76,784 views): post 1 short, post 2 the profile's normal length. Keep the same in the app (Posts.tsx).
SHORT_SLOT = {"anahad": (1, 1200, 1500)}


def length_rule(acc, slot=None):
    short = SHORT_SLOT.get(acc.get("id"))
    if short and slot == short[0]:
        return short[1], short[2]
    lo, hi = acc.get("min_chars"), acc.get("max_chars")
    if not lo and not hi:
        return None
    lo = int(lo or 0)
    hi = int(hi or 0) or None
    return lo, hi


LENGTH_SLACK = 0.10      # a post may be 10% shorter or longer than its profile's range


def ok_range(rule):
    lo, hi = rule
    return int(lo * (1 - LENGTH_SLACK)), (int(hi * (1 + LENGTH_SLACK)) if hi else None)


def in_range(n, rule):
    lo, hi = ok_range(rule)
    return n >= lo and (hi is None or n <= hi)


def range_text(rule):
    lo, hi = rule
    if hi:
        return f"{lo} to {hi} characters (about {lo // 6} to {hi // 5} Hindi words)"
    return f"at least {lo} characters (about {lo // 6} Hindi words or more)"


def fit_length(acc, post, rule):
    """Only when the post is outside the range (with 10% slack): Gemini rewrites the WHOLE post longer
    or shorter, keeping its meaning, its points and its form. No sentences are cut by code."""
    tag_len = len(acc.get("hashtag") or "") + 2 if (acc.get("hashtag_pos") or "none") != "none" else 0
    for _ in range(2):
        n = len(post["body"])
        if in_range(n, rule):
            return post
        lo, hi = rule
        goal = f"between {lo - tag_len} and {(hi or lo + 300) - tag_len} characters"
        what = ("LONGER: deepen the same points (explain more, an example, a shloka with its meaning); "
                "do not add a new subject") if n < lo else \
            ("SHORTER: say the same points in fewer words, remove repetition; keep EVERY point, "
             "the numbering, the opening line and the closing line")
        prompt = f"""This Hindi Facebook post has {n - tag_len} characters. Rewrite it {what}, so that it has
{goal}. Its meaning, message, structure (paragraphs, numbered points, question/answer form), voice,
opening line and closing line must stay the same. Plain text, Devanagari. Do not add hashtags.

POST:
{post["body"]}

Answer ONLY with JSON: {{"body": "..."}}"""
        data = gemini_json(prompt)
        body = (data.get("body") or "").strip() if isinstance(data, dict) else ""
        if len(body) < 50:
            break
        post = {**post, "body": place_hashtag(body, acc.get("hashtag"), acc.get("hashtag_pos"))}
    log(f"{acc['name']}: length {len(post['body'])} still outside {ok_range(rule)}")
    return post


# ------------------------------------------------------------------ photos --
def storage(method, path, **kw):
    r = requests.request(method, f"{SUPABASE_URL}/storage/v1/{path}",
                         headers={"apikey": KEY, "Authorization": f"Bearer {KEY}", **kw.pop("headers", {})},
                         timeout=60, **kw)
    return r


def remove_photos(paths):
    if paths:
        storage("DELETE", f"object/{BUCKET}", json={"prefixes": list(paths)})


def _strip_html(t):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", t or "")).strip()


# Photos: every site is asked with a random page, more results than needed are taken, and photos used
# in the last USED_DAYS days (on any profile) or already given to another post today are left out.
USED_DAYS = 90
PER_QUERY = 12
_used_lock = threading.Lock()
_used_refs = None  # refs of photos given to posts (loaded once per run)


def used_refs():
    global _used_refs
    with _used_lock:
        if _used_refs is None:
            since = (datetime.now(IST).date() - timedelta(days=USED_DAYS)).isoformat()
            refs = set()
            try:
                for row in sb("GET", "social_drafts", {"select": "photos", "for_date": f"gte.{since}"}):
                    for ph in row.get("photos") or []:
                        refs.add(ph.get("ref") or ph.get("page") or "")
            except Exception as e:  # noqa: BLE001 - without the list, photos can only repeat more
                log("used photos", e)
            try:  # posts that left the app (posted, or 11 PM) keep their photo ids here (SQL 26)
                for row in sb("GET", "social_memory", {"select": "photo_refs", "for_date": f"gte.{since}"}):
                    refs.update(row.get("photo_refs") or [])
            except Exception as e:  # noqa: BLE001
                log("used photos (memory)", e)
            refs.discard("")
            _used_refs = refs
        return _used_refs


def _pexels(q, n, page=1):
    r = requests.get("https://api.pexels.com/v1/search", timeout=20, headers={"Authorization": PEXELS_KEY},
                     params={"query": q, "per_page": n, "page": page})
    if not r.ok:
        log("Pexels", r.status_code, r.text[:120])
        return []
    return [{"source": "pexels", "ref": f"pexels:{p['id']}", "get": p["src"].get("large2x") or p["src"]["large"],
             "credit": f"Photo: {p.get('photographer') or ''} / Pexels", "page": p.get("url") or ""}
            for p in r.json().get("photos", [])[:n]]


def _pixabay(q, n, page=1, kind="photo"):
    """kind "photo", or "illustration" (digital art)"""
    r = requests.get("https://pixabay.com/api/", timeout=20,
                     params={"key": PIXABAY_KEY, "q": q, "image_type": kind, "safesearch": "true",
                             "min_width": 1000 if kind == "illustration" else 1200, "per_page": max(3, n), "page": page})
    if not r.ok:
        log("Pixabay", r.status_code, r.text[:120])
        return []
    word = "Image" if kind == "illustration" else "Photo"
    hits = r.json().get("hits", [])
    if kind == "illustration":  # Pixabay's search is loose ("kali" also finds witches, angels): keep only
        tags = lambda h: {t.strip() for t in (h.get("tags") or "").lower().split(",")}  # noqa: E731
        cosmic = bool(COSMIC_TAGS & set(q.lower().split()))
        hits = [h for h in hits if not ART_BLOCK & tags(h)
                and (ART_TAGS & tags(h) or (cosmic and COSMIC_TAGS & tags(h)))]
    return [{"source": "pixabay", "ref": f"pixabay:{p['id']}", "get": p.get("largeImageURL") or p["webformatURL"],
             "credit": f"{word}: {p.get('user') or ''} / Pixabay", "page": p.get("pageURL") or ""}
            for p in hits[:n]]


# art is kept only with one of these tags (Indian spiritual pictures) ...
ART_TAGS = {
    "shiva", "lord shiva", "mahadev", "shankar", "bholenath", "shivling", "lingam", "hindu", "hinduism", "india",
    "indian", "kali", "durga", "parvati", "shakti", "hanuman", "krishna", "rama", "ganesha", "ganesh", "vishnu",
    "lakshmi", "saraswati", "bhairav", "trishul", "om", "aum", "mantra", "yantra", "mandala", "chakra",
    "chakras", "kundalini", "meditation", "meditate", "yoga", "yogi", "sadhu", "rishi", "buddha", "buddhism",
    "temple", "diya", "tantra", "lotus", "third eye",
}
# ... or, when the search itself is about the cosmos, with one of these
COSMIC_TAGS = {"cosmic", "cosmos", "universe", "galaxy", "nebula", "space", "stars", "aura", "energy"}
# and never with these (other religions' or fantasy pictures)
ART_BLOCK = {"egyptian", "egypt", "greek", "roman", "norse", "viking", "angel", "witch", "christian",
             "jesus", "christ", "cross", "church", "bible", "demon", "devil", "vampire", "fairy", "elf",
             "sexy", "erotic", "nude", "halloween", "skull", "horns", "surreal"}


def _pixabay_art(q, n, page=1):
    return _pixabay(q, n, page, "illustration")


# the kind of picture each profile uses (seen on the profiles' own photos, 1 Jan 2027):
#   art  - glowing spiritual digital art on dark backgrounds (Pixabay illustrations)
#   mood - emotional / romantic real photos of people, tasteful
#   (others) - photos that fit the post's subject
PICTURE_STYLE = {"anahad": "art", "satya": "art", "samay": "art", "mrityunjay": "mood"}

PHOTO_RULES = {
    None: """And "photo_queries": 3 different ENGLISH searches (2 to 4 words each) for stock-photo sites, for photos
that fit THIS post's own subject: (1) the main thing the post is about, (2) a real place or scene, in
India where it fits, (3) a symbol or a mood of the post. Only things a camera can photograph. Make them
specific to the post (not general words like "spiritual" or "meditation" unless the post is about that),
and different from the searches of the other posts.
The KIND of picture also follows the post: a story of gods, rishis or old times -> add "painting" or
"art" to one search (old Indian paintings); a lesson about life or the mind -> real photos; the mood of
the post decides the light: serious, deep or sad -> words like "dark", "lamp", "night", "mist";
hopeful or joyful -> "sunrise", "bright", "flowers". Do not use one fixed style for every post.""",
    "art": """And "photo_queries": 3 different ENGLISH searches (2 to 4 words each) for DIGITAL ART on an image site.
This profile's pictures are striking spiritual digital art: glowing figures on dark or cosmic
backgrounds - Shiva, Kali, Bhairav, Durga, Hanuman, rishis, meditation with light and chakras, galaxies,
the third eye, yantras, sacred fire, Om. Searches: (1) the deity, figure or symbol at the heart of THIS
post (e.g. "shiva cosmic", "kali goddess dark"), (2) a mystic or cosmic scene that carries the post's
idea (e.g. "meditation galaxy light", "chakra energy"), (3) one symbol or the mood of the post. Put one
word like "art", "cosmic", "glowing", "dark" or "divine" where it fits. Specific to this post and
different from the searches of the other posts; no words a picture cannot show.""",
    "mood": """And "photo_queries": 3 different ENGLISH searches (2 to 4 words each) for stock-photo sites. This
profile's pictures are emotional real photos of people: (1) a portrait that shows the feeling of THIS
post (e.g. "indian woman tears", "man thinking alone", "woman smiling window"), (2) if the post is about
love, longing or a relationship, a couple ("couple romantic evening", "couple holding hands"); otherwise
a scene of its mood ("rain window night", "moonlit night", "lonely road"), (3) a symbol of the post's
subject. Tasteful pictures: no revealing clothes. Specific to this post and different from the other
posts' searches.""",
}


UNSPLASH_H = {"Authorization": f"Client-ID {UNSPLASH_KEY}", "Accept-Version": "v1"}


def _unsplash(q, n, page=1):
    """Unsplash wants its photos shown from its own links (not copied), the photographer named,
    and its 'download' link called when a photo is used (done in pick_photos, only for the ones kept)"""
    r = requests.get("https://api.unsplash.com/search/photos", timeout=20, headers=UNSPLASH_H,
                     params={"query": q, "per_page": n, "page": page, "content_filter": "high"})
    if not r.ok:
        log("Unsplash", r.status_code, r.text[:120])
        return []
    out = []
    for p in r.json().get("results", [])[:n]:
        u = p.get("user") or {}
        out.append({"source": "unsplash", "ref": f"unsplash:{p['id']}", "link": p["urls"]["regular"],
                    "download": (p.get("links") or {}).get("download_location"),
                    "credit": f"Photo: {u.get('name') or ''} / Unsplash",
                    "page": (p.get("links") or {}).get("html") or ""})
    return out


def _wikimedia(q, n, page=1, again=True):
    """Wikimedia Commons: no key needed; many photos ask for the author's name and the licence"""
    r = requests.get("https://commons.wikimedia.org/w/api.php", timeout=25,
                     headers={"User-Agent": "MedioraPosts/1.0 (own Facebook posts; github.com/JainEnclave)"},
                     params={"action": "query", "format": "json", "generator": "search",
                             "gsrsearch": f"{q} filetype:bitmap", "gsrnamespace": 6, "gsrlimit": n * 2,
                             "gsroffset": (page - 1) * n * 2,
                             "prop": "imageinfo", "iiprop": "url|size|mime|extmetadata", "iiurlwidth": 1080})
    if not r.ok:
        log("Wikimedia", r.status_code, r.text[:120])
        return []
    data = r.json()
    pages = sorted((data.get("query") or {}).get("pages", {}).values(), key=lambda x: x.get("index", 0))
    if not pages:
        if again and "too-busy" in str(data.get("error", {}).get("code", "")):
            time.sleep(5)  # Wikimedia's search is sometimes busy for a moment: ask once more
            return _wikimedia(q, n, page, again=False)
        if page > 1:  # fewer results than that page: take the first page
            return _wikimedia(q, n, 1, again)
        log("Wikimedia: nothing found", str(data)[:200])
    out = []
    for pg in pages:
        ii = (pg.get("imageinfo") or [{}])[0]
        if ii.get("mime") not in ("image/jpeg", "image/png") or min(ii.get("width", 0), ii.get("height", 0)) < 800:
            continue
        meta = ii.get("extmetadata") or {}
        artist = _strip_html((meta.get("Artist") or {}).get("value"))[:80]
        lic = _strip_html((meta.get("LicenseShortName") or {}).get("value"))[:40]
        out.append({"source": "wikimedia", "ref": f"wikimedia:{pg.get('pageid')}",
                    "get": ii.get("thumburl") or ii.get("url"),
                    "credit": f"Photo: {artist or 'Wikimedia Commons'} / Wikimedia Commons" + (f", {lic}" if lic else ""),
                    "page": ii.get("descriptionurl") or ""})
        if len(out) == n:
            break
    return out


def _queries(query):
    """the post's photo searches: "a | b | c" (old posts: one search)"""
    qs = [q.strip()[:60] for q in re.split(r"\s*\|\s*", query or "") if q.strip()]
    return qs[:3] or ["indian spiritual"]


def find_photos(query, avoid=None, style=None):
    """up to PHOTOS_TOTAL photos for the post's searches, none used before, mixed between the sites
    and the searches"""
    import random

    qs = _queries(query)
    if style == "art" and PIXABAY_KEY:
        # the other sites have almost no such art; Pixabay photos only fill up if art runs short
        sites = [_pixabay_art, _pixabay]
    else:
        sites = [f for f, ok in ((_unsplash, UNSPLASH_KEY), (_pixabay, PIXABAY_KEY), (_pexels, PEXELS_KEY),
                                 (_wikimedia, style != "mood")) if ok]
    lists = []
    for f in sites:
        # Unsplash allows 50 searches an hour: only the first search there; the others everywhere
        for q in (qs[:1] if f is _unsplash else qs):
            try:
                found = f(q, PER_QUERY, random.randint(1, 3))
                if not found:
                    found = f(q, PER_QUERY, 1)
            except (requests.RequestException, ValueError, KeyError) as e:
                log(f.__name__, e)
                found = []
            random.shuffle(found)
            lists.append(found)
    skip = set(avoid or ())
    out = []
    if style == "art" and PIXABAY_KEY:  # art first, all of it, before any photo
        n_art = len(qs)
        art, photo = lists[:n_art], lists[n_art:]
        for group in (art, photo):
            while len(out) < PHOTOS_TOTAL and any(group):
                for lst in group:
                    while lst:
                        ph = lst.pop(0)
                        if ph["ref"] in skip or ph["page"] in skip:
                            continue
                        skip.add(ph["ref"])
                        out.append(ph)
                        break
                    if len(out) >= PHOTOS_TOTAL:
                        break
        return out
    while len(out) < PHOTOS_TOTAL and any(lists):
        for lst in lists:  # one from each site/search in turn
            while lst:
                ph = lst.pop(0)
                if ph["ref"] in skip or ph["page"] in skip:
                    continue
                skip.add(ph["ref"])
                out.append(ph)
                break
            if len(out) >= PHOTOS_TOTAL:
                break
    return out


def pick_photos(query, test=False, style=None):
    """find_photos, leaving out the photos used before; the picked ones are marked used at once,
    so two posts written at the same time do not get the same photo"""
    used = used_refs()
    with _used_lock:
        avoid = set(used)
    photos = find_photos(query, avoid, style)
    with _used_lock:
        for ph in photos:
            used.add(ph["ref"])
    for ph in photos:  # Unsplash: its download link is called for a photo given to a post
        if ph.get("download") and not test:
            try:
                requests.get(ph["download"], headers=UNSPLASH_H, timeout=15)
            except requests.RequestException:
                pass
    return photos


def save_photos(day, acc_id, slot, query, old):
    """Pixabay, Pexels and Wikimedia photos are made 1080 px JPEG and kept in Supabase (Pixabay links
    do not last); Unsplash photos stay on Unsplash's own links, as Unsplash asks"""
    from PIL import Image, ImageOps

    remove_photos([p["path"] for p in old or [] if p.get("path") and not p["path"].startswith("ext:")])
    saved = []
    stamp = int(time.time())
    for i, ph in enumerate(pick_photos(query, style=PICTURE_STYLE.get(acc_id))):
        item = {"source": ph["source"], "credit": ph["credit"], "page": ph["page"], "ref": ph["ref"]}
        if ph.get("link"):
            saved.append({**item, "path": f"ext:{ph['source']}:{stamp}-{i}", "link": ph["link"]})
            continue
        try:
            r = requests.get(ph["get"], timeout=30,
                             headers={"User-Agent": "MedioraPosts/1.0 (own Facebook posts)"})
            r.raise_for_status()
            im = ImageOps.exif_transpose(Image.open(io.BytesIO(r.content))).convert("RGB")
            im.thumbnail((1600, 1600))
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=86)
            path = f"{day}/{acc_id}-{slot}-{stamp}-{i}.jpg"
            up = storage("POST", f"object/{BUCKET}/{path}", data=buf.getvalue(),
                         headers={"Content-Type": "image/jpeg", "x-upsert": "true"})
            if not up.ok:
                log("photo upload", up.status_code, up.text[:120])
                continue
            saved.append({**item, "path": path})
        except Exception as e:  # noqa: BLE001 - one bad photo must not stop the post
            log("photo", e)
    return saved


def cleanup_photos():
    """photos of posts older than KEEP_PHOTO_DAYS are removed"""
    cutoff = (datetime.now(IST) - timedelta(days=KEEP_PHOTO_DAYS)).date().isoformat()
    old = sb("GET", "social_drafts", {"select": "id,photos", "for_date": f"lt.{cutoff}",
                                      "photos": "neq.[]", "limit": "200"})
    for d in old:
        remove_photos([p["path"] for p in d.get("photos") or [] if p.get("path") and not p["path"].startswith("ext:")])
        sb("PATCH", "social_drafts", {"id": f"eq.{d['id']}"}, {"photos": [], "photo_pick": None, "photo_crop": None,
                                                         "photo_more": []})


# ------------------------------------------------------------------ writing --
def examples(acc_id):
    rows = sb("GET", "social_stats", {
        "select": "text,views,engagement,comments,place",
        "account_id": f"eq.{acc_id}", "use_as_example": "eq.true",
        "views": "not.is.null", "order": "views.desc", "limit": "40",
    })
    seen, out = set(), []
    for r in rows:
        t = (r.get("text") or "").strip()
        k = re.sub(r"\s+", " ", t)[:60]
        if len(t) < 20 or k in seen:
            continue
        seen.add(k)
        out.append(r)
        if len(out) == 10:
            break
    return out


def recent_lines(acc_id, day):
    since = (datetime.fromisoformat(day) - timedelta(days=21)).date().isoformat()
    rows = sb("GET", "social_drafts", {
        "select": "body", "account_id": f"eq.{acc_id}", "for_date": f"gte.{since}",
        "status": "in.(ready,approved,posted)", "order": "for_date.desc", "limit": "40",
    })
    out = [re.sub(r"\s+", " ", r["body"] or "")[:120] for r in rows if r.get("body")]
    try:  # posts that left the app (posted, or 11 PM): their first line is kept (SQL 26)
        mem = sb("GET", "social_memory", {"select": "line", "account_id": f"eq.{acc_id}", "for_date": f"gte.{since}",
                                          "order": "for_date.desc", "limit": "40"})
        out += [m["line"] for m in mem if m.get("line")]
    except Exception as e:  # noqa: BLE001
        log("recent lines (memory)", e)
    return out[:60]


# Every post gets its own form and way of writing. The form turns with the date, the slot and the
# profile, so two posts of a day never share one and the same profile gets a different form each day.
LONG_FORMS = [
    "एक सच्ची-सी लगने वाली घटना या अपना अनुभव ('कल एक साधक मिले...'), उससे निकली सीख",
    "प्रश्न-उत्तर: किसी मित्र/पाठक का प्रश्न और उसका विस्तार से उत्तर",
    "किसी श्लोक, चौपाई या सूत्र की व्याख्या: पहले मूल पंक्ति, फिर अर्थ, फिर आज के जीवन से जोड़",
    "बिंदुवार बातें (जैसे 5 या 7 संकेत/तथ्य), हर बिंदु पर 2-4 पंक्तियाँ",
    "पौराणिक कथा को अपने शब्दों में सुनाना और उसका छिपा अर्थ खोलना",
    "आम धारणा बनाम सत्य: लोग क्या मानते हैं और असल में क्या है",
    "आज के समय पर सीधी, थोड़ी तीखी टिप्पणी या व्यंग्य, फिर शास्त्र की दृष्टि",
    "दो लोगों का संवाद (गुरु-शिष्य, पिता-पुत्र या दो मित्र) और अंत में सार",
    "पाठक से सीधी बात, जैसे पत्र या मन की बात ('आप में से बहुत लोग पूछते हैं...')",
    "एक साधना/अभ्यास का सरल तरीका, किन बातों का ध्यान रखें और किन गलतियों से बचें",
]
SHORT_FORMS = [
    "दो पंक्ति की शायरी",
    "चार पंक्ति की शायरी या कविता जैसी पंक्तियाँ",
    "एक पंक्ति का गहरा विचार और उसके नीचे एक छोटी पंक्ति",
    "कबीर/रहीम जैसे भाव का अपना दोहा-नुमा विचार (किसी कवि का असली दोहा नहीं)",
    "छोटा-सा अनुभव या बात, 3-5 पंक्तियों में",
    "भक्ति भरा नमन या स्तुति, 2-4 पंक्तियाँ, हर दिन किसी और ज्योतिर्लिंग/देवता/रूप पर",
    "जीवन पर हल्की-सी चुटकी जो सोचने पर मजबूर करे",
]

HUMAN_RULES = """How to sound like the real person, not like AI (very important):
- Copy the HABITS of the example posts: their spellings (for example "नही" without the dot, if they write it
  so), their "....", "!!", "???", emojis and the way their lines break. Small imperfections are fine.
- Mix short and long sentences. Some sentences may be incomplete, like people really write.
- Do NOT use these AI habits: "आइए जानते हैं", "आइए समझते हैं", "गहराई में उतरें", "निष्कर्ष:" as a heading
  (unless the examples use it), "यह केवल ... नहीं, बल्कि ...", "महत्वपूर्ण है कि", "अंततः", "संक्षेप में",
  a heading on every part, the same opening pattern every day, many — dashes, bold or markdown.
- Write as a person who believes and has lived this; no textbook tone, no "as an AI".
- Each post must open in a fresh way (not "सावधान:" every time, not always a question)."""


# The profile's own longer writings (series, stories, dialogues) that Maadhav marked to learn the voice
# from: social_stats rows with source='style'. They show how he writes, not what number comes next.
# सत्य कहूं तो: a question-answer or dialogue post may be a शिव - महाकाल dialogue (शिव asks, महाकाल answers),
# in his way of writing; no series number.
SHIV_ACCOUNT = "satya"
SHIV_NOTE = ("इस profile पर प्रश्न-उत्तर या संवाद वाली पोस्ट में प्रश्न पूछने वाले शिव और उत्तर देने वाले महाकाल हो सकते हैं "
             "('शिव:' / 'महाकाल:' या कथा के बीच उद्धरण में संवाद), बिल्कुल नीचे दी गई इनकी अपनी पोस्ट्स की तरह। "
             "कोई भाग-संख्या या series नंबर मत लिखो।")


def style_examples(acc_id, day, n=3):
    rows = sb("GET", "social_stats", {"select": "text", "account_id": f"eq.{acc_id}",
                                      "source": "eq.style", "order": "key.asc", "limit": "60"})
    rows = [r for r in rows if len((r.get("text") or "").strip()) > 200]
    if not rows:
        return []
    d = datetime.fromisoformat(day).toordinal()  # a different few each day
    return [rows[(d * n + k) % len(rows)]["text"] for k in range(min(n, len(rows)))]


def forms_for(acc, day, count, long_profile):
    forms = LONG_FORMS if long_profile else SHORT_FORMS
    d = datetime.fromisoformat(day).toordinal()
    seed = sum(ord(c) for c in acc["id"])
    return [forms[(d * 3 + seed + k * (len(forms) // 2 + 1)) % len(forms)] for k in range(count)]


def write_posts(acc, day, count, trend_list, slots=None, source=None):
    slots = list(slots or range(1, count + 1))
    ex = examples(acc["id"])
    ex_text = "\n\n".join(
        f"--- उदाहरण {i + 1} (views {r['views']:,}, engagement {r.get('engagement') or 0:,}, "
        f"comments {r.get('comments') or 0}) ---\n{r['text'][:1800]}"
        for i, r in enumerate(ex)
    ) or "(अभी कोई उदाहरण नहीं)"
    recent = "\n".join(f"- {x}" for x in recent_lines(acc["id"], day)) or "(कुछ नहीं)"
    tag_rule = {
        "start": f"Do not write the hashtag {acc['hashtag']} yourself; it is added at the very top later.",
        "end": f"Do not write the hashtag {acc['hashtag']} yourself; it is added at the end later. "
               "End the post with a short closing line and one or two emojis such as 🙏🏻 or 🔱.",
        "none": "Do not add hashtags.",
    }[acc.get("hashtag_pos") or "none"]
    rules = [length_rule(acc, sl) for sl in slots[:count]]
    rule = length_rule(acc)
    forms = forms_for(acc, day, count, bool(rule))
    style = style_examples(acc["id"], day)
    shiv_ex = ""
    if style:
        shiv_ex = ("\n\nMore of this profile's OWN writings (longer pieces, stories, series, dialogues). Learn the "
                   "voice, the way of telling, the words, the line breaks and the depth from them; new subject, "
                   "your own words, no series or part number:\n" +
                   "\n\n".join(f"--- लेख {i + 1} ---\n{t[:3000]}" for i, t in enumerate(style)))
    if acc["id"] == SHIV_ACCOUNT:
        shiv_ex = "\n\n" + SHIV_NOTE + shiv_ex
    form_lines = "\n".join(f"Post {k + 1}: {f}" for k, f in enumerate(forms))
    if rule and len(set(rules)) > 1:
        length_line = ("\nLENGTH (each post has its own): " +
                       "; ".join(f"Post {k + 1} must be {range_text(r)}" for k, r in enumerate(rules) if r) +
                       ". A short post is complete in itself: question, 2 lines of opening, 3 points, one "
                       "striking closing line. The examples below are SHORTENED with '...'.")
    else:
        length_line = (f"\nLENGTH: each post must be {range_text(rule)}. The examples below are SHORTENED "
                       "with '...'; the real posts are that long, so write full, detailed posts."
                       if rule else "")
    source_rule = ""
    if source:
        # a post from a video's transcript
        how = ("This is the profile's OWN video: its words, examples and lines may be used, put into a good "
               "written post." if source.get("own") else
               "This is SOMEONE ELSE's video: take only its subject and its ideas; write everything in your own "
               "words and your own examples. Do not copy its sentences, and do not name the video or its speaker.")
        if source.get("kind") == "text":  # the admin's own text
            how = ("This is the profile owner's OWN writing: keep its ideas, its words and its best lines; "
                   "shape it into a good post of this profile (length, style, hashtag). Do not add new claims."
                   if source.get("own") else
                   "This text is from SOMEWHERE ELSE: take only its subject and its ideas; write everything in "
                   "your own words and examples. Do not copy its sentences, and do not name its writer.")
            source_rule = (f"\n\nSUBJECT OF THIS POST: the text below. {how}\n"
                           f"--- text ---\n{source['text'][:12000]}\n--- end ---")
        else:
            source_rule = (f"\n\nSUBJECT OF THIS POST: the video below (its transcript). {how}\n"
                           f"--- transcript ---\n{source['text'][:12000]}\n--- end ---")
    photo_rule = PHOTO_RULES.get(PICTURE_STYLE.get(acc["id"]), PHOTO_RULES[None])
    rule6 = (("The post is on the subject of the text above." if source.get("kind") == "text" else
              "The post is on the subject of the video above.") if source else
             f"The {count} posts must be on different subjects, and on subjects not written in the last 3 weeks.")
    trend_rule = ""
    if acc.get("use_trends") and trend_list:
        trend_rule = ("\nToday's trending searches in India: " + "; ".join(trend_list) +
                      "\nUse one of these ONLY if it truly fits the subjects above; otherwise ignore them all.")
    prompt = f"""You write Facebook posts for the profile "{acc['name']}". Write {count} NEW post(s) in Hindi
(Devanagari script) for {day}.

Subjects of this profile: {acc.get('topics') or ''}
Style of this profile: {acc.get('style') or ''}{length_line}

These are the profile's own posts that got the MOST views. Write in the same voice, form, length and kind
of opening line, so that people react the same way. Do NOT copy or lightly rephrase them: new subject or
new angle, your own words.
{ex_text}

Posts already written in the last 3 weeks (do not repeat these subjects or opening lines):
{recent}
{trend_rule}{source_rule}

FORM of each post (each one is written in its own form and in its own way of speaking; if a form does
not suit this profile's subjects, take the nearest form that suits them):
{form_lines}{shiv_ex}

{HUMAN_RULES}

Rules:
1. Each post is complete and ready to paste. Plain text: no markdown, no ** or headings with #.
2. {tag_rule}
3. Nothing sexually explicit or erotic. Love, relationships and the spiritual view of man and woman are fine
   when written with dignity.
4. No health or medical claims as facts (no cures, no "this makes you younger"), no hate against any group,
   no fake quotes of real people.
5. If you quote a shloka or a scripture, quote it correctly or do not quote it.
6. {rule6}

For each post also give "card_line": one striking line from the post (8 to 25 words, no hashtag) for a
picture card, with 1 to 3 key words wrapped in *stars*.
{photo_rule}

Answer ONLY with JSON: {{"posts": [{{"body": "...", "card_line": "...", "photo_queries": ["...", "...", "..."]}}]}}"""
    data = gemini_json(prompt)
    posts = data.get("posts") if isinstance(data, dict) else data
    out = []
    for p in posts or []:
        body = (p.get("body") or "").strip() if isinstance(p, dict) else ""
        if len(body) < 15:
            continue
        pq = p.get("photo_queries") or [p.get("photo_query") or ""]
        if isinstance(pq, str):
            pq = [pq]
        post = {
            "body": place_hashtag(body, acc.get("hashtag"), acc.get("hashtag_pos")),
            "card_line": (p.get("card_line") or "").replace("#", "").strip()[:400],
            # the 3 searches, kept as "a | b | c"
            "photo_query": " | ".join(str(q).strip()[:60] for q in pq[:3] if str(q).strip())[:200],
        }
        out.append(post)
    if not out:
        raise RuntimeError("Gemini gave no usable post")
    out = out[:count]
    out = [fit_length(acc, p, r) if r else p for p, r in zip(out, rules + [rule] * len(out))]
    return out


def old_photos(acc_id, day, slot):
    rows = sb("GET", "social_drafts", {"select": "photos", "account_id": f"eq.{acc_id}",
                                       "for_date": f"eq.{day}", "slot": f"eq.{slot}"})
    return (rows[0].get("photos") if rows else None) or []


def save(acc_id, day, slot, post):
    photos = save_photos(day, acc_id, slot, post.get("photo_query"), old_photos(acc_id, day, slot))
    sb("POST", "social_drafts", {"on_conflict": "account_id,for_date,slot"}, {
        "account_id": acc_id, "for_date": day, "slot": slot, "body": post["body"],
        "card_line": post["card_line"], "status": "ready", "error": None, "updated_at": now(),
        "approved_at": None, "posted_at": None, "photos": photos,
        "photo_pick": photos[0]["path"] if photos else None, "photo_crop": None, "photo_more": [],
    }, prefer="resolution=merge-duplicates,return=representation")


def fail(acc_id, day, slot, msg):
    sb("POST", "social_drafts", {"on_conflict": "account_id,for_date,slot"}, {
        "account_id": acc_id, "for_date": day, "slot": slot, "status": "error",
        "error": msg[:500], "updated_at": now(),
    }, prefer="resolution=merge-duplicates,return=representation")


def run_day(day):
    accounts = sb("GET", "social_accounts", {"select": "*", "active": "eq.true", "order": "sort.asc"})
    have = sb("GET", "social_drafts", {"select": "id,account_id,slot,status", "for_date": f"eq.{day}"})
    done = {(d["account_id"], d["slot"]) for d in have if d["status"] not in ("writing", "error")}
    try:  # posted posts left the app (SQL 26): never write them again
        done |= {(m["account_id"], m["slot"]) for m in sb("GET", "social_memory", {
            "select": "account_id,slot", "for_date": f"eq.{day}", "how": "eq.posted"})}
    except Exception as e:  # noqa: BLE001
        log("posted posts (memory)", e)
    trend_list = trends() if any(a.get("use_trends") for a in accounts) else []
    made, problems = 0, []

    def one(acc):
        slots = [s for s in SLOTS if (acc["id"], s) not in done]
        if not slots:
            return 0, None
        log(f"{acc['name']}: writing {len(slots)} post(s) for {day}")
        try:
            posts = write_posts(acc, day, len(slots), trend_list, slots)
            for slot, post in zip(slots, posts):
                save(acc["id"], day, slot, post)
            for slot in slots[len(posts):]:
                fail(acc["id"], day, slot, "Gemini wrote fewer posts. Press 'Write again'.")
            log(f"{acc['name']}: done")
            return len(posts), None
        except Exception as e:  # noqa: BLE001 - one profile's problem must not stop the others
            log(f"{acc['name']}: {e}")
            for slot in slots:
                fail(acc["id"], day, slot, str(e))
            return 0, acc["name"]

    # all profiles at the same time, so the day's posts are ready in a few minutes
    with ThreadPoolExecutor(max_workers=max(1, len(accounts))) as ex:
        for n, bad in ex.map(one, accounts):
            made += n
            if bad:
                problems.append(bad)
    try:
        cleanup_photos()
    except Exception as e:  # noqa: BLE001
        log("photo cleanup", e)
    # extra posts (from a transcript, Post 3, 4, ...) set to "write again" with the whole day
    for d in have:
        if d["slot"] not in SLOTS and d["status"] == "writing" and d.get("id"):
            made += 1 if run_one(d["id"]) == 0 else 0
    log(f"done: {made} post(s), problems: {problems}")
    if made:
        notify(None, "आज की posts तैयार हैं", f"{made} नई posts approval के लिए तैयार हैं।", "/")
    elif problems:
        notify(None, "Posts नहीं बन पाईं", "Gemini से posts नहीं बनीं। App में 'Write again' दबाएँ।", "/")
    return 0 if made or not problems else 1


def run_one(draft_id):
    rows = sb("GET", "social_drafts", {"select": "*", "id": f"eq.{draft_id}"})
    if not rows:
        log("post not found")
        return 1
    d = rows[0]
    acc = sb("GET", "social_accounts", {"select": "*", "id": f"eq.{d['account_id']}"})[0]
    try:
        source = None
        if d.get("source_transcript_id"):  # a post from a video's transcript
            tr = sb("GET", "transcripts", {"select": "transcript", "id": f"eq.{d['source_transcript_id']}"})
            if not tr or not (tr[0].get("transcript") or "").strip():
                raise RuntimeError("The transcript of this post is not there any more")
            source = {"text": tr[0]["transcript"], "own": bool(d.get("source_own"))}
        elif (d.get("source_text") or "").strip():  # a post from the admin's own text (SQL 27)
            source = {"text": d["source_text"], "own": bool(d.get("source_own")), "kind": "text"}
        trend_list = trends() if acc.get("use_trends") and not source else []
        post = write_posts(acc, d["for_date"], 1, trend_list, [d["slot"]], source)[0]
        save(d["account_id"], d["for_date"], d["slot"], post)
        return 0
    except Exception as e:  # noqa: BLE001
        log(e)
        sb("PATCH", "social_drafts", {"id": f"eq.{draft_id}"}, {"status": "error", "error": str(e)[:500],
                                                                 "updated_at": now()})
        return 1


def main():
    if JOB.startswith("test_photos:"):
        # only shows which photos would be found (nothing is saved)
        q, style = JOB[12:], None
        if q.startswith(("art:", "mood:")):  # test_photos:art:a | b | c
            style, q = q.split(":", 1)
        for ph in pick_photos(q, test=True, style=style):
            log(ph["source"], ph["ref"], ph["credit"], ph.get("get") or ph.get("link"))
        return 0
    import heartbeat
    heartbeat.start("social_drafts", {"status": "eq.writing"})
    if JOB.startswith("draft:"):
        return run_one(JOB[6:])
    if JOB.startswith("drafts:"):  # posts from a transcript, one per chosen profile, at the same time
        ids = [x for x in JOB[7:].split(",") if x]
        with ThreadPoolExecutor(max_workers=max(1, len(ids))) as ex:
            res = list(ex.map(run_one, ids))
        if any(r == 0 for r in res):
            notify(None, "वीडियो से posts तैयार", f"{res.count(0)} post(s) approval के लिए तैयार हैं।", "/")
        return 0 if all(r == 0 for r in res) else 1
    day = JOB[5:] if JOB.startswith("date:") else datetime.now(IST).date().isoformat()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        log("wrong date", day)
        return 1
    return run_day(day)


if __name__ == "__main__":
    sys.exit(main())
