// Supabase Edge Function: "transcribe"
// Deploy from Supabase Dashboard > Edge Functions > Deploy a new function > Via Editor.
// Name the function exactly: transcribe
// Turn OFF "Verify JWT" for this function (the app checks a PIN instead).
//
// Secrets needed (Edge Functions > Secrets):
//   APP_PIN       the PIN that opens the app
//   GITHUB_TOKEN  fine-grained token with Actions: Read and write on the worker repo
//   GITHUB_REPO   JainEnclave/video-transcriber-worker
//   GEMINI_API_KEY (for writing a script from a topic)
// SUPABASE_URL and the server key (SUPABASE_SECRET_KEYS / SUPABASE_SERVICE_ROLE_KEY)
// are provided by Supabase automatically.

import { createClient } from "npm:@supabase/supabase-js@2";

const cors = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers":
    "authorization, x-client-info, apikey, content-type",
  "Access-Control-Allow-Methods": "POST, OPTIONS",
};

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { ...cors, "Content-Type": "application/json" },
  });

// New projects: secret keys arrive as a JSON dictionary (SUPABASE_SECRET_KEYS).
// Older projects: the legacy SUPABASE_SERVICE_ROLE_KEY. Use whichever exists.
function serverKey(): string {
  try {
    const keys = JSON.parse(Deno.env.get("SUPABASE_SECRET_KEYS") ?? "{}");
    const k = keys["default"] ?? Object.values(keys)[0];
    if (typeof k === "string" && k) return k;
  } catch {
    /* fall through */
  }
  return Deno.env.get("SUPABASE_SERVICE_ROLE_KEY") ?? "";
}

const db = createClient(Deno.env.get("SUPABASE_URL")!, serverKey(), {
  auth: { persistSession: false },
});

