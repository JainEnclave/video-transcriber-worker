# video-transcriber-worker

GitHub Actions worker for the Video Transcriber app.

- `.github/workflows/transcribe.yml` – started by the Supabase edge function with a `job_id`.
- `transcribe.py` – downloads/links the video, asks Gemini for a Hindi transcript, saves it to Supabase.
- `supabase-setup/` – SQL and edge function code to paste into the Supabase dashboard (reference copy).

Repository secrets: `GEMINI_API_KEY`, `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`, `IG_COOKIES`.
Optional repository variable: `GEMINI_MODEL`.
