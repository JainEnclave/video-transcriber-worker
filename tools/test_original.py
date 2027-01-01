"""Test (nothing saved): transcript of a public YouTube video in the ORIGINAL language, and SRT lines."""
import sys
import transcribe as T

url = sys.argv[1]
dur = T.youtube_page_info(url)[1] or T.youtube_duration(url) or 60
text = T.transcribe_youtube_link(url, dur, T.build_prompt(False, True))
lang, text = T.take_language(text)
print("LANG:", lang)
print(T.clean(text)[:800])
