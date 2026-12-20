// Supabase Edge Function: "transcribe"
// Deploy from Supabase Dashboard > Edge Functions > Deploy a new function > Via Editor.
// Name the function exactly: transcribe
// Turn OFF "Verify JWT" for this function (the app checks a PIN instead).
//
// Secrets needed (Edge Functions > Secrets):
//   APP_PIN       the PIN that opens the app
//   GITHUB_TOKEN  fine-grained token with Actions: Read and write on the worker repo
//   GITHUB_REPO   JainEnclave/video-transcriber-worker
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

async function dispatch(jobId: string): Promise<string | null> {
  const token = Deno.env.get("GITHUB_TOKEN");
  const repo = Deno.env.get("GITHUB_REPO");
  if (!token || !repo) return "GITHUB_TOKEN / GITHUB_REPO secret नहीं मिला";
  const r = await fetch(
    `https://api.github.com/repos/${repo}/actions/workflows/transcribe.yml/dispatches`,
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

      default:
        return json({ error: "Unknown action" }, 400);
    }
  } catch (e) {
    console.error(e);
    return json({ error: "Server गड़बड़ी: " + (e as Error).message }, 500);
  }
});
