"""A2 test: a 20-30 s Animated Graphics sample reel in each theme.
Azure voice (timing drives each scene) + HyperFrames graphics + new word-box captions
+ generated music + the normal final mix. Prints only timings and counts (no keys, no personal data)."""
import json
import os
import sys
import time
from pathlib import Path

os.environ.setdefault("SUPABASE_URL", "http://unused.local")
os.environ.setdefault("SUPABASE_SERVICE_ROLE_KEY", "unused")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import make_video as mv  # noqa: E402
import graphics as G     # noqa: E402

mv.progress = lambda *a, **k: None

SCENES = [
    ("सुबह 5 बजे उठने का असली जादू, एक छोटी आदत जो पूरा दिन बदल देती है।",
     "headline", {"kicker": "सुबह की आदत", "title": "सुबह 5 बजे उठने का असली जादू",
                  "sub": "एक छोटी आदत, जो पूरा दिन बदल देती है"}),
    ("क्या सच में जल्दी उठना ज़रूरी है? ज़रूरी नहीं, पर सुबह का शांत समय सिर्फ़ आपका होता है।",
     "qa", {"question": "क्या सच में जल्दी उठना ज़रूरी है?",
            "answer": "ज़रूरी नहीं, पर सुबह का शांत समय सिर्फ़ आपका होता है।"}),
    ("रोज़ का सिर्फ़ एक घंटा, साल में पूरे 365 घंटे बन जाता है।",
     "number", {"title": "हर दिन सिर्फ़ 1 घंटा", "value": "365", "unit": "घंटे हर साल",
                "label": "रोज़ का एक घंटा, साल में पूरे 365 घंटे बन जाता है।"}),
    ("शुरुआत के तीन कदम: रात दस बजे तक सो जाइए, अलार्म बिस्तर से दूर रखिए, और उठते ही एक गिलास पानी।",
     "steps", {"title": "शुरुआत के 3 कदम",
               "items": ["रात 10 बजे तक सो जाइए", "अलार्म बिस्तर से दूर रखिए", "उठते ही एक गिलास पानी"]}),
    ("सुबह के चार अच्छे काम: ध्यान, टहलना, पढ़ना और दिन की योजना।",
     "list", {"title": "सुबह के 4 अच्छे काम", "items": ["10 मिनट ध्यान", "थोड़ा टहलना", "कुछ पन्ने पढ़ना",
                                                      "दिन की योजना"]}),
    ("देर से उठने पर भागदौड़ और थकान, जल्दी उठने पर सुकून और ताज़गी।",
     "compare", {"title": "फ़र्क साफ़ दिखता है",
                 "left": {"label": "देर से उठना", "points": ["भागदौड़", "जल्दबाज़ी", "थकान"]},
                 "right": {"label": "जल्दी उठना", "points": ["सुकून", "समय", "ताज़गी"]}}),
    ("तो आज ही अलार्म पाँच बजे का लगाइए।",
     "phone", {"app": "अलार्म", "time": "5:00", "lines": ["उठिए! आज का दिन आपका है", "पानी पीना न भूलें"]}),
    ("ऐसी और बातों के लिए फ़ॉलो कीजिए।",
     "follow", {"name": "Mediora", "handle": "@mediora", "cta": "Follow करें"}),
]
SUB_COLOURS = {  # (text, box, spoken word) — box colour = the theme's main colour
    "steel": ("#1F2A37", "#4D667F", "#FFFFFF"),
    "orange": ("#3A2314", "#F07A1E", "#FFFFFF"),
    "dark": ("#F2F5F8", "#E8913A", "#FFFFFF"),
}
PAUSE = 0.45
LOGO = Path(__file__).resolve().parent.parent / "graphics" / "logo-default.png"


def main():
    out_dir = Path("samples")
    out_dir.mkdir(exist_ok=True)
    work = Path("work_gfx")
    work.mkdir(exist_ok=True)
    report = {}

    t = time.time()
    items = [(text, mv.VOICES["ai_male"], "+0%", "+0Hz") for text, _, _ in SCENES]
    spoken = mv.azure_sentences(items, work)
    report["voice_seconds"] = round(time.time() - t, 1)
    report["voice_chars"] = sum(len(x[0]) for x in items)

    # each scene lasts as long as its sentence + a short pause
    durs, pads, all_words, start = [], [], [], 0.0
    for i, (wav, words) in enumerate(spoken):
        d = round(mv.media_duration(wav) + PAUSE, 3)
        p = work / f"pad_{i:02d}.wav"
        mv.to_wav(wav, p, pad_to=d)
        durs.append(d)
        pads.append(p)
        all_words.append((start, words))
        start += d
    total = round(start, 3)
    narration = work / "narration.wav"
    mv.concat_files(pads, narration)
    report["total_seconds"] = total
    report["words_timed"] = sum(len(w) for _, w in all_words)

    music = mv.make_music(total, work, False)

    for theme in ("steel", "orange", "dark"):
        for W, H in ((1080, 1920),) + (((1920, 1080),) if theme == "steel" else ()):
            tag = f"{theme}_{'reel' if H > W else 'long'}"
            scenes, s0 = [], 0.0
            for (_, design, fields), d in zip(SCENES, durs):
                scenes.append({"design": design, "fields": fields, "start": s0, "dur": d})
                s0 += d
            html = G.composition(scenes, W, H, theme, logo_src="logo.png")
            silent = work / f"{tag}_silent.mp4"
            r_sec = G.render(html, silent, work / tag, quality="standard", files={"logo.png": LOGO})
            groups = []
            for off, words in all_words:
                groups += mv.word_groups(words, off, 4 if H > W else 6)
            ass = work / f"{tag}.ass"
            tc, bc, ac = SUB_COLOURS[theme]
            mv.write_ass_wordbox(groups, W, H, ass, text=tc, box=bc, active=ac, outline=False, bottom=0.10)
            t = time.time()
            mv.final_mix(str(silent), str(narration), str(music), str(ass), total, H > W, False,
                         str(out_dir / f"{tag}.mp4"), photo_look=False)
            report[tag] = {"render_seconds": round(r_sec, 1), "mix_seconds": round(time.time() - t, 1),
                           "mb": round((out_dir / f"{tag}.mp4").stat().st_size / 1e6, 2)}
            print(tag, report[tag], flush=True)
    print("REPORT", json.dumps(report), flush=True)
    (out_dir / "report.json").write_text(json.dumps(report, indent=1))


if __name__ == "__main__":
    main()
