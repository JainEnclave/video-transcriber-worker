"""Check the Microsoft voices: which Hindi voices exist, and that a changed pitch works."""
import asyncio
import edge_tts


async def main():
    vs = await edge_tts.list_voices()
    print("hi-IN voices:", [(x["ShortName"], x["Gender"]) for x in vs if x["Locale"] == "hi-IN"])
    for v, p in [("hi-IN-MadhurNeural", "+0Hz"), ("hi-IN-MadhurNeural", "-14Hz"),
                 ("hi-IN-SwaraNeural", "+0Hz"), ("hi-IN-SwaraNeural", "+10Hz")]:
        c = edge_tts.Communicate("प्रश्न सरल है, उत्तर गूढ़ है।", v, pitch=p, boundary="WordBoundary")
        n = w = 0
        async for ch in c.stream():
            if ch["type"] == "audio":
                n += len(ch["data"])
            elif ch["type"] == "WordBoundary":
                w += 1
        print(v, p, "audio bytes", n, "words", w)

asyncio.run(main())
