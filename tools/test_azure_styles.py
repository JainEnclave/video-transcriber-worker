"""Which Hindi Azure voices have emotion styles (express-as)? Prints names and styles only."""
import os, requests
key, reg = os.environ["AZURE_SPEECH_KEY"].strip(), os.environ["AZURE_SPEECH_REGION"].strip()
r = requests.get(f"https://{reg}.tts.speech.microsoft.com/cognitiveservices/voices/list",
                 headers={"Ocp-Apim-Subscription-Key": key}, timeout=30)
print("HTTP", r.status_code)
for v in r.json():
    if v.get("Locale") == "hi-IN":
        print(v.get("ShortName"), "| styles:", v.get("StyleList") or "-", "| roles:", v.get("RolePlayList") or "-",
              "| type:", v.get("VoiceType"), "| tag:", (v.get("VoiceTag") or {}).get("TailoredScenarios", "-"))