function samePin(a: string, b: string) {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

function detectPlatform(u: URL): string {
  const h = u.hostname.toLowerCase();
  if (h.includes("youtube.com") || h === "youtu.be") return "youtube";
  if (h.includes("facebook.com") || h === "fb.watch" || h.includes("fb.com")) return "facebook";
  if (h.includes("instagram.com")) return "instagram";
  return "other";
}

async function dispatch(jobId: string, workflow = "transcribe.yml"): Promise<string | null> {
  const token = Deno.env.get("GITHUB_TOKEN");
  const repo = Deno.env.get("GITHUB_REPO");
  if (!token || !repo) return "GITHUB_TOKEN / GITHUB_REPO secret नहीं मिला";
  const r = await fetch(
    `https://api.github.com/repos/${repo}/actions/workflows/${workflow}/dispatches`,
    {
      method: "POST",
      headers: {
        Authorization: `Bearer ${token}`,
        Accept: "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json",
        "User-Agent": "video-transcriber",
      },
      body: JSON.stringify({ ref: "main", inputs: { job_id: jobId } }),
    },
  );
  if (r.status === 204) return null;
  return `GitHub ने काम शुरू नहीं किया (HTTP ${r.status}): ${(await r.text()).slice(0, 200)}`;
}


const GEMINI_MODELS = ["gemini-flash-latest", "gemini-3.6-flash", "gemini-3-flash-preview", "gemini-2.5-flash"];

async function geminiText(prompt: string): Promise<string> {
  const key = Deno.env.get("GEMINI_API_KEY");
  if (!key) throw new Error("Supabase में GEMINI_API_KEY secret नहीं मिला");
  let last = "";
  for (const model of GEMINI_MODELS) {
    const r = await fetch(
      `https://generativelanguage.googleapis.com/v1beta/models/${model}:generateContent`,
      {
        method: "POST",
        headers: { "x-goog-api-key": key, "Content-Type": "application/json" },
        body: JSON.stringify({
          contents: [{ role: "user", parts: [{ text: prompt }] }],
          generationConfig: { temperature: 0.8, maxOutputTokens: 16384 },
        }),
      },
    );
    if (r.status === 404 || r.status === 429 || r.status >= 500) {
      last = `${model}: HTTP ${r.status}`;
      continue;
    }
    if (!r.ok) throw new Error(`Gemini HTTP ${r.status}: ${(await r.text()).slice(0, 200)}`);
    const data = await r.json();
    const parts = data?.candidates?.[0]?.content?.parts ?? [];
    const text = parts
      .filter((p: { thought?: boolean }) => !p.thought)
      .map((p: { text?: string }) => p.text ?? "")
      .join("")
      .trim();
    if (text) return text;
    last = `${model}: खाली जवाब`;
  }
  throw new Error("Gemini अभी जवाब नहीं दे रहा (" + last + ")। थोड़ी देर बाद कोशिश करें।");
}

// Hindi narration runs at about 2.3 words per second
const LENGTHS: Record<string, { desc: string; max: number }> = {
  reel: { desc: "a short reel of 30 to 60 seconds", max: 130 },
  "3": { desc: "about 3 minutes", max: 420 },
  "5": { desc: "about 5 minutes", max: 690 },
  "10": { desc: "about 10 minutes", max: 1380 },
  "15": { desc: "about 15 minutes", max: 2070 },
  "20": { desc: "about 20 minutes", max: 2760 },
};

const wordCount = (t: string) => t.split(/\s+/).filter(Boolean).length;
const clean = (t: string) => t.replace(/^```[a-z]*\s*|\s*```$/g, "").trim();

const VOICES = ["ai_male", "ai_female", "own_recording", "own_clone"];

Deno.serve(async (req) => {
  if (req.method === "OPTIONS") return new Response("ok", { headers: cors });
  if (req.method !== "POST") return json({ error: "Method not allowed" }, 405);

  let body: Record<string, unknown>;
  try {
    body = await req.json();
  } catch {
    return json({ error: "Bad request" }, 400);
  }

  const appPin = Deno.env.get("APP_PIN") ?? "";
  const pin = String(body.pin ?? "");
  if (!appPin || !samePin(pin, appPin)) {
    await new Promise((r) => setTimeout(r, 1500)); // slow down guessing
    return json({ error: "गलत PIN" }, 401);
  }

  const action = String(body.action ?? "");
  const id = typeof body.id === "string" ? body.id : "";

  try {
    switch (action) {
      case "ping":
        return json({ ok: true });

      case "submit": {
        let u: URL;
        try {
          u = new URL(String(body.url ?? "").trim());
          if (!/^https?:$/.test(u.protocol)) throw new Error();
        } catch {
          return json({ error: "सही video link डालें (https:// से शुरू)" }, 400);
        }
        const { data, error } = await db
          .from("transcripts")
          .insert({
            url: u.toString(),
            platform: detectPlatform(u),
            include_lyrics: body.lyrics === true,
          })
          .select("id")
          .single();
        if (error) throw error;
        const err = await dispatch(data.id);
        if (err) {
          await db.from("transcripts").update({ status: "error", error: err }).eq("id", data.id);
          return json({ error: err }, 502);
        }
        return json({ id: data.id });
      }

      case "list": {
        const { data, error } = await db
          .from("transcripts")
          .select("id,url,platform,title,status,error,include_lyrics,created_at,updated_at,transcript")
          .order("created_at", { ascending: false })
          .limit(100);
        if (error) throw error;
        const items = (data ?? []).map(({ transcript, ...rest }) => ({
          ...rest,
          preview: transcript ? transcript.slice(0, 160) : null,
        }));
        return json({ items });
      }

      case "get": {
        if (!id) return json({ error: "id नहीं मिला" }, 400);
        const { data, error } = await db.from("transcripts").select("*").eq("id", id).single();
        if (error) throw error;
        return json({ item: data });
      }

      case "delete": {
        if (!id) return json({ error: "id नहीं मिला" }, 400);
        const { error } = await db.from("transcripts").delete().eq("id", id);
        if (error) throw error;
        return json({ ok: true });
      }

      case "retry": {
        if (!id) return json({ error: "id नहीं मिला" }, 400);
        const { error } = await db
          .from("transcripts")
          .update({ status: "pending", error: null, updated_at: new Date().toISOString() })
          .eq("id", id);
        if (error) throw error;
        const err = await dispatch(id);
        if (err) {
          await db.from("transcripts").update({ status: "error", error: err }).eq("id", id);
          return json({ error: err }, 502);
        }
        return json({ ok: true });
      }


      // ---------------- Phase 2: script -> video ----------------
      case "write_script": {
        const topic = String(body.topic ?? "").trim();
        if (!topic) return json({ error: "विषय लिखें" }, 400);
        const len = LENGTHS[String(body.length ?? "reel")] ?? LENGTHS.reel;
        const min = Math.round(len.max * 0.75);
        let script = clean(
          await geminiText(
            `Write a narration script in simple, natural Hindi (Devanagari script) for a social media video on this topic: "${topic}".\n` +
              `Length: ${len.desc}. STRICT LIMIT: between ${min} and ${len.max} words in total. Count carefully.\n` +
              "Rules: start with a strong hook line; speak directly to the viewer; short clear sentences; " +
              "factually careful and respectful; no headings, no scene directions, no emojis, no hashtags, " +
              "no speaker labels; write numbers as words where natural. Output only the script text.",
          ),
        );
        if (wordCount(script) > len.max * 1.15) {
          script = clean(
            await geminiText(
              `Shorten this Hindi narration script to at most ${len.max} words. Keep the hook, the meaning ` +
                `and the style; keep it in Devanagari. Output only the shortened script.\n\n${script}`,
            ),
          );
        }
        return json({ script, words: wordCount(script) });
      }

      case "upload_url": {
        const kind = String(body.kind ?? "");
        const ext = String(body.ext ?? "mp3").replace(/[^a-z0-9]/gi, "").slice(0, 5) || "mp3";
        let bucket: string, path: string;
        if (kind === "recording") {
          bucket = "recordings";
          path = `${crypto.randomUUID()}.${ext}`;
        } else if (kind === "voice_sample") {
          bucket = "voice";
          path = `sample.${ext}`;
          // only one sample: remove older ones
          const { data: old } = await db.storage.from("voice").list();
          const olds = (old ?? []).map((f) => f.name);
          if (olds.length) await db.storage.from("voice").remove(olds);
        } else return json({ error: "Bad kind" }, 400);
        const { data, error } = await db.storage.from(bucket).createSignedUploadUrl(path);
        if (error) throw error;
        return json({ bucket, path: data.path, token: data.token });
      }

      case "voice_status": {
        const { data } = await db.storage.from("voice").list();
        const f = (data ?? []).find((x) => x.name.startsWith("sample."));
        return json({ has_sample: !!f, updated_at: f?.updated_at ?? null });
      }

      case "create_video": {
        const voice = String(body.voice ?? "ai_male");
        if (!VOICES.includes(voice)) return json({ error: "आवाज़ चुनें" }, 400);
        const script = String(body.script ?? "").trim();
        const recording_path = typeof body.recording_path === "string" ? body.recording_path : null;
        if (voice === "own_recording" && !recording_path)
          return json({ error: "पहले अपनी recording upload करें" }, 400);
        if (voice !== "own_recording" && script.length < 20)
          return json({ error: "Script बहुत छोटी है" }, 400);
        if (voice === "own_clone") {
          const { data } = await db.storage.from("voice").list();
          if (!(data ?? []).some((x) => x.name.startsWith("sample.")))
            return json({ error: "पहले अपनी आवाज़ का नमूना upload करें" }, 400);
        }
        const row = {
          script,
          voice,
          recording_path,
          format: body.format === "long" ? "long" : "reel",
          quality: Number(body.quality) === 1080 ? 1080 : 720,
          ai_images: body.ai_images === true,
          subtitles: body.subtitles !== false,
          non_commercial: body.non_commercial === true,
          source_transcript_id: typeof body.source_transcript_id === "string" ? body.source_transcript_id : null,
        };
        const { data, error } = await db.from("videos").insert(row).select("id").single();
        if (error) throw error;
        const err = await dispatch(data.id, "make_video.yml");
        if (err) {
          await db.from("videos").update({ status: "error", error: err }).eq("id", data.id);
          return json({ error: err }, 502);
        }
        return json({ id: data.id });
      }

      case "list_videos": {
        const { data, error } = await db
          .from("videos")
          .select("id,title,format,quality,voice,status,progress,error,storage,size_bytes,duration_sec,created_at,script")
          .order("created_at", { ascending: false })
          .limit(100);
        if (error) throw error;
        const items = (data ?? []).map(({ script, ...rest }) => ({
          ...rest,
          preview: script ? script.slice(0, 120) : null,
        }));
        return json({ items });
      }

      case "video_link": {
        if (!id) return json({ error: "id नहीं मिला" }, 400);
        const { data: v, error } = await db.from("videos").select("*").eq("id", id).single();
        if (error) throw error;
        if (v.status !== "done" || !v.video_path) return json({ error: "Video उपलब्ध नहीं है" }, 400);
        if (v.storage === "github") return json({ url: v.video_path, needs_github_login: true });
        const name = (v.title || "video").replace(/[^\p{L}\p{N} _-]/gu, "").slice(0, 60) || "video";
        const { data: s, error: e2 } = await db.storage
          .from("videos")
          .createSignedUrl(v.video_path, 3600, { download: `${name}.mp4` });
        if (e2) throw e2;
        return json({ url: s.signedUrl, needs_github_login: false });
      }

      case "delete_video": {
        if (!id) return json({ error: "id नहीं मिला" }, 400);
        const { data: v } = await db.from("videos").select("storage,video_path,recording_path").eq("id", id).single();
        if (v?.storage === "supabase" && v.video_path) await db.storage.from("videos").remove([v.video_path]);
        if (v?.recording_path) await db.storage.from("recordings").remove([v.recording_path]);
        const { error } = await db.from("videos").delete().eq("id", id);
        if (error) throw error;
        return json({ ok: true });
      }

      case "retry_video": {
        if (!id) return json({ error: "id नहीं मिला" }, 400);
        const { error } = await db
          .from("videos")
          .update({ status: "pending", error: null, progress: null, updated_at: new Date().toISOString() })
          .eq("id", id);
        if (error) throw error;
        const err = await dispatch(id, "make_video.yml");
        if (err) {
          await db.from("videos").update({ status: "error", error: err }).eq("id", id);
          return json({ error: err }, 502);
        }
        return json({ ok: true });
      }

      default:
        return json({ error: "Unknown action" }, 400);
    }
  } catch (e) {
    console.error(e);
    return json({ error: "Server गड़बड़ी: " + (e as Error).message }, 500);
  }
});
