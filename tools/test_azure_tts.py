"""Test (nothing saved): Azure Speech with Madhur and Swara, one Hindi sentence each, with word timing.
The key is never printed (the repo and its logs are public)."""
import os
import wave

import azure.cognitiveservices.speech as speechsdk

KEY = (os.environ.get("AZURE_SPEECH_KEY") or "").strip()
REGION = (os.environ.get("AZURE_SPEECH_REGION") or "").strip()
print("key set:", bool(KEY), "| region:", REGION or "(missing)")

TEXT = "नमस्ते, यह Azure की आवाज़ की एक छोटी जाँच है, और हर शब्द का समय भी देखा जा रहा है।"
for voice in ("hi-IN-MadhurNeural", "hi-IN-SwaraNeural"):
    cfg = speechsdk.SpeechConfig(subscription=KEY, region=REGION)
    cfg.speech_synthesis_voice_name = voice
    cfg.set_speech_synthesis_output_format(speechsdk.SpeechSynthesisOutputFormat.Riff24Khz16BitMonoPcm)
    out = f"{voice}.wav"
    syn = speechsdk.SpeechSynthesizer(speech_config=cfg, audio_config=speechsdk.audio.AudioOutputConfig(filename=out))
    words = []
    syn.synthesis_word_boundary.connect(lambda e: words.append(
        (e.text, e.audio_offset / 1e7, e.duration.total_seconds(), str(e.boundary_type).split(".")[-1])))
    r = syn.speak_text_async(TEXT).get()
    if r.reason != speechsdk.ResultReason.SynthesizingAudioCompleted:
        d = r.cancellation_details
        print(voice, "FAILED:", r.reason, d.reason, (d.error_details or "")[:200].replace(KEY, "***") if KEY else "")
        continue
    del syn
    with wave.open(out) as w:
        secs = w.getnframes() / w.getframerate()
    spoken = [w for w in words if w[3] == "Word"]
    print(f"{voice}: OK, audio {secs:.2f} s, {len(spoken)} words with timing")
    for t, a, d, _ in spoken:
        print(f"   {a:5.2f}s +{d:4.2f}s  {t}")
    ok = all(b[1] >= a[1] for a, b in zip(spoken, spoken[1:])) and spoken and spoken[-1][1] <= secs
    print("   timing in order and inside the audio:", bool(ok))
