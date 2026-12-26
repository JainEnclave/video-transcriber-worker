"""Posts tab: 2 new posts a day for each of your Facebook profiles, written by Gemini in the style
of that profile's 10 most-viewed posts. You approve them in the app and copy-paste them.

Runs from .github/workflows/social.yml:
  every day at about 9:00 (India)  -> today's missing posts of all active profiles
  JOB_ID "date:YYYY-MM-DD"         -> the missing posts of that day ("Write the day's posts")
  JOB_ID "draft:<id>"              -> this one post written again ("Write again")
"""

import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

from notify import notify

SUPABASE_URL = os.environ["SUPABASE_URL"].rstrip("/")
KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"].strip()
GEMINI_KEY = (os.environ.get("GEMINI_API_KEY") or "").strip()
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
        "gemini-2.5-flash",
        "gemini-flash-latest",
    ]
    if m
]


def log(*a):
    print(*a, flush=True)


def sb(method, table, params=None, body=None, prefer="return=representation"):
    r = requests.request(method, f"{SUPABASE_URL}/rest/v1/{table}", headers={**H, "Prefer": prefer},
                         params=params, json=body, timeout=30)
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
    return [re.sub(r"\s+", " ", r["body"] or "")[:120] for r in rows if r.get("body")]


def write_posts(acc, day, count, trend_list):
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
    trend_rule = ""
    if acc.get("use_trends") and trend_list:
        trend_rule = ("\nToday's trending searches in India: " + "; ".join(trend_list) +
                      "\nUse one of these ONLY if it truly fits the subjects above; otherwise ignore them all.")
    prompt = f"""You write Facebook posts for the profile "{acc['name']}". Write {count} NEW post(s) in Hindi
(Devanagari script) for {day}.

Subjects of this profile: {acc.get('topics') or ''}
Style of this profile: {acc.get('style') or ''}

These are the profile's own posts that got the MOST views. Write in the same voice, form, length and kind
of opening line, so that people react the same way. Do NOT copy or lightly rephrase them: new subject or
new angle, your own words.
{ex_text}

Posts already written in the last 3 weeks (do not repeat these subjects or opening lines):
{recent}
{trend_rule}

Rules:
1. Each post is complete and ready to paste. Plain text: no markdown, no ** or headings with #.
2. {tag_rule}
3. Nothing sexually explicit or erotic. Love, relationships and the spiritual view of man and woman are fine
   when written with dignity.
4. No health or medical claims as facts (no cures, no "this makes you younger"), no hate against any group,
   no fake quotes of real people.
5. If you quote a shloka or a scripture, quote it correctly or do not quote it.
6. The {count} posts must be on different subjects.

For each post also give "card_line": one striking line from the post (8 to 25 words, no hashtag) for a
picture card, with 1 to 3 key words wrapped in *stars*.

Answer ONLY with JSON: {{"posts": [{{"body": "...", "card_line": "..."}}]}}"""
    data = gemini_json(prompt)
    posts = data.get("posts") if isinstance(data, dict) else data
    out = []
    for p in posts or []:
        body = (p.get("body") or "").strip() if isinstance(p, dict) else ""
        if len(body) < 15:
            continue
        out.append({
            "body": place_hashtag(body, acc.get("hashtag"), acc.get("hashtag_pos")),
            "card_line": (p.get("card_line") or "").replace("#", "").strip()[:400],
        })
    if not out:
        raise RuntimeError("Gemini gave no usable post")
    return out[:count]


def save(acc_id, day, slot, post):
    sb("POST", "social_drafts", {"on_conflict": "account_id,for_date,slot"}, {
        "account_id": acc_id, "for_date": day, "slot": slot, "body": post["body"],
        "card_line": post["card_line"], "status": "ready", "error": None, "updated_at": now(),
    }, prefer="resolution=merge-duplicates,return=representation")


def fail(acc_id, day, slot, msg):
    sb("POST", "social_drafts", {"on_conflict": "account_id,for_date,slot"}, {
        "account_id": acc_id, "for_date": day, "slot": slot, "status": "error",
        "error": msg[:500], "updated_at": now(),
    }, prefer="resolution=merge-duplicates,return=representation")


def run_day(day):
    accounts = sb("GET", "social_accounts", {"select": "*", "active": "eq.true", "order": "sort.asc"})
    have = sb("GET", "social_drafts", {"select": "account_id,slot,status", "for_date": f"eq.{day}"})
    done = {(d["account_id"], d["slot"]) for d in have if d["status"] not in ("writing", "error")}
    trend_list = trends() if any(a.get("use_trends") for a in accounts) else []
    made, problems = 0, []
    for acc in accounts:
        slots = [s for s in SLOTS if (acc["id"], s) not in done]
        if not slots:
            continue
        log(f"{acc['name']}: writing {len(slots)} post(s) for {day}")
        try:
            posts = write_posts(acc, day, len(slots), trend_list)
            for slot, post in zip(slots, posts):
                save(acc["id"], day, slot, post)
                made += 1
            for slot in slots[len(posts):]:
                fail(acc["id"], day, slot, "Gemini wrote fewer posts. Press 'Write again'.")
        except Exception as e:  # noqa: BLE001 - one profile's problem must not stop the others
            log(f"{acc['name']}: {e}")
            problems.append(acc["name"])
            for slot in slots:
                fail(acc["id"], day, slot, str(e))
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
        post = write_posts(acc, d["for_date"], 1, trends() if acc.get("use_trends") else [])[0]
        sb("PATCH", "social_drafts", {"id": f"eq.{draft_id}"}, {
            "body": post["body"], "card_line": post["card_line"], "status": "ready", "error": None,
            "updated_at": now(),
        })
        return 0
    except Exception as e:  # noqa: BLE001
        log(e)
        sb("PATCH", "social_drafts", {"id": f"eq.{draft_id}"}, {"status": "error", "error": str(e)[:500],
                                                                 "updated_at": now()})
        return 1


def main():
    if JOB.startswith("draft:"):
        return run_one(JOB[6:])
    day = JOB[5:] if JOB.startswith("date:") else datetime.now(IST).date().isoformat()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        log("wrong date", day)
        return 1
    return run_day(day)


if __name__ == "__main__":
    sys.exit(main())
