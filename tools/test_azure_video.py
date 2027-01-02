"""Test (nothing saved): the video's Azure voice path — several sentences in one request, cut per
sentence with word timing, conversation pitch, and the silence trim. The key is never printed."""
import sys
import tempfile
from pathlib import Path

import make_video as M

M.progress = lambda *a, **k: None
sents = ["नमस्ते दोस्तों, आज हम एक छोटी सी बात करेंगे।",
         "क्या आप जानते हैं कि सुबह जल्दी उठने से दिन कितना बदल जाता है?",
         "पहला कदम: रात को समय पर सोइए।",
         "दूसरा कदम, सुबह उठते ही पानी पीजिए, और फ़ोन से थोड़ी दूरी रखिए।",
         "शिव: यह बात सच है।", "महाकाल: हाँ, बिल्कुल सच है।"]
items = [(t, "hi-IN-MadhurNeural", "+0%", "+0Hz") for t in sents[:4]]
items += [(sents[4].split(":", 1)[1].strip(), "hi-IN-MadhurNeural", "+0%", "+0Hz"),
          (sents[5].split(":", 1)[1].strip(), "hi-IN-MadhurNeural", "+0%", "-14Hz")]
with tempfile.TemporaryDirectory() as td:
    work = Path(td)
    out = M.azure_sentences(items, work)
    ok = True
    for (t, v, r, p), (seg, words) in zip(items, out):
        dur = M.media_duration(seg)
        w = work / (seg.stem + "_t.wav")
        M.trim_silence(seg, w)
        n = len(t.split())
        good = len(words) >= 0.85 * n and (not words or words[-1][1] <= dur + 0.05) and words[0][0] >= -0.01
        ok &= good
        print(f"{'OK ' if good else 'BAD'} {dur:5.2f}s -> {M.media_duration(w):5.2f}s trimmed | "
              f"{len(words)}/{n} words | first {words[0][0]:.2f}s last ends {words[-1][1]:.2f}s | pitch {p} | {t[:30]}")
    print("requests:", M.AZURE_STATS["requests"], "letters:", M.AZURE_STATS["chars"],
          "voice seconds:", round(M.AZURE_STATS["seconds"], 1))
    sys.exit(0 if ok else 1)
