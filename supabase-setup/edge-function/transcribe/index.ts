// Supabase Edge Function (deployed with the name "bright-api")
// Deploy: Supabase Dashboard > Edge Functions > bright-api > Code > paste > Deploy.
// "Verify JWT" must stay OFF (the app uses its own PIN login).
//
// Secrets needed (Edge Functions > Secrets):
//   APP_PIN       the admin PIN (6 digits)
//   GITHUB_TOKEN  fine-grained token with Actions: Read and write on the worker repo
//   GITHUB_REPO   JainEnclave/video-transcriber-worker
//   GEMINI_API_KEY (for writing a script from a topic)
// SUPABASE_URL and the server key (SUPABASE_SECRET_KEYS / SUPABASE_SERVICE_ROLE_KEY)
// are provided by Supabase automatically.
//
// Users: each user logs in with their own PIN (made by the admin). Users get a
// daily quota (FREE_T transcripts + FREE_V reels, reset at midnight India time),
// then any extra credits the admin added. Users' items are deleted after 24 hours.
// Downloader: audio/video from a link, FREE_D per user per day.

import { createClient } from "npm:@supabase/supabase-js@2";

const FREE_T = 3; // free transcripts per user per day
const FREE_V = 1; // free reels per user per day
const FREE_D = 2; // free downloads per user per day
const ADMIN_KEEP_DAYS = 3; // admin's new transcripts and downloads
const USER_KEEP_HOURS = 24;
const USER_MAX_WORDS = 150; // about 60 seconds of narration
const MAX_FAILS = 5; // wrong PINs allowed per 15 minutes from one network

const cors = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers": "authorization, x-client-info, apikey, content-type",
  "Access-Control-Allow-Methods": "POST, OPTIONS",
};

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { ...cors, "Content-Type": "application/json" },
  });

class HttpError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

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

// ------------------------------------------------------------ helpers --
function sameText(a: string, b: string) {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

async function sha256(text: string): Promise<string> {
  const buf = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

function randomHex(bytes: number) {
  const a = new Uint8Array(bytes);
  crypto.getRandomValues(a);
  return [...a].map((b) => b.toString(16).padStart(2, "0")).join("");
}

function randomPin(): string {
  const a = new Uint32Array(1);
  crypto.getRandomValues(a);
  return String(a[0] % 1_000_000).padStart(6, "0");
}

function detectPlatform(u: URL): string {
  const h = u.hostname.toLowerCase();
  if (h.includes("youtube.com") || h === "youtu.be") return "youtube";
  if (h.includes("facebook.com") || h === "fb.watch" || h.includes("fb.com")) return "facebook";
  if (h.includes("instagram.com")) return "instagram";
  return "other";
}

/** Morning posts. Safe without a login: it only starts the writing of today's MISSING posts,
 * and at most once in 20 minutes. */
// photo files of posts that were deleted (posted, or 11 PM): SQL 26 lists them, here they are removed
async function emptyPhotoTrash(): Promise<void> {
  const { data } = await db.from("social_photo_trash").select("path").limit(500);
  const paths = (data ?? []).map((r) => r.path as string);
  if (!paths.length) return;
  const { error } = await db.storage.from("social").remove(paths);
  if (!error) await db.from("social_photo_trash").delete().in("path", paths);
}

async function cronSocial(): Promise<Response> {
  const today = istToday();
  await emptyPhotoTrash().catch(() => {});
  const [{ count: active }, { count: have }, { data: last }, { data: gone }] = await Promise.all([
    db.from("social_accounts").select("id", { count: "exact", head: true }).eq("active", true),
    db
      .from("social_drafts")
      .select("id", { count: "exact", head: true })
      .eq("for_date", today)
      .lte("slot", 2) // the day's 2 posts; posts from a transcript (3, 4, ...) are extra
      .neq("status", "error"),
    db.from("social_cron").select("last_at").eq("id", 1).maybeSingle(),
    // today's posts that were posted and left the app (SQL 26) count as there
    db.from("social_memory").select("account_id,slot").eq("for_date", today).lte("slot", 2),
  ]);
  const goneCount = new Set((gone ?? []).map((g) => `${g.account_id}:${g.slot}`)).size;
  if ((have ?? 0) + goneCount >= (active ?? 0) * 2) return json({ ok: true, skipped: "all posts are there" });
  if (last?.last_at && Date.now() - new Date(last.last_at).getTime() < 20 * 60_000)
    return json({ ok: true, skipped: "started a short time ago" });
  await db.from("social_cron").upsert({ id: 1, last_at: new Date().toISOString() });
  const err = await dispatch(`date:${today}`, "social.yml");
  if (err) return json({ error: err }, 502);
  return json({ ok: true, started: today });
}

async function dispatch(jobId: string, workflow = "transcribe.yml"): Promise<string | null> {
  const token = Deno.env.get("GITHUB_TOKEN");
  const repo = Deno.env.get("GITHUB_REPO");
  if (!token || !repo) return "GITHUB_TOKEN / GITHUB_REPO secret not found";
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
  return `GitHub did not start the job (HTTP ${r.status}): ${(await r.text()).slice(0, 200)}`;
}

const GEMINI_MODELS = ["gemini-3-flash-preview", "gemini-3.6-flash", "gemini-2.5-flash", "gemini-flash-latest"];

// The edge function itself is stopped by Supabase after about 150 s, so each Gemini
// model gets a time limit and a slow one is skipped for the next, all within one budget.
async function geminiText(
  prompt: string,
  models = GEMINI_MODELS,
  extraParts: Record<string, unknown>[] = [],
  budgetMs = 120_000,
  temperature?: number,
): Promise<string> {
  const key = Deno.env.get("GEMINI_API_KEY");
  if (!key) throw new Error("GEMINI_API_KEY secret not found in Supabase");
  const deadline = Date.now() + budgetMs;
  let last = "";
  for (const [i, model] of models.entries()) {
    const left = deadline - Date.now();
    if (left < 8_000) break;
    // early models get a fair share; the last one may use what is left
    const limit = i === models.length - 1 ? left : Math.min(left, 50_000);
    let r: Response;
    // "thinking" makes these models much slower and is not needed here: turn it off,
    // and if a model does not accept that setting, ask it again without it
    const call = (noThink: boolean) =>
      fetch(`https://generativelanguage.googleapis.com/v1beta/models/${model}:generateContent`, {
        method: "POST",
        headers: { "x-goog-api-key": key, "Content-Type": "application/json" },
        body: JSON.stringify({
          contents: [{ role: "user", parts: [...extraParts, { text: prompt }] }],
          generationConfig: {
            temperature: temperature ?? (extraParts.length ? 0.2 : 0.8),
            maxOutputTokens: 16384,
            ...(noThink ? { thinkingConfig: { thinkingBudget: 0 } } : {}),
          },
        }),
        signal: AbortSignal.timeout(Math.max(5_000, deadline - Date.now() < limit ? deadline - Date.now() : limit)),
      });
    try {
      r = await call(true);
      if (r.status === 400) r = await call(false);
    } catch {
      last = `${model}: no reply in ${Math.round(limit / 1000)} s`;
      continue;
    }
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
    last = `${model}: empty reply`;
  }
  throw new HttpError(
    503,
    "Gemini is slow or busy right now (" + (last || "time limit") + "). Please try again in a minute.",
  );
}

// light, fast models first for quick text jobs (rewriting a transcript for sharing)
const FAST_MODELS = ["gemini-flash-lite-latest", "gemini-2.5-flash-lite", ...GEMINI_MODELS];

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

// languages a video can be made in (the worker has a Microsoft voice and a font for each)
const LANG_NAMES: Record<string, string> = {
  hindi: "simple, natural Hindi (Devanagari script)",
  english: "simple, natural English",
  marathi: "simple, natural Marathi (Devanagari script)",
  gujarati: "simple, natural Gujarati (Gujarati script)",
  bengali: "simple, natural Bengali (Bengali script)",
  tamil: "simple, natural Tamil (Tamil script)",
  telugu: "simple, natural Telugu (Telugu script)",
  kannada: "simple, natural Kannada (Kannada script)",
  malayalam: "simple, natural Malayalam (Malayalam script)",
  urdu: "simple, natural Urdu (Urdu script)",
};
const VIDEO_LANGS = Object.keys(LANG_NAMES);

// ------------------------------------------------------------ session --
type Me = { isAdmin: boolean; userId: string | null; name: string };

const ADMIN_NAME = "Admin";

async function logActivity(me: Me | null, action: string, detail?: Record<string, unknown>) {
  try {
    await db.from("activity").insert({
      user_id: me?.userId ?? null,
      actor: me?.name ?? "?",
      action,
      detail: detail ?? null,
    });
  } catch (e) {
    console.error("activity", e);
  }
}

function clientIp(req: Request) {
  return (req.headers.get("x-forwarded-for") ?? "").split(",")[0].trim() || "unknown";
}

async function findUserByPin(pin: string) {
  const { data, error } = await db.from("app_users").select("id,name,active,pin_salt,pin_hash");
  if (error) throw error;
  for (const u of data ?? []) {
    if (sameText(await sha256(u.pin_salt + pin), u.pin_hash)) return u;
  }
  return null;
}

// Admin PIN: once the admin changes it in the app it is kept (hashed) in app_state;
// until then the APP_PIN secret is used.
async function isAdminPin(pin: string): Promise<boolean> {
  const { data } = await db.from("app_state").select("key,value").in("key", ["admin_pin_salt", "admin_pin_hash"]);
  const salt = data?.find((r) => r.key === "admin_pin_salt")?.value;
  const hash = data?.find((r) => r.key === "admin_pin_hash")?.value;
  if (salt && hash) return sameText(await sha256(salt + pin), hash);
  const appPin = Deno.env.get("APP_PIN") ?? "";
  return !!appPin && sameText(pin, appPin);
}

/** Why a PIN can't be used (null = fine). exceptUser: that user's own current PIN is allowed. */
async function pinProblem(pin: string, exceptUser: string | null, forAdmin: boolean): Promise<string | null> {
  if (!/^\d{6}$/.test(pin)) return "The PIN must be exactly 6 digits";
  if (/^(\d)\1{5}$/.test(pin) || ["123456", "654321", "012345", "123123"].includes(pin))
    return "This PIN is too easy to guess, choose another";
  if (!forAdmin && (await isAdminPin(pin))) return "This PIN is already in use, choose another";
  const { data } = await db.from("app_users").select("id,pin_salt,pin_hash");
  for (const u of data ?? []) {
    if (u.id !== exceptUser && sameText(await sha256(u.pin_salt + pin), u.pin_hash))
      return "This PIN is already in use, choose another";
  }
  return null;
}

async function login(req: Request, pin: string) {
  const ipHash = await sha256("ip:" + clientIp(req));
  const since = new Date(Date.now() - 15 * 60 * 1000).toISOString();
  const { count } = await db
    .from("login_attempts")
    .select("id", { count: "exact", head: true })
    .eq("ip_hash", ipHash)
    .eq("ok", false)
    .gte("created_at", since);
  if ((count ?? 0) >= MAX_FAILS)
    return json({ error: "Too many wrong PINs. Please try again after 15 minutes." }, 429);

  let me: Me | null = null;
  if (/^\d{4,8}$/.test(pin)) {
    if (await isAdminPin(pin)) {
      me = { isAdmin: true, userId: null, name: ADMIN_NAME };
    } else {
      const u = await findUserByPin(pin);
      if (u && !u.active) {
        await db.from("login_attempts").insert({ ip_hash: ipHash, ok: true });
        return json({ error: "This account is inactive. Please contact the Admin." }, 403);
      }
      if (u) me = { isAdmin: false, userId: u.id, name: u.name };
    }
  }
  await db.from("login_attempts").insert({ ip_hash: ipHash, ok: !!me });
  if (!me) {
    await new Promise((r) => setTimeout(r, 1200));
    return json({ error: "Wrong PIN" }, 401);
  }
  const token = randomHex(32);
  await db.from("app_sessions").insert({
    token_hash: await sha256(token),
    user_id: me.userId,
    is_admin: me.isAdmin,
  });
  if (me.userId) await db.from("app_users").update({ last_seen_at: new Date().toISOString() }).eq("id", me.userId);
  await logActivity(me, "login");
  return json({ token, role: me.isAdmin ? "admin" : "user", name: me.name });
}

async function authenticate(token: string): Promise<Me> {
  if (!/^[0-9a-f]{64}$/.test(token)) throw new HttpError(401, "Please enter your PIN again");
  const hash = await sha256(token);
  const { data: s } = await db
    .from("app_sessions")
    .select("user_id,is_admin,last_used_at")
    .eq("token_hash", hash)
    .maybeSingle();
  if (!s) throw new HttpError(401, "Please enter your PIN again");
  let me: Me;
  if (s.is_admin) {
    me = { isAdmin: true, userId: null, name: ADMIN_NAME };
  } else {
    const { data: u } = await db.from("app_users").select("id,name,active").eq("id", s.user_id).maybeSingle();
    if (!u || !u.active) {
      await db.from("app_sessions").delete().eq("token_hash", hash);
      throw new HttpError(401, "This account is inactive");
    }
    me = { isAdmin: false, userId: u.id, name: u.name };
  }
  // note "last seen" at most every 10 minutes
  if (Date.now() - new Date(s.last_used_at).getTime() > 10 * 60 * 1000) {
    const now = new Date().toISOString();
    await db.from("app_sessions").update({ last_used_at: now }).eq("token_hash", hash);
    if (me.userId) await db.from("app_users").update({ last_seen_at: now }).eq("id", me.userId);
  }
  return me;
}

// ------------------------------------------------------------ quota --
async function quota(userId: string) {
  const { data, error } = await db.rpc("quota_summary", {
    p_user: userId,
    p_free_t: FREE_T,
    p_free_v: FREE_V,
    p_free_d: FREE_D,
  });
  if (error) throw error;
  return data;
}

type Kind = "transcript" | "video" | "download";
const FREE: Record<Kind, number> = { transcript: FREE_T, video: FREE_V, download: FREE_D };

async function takeQuota(me: Me, kind: Kind, jobId: string) {
  if (me.isAdmin || !me.userId) return;
  const { data, error } = await db.rpc("consume_quota", {
    p_user: me.userId,
    p_kind: kind,
    p_job: jobId,
    p_free: FREE[kind],
  });
  if (error) throw error;
  if (data === "none") {
    const what = { transcript: "transcript", video: "video", download: "download" }[kind];
    throw new HttpError(
      429,
      `Today's ${FREE[kind]} ${what}(s) are used up and there are no extra credits. Please try again tomorrow.`,
    );
  }
}

function toBase64(bytes: Uint8Array) {
  let bin = "";
  for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(bin);
}

async function giveBackQuota(jobId: string) {
  await db.from("usage").delete().eq("job_id", jobId);
}

// ------------------------------------------------------------ AI jobs --
// Gemini can take a while, and phones drop long-waiting requests. So AI actions answer
// at once with a job id, finish in the background, and the app asks "ai_result" every few seconds.
declare const EdgeRuntime: { waitUntil(p: Promise<unknown>): void } | undefined;

/** SRT -> short "M:SS words" lines (for summaries and questions with times) */
function srtLines(srt: string) {
  const out: string[] = [];
  for (const block of srt.replace(/\r/g, "").split(/\n\s*\n/)) {
    const m = block.match(/(\d{1,2}):(\d{2}):(\d{2})[,.]\d+\s*-->/);
    if (!m) continue;
    const words = block.split("\n").filter((l) => l && !/-->/.test(l) && !/^\d+$/.test(l.trim())).join(" ");
    const h = Number(m[1]);
    const t = h ? `${h}:${m[2]}:${m[3]}` : `${Number(m[2])}:${m[3]}`;
    out.push(`${t} ${words}`);
  }
  return out.join("\n").slice(0, 120000);
}

async function startAiJob(work: () => Promise<Record<string, unknown>>): Promise<Response> {
  const job = crypto.randomUUID();
  const key = `ai:${job}`;
  await db.from("app_state").insert({ key, value: JSON.stringify({ status: "running" }) });
  const run = (async () => {
    let value: Record<string, unknown>;
    try {
      value = { status: "done", result: await work() };
    } catch (e) {
      value = { status: "error", error: (e as Error).message || "Something went wrong" };
    }
    await db
      .from("app_state")
      .update({ value: JSON.stringify(value), updated_at: new Date().toISOString() })
      .eq("key", key);
  })();
  if (typeof EdgeRuntime !== "undefined" && EdgeRuntime?.waitUntil) EdgeRuntime.waitUntil(run);
  else await run;
  return json({ job });
}

// ------------------------------------------------------------ edit scenes --
const MAX_REMAKES_PER_DAY = 3; // per video, not counted in the quota

function istToday() {
  return new Date().toLocaleDateString("en-CA", { timeZone: "Asia/Kolkata" });
}

/** every file under a folder of a bucket, also in its sub-folders */
async function removeFolder(bucket: string, folder: string) {
  for (let round = 0; round < 50; round++) {
    const { data } = await db.storage.from(bucket).list(folder, { limit: 1000 });
    if (!data?.length) return;
    const files = data.filter((f) => f.id).map((f) => `${folder}/${f.name}`);
    for (const sub of data.filter((f) => !f.id)) await removeFolder(bucket, `${folder}/${sub.name}`);
    if (!files.length) return;
    await db.storage.from(bucket).remove(files);
    if (data.length < 1000) return;
  }
}

async function removeEditKit(videoId: string) {
  try {
    const dir = `edit/${videoId}`;
    const { data } = await db.storage.from("videos").list(dir, { limit: 1000 });
    const names = (data ?? []).filter((f) => f.id).map((f) => `${dir}/${f.name}`);
    if (names.length) await db.storage.from("videos").remove(names);
  } catch (e) {
    console.error("edit kit", e);
  }
}

// ------------------------------------------------------------ cleanup --
// Users' transcripts and videos are deleted 24 hours after they were made.
async function cleanupIfDue() {
  const { data: st } = await db.from("app_state").select("value").eq("key", "cleanup").maybeSingle();
  if (st && Date.now() - Number(st.value) < 15 * 60 * 1000) return;
  await db.from("app_state").upsert({ key: "cleanup", value: String(Date.now()), updated_at: new Date().toISOString() });
  const cutoff = new Date(Date.now() - USER_KEEP_HOURS * 3600 * 1000).toISOString();
  try {
    const { data: vids } = await db
      .from("videos")
      .select("id,storage,video_path,recording_path")
      .not("user_id", "is", null)
      .lt("created_at", cutoff);
    for (const v of vids ?? []) {
      if (v.storage === "supabase" && v.video_path) await db.storage.from("videos").remove([v.video_path]);
      if (v.recording_path) await db.storage.from("recordings").remove([v.recording_path]);
      await removeEditKit(v.id);
      await db.from("videos").delete().eq("id", v.id);
    }
    await db.from("transcripts").delete().not("user_id", "is", null).lt("created_at", cutoff);

    // users' downloads (always in Supabase)
    const { data: dls } = await db
      .from("downloads")
      .select("id,file_path,storage")
      .not("user_id", "is", null)
      .lt("created_at", cutoff);
    for (const d of dls ?? []) {
      if (d.storage === "supabase" && d.file_path) await db.storage.from("downloads").remove([d.file_path]);
      await db.from("downloads").delete().eq("id", d.id);
    }

    // admin: transcripts made after this rule started, and downloaded files, after ADMIN_KEEP_DAYS
    const adminCutoff = new Date(Date.now() - ADMIN_KEEP_DAYS * 86400 * 1000).toISOString();
    const { data: from } = await db
      .from("app_state")
      .select("value")
      .eq("key", "admin_transcript_expiry_from")
      .maybeSingle();
    if (from?.value) {
      await db
        .from("transcripts")
        .delete()
        .is("user_id", null)
        .gte("created_at", new Date(from.value).toISOString())
        .lt("created_at", adminCutoff)
        .eq("keep", false);
    }
    const { data: adl } = await db
      .from("downloads")
      .select("id,file_path,storage")
      .is("user_id", null)
      .eq("status", "done")
      .eq("storage", "supabase")
      .eq("keep", false)
      .lt("created_at", adminCutoff);
    for (const d of adl ?? []) {
      if (d.file_path) await db.storage.from("downloads").remove([d.file_path]);
      await db.from("downloads").update({ status: "expired", file_path: null }).eq("id", d.id);
    }
    const dayAgo = new Date(Date.now() - 24 * 3600 * 1000).toISOString();
    await db
      .from("app_state")
      .delete()
      .like("key", "ai:%")
      .lt("updated_at", new Date(Date.now() - 3600 * 1000).toISOString());
    await db.from("login_attempts").delete().lt("created_at", dayAgo);
  } catch (e) {
    console.error("cleanup", e);
  }
}

// ------------------------------------------------------------ scope --
function userCutoff() {
  return new Date(Date.now() - USER_KEEP_HOURS * 3600 * 1000).toISOString();
}

/** A short file name: the first few words of the title (no hashtags or signs) + 4 letters of the id. */
function shortName(title: string | null | undefined, fallback: string, id: string) {
  const words = String(title ?? "")
    .replace(/^\((Part|Subtitles)\)\s*/i, (m) => m.slice(1, -2).trim() + " ")
    .replace(/#\S+/g, " ")
    .replace(/[^\p{L}\p{M}\p{N} ]+/gu, " ")
    .trim()
    .split(/\s+/)
    .filter(Boolean)
    .slice(0, 4)
    .join(" ")
    .slice(0, 30)
    .trim();
  return `${words || fallback}-${id.slice(0, 4)}`;
}

/** body.dub -> the stored options, or null; throws 400 for a wrong language */
function dubOptions(raw: unknown): Record<string, unknown> | null {
  if (!raw || typeof raw !== "object") return null;
  const d = raw as Record<string, unknown>;
  const language = String(d.language ?? "");
  if (![...VIDEO_LANGS, "hinglish"].includes(language)) throw new HttpError(400, "Choose the language");
  return {
    language,
    voice: ["male", "female"].includes(String(d.voice)) ? String(d.voice) : "auto",
    original: d.original === "off" ? "off" : "low",
    subtitles: d.subtitles === true,
  };
}

const LOGO_POSITIONS = ["top_right", "top_left", "bottom_right", "bottom_left", "center", "moving"];

async function ownedRow(table: "transcripts" | "videos" | "downloads", id: string, me: Me, cols = "*") {
  if (!id) throw new HttpError(400, "id missing");
  // deno-lint-ignore no-explicit-any
  const { data, error } = await db.from(table).select(cols).eq("id", id).maybeSingle<any>();
  if (error) throw error;
  if (!data) throw new HttpError(404, "Not found");
  if (!me.isAdmin) {
    // deno-lint-ignore no-explicit-any
    const { data: own } = await db.from(table).select("user_id,created_at").eq("id", id).single<any>();
    if (own.user_id !== me.userId || own.created_at < userCutoff()) throw new HttpError(404, "Not found");
  }
  return data;
}

async function userNames(): Promise<Record<string, string>> {
  const { data } = await db.from("app_users").select("id,name");
  return Object.fromEntries((data ?? []).map((u) => [u.id, u.name]));
}

function ownerFolder(me: Me) {
  return me.isAdmin ? "" : `${me.userId}/`;
}

// ------------------------------------------------------------ push --
// Keys for phone notifications (Web Push / VAPID): made once, kept in app_state
// (locked to the server key). The worker sends the notifications with them.
function b64url(bytes: Uint8Array) {
  let s = "";
  for (const b of bytes) s += String.fromCharCode(b);
  return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}
function fromB64url(s: string) {
  const b = atob(s.replace(/-/g, "+").replace(/_/g, "/") + "===".slice((s.length + 3) % 4));
  return Uint8Array.from(b, (c) => c.charCodeAt(0));
}

async function vapidPublicKey(): Promise<string> {
  const { data } = await db.from("app_state").select("value").eq("key", "vapid_public").maybeSingle();
  if (data?.value) return data.value;
  const kp = (await crypto.subtle.generateKey({ name: "ECDSA", namedCurve: "P-256" }, true, [
    "sign",
    "verify",
  ])) as CryptoKeyPair;
  const jwk = await crypto.subtle.exportKey("jwk", kp.privateKey);
  const pub = new Uint8Array(65);
  pub[0] = 4;
  pub.set(fromB64url(jwk.x!), 1);
  pub.set(fromB64url(jwk.y!), 33);
  const now = new Date().toISOString();
  // first writer wins (two requests at once must not make two different keys)
  await db.from("app_state").upsert(
    [
      { key: "vapid_private", value: jwk.d!, updated_at: now },
      { key: "vapid_public", value: b64url(pub), updated_at: now },
    ],
    { onConflict: "key", ignoreDuplicates: true },
  );
  const { data: again } = await db.from("app_state").select("value").eq("key", "vapid_public").single();
  if (!again?.value) throw new Error("Could not create notification keys");
  return again.value;
}

/** Azure Speech letters used this month (Free F0: 5 lakh a month), from job_metrics (SQL 29) */
async function azureThisMonth() {
  const start = new Date();
  start.setUTCDate(1);
  start.setUTCHours(0, 0, 0, 0);
  const { data, error } = await db
    .from("job_metrics")
    .select("chars,requests")
    .eq("engine", "azure")
    .gte("created_at", start.toISOString());
  if (error) return null;
  const chars = (data ?? []).reduce((a, r) => a + (r.chars ?? 0), 0);
  return { chars, requests: (data ?? []).reduce((a, r) => a + (r.requests ?? 0), 0), free: 500_000 };
}

async function githubRunsThisMonth() {
  const token = Deno.env.get("GITHUB_TOKEN");
  const repo = Deno.env.get("GITHUB_REPO");
  if (!token || !repo) return null;
  const start = new Date();
  start.setUTCDate(1);
  const since = start.toISOString().slice(0, 10);
  let runs = 0;
  let seconds = 0;
  for (let page = 1; page <= 5; page++) {
    const r = await fetch(
      `https://api.github.com/repos/${repo}/actions/runs?created=%3E%3D${since}&per_page=100&page=${page}`,
      {
        headers: {
          Authorization: `Bearer ${token}`,
          Accept: "application/vnd.github+json",
          "User-Agent": "video-transcriber",
        },
      },
    );
    if (!r.ok) return null;
    const d = await r.json();
    for (const run of d.workflow_runs ?? []) {
      runs++;
      const a = new Date(run.run_started_at ?? run.created_at).getTime();
      const b = new Date(run.updated_at).getTime();
      if (b > a) seconds += (b - a) / 1000;
    }
    if ((d.workflow_runs ?? []).length < 100) break;
  }
  return { runs, minutes: Math.round(seconds / 60) };
}

// ------------------------------------------------------------ admin --
async function newUniquePin(): Promise<string> {
  for (let i = 0; i < 50; i++) {
    const pin = randomPin();
    if (!(await pinProblem(pin, null, false))) return pin;
  }
  throw new Error("Could not create a new PIN, please try again");
}

async function adminAction(action: string, body: Record<string, unknown>, me: Me) {
  const id = typeof body.id === "string" ? body.id : "";
  switch (action) {
    case "admin_users": {
      const { data, error } = await db
        .from("app_users")
        .select("id,name,mobile,active,created_at,last_seen_at")
        .order("created_at", { ascending: true });
      if (error) throw error;
      const users = await Promise.all((data ?? []).map(async (u) => ({ ...u, quota: await quota(u.id) })));
      return json({ users });
    }

    case "admin_add_user": {
      const name = String(body.name ?? "").trim().slice(0, 60);
      const mobile = String(body.mobile ?? "").replace(/[^\d+]/g, "").slice(0, 15) || null;
      if (!name) return json({ error: "Enter a name" }, 400);
      const pin = await newUniquePin();
      const salt = randomHex(16);
      const { data, error } = await db
        .from("app_users")
        .insert({ name, mobile, pin_salt: salt, pin_hash: await sha256(salt + pin) })
        .select("id")
        .single();
      if (error) throw error;
      await logActivity(me, "admin_add_user", { user: name });
      return json({ id: data.id, pin });
    }

    case "admin_reset_pin": {
      if (!id) return json({ error: "id missing" }, 400);
      // the admin may type a PIN, or leave it empty for a random one
      const wanted = String(body.pin ?? "").trim();
      if (wanted) {
        const problem = await pinProblem(wanted, id, false);
        if (problem) return json({ error: problem }, 400);
      }
      const pin = wanted || (await newUniquePin());
      const salt = randomHex(16);
      const { data: u, error } = await db
        .from("app_users")
        .update({ pin_salt: salt, pin_hash: await sha256(salt + pin) })
        .eq("id", id)
        .select("name")
        .single();
      if (error) throw error;
      await db.from("app_sessions").delete().eq("user_id", id);
      await logActivity(me, "admin_reset_pin", { user: u.name });
      return json({ pin });
    }

    case "admin_update_user": {
      if (!id) return json({ error: "id missing" }, 400);
      const patch: Record<string, unknown> = {};
      if (typeof body.active === "boolean") patch.active = body.active;
      if (typeof body.name === "string" && body.name.trim()) patch.name = body.name.trim().slice(0, 60);
      if (typeof body.mobile === "string") patch.mobile = body.mobile.replace(/[^\d+]/g, "").slice(0, 15) || null;
      const { data: u, error } = await db.from("app_users").update(patch).eq("id", id).select("name").single();
      if (error) throw error;
      if (patch.active === false) await db.from("app_sessions").delete().eq("user_id", id);
      await logActivity(me, "admin_update_user", { user: u.name, ...patch });
      return json({ ok: true });
    }

    case "admin_delete_user": {
      // everything of this user is removed for ever: files, transcripts, videos, downloads,
      // credits, usage, activity, devices. The app asks the admin to type DELETE first.
      if (!id) return json({ error: "id missing" }, 400);
      if (body.confirm !== "DELETE") return json({ error: "Type DELETE to confirm" }, 400);
      const { data: u } = await db.from("app_users").select("id").eq("id", id).maybeSingle();
      if (!u) return json({ error: "This user was not found" }, 404);
      const counts = { transcripts: 0, videos: 0, downloads: 0 };
      const { data: vids } = await db
        .from("videos")
        .select("id,storage,video_path,recording_path")
        .eq("user_id", id);
      for (const v of vids ?? []) {
        if (v.storage === "supabase" && v.video_path) await db.storage.from("videos").remove([v.video_path]);
        if (v.recording_path) await db.storage.from("recordings").remove([v.recording_path]);
        await db.storage.from("videos").remove([`thumbs/${v.id}.jpg`]);
        await removeEditKit(v.id);
        await db.from("posts").delete().eq("media_table", "videos").eq("media_id", v.id);
        const { error } = await db.from("videos").delete().eq("id", v.id);
        if (error) throw error;
        counts.videos++;
      }
      const { data: dls } = await db.from("downloads").select("id,storage,file_path").eq("user_id", id);
      for (const d of dls ?? []) {
        if (d.storage === "supabase" && d.file_path) await db.storage.from("downloads").remove([d.file_path]);
        await db.from("posts").delete().eq("media_table", "downloads").eq("media_id", d.id);
        const { error } = await db.from("downloads").delete().eq("id", d.id);
        if (error) throw error;
        counts.downloads++;
      }
      const { data: trs, error: tErr } = await db.from("transcripts").delete().eq("user_id", id).select("id");
      if (tErr) throw tErr;
      counts.transcripts = trs?.length ?? 0;
      // the user's own folders (recordings, own voice)
      for (const bucket of ["recordings", "voice"]) await removeFolder(bucket, id);
      for (const t of ["app_sessions", "push_subs", "usage", "credits", "activity"]) {
        const { error } = await db.from(t).delete().eq("user_id", id);
        if (error) throw error;
      }
      const { error } = await db.from("app_users").delete().eq("id", id);
      if (error) throw error;
      await logActivity(me, "admin_delete_user", counts);
      return json({ ok: true, ...counts });
    }

    case "admin_add_credit": {
      const userId = String(body.user_id ?? "");
      const kind = ["video", "transcript", "download"].includes(String(body.kind)) ? String(body.kind) : "";
      const amount = Math.floor(Number(body.amount));
      const validTill = String(body.valid_till ?? "");
      if (!userId || !kind) return json({ error: "Choose the user and type" }, 400);
      if (!(amount > 0 && amount <= 1000)) return json({ error: "Enter a valid number of credits" }, 400);
      if (!/^\d{4}-\d{2}-\d{2}$/.test(validTill)) return json({ error: "Choose a valid date" }, 400);
      const { data: u } = await db.from("app_users").select("name").eq("id", userId).single();
      const { error } = await db.from("credits").insert({
        user_id: userId,
        kind,
        amount,
        valid_till: validTill,
        note: String(body.note ?? "").slice(0, 200) || null,
      });
      if (error) throw error;
      await logActivity(me, "admin_add_credit", { user: u?.name, kind, amount, valid_till: validTill });
      return json({ ok: true });
    }

    case "admin_credits": {
      const userId = String(body.user_id ?? "");
      const { data, error } = await db
        .from("credits")
        .select("id,kind,amount,valid_till,note,created_at")
        .eq("user_id", userId)
        .order("created_at", { ascending: false });
      if (error) throw error;
      const ids = (data ?? []).map((c) => c.id);
      const used: Record<string, number> = {};
      if (ids.length) {
        const { data: us } = await db.from("usage").select("credit_id").in("credit_id", ids).eq("refunded", false);
        for (const r of us ?? []) used[r.credit_id] = (used[r.credit_id] ?? 0) + 1;
      }
      return json({ credits: (data ?? []).map((c) => ({ ...c, used: used[c.id] ?? 0 })) });
    }

    case "admin_usage": {
      const { data: usage, error } = await db.rpc("admin_usage");
      if (error) throw error;
      const monthStart = new Date();
      monthStart.setUTCDate(1);
      monthStart.setUTCHours(0, 0, 0, 0);
      // files served by the app this month (each "download" link counted as one full download)
      const { data: served } = await db
        .from("activity")
        .select("action,detail")
        .in("action", ["video_download", "download_file"])
        .gte("created_at", monthStart.toISOString());
      let servedBytes = 0;
      for (const a of served ?? []) servedBytes += Number((a.detail as { size?: number })?.size ?? 0);
      const today = new Date(Date.now() - 24 * 3600 * 1000).toISOString();
      const { count: activeUsers } = await db
        .from("app_users")
        .select("id", { count: "exact", head: true })
        .gte("last_seen_at", today);
      return json({
        ...usage,
        served_bytes: servedBytes,
        served_count: (served ?? []).length,
        github: await githubRunsThisMonth(),
        azure: await azureThisMonth(),
        active_users_24h: activeUsers ?? 0,
      });
    }

    case "admin_activity": {
      let q = db
        .from("activity")
        .select("id,user_id,actor,action,detail,created_at")
        .order("created_at", { ascending: false })
        .limit(Math.min(Number(body.limit) || 200, 500));
      if (body.user_id === "admin") q = q.is("user_id", null);
      else if (typeof body.user_id === "string" && body.user_id) q = q.eq("user_id", body.user_id);
      const { data, error } = await q;
      if (error) throw error;
      return json({ items: data ?? [] });
    }
  }
  return json({ error: "Unknown action" }, 400);
}

// ------------------------------------------------------------ main --
Deno.serve(async (req) => {
  if (req.method === "OPTIONS") return new Response("ok", { headers: cors });
  if (req.method !== "POST") return json({ error: "Method not allowed" }, 405);

  let body: Record<string, unknown>;
  try {
    body = await req.json();
  } catch {
    return json({ error: "Bad request" }, 400);
  }
  const action = String(body.action ?? "");

  try {
    if (action === "login") return await login(req, String(body.pin ?? ""));
    // called by Supabase itself every morning (pg_cron, SQL 18): writes only the day's missing posts
    if (action === "cron_social") return await cronSocial();

    const me = await authenticate(String(body.token ?? ""));
    await cleanupIfDue();
    const id = typeof body.id === "string" ? body.id : "";

    if (action.startsWith("admin_")) {
      if (!me.isAdmin) return json({ error: "This is for the Admin only" }, 403);
      return await adminAction(action, body, me);
    }

    switch (action) {
      case "me":
        return json({
          role: me.isAdmin ? "admin" : "user",
          name: me.name,
          quota: me.userId ? await quota(me.userId) : null,
          keep_hours: me.isAdmin ? null : USER_KEEP_HOURS,
        });

      // anyone: change their own PIN (current PIN needed)
      case "change_pin": {
        const current = String(body.current ?? "");
        const next = String(body.new ?? "");
        let ok = false;
        if (me.isAdmin) ok = await isAdminPin(current);
        else {
          const { data: u } = await db
            .from("app_users")
            .select("pin_salt,pin_hash")
            .eq("id", me.userId)
            .single();
          ok = !!u && sameText(await sha256(u.pin_salt + current), u.pin_hash);
        }
        if (!ok) {
          await new Promise((r) => setTimeout(r, 1000));
          return json({ error: "The current PIN is wrong" }, 400);
        }
        if (next === current) return json({ error: "The new PIN is the same as the current one" }, 400);
        const problem = await pinProblem(next, me.userId, me.isAdmin);
        if (problem) return json({ error: problem }, 400);
        const salt = randomHex(16);
        const hash = await sha256(salt + next);
        const myToken = await sha256(String(body.token));
        if (me.isAdmin) {
          const now = new Date().toISOString();
          await db.from("app_state").upsert([
            { key: "admin_pin_salt", value: salt, updated_at: now },
            { key: "admin_pin_hash", value: hash, updated_at: now },
          ]);
          // log out the admin's other devices
          await db.from("app_sessions").delete().eq("is_admin", true).neq("token_hash", myToken);
        } else {
          await db.from("app_users").update({ pin_salt: salt, pin_hash: hash }).eq("id", me.userId);
          await db.from("app_sessions").delete().eq("user_id", me.userId).neq("token_hash", myToken);
        }
        await logActivity(me, "change_pin");
        return json({ ok: true });
      }

      case "logout": {
        await db.from("app_sessions").delete().eq("token_hash", await sha256(String(body.token)));
        await logActivity(me, "logout");
        return json({ ok: true });
      }

      case "submit": {
        let u: URL;
        try {
          u = new URL(String(body.url ?? "").trim());
          if (!/^https?:$/.test(u.protocol)) throw new Error();
        } catch {
          return json({ error: "Enter a valid video link (starting with https://)" }, 400);
        }
        const jobId = crypto.randomUUID();
        await takeQuota(me, "transcript", jobId);
        const { error } = await db.from("transcripts").insert({
          id: jobId,
          url: u.toString(),
          platform: detectPlatform(u),
          include_lyrics: body.lyrics === true,
          // "original": as spoken, in its own language (SQL 28); otherwise Hindi as before
          ...(body.language === "original" ? { language: "original" } : {}),
          user_id: me.userId,
        });
        if (error) {
          await giveBackQuota(jobId);
          throw error;
        }
        await logActivity(me, "transcript_submit", { id: jobId, platform: detectPlatform(u), url: u.toString() });
        const err = await dispatch(jobId);
        if (err) {
          await db.from("transcripts").update({ status: "error", error: err }).eq("id", jobId);
          return json({ error: err }, 502);
        }
        return json({ id: jobId });
      }

      // transcript from the user's own audio/video file (already uploaded with upload_url)
      case "submit_file": {
        const path = String(body.path ?? "");
        const folder = ownerFolder(me);
        const okPath = path.startsWith(`${folder}tx-`) && !path.includes("..") && /^[\w./-]+$/.test(path);
        if (!okPath) return json({ error: "File not found, please upload again" }, 400);
        const name = String(body.name ?? "").trim().slice(0, 200) || "My file";
        const jobId = crypto.randomUUID();
        await takeQuota(me, "transcript", jobId);
        const { error } = await db.from("transcripts").insert({
          id: jobId,
          url: `upload://recordings/${path}`,
          platform: "other",
          title: name,
          include_lyrics: body.lyrics === true,
          // "original": as spoken, in its own language (SQL 28); otherwise Hindi as before
          ...(body.language === "original" ? { language: "original" } : {}),
          user_id: me.userId,
        });
        if (error) {
          await giveBackQuota(jobId);
          throw error;
        }
        await logActivity(me, "transcript_file", { id: jobId, title: name });
        const err = await dispatch(jobId);
        if (err) {
          await db.from("transcripts").update({ status: "error", error: err }).eq("id", jobId);
          return json({ error: err }, 502);
        }
        return json({ id: jobId });
      }

      case "list": {
        let q = db
          .from("transcripts")
          .select("id,url,platform,title,status,error,include_lyrics,srt_status,source_lang,language,srt_language,keep,folder,backed_up_at,summary,watch_id,created_at,updated_at,transcript,user_id")
          .order("created_at", { ascending: false })
          .limit(100);
        if (!me.isAdmin) q = q.eq("user_id", me.userId).gte("created_at", userCutoff());
        else {
          if (body.kept === true) q = q.eq("keep", true);
          if (typeof body.folder === "string" && body.folder) q = q.eq("folder", body.folder.slice(0, 40));
        }
        // Search in title, link and the full transcript text
        const term = String(body.q ?? "")
          .replace(/[%_,()*\\"'.:]/g, " ")
          .trim()
          .slice(0, 60);
        if (term) q = q.or(`title.ilike."*${term}*",transcript.ilike."*${term}*",url.ilike."*${term}*"`);
        const { data, error } = await q;
        if (error) throw error;
        const names = me.isAdmin ? await userNames() : {};
        const low = term.toLowerCase();
        const items = (data ?? []).map(({ transcript, user_id, ...rest }) => {
          let preview = transcript ? transcript.slice(0, 160) : null;
          if (low && transcript) {
            const at = transcript.toLowerCase().indexOf(low);
            if (at > 60) preview = "…" + transcript.slice(at - 50, at + 110);
          }
          return {
            ...rest,
            owner: me.isAdmin ? (user_id ? names[user_id] ?? "?" : null) : null,
            preview,
          };
        });
        return json({ items });
      }

      case "get": {
        const item = await ownedRow("transcripts", id, me);
        return json({ item });
      }

      // वक्ताओं के नाम बदलना (पुरुष 1 → शिव …): सिर्फ़ लाइन की शुरुआत वाला नाम, बातों के बीच के शब्द नहीं।
      case "rename_speakers": {
        const row = await ownedRow("transcripts", id, me, "id,title,transcript");
        const map = new Map<string, string>();
        for (const [from, to] of Object.entries((body.names ?? {}) as Record<string, unknown>)) {
          const f = String(from).trim();
          const t = String(to ?? "").replace(/[:：\r\n()（）]/g, " ").replace(/\s+/g, " ").trim().slice(0, 40);
          if (f && t && f !== t) map.set(f, t);
        }
        if (!map.size) throw new HttpError(400, "No new name written");
        const esc = (x: string) => x.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
        const olds = [...map.keys()].sort((a, b) => b.length - a.length).map(esc).join("|");
        const re = new RegExp(`^(\\s*)(${olds})(\\s*(?:[(（][^)）\\n]{0,60}[)）])?\\s*[:：])`);
        let changed = 0;
        const out = String(row.transcript ?? "")
          .split("\n")
          .map((ln) => ln.replace(re, (_m, sp: string, name: string, rest: string) => {
            changed++;
            return sp + (map.get(name) ?? name) + rest;
          }))
          .join("\n");
        if (!changed) throw new HttpError(400, "These speakers were not found at the start of any line");
        const { error } = await db.from("transcripts").update({ transcript: out }).eq("id", id);
        if (error) throw error;
        await logActivity(me, "transcript_rename_speakers", { id, names: Object.fromEntries(map), lines: changed });
        return json({ transcript: out, lines: changed });
      }

      case "delete": {
        const row = await ownedRow("transcripts", id, me, "id,title");
        const { error } = await db.from("transcripts").delete().eq("id", id);
        if (error) throw error;
        await logActivity(me, "transcript_delete", { id, title: row.title });
        return json({ ok: true });
      }

      case "make_srt": {
        const row = await ownedRow("transcripts", id, me, "id,url,title,status,srt_status,language");
        if (String(row.url).startsWith("upload://"))
          throw new HttpError(400, "An SRT can be made only for video links. Your own file is not kept after the transcript.");
        if (row.status !== "done") throw new HttpError(400, "The transcript is not ready yet.");
        if (row.srt_status === "pending" || row.srt_status === "processing") return json({ ok: true });
        // the subtitles' language: asked for, or the transcript's own (SQL 28)
        const srtLang = body.language === "original" || body.language === "hindi" ? body.language : row.language;
        const { error } = await db
          .from("transcripts")
          .update({ srt_status: "pending", srt: null, ...(srtLang === "original" ? { srt_language: "original" } : { srt_language: null }) })
          .eq("id", id);
        if (error) throw error;
        const err = await dispatch(`srt:${id}`);
        if (err) {
          await db.from("transcripts").update({ srt_status: null }).eq("id", id);
          throw new HttpError(502, err);
        }
        await logActivity(me, "transcript_srt", { id, title: row.title });
        return json({ ok: true });
      }

      // the video of a transcript's link with its SRT printed on the picture (shows in Download)
      case "subtitle_video": {
        const row = await ownedRow("transcripts", id, me, "id,url,platform,title,status,srt_status");
        if (String(row.url).startsWith("upload://"))
          throw new HttpError(400, "This works only for video links.");
        if (row.srt_status !== "done") throw new HttpError(400, "Make the SRT first.");
        const jobId = crypto.randomUUID();
        await takeQuota(me, "download", jobId);
        const { error } = await db.from("downloads").insert({
          id: jobId,
          user_id: me.userId,
          url: `subs://${id}`,
          platform: row.platform ?? "other",
          kind: "video",
          title: `(Subtitles) ${row.title ?? "Video"}`.slice(0, 300),
        });
        if (error) {
          await giveBackQuota(jobId);
          throw error;
        }
        await logActivity(me, "subtitle_video", { id: jobId, transcript: id });
        const err = await dispatch(jobId, "download.yml");
        if (err) {
          await db.from("downloads").update({ status: "error", error: err }).eq("id", jobId);
          return json({ error: err }, 502);
        }
        return json({ id: jobId });
      }

      case "get_srt": {
        const row = await ownedRow("transcripts", id, me, "id,title,srt,srt_status");
        return json({ srt: row.srt ?? null, status: row.srt_status ?? null, title: row.title ?? null });
      }

      case "retry": {
        const row = await ownedRow("transcripts", id, me, "id,user_id");
        if (row.user_id) await takeQuota(me, "transcript", id);
        const { error } = await db
          .from("transcripts")
          .update({ status: "pending", error: null, updated_at: new Date().toISOString() })
          .eq("id", id);
        if (error) throw error;
        await logActivity(me, "transcript_retry", { id });
        const err = await dispatch(id);
        if (err) {
          await db.from("transcripts").update({ status: "error", error: err }).eq("id", id);
          return json({ error: err }, 502);
        }
        return json({ ok: true });
      }

      // Translator (admin): one piece of text (up to 6000 letters) or one page picture
      case "translate": {
        if (!me.isAdmin) return json({ error: "Only the admin can use the translator" }, 403);
        const to = String(body.to ?? "");
        const from = String(body.from ?? "auto");
        const same = to === "same"; // only read the text of a picture, no translation
        if (!same && !VIDEO_LANGS.includes(to)) return json({ error: "Choose the language to translate into" }, 400);
        const fromName = VIDEO_LANGS.includes(from) ? LANG_NAMES[from] : null;
        const text = String(body.text ?? "").trim();
        const image = typeof body.image === "string" ? body.image : "";
        if (!text && !image) return json({ error: "Nothing to translate" }, 400);
        if (text.length > 6000) return json({ error: "Too long: send at most 6000 letters at a time" }, 400);
        if (image.length > 5_500_000) return json({ error: "The page picture is too big" }, 400);
        const style =
          body.style === "word"
            ? "Translate word to word: keep the original order and every word as close as the target " +
              "language allows; do not add, drop or explain anything."
            : "Translate by meaning: keep the full sense, tone and feeling, in simple natural everyday " +
              "language a reader of that language speaks; do not add, drop or explain anything.";
        if (same && !image) return json({ error: "Choose a language to translate into" }, 400);
        const prompt = same
          ? "Read ALL the text in this picture (a photo, screenshot or scanned page), in order, exactly as " +
            "written, in its own language and script. Do not translate, summarize or add anything. Keep " +
            "headings, paragraphs, lists and line breaks; ignore buttons, icons and app menus in screenshots. " +
            "Reply with the text only."
          : `${image ? "Read all the text in this picture (a photo, screenshot or page) and translate it" : "Translate the text below"}` +
          `${fromName ? ` from ${fromName}` : ""} into ${LANG_NAMES[to]}.\n${style}\n` +
          "Keep the line breaks, paragraphs, lists, numbers, names, hashtags and emojis as they are. " +
          "Keep verses in Sanskrit as they are and put their translation after them. " +
          "Reply with the translation only: no title, no notes, no quotes around it." +
          (text ? `\n\nTEXT:\n${text}` : "");
        const mime = ["image/png", "image/webp", "image/heic", "image/heif"].includes(String(body.mime))
          ? String(body.mime)
          : "image/jpeg";
        const parts = image ? [{ inlineData: { mimeType: mime, data: image } }] : [];
        // in the background (the app asks for the result), so a dropped mobile connection does not lose it
        return startAiJob(async () => {
          const out = await geminiText(prompt, GEMINI_MODELS, parts, 120_000, 0.2);
          await logActivity(me, "translate", { to, letters: text.length, image: !!image });
          return { text: out };
        });
      }

      // rewrite a transcript for sharing (shorter / longer / new wording / hashtags / language)
      case "rewrite_transcript":
        return startAiJob(async () => {
        // a saved transcript (id), or text from voice typing (text)
        const text = id
          ? String((await ownedRow("transcripts", id, me, "id,title,transcript")).transcript ?? "").trim()
          : String(body.text ?? "").trim().slice(0, 60000);
        if (!text) throw new HttpError(400, "The transcript is empty");
        const length = ["short", "same", "long"].includes(String(body.length)) ? String(body.length) : "same";
        const language = [...VIDEO_LANGS, "hinglish"].includes(String(body.language))
          ? String(body.language)
          : "hindi";
        const reword = body.reword === true;
        const hashtags = body.hashtags === true;
        const rules = [
          length === "short"
            ? "Make it about half as long: keep only the main points, in flowing sentences."
            : length === "long"
              ? "Make it somewhat longer (about 1.5 times): explain the points a little more, add no new facts."
              : "Keep about the same length.",
          reword
            ? "Rewrite it in fresh, natural wording: same meaning, different sentences."
            : "Keep the original wording as much as possible; only tidy it up.",
          language === "hinglish"
            ? "Write in Hinglish: Hindi written in Roman (English) letters, as people type on WhatsApp."
            : `Write in ${LANG_NAMES[language]} (translate if the original is in another language).`,
          hashtags
            ? "At the end, on a new line, add 6 to 10 relevant hashtags (mix of Hindi and English words, no spaces inside a hashtag)."
            : "Do not add hashtags.",
          !reword && length === "same" && !hashtags
            ? "This is a faithful copy / translation: keep the layout exactly (headings, line breaks, lists, table rows with ' | ', the '--- 2 ---' page lines); no markdown signs, no emojis unless the original has them."
            : "Keep it ready to paste in WhatsApp or as a social media caption: short paragraphs, no headings, no markdown, no emojis unless the original has them.",
          "If it is a conversation with speaker labels at the start of lines (like 'पुरुष 1:' or a name and a colon), keep it as a conversation: every turn on a new paragraph starting with the same label (translate the words पुरुष / स्त्री into the chosen language, keep real names).",
          "Do not add facts that are not in the original. Output only the final text.",
        ];
        const out = clean(
          await geminiText(
            `Here is a transcript of a video. Prepare it for sharing.\n- ${rules.join("\n- ")}\n\nTRANSCRIPT:\n${text.slice(0, 60000)}`,
            FAST_MODELS,
          ),
        );
        await logActivity(me, id ? "transcript_rewrite" : "voice_rewrite", { id: id || null, length, language, reword, hashtags });
        return { text: out };
        });

      // ready-made post kit for social media from a transcript (id) or typed text (text)
      // ---- Posts to Facebook Page / Instagram (admin) ----
      case "create_post": {
        if (!me.isAdmin) return json({ error: "Only the admin can do this" }, 403);
        const table = body.source === "video" ? "videos" : "downloads";
        const row = await ownedRow(table, id, me, "id,status");
        if (row.status !== "done") return json({ error: "The file is not ready (or has expired)." }, 400);
        const targets = (Array.isArray(body.targets) ? body.targets : [])
          .map(String)
          .filter((t: string) => t === "facebook" || t === "instagram");
        if (!targets.length) return json({ error: "Choose Facebook and / or Instagram" }, 400);
        const when = body.at ? new Date(String(body.at)) : new Date();
        if (Number.isNaN(when.getTime())) return json({ error: "Choose a proper date and time" }, 400);
        if (when.getTime() > Date.now() + 60 * 24 * 3600 * 1000)
          return json({ error: "A post can be planned up to 60 days ahead" }, 400);
        const later = when.getTime() > Date.now() + 2 * 60 * 1000;
        const postId = crypto.randomUUID();
        const { error } = await db.from("posts").insert({
          id: postId,
          media_table: table,
          media_id: id,
          targets: [...new Set(targets)],
          caption: String(body.caption ?? "").slice(0, 2200),
          scheduled_at: when.toISOString(),
        });
        if (error) throw error;
        if (later) {
          // keep the file until it is posted
          await db.from(table).update({ keep: true }).eq("id", id);
        } else {
          const err = await dispatch(postId, "publish.yml");
          if (err) {
            await db.from("posts").update({ status: "error", error: err }).eq("id", postId);
            return json({ error: err }, 502);
          }
        }
        await logActivity(me, "post_create", { id: postId, targets, later });
        return json({ id: postId, later });
      }

      case "list_posts": {
        if (!me.isAdmin) return json({ error: "Only the admin can do this" }, 403);
        const { data, error } = await db
          .from("posts")
          .select("*")
          .order("scheduled_at", { ascending: false })
          .limit(50);
        if (error) throw error;
        const titles: Record<string, string> = {};
        for (const t of ["videos", "downloads"] as const) {
          const ids = (data ?? []).filter((p) => p.media_table === t).map((p) => p.media_id);
          if (ids.length) {
            const { data: rows } = await db.from(t).select("id,title").in("id", ids);
            for (const r of rows ?? []) titles[r.id] = r.title ?? "";
          }
        }
        return json({ items: (data ?? []).map((p) => ({ ...p, title: titles[p.media_id] ?? null })) });
      }

      case "delete_post": {
        if (!me.isAdmin) return json({ error: "Only the admin can do this" }, 403);
        const { error } = await db.from("posts").delete().eq("id", id).neq("status", "posting");
        if (error) throw error;
        return json({ ok: true });
      }

      case "retry_post": {
        if (!me.isAdmin) return json({ error: "Only the admin can do this" }, 403);
        await db.from("posts").update({ status: "pending", error: null }).eq("id", id).eq("status", "error");
        const err = await dispatch(id, "publish.yml");
        if (err) return json({ error: err }, 502);
        return json({ ok: true });
      }

      // ---- Google Drive backup of kept items (admin) ----
      case "backup_now": {
        if (!me.isAdmin) return json({ error: "Only the admin can do this" }, 403);
        const err = await dispatch("now", "backup.yml");
        if (err) return json({ error: err }, 502);
        await logActivity(me, "backup_now", {});
        return json({ ok: true });
      }

      // ---- YouTube channel watch (admin) ----
      case "list_watches": {
        if (!me.isAdmin) return json({ error: "Only the admin can do this" }, 403);
        const { data, error } = await db.from("watches").select("*").order("created_at", { ascending: true });
        if (error) throw error;
        return json({ items: data ?? [] });
      }

      case "add_watch": {
        if (!me.isAdmin) return json({ error: "Only the admin can do this" }, 403);
        const raw = String(body.url ?? "").trim();
        let channelId = raw.match(/(UC[\w-]{22})/)?.[1] ?? null;
        let title: string | null = null;
        if (!channelId) {
          let u: URL;
          try {
            u = new URL(raw.startsWith("@") ? `https://www.youtube.com/${raw}` : raw);
          } catch {
            return json({ error: "Paste the channel link, like https://www.youtube.com/@name" }, 400);
          }
          if (!/(^|\.)youtube\.com$|^youtu\.be$/.test(u.hostname))
            return json({ error: "Only YouTube channels can be watched" }, 400);
          const page = await fetch(u.toString(), {
            headers: { "User-Agent": "Mozilla/5.0", "Accept-Language": "en", Cookie: "CONSENT=YES+1" },
          }).then((r) => r.text()).catch(() => "");
          channelId =
            page.match(/"externalId":"(UC[\w-]{22})"/)?.[1] ??
            page.match(/itemprop="channelId" content="(UC[\w-]{22})"/)?.[1] ??
            page.match(/"channelId":"(UC[\w-]{22})"/)?.[1] ??
            null;
          if (!channelId) return json({ error: "Could not find this channel. Paste the channel's own link." }, 400);
        }
        const feed = await fetch(`https://www.youtube.com/feeds/videos.xml?channel_id=${channelId}`)
          .then((r) => (r.ok ? r.text() : ""))
          .catch(() => "");
        if (!feed) return json({ error: "This channel could not be read. Check the link." }, 400);
        title = feed.match(/<title>([^<]*)<\/title>/)?.[1]?.replace(/&amp;/g, "&") ?? null;
        const last = feed.match(/<yt:videoId>([\w-]+)<\/yt:videoId>/)?.[1] ?? null;
        const { error } = await db.from("watches").upsert(
          { channel_id: channelId, title, channel_url: raw.slice(0, 300), last_video_id: last, active: true,
            last_checked: new Date().toISOString() },
          { onConflict: "channel_id" },
        );
        if (error) throw error;
        await logActivity(me, "watch_add", { title });
        return json({ ok: true, title });
      }

      case "set_watch": {
        if (!me.isAdmin) return json({ error: "Only the admin can do this" }, 403);
        if (body.remove === true) {
          const { error } = await db.from("watches").delete().eq("id", id);
          if (error) throw error;
        } else {
          const { error } = await db.from("watches").update({ active: body.active === true }).eq("id", id);
          if (error) throw error;
        }
        return json({ ok: true });
      }

      // ---- Posts tab (admin): 2 posts a day for each Facebook profile, approval, copy-paste ----
      case "social_list": {
        if (!me.isAdmin) return json({ error: "Only the admin can do this" }, 403);
        const date = /^\d{4}-\d{2}-\d{2}$/.test(String(body.date ?? "")) ? String(body.date) : istToday();
        await emptyPhotoTrash().catch(() => {});
        const [acc, drafts, days, gone] = await Promise.all([
          db.from("social_accounts").select("*").order("sort", { ascending: true }),
          db.from("social_drafts").select("*").eq("for_date", date).order("slot", { ascending: true }),
          db.from("social_drafts").select("for_date,status").order("for_date", { ascending: false }).limit(400),
          db.from("social_memory").select("account_id,slot,how").eq("for_date", date),
        ]);
        if (acc.error) throw acc.error;
        if (drafts.error) throw drafts.error;
        // photos of the posts: links that work for 6 hours
        const paths = (drafts.data ?? []).flatMap((d) =>
          ((d.photos ?? []) as { path?: string }[])
            .map((p) => p.path)
            .filter((x): x is string => !!x && !x.startsWith("ext:")),
        );
        const urls: Record<string, string> = {};
        if (paths.length) {
          const { data: signed } = await db.storage.from("social").createSignedUrls(paths, 6 * 3600);
          for (const x of signed ?? []) if (x.path && x.signedUrl) urls[x.path] = x.signedUrl;
        }
        for (const d of drafts.data ?? []) {
          // Unsplash photos stay on Unsplash's own links
          d.photos = ((d.photos ?? []) as { path: string; link?: string }[]).map((p) => ({
            ...p,
            url: p.link ?? urls[p.path] ?? null,
          }));
        }
        const byDay: Record<string, { total: number; waiting: number }> = {};
        for (const d of days.data ?? []) {
          const x = (byDay[d.for_date] ??= { total: 0, waiting: 0 });
          x.total++;
          if (d.status === "ready" || d.status === "approved") x.waiting++;
        }
        return json({
          date,
          today: istToday(),
          accounts: acc.data ?? [],
          drafts: drafts.data ?? [],
          // posts of this day that left the app (posted, or deleted at 11 PM)
          gone: gone.data ?? [],
          days: Object.entries(byDay).slice(0, 30).map(([d, v]) => ({ date: d, ...v })),
        });
      }

      // delete one post (and its stored photos); its numbers stay, without the link to it
      case "social_delete_draft": {
        if (!me.isAdmin) return json({ error: "Only the admin can do this" }, 403);
        const id = String(body.id ?? "");
        const { data: cur } = await db.from("social_drafts").select("id,status,photos").eq("id", id).maybeSingle();
        if (!cur) return json({ error: "This post is not there any more" }, 404);
        if (cur.status === "writing") return json({ error: "It is being written now: wait a minute" }, 409);
        const paths = ((cur.photos ?? []) as { path: string }[])
          .map((p) => p.path)
          .filter((p) => p && !p.startsWith("ext:"));
        if (paths.length) await db.storage.from("social").remove(paths);
        const { error } = await db.from("social_drafts").delete().eq("id", id);
        if (error) return json({ error: "Could not delete: " + error.message }, 500);
        return json({ ok: true });
      }

      // posts from a transcript: one extra post of today for every chosen profile
      // ... or from the admin's own text (written or pasted in the Posts tab; SQL 27)
      case "social_from_text":
      case "social_from_transcript": {
        if (!me.isAdmin) return json({ error: "Only the admin can do this" }, 403);
        const fromText = action === "social_from_text";
        const tid = fromText ? null : String(body.transcript_id ?? "");
        const text = fromText ? String(body.text ?? "").trim() : null;
        if (fromText) {
          if ((text ?? "").length < 30) return json({ error: "Write a little more (at least 30 letters)" }, 400);
          if ((text ?? "").length > 20000) return json({ error: "The text is too long (20,000 letters at most)" }, 400);
        } else {
          const { data: tr } = await db.from("transcripts").select("id,status,transcript").eq("id", tid).maybeSingle();
          if (!tr || tr.status !== "done" || !String(tr.transcript ?? "").trim())
            return json({ error: "This transcript is not ready" }, 400);
        }
        const ids = Array.isArray(body.accounts) ? (body.accounts as unknown[]).map(String).slice(0, 10) : [];
        const { data: accs } = await db.from("social_accounts").select("id").in("id", ids.length ? ids : ["-"]);
        if (!accs?.length) return json({ error: "Choose at least one profile" }, 400);
        const today = istToday();
        const made: string[] = [];
        for (const a of accs) {
          const { data: last } = await db
            .from("social_drafts")
            .select("slot")
            .eq("account_id", a.id)
            .eq("for_date", today)
            .order("slot", { ascending: false })
            .limit(1);
          const { data: lastGone } = await db
            .from("social_memory")
            .select("slot")
            .eq("account_id", a.id)
            .eq("for_date", today)
            .order("slot", { ascending: false })
            .limit(1);
          const slot = Math.max(3, Number(last?.[0]?.slot ?? 0) + 1, Number(lastGone?.[0]?.slot ?? 0) + 1);
          if (slot > 20) return json({ error: "Too many posts for today on one profile" }, 400);
          const { data: row, error } = await db
            .from("social_drafts")
            .insert({
              account_id: a.id,
              for_date: today,
              slot,
              status: "writing",
              source_transcript_id: tid,
              ...(fromText ? { source_text: text } : {}),
              source_own: body.own === true,
            })
            .select("id")
            .single();
          if (error) throw error;
          made.push(row.id);
        }
        const err = await dispatch(`drafts:${made.join(",")}`, "social.yml");
        if (err) {
          await db.from("social_drafts").update({ status: "error", error: err }).in("id", made);
          return json({ error: err }, 502);
        }
        await logActivity(me, fromText ? "social_from_text" : "social_from_transcript", {
          ...(fromText ? { letters: (text ?? "").length } : { transcript: tid }),
          posts: made.length,
        });
        return json({ ok: true, count: made.length, date: today });
      }

      case "social_update_draft": {
        if (!me.isAdmin) return json({ error: "Only the admin can do this" }, 403);
        const f: Record<string, unknown> = { updated_at: new Date().toISOString() };
        if (typeof body.body === "string") f.body = body.body.slice(0, 20000);
        if (typeof body.card_line === "string") f.card_line = body.card_line.slice(0, 400);
        if (typeof body.use_picture === "boolean") f.use_picture = body.use_picture;
        if (["none", "photo", "photo_line"].includes(String(body.picture_mode))) f.picture_mode = body.picture_mode;
        if (typeof body.photo_pick === "string") {
          const { data: cur } = await db.from("social_drafts").select("photos").eq("id", id).maybeSingle();
          const ok = ((cur?.photos ?? []) as { path: string }[]).some((p) => p.path === body.photo_pick);
          if (!ok) return json({ error: "This photo is not one of this post's photos" }, 400);
          f.photo_pick = body.photo_pick;
          f.photo_crop = null;
        }
        if (body.photo_crop === null) f.photo_crop = null;
        else if (body.photo_crop && typeof body.photo_crop === "object") {
          const c = body.photo_crop as Record<string, unknown>;
          const n = (k: string) => Math.min(1, Math.max(0, Number(c[k])));
          const crop = { x: n("x"), y: n("y"), w: n("w"), h: n("h") };
          if (Object.values(crop).some((v) => !Number.isFinite(v)) || crop.w < 0.02 || crop.h < 0.02)
            return json({ error: "This crop is not right" }, 400);
          crop.w = Math.min(crop.w, 1 - crop.x);
          crop.h = Math.min(crop.h, 1 - crop.y);
          f.photo_crop = crop;
        }
        // 2nd and 3rd photo of the post: [{path, crop}], each one of this post's photos
        if (Array.isArray(body.photo_more)) {
          const { data: cur } = await db.from("social_drafts").select("photos,photo_pick").eq("id", id).maybeSingle();
          const paths = new Set(((cur?.photos ?? []) as { path: string }[]).map((p) => p.path));
          const first = String(f.photo_pick ?? cur?.photo_pick ?? "");
          const more: { path: string; crop: Record<string, number> | null }[] = [];
          for (const x of (body.photo_more as unknown[]).slice(0, 2)) {
            const o = (x ?? {}) as Record<string, unknown>;
            const path = String(o.path ?? "");
            if (!paths.has(path) || path === first || more.some((m) => m.path === path))
              return json({ error: "This photo is not one of this post's photos" }, 400);
            let crop: Record<string, number> | null = null;
            if (o.crop && typeof o.crop === "object") {
              const c = o.crop as Record<string, unknown>;
              const n = (k: string) => Math.min(1, Math.max(0, Number(c[k])));
              crop = { x: n("x"), y: n("y"), w: n("w"), h: n("h") };
              if (Object.values(crop).some((v) => !Number.isFinite(v)) || crop.w < 0.02 || crop.h < 0.02)
                return json({ error: "This crop is not right" }, 400);
              crop.w = Math.min(crop.w, 1 - crop.x);
              crop.h = Math.min(crop.h, 1 - crop.y);
            }
            more.push({ path, crop });
          }
          f.photo_more = more;
        }
        if (typeof body.post_link === "string") f.post_link = body.post_link.trim().slice(0, 500) || null;
        const st = String(body.status ?? "");
        if (["ready", "approved", "posted", "rejected"].includes(st)) {
          f.status = st;
          if (st === "approved") f.approved_at = new Date().toISOString();
          if (st === "posted") f.posted_at = new Date().toISOString();
          if (st === "ready") Object.assign(f, { approved_at: null, posted_at: null });
        }
        const { data, error } = await db.from("social_drafts").update(f).eq("id", id).select("*").maybeSingle();
        if (error) throw error;
        if (!data) return json({ error: "This post was not found" }, 404);
        if (data.status === "posted") {
          // posted: the post and its photos leave the app; a short memory stays (SQL 26)
          const { data: files, error: fe } = await db.rpc("social_forget", { p_ids: [id] });
          if (fe) return json({ error: "Marked as posted, but could not remove it: " + fe.message }, 500);
          const paths = (files ?? []) as string[];
          if (paths.length) {
            const { error: re } = await db.storage.from("social").remove(paths);
            if (!re) await db.from("social_photo_trash").delete().in("path", paths);
          }
          return json({ item: null, deleted: true });
        }
        return json({ item: data });
      }

      case "social_write": {
        // write again one post (id), or all missing posts of a day (date)
        if (!me.isAdmin) return json({ error: "Only the admin can do this" }, 403);
        let job: string;
        if (id) {
          const { data, error } = await db
            .from("social_drafts")
            .update({ status: "writing", error: null, updated_at: new Date().toISOString() })
            .eq("id", id)
            .in("status", ["ready", "approved", "rejected", "error"])
            .select("id");
          if (error) throw error;
          if (!data?.length) return json({ error: "A posted post cannot be written again" }, 400);
          job = `draft:${id}`;
        } else {
          const date = /^\d{4}-\d{2}-\d{2}$/.test(String(body.date ?? "")) ? String(body.date) : istToday();
          if (body.all === true) {
            // write the whole day again: every post that is not posted yet (approved ones too)
            const { error } = await db
              .from("social_drafts")
              .update({ status: "writing", error: null, updated_at: new Date().toISOString() })
              .eq("for_date", date)
              .neq("status", "posted");
            if (error) throw error;
          }
          job = `date:${date}`;
        }
        const err = await dispatch(job, "social.yml");
        if (err) {
          if (id) await db.from("social_drafts").update({ status: "error", error: err }).eq("id", id);
          return json({ error: err }, 502);
        }
        await logActivity(me, "social_write", { job });
        return json({ ok: true });
      }

      case "social_update_account": {
        if (!me.isAdmin) return json({ error: "Only the admin can do this" }, 403);
        const f: Record<string, unknown> = { updated_at: new Date().toISOString() };
        for (const k of ["name", "profile_url", "hashtag", "topics", "style"]) {
          if (typeof body[k] === "string") f[k] = (body[k] as string).trim().slice(0, 3000) || null;
        }
        if (f.name === null) return json({ error: "The name cannot be empty" }, 400);
        if (["start", "end", "none"].includes(String(body.hashtag_pos))) f.hashtag_pos = body.hashtag_pos;
        if (typeof body.use_trends === "boolean") f.use_trends = body.use_trends;
        if (typeof body.active === "boolean") f.active = body.active;
        for (const k of ["min_chars", "max_chars"]) {
          if (body[k] === undefined) continue;
          const n = Number(body[k]);
          f[k] = body[k] === null || body[k] === "" || !Number.isFinite(n) || n <= 0 ? null : Math.min(20000, Math.round(n));
        }
        if (f.min_chars && f.max_chars && (f.min_chars as number) > (f.max_chars as number))
          return json({ error: "The shortest length is more than the longest" }, 400);
        if (body.followers !== undefined)
          f.followers = Number.isFinite(Number(body.followers)) ? Math.max(0, Math.round(Number(body.followers))) : null;
        const { data, error } = await db.from("social_accounts").update(f).eq("id", id).select("*").maybeSingle();
        if (error) throw error;
        if (!data) return json({ error: "This profile was not found" }, 404);
        return json({ item: data });
      }

      case "social_stats": {
        if (!me.isAdmin) return json({ error: "Only the admin can do this" }, 403);
        const acc = String(body.account_id ?? "");
        let q = db
          .from("social_stats")
          .select("id,account_id,post_date,text,place,views,viewers,engagement,comments,impressions,link,use_as_example,source")
          .order("views", { ascending: false, nullsFirst: false })
          .limit(acc ? 200 : 500);
        if (acc) q = q.eq("account_id", acc);
        const { data, error } = await q;
        if (error) throw error;
        return json({ items: data ?? [] });
      }

      case "social_set_stat": {
        if (!me.isAdmin) return json({ error: "Only the admin can do this" }, 403);
        if (body.remove === true) {
          const { error } = await db.from("social_stats").delete().eq("id", id);
          if (error) throw error;
        } else {
          const { error } = await db
            .from("social_stats")
            .update({ use_as_example: body.use_as_example === true, updated_at: new Date().toISOString() })
            .eq("id", id);
          if (error) throw error;
        }
        return json({ ok: true });
      }

      case "social_import": {
        // rows read from Facebook's "Export data" file (or a file Claude made): same post again = numbers updated
        if (!me.isAdmin) return json({ error: "Only the admin can do this" }, 403);
        const acc = String(body.account_id ?? "");
        const { data: a } = await db.from("social_accounts").select("id").eq("id", acc).maybeSingle();
        if (!a) return json({ error: "Choose the profile this file belongs to" }, 400);
        const rows = (Array.isArray(body.rows) ? body.rows : []).slice(0, 2000) as Record<string, unknown>[];
        const num = (v: unknown) => {
          const n = Number(String(v ?? "").replace(/[,\s]/g, ""));
          return Number.isFinite(n) && String(v ?? "").trim() !== "" ? Math.round(n) : null;
        };
        const parsed = rows
          .map((r) => {
            const text = String(r.text ?? "").trim().slice(0, 6000);
            const date = /^\d{4}-\d{2}-\d{2}$/.test(String(r.post_date ?? "")) ? String(r.post_date) : null;
            const link = String(r.link ?? "").trim().slice(0, 500) || null;
            const key = `${acc}:` + (link ?? `${date ?? "?"}:${text.slice(0, 80)}`);
            return {
              account_id: acc,
              key,
              post_date: date,
              text: text || null,
              place: String(r.place ?? "").trim().slice(0, 200) || null,
              views: num(r.views),
              viewers: num(r.viewers),
              engagement: num(r.engagement),
              comments: num(r.comments),
              impressions: num(r.impressions),
              link,
              use_as_example: text.length >= 20,
              source: String(body.source ?? "file").slice(0, 60),
              updated_at: new Date().toISOString(),
            };
          })
          .filter((r) => r.views !== null || r.engagement !== null);
        if (!parsed.length) return json({ error: "No post with views was found in this file" }, 400);
        // one row per key (the last one wins), so the upsert does not fail on repeats
        const unique = [...new Map(parsed.map((r) => [r.key, r])).values()];
        const { error } = await db.from("social_stats").upsert(unique, { onConflict: "key" });
        if (error) throw error;
        await logActivity(me, "social_import", { account: acc, rows: unique.length });
        return json({ ok: true, rows: unique.length });
      }

      // Summary, key points and chapters (with times when the SRT is made) of a transcript
      case "summary":
        return startAiJob(async () => {
          const row = await ownedRow("transcripts", id, me, "id,title,transcript,srt,srt_status");
          const text = String(row.transcript ?? "").trim();
          if (!text) throw new HttpError(400, "There is no text");
          const timed = row.srt_status === "done" && row.srt ? srtLines(String(row.srt)) : "";
          const language = [...VIDEO_LANGS, "hinglish"].includes(String(body.language)) ? String(body.language) : "hindi";
          const langRule =
            language === "hinglish"
              ? "Write in Hinglish: Hindi in Roman (English) letters."
              : `Write in ${LANG_NAMES[language]}.`;
          const raw = clean(
            await geminiText(
              "Read this video transcript and summarise it. " + langRule +
                " Use only what is said; add nothing. Return only JSON:\n" +
                '{"summary": "the gist in 4-6 sentences", "key_points": [5 to 10 short key points]' +
                (timed
                  ? ', "chapters": [{"t": "M:SS or H:MM:SS when the topic starts", "title": "short chapter title"}] ' +
                    "(4 to 12 chapters, the first at 0:00, times taken from the timed text)"
                  : "") +
                "}\n\n" +
                (timed ? `TIMED TEXT (time then words):\n${timed}` : `TRANSCRIPT:\n${text}`),
              GEMINI_MODELS,
            ),
          );
          let r: Record<string, unknown>;
          try {
            r = JSON.parse(raw.slice(raw.indexOf("{"), raw.lastIndexOf("}") + 1));
          } catch {
            throw new Error("Gemini gave an unexpected answer. Please try again.");
          }
          const list = (v: unknown) => (Array.isArray(v) ? v.map((x) => String(x).trim()).filter(Boolean) : []);
          const chapters = (Array.isArray(r.chapters) ? r.chapters : [])
            .map((c: Record<string, unknown>) => ({ t: String(c?.t ?? "").trim(), title: String(c?.title ?? "").trim() }))
            .filter((c: { t: string; title: string }) => /^\d{1,2}(:\d{2}){1,2}$/.test(c.t) && c.title)
            .slice(0, 20);
          await logActivity(me, "summary", { id });
          return {
            summary: String(r.summary ?? "").trim(),
            key_points: list(r.key_points).slice(0, 12),
            chapters,
            has_times: !!timed,
          };
        });

      // Ask a question about one transcript: the answer comes only from what is said in it
      case "ask":
        return startAiJob(async () => {
          const row = await ownedRow("transcripts", id, me, "id,transcript,srt,srt_status");
          const text = String(row.transcript ?? "").trim();
          if (!text) throw new HttpError(400, "There is no text");
          const q = String(body.question ?? "").trim().slice(0, 500);
          if (!q) throw new HttpError(400, "Write a question");
          const timed = row.srt_status === "done" && row.srt ? srtLines(String(row.srt)) : "";
          const hist = (Array.isArray(body.history) ? body.history : [])
            .slice(-6)
            .map((h: Record<string, unknown>) => `Q: ${String(h?.q ?? "").slice(0, 300)}\nA: ${String(h?.a ?? "").slice(0, 800)}`)
            .join("\n");
          const answer = await geminiText(
            "Answer the question using ONLY this video's transcript. Answer in the same language and script as the " +
              "question (Hindi question -> Hindi answer). Be short and clear. If the transcript does not say it, " +
              'say so plainly (for example "इस वीडियो में इसके बारे में नहीं बताया गया है।"). ' +
              (timed ? "Where it helps, mention the time (M:SS) where it is said. " : "") +
              "\n\n" +
              (timed ? `TIMED TEXT:\n${timed}` : `TRANSCRIPT:\n${text}`) +
              (hist ? `\n\nEARLIER QUESTIONS:\n${hist}` : "") +
              `\n\nQUESTION: ${q}`,
            FAST_MODELS,
          );
          await logActivity(me, "ask", { id });
          return { answer: clean(answer).trim() };
        });

      case "post_kit":
        return startAiJob(async () => {
          const text = id
            ? String((await ownedRow("transcripts", id, me, "id,transcript")).transcript ?? "").trim()
            : String(body.text ?? "").trim().slice(0, 60000);
          if (!text) throw new HttpError(400, "There is no text");
          const language = [...VIDEO_LANGS, "hinglish"].includes(String(body.language))
            ? String(body.language)
            : "hindi";
          const langRule =
            language === "hinglish"
              ? "Write everything in Hinglish: Hindi in Roman (English) letters."
              : `Write everything in ${LANG_NAMES[language]}.`;
          const raw = clean(
            await geminiText(
              "From this video transcript, prepare a ready-to-use social media post kit. " +
                langRule +
                " Do not add facts that are not in the transcript. Return only JSON with these keys:\n" +
                '{"titles": [3 catchy titles for YouTube, each under 70 characters], ' +
                '"description": "a YouTube description of 3-5 short paragraphs", ' +
                '"key_points": [4 to 7 short key points], ' +
                '"caption": "a short Facebook/Instagram caption, 2-4 lines", ' +
                '"hashtags": [10 to 15 relevant hashtags, each starting with #, no spaces inside]}\n\n' +
                `TRANSCRIPT:\n${text}`,
              FAST_MODELS,
            ),
          );
          let kit: Record<string, unknown>;
          try {
            kit = JSON.parse(raw.slice(raw.indexOf("{"), raw.lastIndexOf("}") + 1));
          } catch {
            throw new Error("Gemini gave an unexpected answer. Please try again.");
          }
          const list = (v: unknown) => (Array.isArray(v) ? v.map((x) => String(x).trim()).filter(Boolean) : []);
          await logActivity(me, "post_kit", { id: id || null, language });
          return {
            titles: list(kit.titles).slice(0, 5),
            description: String(kit.description ?? "").trim(),
            key_points: list(kit.key_points).slice(0, 10),
            caption: String(kit.caption ?? "").trim(),
            hashtags: list(kit.hashtags)
              .map((h) => (h.startsWith("#") ? h : `#${h}`).replace(/\s+/g, ""))
              .slice(0, 20),
          };
        });

      case "ai_result": {
        const job = String(body.job ?? "");
        if (!/^[0-9a-f-]{36}$/.test(job)) return json({ error: "Bad job" }, 400);
        const { data } = await db.from("app_state").select("value").eq("key", `ai:${job}`).maybeSingle();
        if (!data) return json({ status: "error", error: "Not found (please try again)" });
        return json(JSON.parse(data.value));
      }

      // voice typing: a short recording from the phone -> text (more accurate than live typing)
      case "voice_to_text":
        return startAiJob(async () => {
        const audio = String(body.audio ?? "");
        const mime = String(body.mime ?? "audio/webm").split(";")[0];
        if (!audio || !/^audio\/[a-z0-9.+-]+$/i.test(mime)) throw new HttpError(400, "No recording received");
        if (audio.length > 14_000_000) throw new HttpError(400, "Recording is too long (keep it under about 10 minutes)");
        const lang = body.language === "english" ? "english" : "hindi";
        const text = clean(
          await geminiText(
            lang === "hindi"
              ? "Write down exactly what is spoken in this recording, in Hindi (Devanagari script). Keep English words the speaker mixes in, written in Devanagari. Add proper punctuation (comma, पूर्ण विराम।, question marks) and paragraph breaks. Output only the text."
              : "Write down exactly what is spoken in this recording, in English, with proper punctuation and paragraph breaks. Output only the text.",
            FAST_MODELS,
            [{ inline_data: { mime_type: mime, data: audio } }],
          ),
        );
        await logActivity(me, "voice_typing", { language: lang, chars: text.length });
        return { text };
        });

      // ---------------- script -> video ----------------
      case "write_script":
        return startAiJob(async () => {
        // id = a finished transcript: write a NEW script on the same subject, in fresh words
        const source = id
          ? String((await ownedRow("transcripts", id, me, "id,transcript")).transcript ?? "")
              .trim()
              .slice(0, 30000)
          : "";
        if (id && !source) throw new HttpError(400, "The transcript is empty");
        const topic = source ? "the subject of the video transcript given below" : String(body.topic ?? "").trim();
        if (!topic) throw new HttpError(400, "Enter a topic");
        const lengthKey = me.isAdmin ? String(body.length ?? "reel") : "reel";
        const language = VIDEO_LANGS.includes(String(body.language)) ? String(body.language) : "hindi";
        const len = LENGTHS[lengthKey] ?? LENGTHS.reel;
        const min = Math.round(len.max * 0.75);
        const started = Date.now();
        let script = clean(
          await geminiText(
            `Write a narration script in ${LANG_NAMES[language]} for a social media video on this topic: "${topic}".\n` +
              `Length: ${len.desc}. STRICT LIMIT: between ${min} and ${len.max} words in total. Count carefully.\n` +
              "Rules: start with a strong hook line; speak directly to the viewer; short clear sentences; " +
              "factually careful and respectful; no headings, no scene directions, no emojis, no hashtags, " +
              "no speaker labels; write numbers as words where natural. Output only the script text." +
              (source
                ? "\nUse the main ideas and facts of this transcript, but write a completely new, original script " +
                  "in your own words: do not copy its sentences and add no facts that are not in it.\n\nTranscript:\n" +
                  source
                : ""),
            GEMINI_MODELS,
            [],
            100_000,
          ),
        );
        // too long: ask a fast model to shorten it, only if there is time left (else keep it; it can be edited)
        const left = 135_000 - (Date.now() - started);
        if (wordCount(script) > len.max * 1.15 && left > 15_000) {
          try {
            script = clean(
              await geminiText(
                `Shorten this Hindi narration script to at most ${len.max} words. Keep the hook, the meaning ` +
                  `and the style and the language. Output only the shortened script.\n\n${script}`,
                FAST_MODELS,
                [],
                left - 5_000,
              ),
            );
          } catch {
            /* keep the longer script */
          }
        }
        await logActivity(me, "write_script", {
          topic: source ? `(from transcript) ${source.slice(0, 120)}` : topic.slice(0, 200),
          length: lengthKey,
        });
        return { script, words: wordCount(script) };
        });

      // text from photos, screenshots, camera scans or a PDF; saved in History like a transcript
      case "ocr":
        return startAiJob(async () => {
          const paths: string[] = (Array.isArray(body.paths) ? body.paths : []).map(String).slice(0, 10);
          if (!paths.length) throw new HttpError(400, "Choose a photo or a PDF first");
          const folder = ownerFolder(me);
          for (const p of paths)
            if (!p.startsWith(`${folder}ocr-`) || p.includes("..") || !/^[\w./-]+$/.test(p))
              throw new HttpError(400, "File not found, please choose it again");
          const jobId = crypto.randomUUID();
          await takeQuota(me, "transcript", jobId);
          try {
            const parts: Record<string, unknown>[] = [];
            let total = 0;
            for (const p of paths) {
              const { data: blob, error } = await db.storage.from("recordings").download(p);
              if (error || !blob) throw new HttpError(400, "File not found, please choose it again");
              const bytes = new Uint8Array(await blob.arrayBuffer());
              total += bytes.length;
              if (total > 18 * 1024 * 1024)
                throw new HttpError(400, "The files are too big together (over 18 MB). Send fewer pages at a time.");
              const ext = p.split(".").pop()!.toLowerCase();
              const mime =
                ext === "pdf" ? "application/pdf"
                : ext === "png" ? "image/png"
                : ext === "webp" ? "image/webp"
                : ext === "heic" ? "image/heic"
                : ext === "heif" ? "image/heif"
                : "image/jpeg";
              parts.push({ inline_data: { mime_type: mime, data: toBase64(bytes) } });
            }
            const raw = await geminiText(
              "Read ALL the text in these pictures / pages (photos, screenshots, camera scans or a PDF), in order, " +
                "exactly as written, in its own language and script. Do not translate, summarize, explain or add anything.\n" +
                "Keep the layout: headings on their own line, a blank line between paragraphs, one item per line in lists, " +
                "and keep line breaks of poems, addresses and bills. Write a table row by row, with ' | ' between the cells. " +
                "Ignore buttons, icons and app menus in screenshots; keep the messages / content. " +
                "If there are several pictures, start each one with a line like '--- 2 ---'.\n" +
                "Answer in exactly this form:\nLANGUAGE: <the main language of the text, in English, e.g. Hindi, English, Gujarati>\n" +
                "TEXT:\n<the text>",
              GEMINI_MODELS,
              parts,
              120_000,
            );
            const lang = (raw.match(/^\s*LANGUAGE:\s*([^\n]+)/i)?.[1] ?? "").trim().replace(/[^\p{L} ,-]/gu, "").slice(0, 40);
            const text = raw.replace(/^\s*LANGUAGE:[^\n]*\n/i, "").replace(/^\s*TEXT:\s*\n?/i, "").trim();
            if (!text) throw new HttpError(422, "No text was found in these pictures.");
            const firstLine = text.split("\n").map((l) => l.trim()).find((l) => l && !/^---/.test(l)) ?? "";
            const { error } = await db.from("transcripts").insert({
              id: jobId,
              user_id: me.userId,
              url: `ocr://${paths.length} file${paths.length > 1 ? "s" : ""}`,
              platform: "image",
              title: firstLine.slice(0, 90) || "Text from pictures",
              status: "done",
              transcript: text,
              source_lang: lang || null,
            });
            if (error) throw error;
            await logActivity(me, "ocr", { id: jobId, files: paths.length, language: lang });
            return { id: jobId, language: lang };
          } catch (e) {
            await giveBackQuota(jobId);
            throw e;
          } finally {
            await db.storage.from("recordings").remove(paths);
          }
        });

      case "upload_url": {
        const kind = String(body.kind ?? "");
        const ext = String(body.ext ?? "mp3").replace(/[^a-z0-9]/gi, "").slice(0, 5) || "mp3";
        const folder = ownerFolder(me);
        let bucket: string, path: string;
        if (kind === "recording") {
          bucket = "recordings";
          path = `${folder}${crypto.randomUUID()}.${ext}`;
        } else if (kind === "scene_file") {
          bucket = "recordings";
          path = `${folder}scene-${crypto.randomUUID()}.${ext}`;
        } else if (kind === "ocr_file") {
          bucket = "recordings";
          path = `${folder}ocr-${crypto.randomUUID()}.${ext}`;
        } else if (kind === "clip_file") {
          bucket = "recordings";
          path = `${folder}clip-${crypto.randomUUID()}.${ext}`;
        } else if (kind === "tool_file") {
          bucket = "recordings";
          path = `${folder}tool-${crypto.randomUUID()}.${ext}`;
        } else if (kind === "transcript_file") {
          bucket = "recordings";
          path = `${folder}tx-${crypto.randomUUID()}.${ext}`;
        } else if (kind === "logo") {
          bucket = "voice";
          path = `${folder}logo.${ext}`;
          // one logo per person: remove the older one
          const { data: old } = await db.storage.from("voice").list(folder.replace(/\/$/, ""));
          const olds = (old ?? []).filter((f) => f.name.startsWith("logo.")).map((f) => folder + f.name);
          if (olds.length) await db.storage.from("voice").remove(olds);
        } else if (kind === "voice_sample") {
          bucket = "voice";
          path = `${folder}sample.${ext}`;
          // only one sample per person: remove older ones
          const { data: old } = await db.storage.from("voice").list(folder.replace(/\/$/, ""));
          const olds = (old ?? []).filter((f) => f.name.startsWith("sample.")).map((f) => folder + f.name);
          if (olds.length) await db.storage.from("voice").remove(olds);
        } else return json({ error: "Bad kind" }, 400);
        const { data, error } = await db.storage.from(bucket).createSignedUploadUrl(path);
        if (error) throw error;
        await logActivity(me, kind === "recording" ? "upload_recording" : "upload_voice_sample");
        return json({ bucket, path: data.path, token: data.token });
      }

      case "voice_status": {
        const folder = ownerFolder(me);
        const { data } = await db.storage.from("voice").list(folder.replace(/\/$/, ""));
        const f = (data ?? []).find((x) => x.name.startsWith("sample."));
        const lg = (data ?? []).find((x) => x.name.startsWith("logo."));
        let logo_url: string | null = null;
        if (lg) {
          const { data: su } = await db.storage.from("voice").createSignedUrl(folder + lg.name, 3600);
          logo_url = su?.signedUrl ?? null;
        }
        const { data: bk } = await db.from("app_state").select("value").eq("key", `brand:${folder}`).maybeSingle();
        let brand: Record<string, unknown> | null = null;
        try {
          brand = bk?.value ? JSON.parse(String(bk.value)) : null;
        } catch {
          brand = null;
        }
        return json({ has_sample: !!f, updated_at: f?.updated_at ?? null, logo_url, brand });
      }

      // brand kit: name, mobile number, colour, end text, logo place — saved once, used everywhere
      case "save_brand": {
        const b = (body.brand ?? {}) as Record<string, unknown>;
        const str = (v: unknown, n: number) => (typeof v === "string" ? v.trim().slice(0, n) : "");
        const colour = str(b.colour, 7);
        const brand = {
          name: str(b.name, 60),
          phone: str(b.phone, 20).replace(/[^0-9+ -]/g, ""),
          colour: /^#[0-9a-fA-F]{6}$/.test(colour) ? colour : "",
          end_text: str(b.end_text, 120),
          tagline: str(b.tagline, 60),
          logo_pos: LOGO_POSITIONS.includes(String(b.logo_pos)) ? String(b.logo_pos) : "",
          add_logo: b.add_logo !== false,
          // names for "Wishes from": business (brand number + logo) or family (own number, no logo)
          senders: (Array.isArray(b.senders) ? (b.senders as Record<string, unknown>[]) : [])
            .slice(0, 30)
            .map((x) => ({
              name: str(x?.name, 60),
              phone: str(x?.phone, 20).replace(/[^0-9+ -]/g, ""),
              kind: x?.kind === "family" ? "family" : "business",
            }))
            .filter((x) => x.name),
        };
        await db.from("app_state").upsert({
          key: `brand:${ownerFolder(me)}`,
          value: JSON.stringify(brand),
          updated_at: new Date().toISOString(),
        });
        return json({ ok: true, brand });
      }

      case "create_video": {
        const voice = String(body.voice ?? "ai_male");
        if (!VOICES.includes(voice)) return json({ error: "Choose a voice" }, 400);
        const script = String(body.script ?? "").trim();
        const recording_path = typeof body.recording_path === "string" ? body.recording_path : null;
        if (voice === "own_recording" && !recording_path)
          return json({ error: "Upload your recording first" }, 400);
        if (recording_path && !me.isAdmin && !recording_path.startsWith(ownerFolder(me)))
          return json({ error: "Recording not found" }, 400);
        if (voice !== "own_recording" && script.length < 20) return json({ error: "The script is too short" }, 400);
        if (!me.isAdmin && voice !== "own_recording" && wordCount(script) > USER_MAX_WORDS)
          return json(
            { error: `A reel can be up to 60 seconds. Keep the script to ${USER_MAX_WORDS} words (now ${wordCount(script)}).` },
            400,
          );
        if (voice === "own_clone") {
          const folder = ownerFolder(me);
          const { data } = await db.storage.from("voice").list(folder.replace(/\/$/, ""));
          if (!(data ?? []).some((x) => x.name.startsWith("sample.")))
            return json({ error: "Upload your voice sample first" }, 400);
        }
        const jobId = crypto.randomUUID();
        await takeQuota(me, "video", jobId);
        const row = {
          id: jobId,
          user_id: me.userId,
          script,
          voice,
          recording_path,
          format: me.isAdmin && body.format === "long" ? "long" : "reel",
          quality: me.isAdmin && Number(body.quality) === 1080 ? 1080 : 720,
          ai_images: body.ai_images === true,
          subtitles: body.subtitles !== false,
          non_commercial: body.non_commercial === true,
          caption_style: ["classic", "box", "bold", "minimal"].includes(String(body.caption_style))
            ? String(body.caption_style)
            : "classic",
          highlight: body.highlight === true,
          voice_speed: Math.max(-30, Math.min(30, Math.round(Number(body.voice_speed) || 0))),
          language: VIDEO_LANGS.includes(String(body.language)) ? String(body.language) : "hindi",
          add_logo: body.add_logo === true,
          logo_pos: LOGO_POSITIONS.includes(String(body.logo_pos)) ? String(body.logo_pos) : "top_right",
          end_text: String(body.end_text ?? "").trim().slice(0, 80) || null,
          source_transcript_id: typeof body.source_transcript_id === "string" ? body.source_transcript_id : null,
        } as Record<string, unknown>;
        // a conversation: the voice of every speaker (only when there is one; needs SQL 23)
        if (body.speaker_voices && typeof body.speaker_voices === "object" && !Array.isArray(body.speaker_voices)) {
          const sv: Record<string, string> = {};
          for (const [k, v] of Object.entries(body.speaker_voices as Record<string, unknown>).slice(0, 8)) {
            const name = String(k).trim().slice(0, 40);
            const kind = String(v);
            if (name && ["male", "male_deep", "female", "female_soft", "story"].includes(kind)) sv[name] = kind;
          }
          if (Object.keys(sv).length) row.speaker_voices = sv;
        }
        const { error } = await db.from("videos").insert(row);
        if (error) {
          await giveBackQuota(jobId);
          throw error;
        }
        await logActivity(me, "video_create", {
          id: jobId,
          voice,
          format: row.format,
          quality: row.quality,
          words: wordCount(script),
        });
        const err = await dispatch(jobId, "make_video.yml");
        if (err) {
          await db.from("videos").update({ status: "error", error: err }).eq("id", jobId);
          return json({ error: err }, 502);
        }
        return json({ id: jobId });
      }

      // reel(s) cut out of a long or horizontal video: a link or the user's own file
      case "create_clip": {
        const raw = String(body.source ?? "").trim();
        let source: string;
        if (raw.startsWith("upload://")) {
          const path = raw.slice("upload://recordings/".length);
          const ok = raw.startsWith("upload://recordings/") && path.startsWith(`${ownerFolder(me)}clip-`) &&
            !path.includes("..") && /^[\w./-]+$/.test(path);
          if (!ok) return json({ error: "File not found, please upload again" }, 400);
          source = raw;
        } else {
          let u: URL;
          try {
            u = new URL(raw);
          } catch {
            return json({ error: "Paste a valid video link" }, 400);
          }
          if (!/^https?:$/.test(u.protocol)) return json({ error: "Paste a valid video link" }, 400);
          source = u.toString();
        }
        const mode = body.mode === "best" ? "best" : "part";
        const maxLen = me.isAdmin ? Math.max(20, Math.min(90, Math.round(Number(body.max_len) || 60))) : 60;
        const start = Math.max(0, Number(body.start) || 0);
        const endRaw = body.end === null || body.end === undefined || body.end === "" ? null : Number(body.end);
        if (mode === "part" && endRaw !== null) {
          if (!(endRaw > start)) return json({ error: "'To' must be after 'From'" }, 400);
          if (endRaw - start > maxLen + 1)
            return json({ error: `A reel can be up to ${maxLen} seconds. Choose a shorter part.` }, 400);
        }
        const clip = {
          source,
          mode,
          count: me.isAdmin ? Math.max(1, Math.min(5, Math.round(Number(body.count) || 1))) : 1,
          start: mode === "part" ? start : null,
          end: mode === "part" ? (endRaw ?? start + maxLen) : null,
          max_len: maxLen,
          layout: body.layout === "crop" ? "crop" : "blur",
          captions: body.captions === true,
        };
        const jobId = crypto.randomUUID();
        await takeQuota(me, "video", jobId);
        const { error } = await db.from("videos").insert({
          id: jobId,
          user_id: me.userId,
          title: String(body.title ?? "").trim().slice(0, 200) || null,
          script: "",
          voice: "clip",
          format: "reel",
          quality: me.isAdmin && Number(body.quality) === 1080 ? 1080 : 720,
          subtitles: clip.captions,
          caption_style: ["classic", "box", "bold", "minimal"].includes(String(body.caption_style))
            ? String(body.caption_style)
            : "classic",
          highlight: body.highlight === true,
          add_logo: body.add_logo === true,
          logo_pos: LOGO_POSITIONS.includes(String(body.logo_pos)) ? String(body.logo_pos) : "top_right",
          end_text: String(body.end_text ?? "").trim().slice(0, 80) || null,
          clip,
        });
        if (error) {
          await giveBackQuota(jobId);
          throw error;
        }
        await logActivity(me, "video_clip", { id: jobId, mode, count: clip.count, layout: clip.layout });
        const err = await dispatch(jobId, "make_video.yml");
        if (err) {
          await db.from("videos").update({ status: "error", error: err }).eq("id", jobId);
          return json({ error: err }, 502);
        }
        return json({ id: jobId });
      }

      // admin: keep an item forever (not removed by the 3-day rule) and / or put it in a folder
      case "set_keep": {
        if (!me.isAdmin) throw new HttpError(403, "Only the admin can keep items");
        const table = String(body.table ?? "");
        if (!["transcripts", "videos", "downloads"].includes(table)) throw new HttpError(400, "Wrong item");
        const patch: Record<string, unknown> = {};
        if (typeof body.keep === "boolean") patch.keep = body.keep;
        if (body.folder !== undefined) patch.folder = String(body.folder ?? "").trim().slice(0, 40) || null;
        if (!Object.keys(patch).length) throw new HttpError(400, "Nothing to change");
        const { data, error } = await db.from(table).update(patch).eq("id", id).select("id,status").maybeSingle();
        if (error) throw error;
        if (!data) throw new HttpError(404, "Not found");
        if (patch.keep === true && data.status === "expired")
          throw new HttpError(400, "This file has already expired and cannot be kept.");
        return json({ ok: true });
      }

      case "list_folders": {
        if (!me.isAdmin) return json({ folders: [] });
        const names = new Set<string>();
        for (const t of ["transcripts", "videos", "downloads"]) {
          const { data } = await db.from(t).select("folder").not("folder", "is", null).limit(1000);
          for (const r of data ?? []) if (r.folder) names.add(String(r.folder));
        }
        return json({ folders: [...names].sort() });
      }

      case "list_videos": {
        let q = db
          .from("videos")
          .select(
            "id,title,format,quality,voice,status,progress,progress_pct,error,storage,size_bytes,duration_sec,keep,folder,backed_up_at,created_at,script,user_id,editable",
          )
          .order("created_at", { ascending: false })
          .limit(100);
        if (!me.isAdmin) q = q.eq("user_id", me.userId).gte("created_at", userCutoff());
        else {
          if (body.kept === true) q = q.eq("keep", true);
          if (typeof body.folder === "string" && body.folder) q = q.eq("folder", body.folder.slice(0, 40));
        }
        const { data, error } = await q;
        if (error) throw error;
        const names = me.isAdmin ? await userNames() : {};
        // small pictures of finished videos (made by the worker; older videos have none)
        const thumbs: Record<string, string> = {};
        const done = (data ?? []).filter((v) => v.status === "done").map((v) => `thumbs/${v.id}.jpg`);
        if (done.length) {
          const { data: signed } = await db.storage.from("videos").createSignedUrls(done, 6 * 3600);
          for (const sgn of signed ?? []) if (sgn.signedUrl && sgn.path) thumbs[sgn.path] = sgn.signedUrl;
        }
        const items = (data ?? []).map(({ script, user_id, ...rest }) => ({
          ...rest,
          owner: me.isAdmin ? (user_id ? names[user_id] ?? "?" : null) : null,
          preview: script ? script.slice(0, 120) : null,
          thumb: thumbs[`thumbs/${rest.id}.jpg`] ?? null,
        }));
        return json({ items });
      }

      case "video_link": {
        const v = await ownedRow("videos", id, me);
        if (v.status !== "done" || !v.video_path) return json({ error: "Video is not available" }, 400);
        await logActivity(me, "video_download", { id, title: v.title, size: v.size_bytes ?? 0 });
        if (v.storage === "github") return json({ url: v.video_path, needs_github_login: true });
        const name = shortName(v.title, "video", id);
        const { data: s, error: e2 } = await db.storage
          .from("videos")
          .createSignedUrl(v.video_path, 3600, { download: `${name}.mp4` });
        if (e2) throw e2;
        return json({ url: s.signedUrl, needs_github_login: false });
      }

      // scenes of a finished video, with pictures to show and other stock choices
      case "get_scenes": {
        const v = await ownedRow("videos", id, me, "id,status,editable,scenes,remake_count,remake_day");
        if (!v.editable || !v.scenes) return json({ error: "This video cannot be edited" }, 400);
        type Alt = { id: string; kind: string; thumb?: string };
        type Scene = { text: string; dur: number; kind: string; src: { type: string; thumb?: string; path?: string; ai?: boolean }; alts?: Alt[] };
        const scenes: Scene[] = v.scenes.scenes ?? [];
        const out = await Promise.all(
          scenes.map(async (sc, i) => {
            let thumb: string | null = sc.src?.thumb ?? null;
            if (sc.src?.type === "storage" && sc.src.path && sc.kind === "image") {
              const { data } = await db.storage.from("videos").createSignedUrl(sc.src.path, 3600);
              thumb = data?.signedUrl ?? null;
            }
            return {
              i,
              text: sc.text,
              dur: sc.dur,
              kind: sc.kind,
              source: sc.src?.type === "storage" ? (sc.src.ai ? "ai" : "own") : sc.src?.type === "url" ? "stock" : "plain",
              thumb,
              alts: (sc.alts ?? []).map((a) => ({ id: a.id, kind: a.kind, thumb: a.thumb ?? null })),
            };
          }),
        );
        const used = v.remake_day === istToday() ? v.remake_count : 0;
        return json({ scenes: out, remakes_left: Math.max(0, MAX_REMAKES_PER_DAY - used), busy: v.status !== "done" });
      }

      // re-make a finished video with some scenes changed (not counted in the quota)
      case "remake_video": {
        const v = await ownedRow("videos", id, me, "id,title,status,editable,scenes,remake_count,remake_day");
        if (!v.editable || !v.scenes) return json({ error: "This video cannot be edited" }, 400);
        if (v.status !== "done") return json({ error: "Wait until the video is ready" }, 400);
        const today = istToday();
        const used = v.remake_day === today ? v.remake_count : 0;
        if (used >= MAX_REMAKES_PER_DAY)
          return json({ error: `This video can be re-made ${MAX_REMAKES_PER_DAY} times a day. Try again tomorrow.` }, 429);
        const scenes = v.scenes.scenes ?? [];
        const raw = (body.changes ?? {}) as Record<string, { type?: string; alt_id?: string; prompt?: string; path?: string }>;
        const changes: Record<string, unknown> = {};
        for (const [k, c] of Object.entries(raw)) {
          const i = Number(k);
          if (!Number.isInteger(i) || i < 0 || i >= scenes.length || !c) continue;
          if (c.type === "alt" && (scenes[i].alts ?? []).some((a: { id: string }) => a.id === c.alt_id))
            changes[k] = { type: "alt", alt_id: c.alt_id };
          else if (c.type === "ai") changes[k] = { type: "ai", prompt: String(c.prompt ?? "").slice(0, 300) };
          else if (c.type === "upload" && typeof c.path === "string" && c.path.startsWith(`${ownerFolder(me)}scene-`) && !c.path.includes(".."))
            changes[k] = { type: "upload", path: c.path };
        }
        if (!Object.keys(changes).length) return json({ error: "Choose at least one scene to change" }, 400);
        const { error } = await db
          .from("videos")
          .update({
            scene_changes: changes,
            remake: true,
            status: "pending",
            error: null,
            progress: null,
            progress_pct: null,
            remake_count: used + 1,
            remake_day: today,
            updated_at: new Date().toISOString(),
          })
          .eq("id", id);
        if (error) throw error;
        await logActivity(me, "video_remake", { id, title: v.title, scenes: Object.keys(changes).length });
        const err = await dispatch(id, "make_video.yml");
        if (err) {
          await db.from("videos").update({ status: "done", remake: false, error: "Re-make could not start: " + err }).eq("id", id);
          return json({ error: err }, 502);
        }
        return json({ ok: true });
      }

      case "delete_video": {
        const v = await ownedRow("videos", id, me, "id,title,storage,video_path,recording_path");
        if (v.storage === "supabase" && v.video_path) await db.storage.from("videos").remove([v.video_path]);
        if (v.recording_path) await db.storage.from("recordings").remove([v.recording_path]);
        await db.storage.from("videos").remove([`thumbs/${id}.jpg`]);
        await removeEditKit(id);
        const { error } = await db.from("videos").delete().eq("id", id);
        if (error) throw error;
        await logActivity(me, "video_delete", { id, title: v.title });
        return json({ ok: true });
      }

      case "retry_video": {
        const row = await ownedRow("videos", id, me, "id,user_id");
        if (row.user_id) await takeQuota(me, "video", id);
        // "Make with the old voice" (SQL 29): the user's own choice after an Azure error
        const oldVoice = body.voice_engine === "edge";
        const { error } = await db
          .from("videos")
          .update({
            status: "pending",
            error: null,
            progress: null,
            updated_at: new Date().toISOString(),
            ...(oldVoice ? { voice_engine: "edge" } : {}),
          })
          .eq("id", id);
        if (error) throw error;
        await logActivity(me, "video_retry", { id, ...(oldVoice ? { voice: "old" } : {}) });
        const err = await dispatch(id, "make_video.yml");
        if (err) {
          await db.from("videos").update({ status: "error", error: err }).eq("id", id);
          return json({ error: err }, 502);
        }
        return json({ ok: true });
      }

      // ---------------- phone notifications ----------------
      case "push_key":
        return json({ key: await vapidPublicKey() });

      case "push_subscribe": {
        const sub = body.subscription as { endpoint?: string; keys?: { p256dh?: string; auth?: string } };
        if (!sub?.endpoint || !sub.keys?.p256dh || !sub.keys?.auth || !/^https:\/\//.test(sub.endpoint))
          return json({ error: "Bad subscription" }, 400);
        const { error } = await db.from("push_subs").upsert(
          { user_id: me.userId, endpoint: sub.endpoint, p256dh: sub.keys.p256dh, auth: sub.keys.auth },
          { onConflict: "endpoint" },
        );
        if (error) throw error;
        await logActivity(me, "push_on");
        return json({ ok: true });
      }

      case "push_unsubscribe": {
        const endpoint = String(body.endpoint ?? "");
        if (endpoint) await db.from("push_subs").delete().eq("endpoint", endpoint);
        return json({ ok: true });
      }

      // ---------------- downloader ----------------
      case "submit_download": {
        let u: URL;
        try {
          u = new URL(String(body.url ?? "").trim());
          if (!/^https?:$/.test(u.protocol)) throw new Error();
        } catch {
          return json({ error: "Enter a valid link (starting with https://)" }, 400);
        }
        const kind = body.kind === "audio" ? "audio" : "video";
        // optional: the voice translated into another language (dubbed video)
        const dub = dubOptions(body.dub);
        // optional part only: start / end in seconds
        const num = (v: unknown) => (v === null || v === undefined || v === "" ? null : Number(v));
        const start = num(body.start);
        const end = num(body.end);
        if ((start !== null && !(start >= 0)) || (end !== null && !(end > 0)))
          return json({ error: "Enter the times like 1:30" }, 400);
        if (start !== null && end !== null && end <= start)
          return json({ error: "The end time must be after the start time" }, 400);
        const jobId = crypto.randomUUID();
        await takeQuota(me, "download", jobId);
        const { error } = await db.from("downloads").insert({
          id: jobId,
          user_id: me.userId,
          url: u.toString(),
          platform: detectPlatform(u),
          kind,
          start_sec: start,
          end_sec: end,
          ...(dub ? { dub } : {}),
        });
        if (error) {
          await giveBackQuota(jobId);
          throw error;
        }
        await logActivity(me, dub ? "download_dub" : "download_submit", {
          id: jobId,
          platform: detectPlatform(u),
          url: u.toString(),
          kind,
          ...(dub ? { language: dub.language } : {}),
        });
        const err = await dispatch(jobId, "download.yml");
        if (err) {
          await db.from("downloads").update({ status: "error", error: err }).eq("id", jobId);
          return json({ error: err }, 502);
        }
        return json({ id: jobId });
      }

      // only a part (From–To) of a video made in the app, or of a finished download
      case "save_part": {
        const fromVideo = body.source === "video";
        const table = fromVideo ? "videos" : "downloads";
        const row = await ownedRow(table, id, me, fromVideo ? "id,status,title" : "id,status,title,kind");
        if (row.status !== "done") throw new HttpError(400, "The file is not ready (or has expired).");
        const num = (v: unknown) => (v === null || v === undefined || v === "" ? null : Number(v));
        const start = num(body.start);
        const end = num(body.end);
        if ((start !== null && !(start >= 0)) || (end !== null && !(end > 0)))
          return json({ error: "Enter the times like 1:30" }, 400);
        const dub = dubOptions(body.dub);
        if (start === null && end === null && !dub) return json({ error: "Enter From and / or To" }, 400);
        if (start !== null && end !== null && end <= start)
          return json({ error: "The end time must be after the start time" }, 400);
        const jobId = crypto.randomUUID();
        const { error } = await db.from("downloads").insert({
          id: jobId,
          user_id: me.userId,
          url: `saved://${table}/${id}`,
          platform: "other",
          kind: fromVideo ? "video" : row.kind === "audio" ? "audio" : "video",
          start_sec: start,
          end_sec: end,
          title: `${dub && start === null && end === null ? `(${String(dub.language).charAt(0).toUpperCase()}${String(dub.language).slice(1)})` : "(Part)"} ${String(row.title ?? "")}`
            .trim()
            .slice(0, 300),
          ...(dub ? { dub } : {}),
        });
        if (error) throw error;
        await logActivity(me, "save_part", { id: jobId, from: table, source_id: id, start, end });
        const err = await dispatch(jobId, "download.yml");
        if (err) {
          await db.from("downloads").update({ status: "error", error: err }).eq("id", jobId);
          return json({ error: err }, 502);
        }
        return json({ id: jobId });
      }

      // Tools that make a new file in "Downloads": compress for WhatsApp, remove photo background,
      // join / cut / speed / music (video editor), reel from own photos.
      case "start_tool": {
        const t = (body.tool ?? {}) as Record<string, unknown>;
        const type = String(t.type ?? "");
        const mine = (v: unknown) =>
          typeof v === "string" && !v.includes("..") && v.startsWith(`${ownerFolder(me)}tool-`);
        const num = (v: unknown) => (v === null || v === undefined || v === "" ? null : Number(v));
        let url = `tool://${type}`;
        let kind = "video";
        let title = "";
        let tool: Record<string, unknown> = { type };
        if (type === "compress") {
          const fromVideo = t.source === "video";
          const table = fromVideo ? "videos" : "downloads";
          const row = await ownedRow(table, String(t.id ?? ""), me, fromVideo ? "id,status,title" : "id,status,title,kind");
          if (row.status !== "done") throw new HttpError(400, "The file is not ready (or has expired).");
          if (!fromVideo && row.kind !== "video") return json({ error: "Only videos can be made smaller" }, 400);
          const mb = Number(t.mb) === 64 ? 64 : 16;
          url = `saved://${table}/${t.id}`;
          tool = { type, mb };
          title = `(WhatsApp ${mb} MB) ${row.title ?? "Video"}`;
        } else if (type === "bg_remove") {
          if (!mine(t.path)) return json({ error: "Upload the photo first" }, 400);
          const bg = String(t.bg ?? "transparent");
          if (!(bg === "transparent" || bg === "white" || bg === "blur" || /^#[0-9a-fA-F]{6}$/.test(bg)))
            return json({ error: "Choose a background" }, 400);
          kind = "image";
          tool = { type, path: t.path, bg };
          title = `(No background) ${String(t.name ?? "Photo").slice(0, 80)}`;
        } else if (type === "edit") {
          const parts = Array.isArray(t.parts) ? (t.parts as Record<string, unknown>[]).slice(0, 15) : [];
          if (!parts.length) return json({ error: "Add at least one video" }, 400);
          const clean: Record<string, unknown>[] = [];
          for (const p of parts) {
            const start = num(p.start);
            const end = num(p.end);
            if ((start !== null && !(start >= 0)) || (end !== null && !(end > 0)) || (start !== null && end !== null && end <= start))
              return json({ error: "Check the From / To times of each video" }, 400);
            const cuts = (Array.isArray(p.cuts) ? (p.cuts as Record<string, unknown>[]) : []).slice(0, 10).map((c) => ({
              start: Number(c.start),
              end: Number(c.end),
            }));
            if (cuts.some((c) => !(c.start >= 0) || !(c.end > c.start)))
              return json({ error: "Check the times of the parts to remove" }, 400);
            if (p.source === "upload") {
              if (!mine(p.path)) return json({ error: "Upload the video first" }, 400);
              clean.push({ src: `upload://recordings/${p.path}`, start, end, cuts });
            } else {
              const table = p.source === "video" ? "videos" : "downloads";
              const row = await ownedRow(table, String(p.id ?? ""), me, "id,status,title");
              if (row.status !== "done") throw new HttpError(400, "One of the videos is not ready (or has expired).");
              clean.push({ src: `saved://${table}/${p.id}`, start, end, cuts });
              if (!title) title = String(row.title ?? "");
            }
          }
          const speed = Math.min(2, Math.max(0.5, Number(t.speed) || 1));
          if (t.music !== null && t.music !== undefined && t.music !== "" && !mine(t.music))
            return json({ error: "Upload the music first" }, 400);
          tool = {
            type,
            parts: clean,
            speed,
            music: t.music || null,
            // without an own music file: "app" (made here), "freesound" (admin only) or none
            music_mode: t.music
              ? "own"
              : t.music_mode === "freesound" && me.isAdmin
                ? "freesound"
                : ["app", "freesound"].includes(String(t.music_mode))
                  ? "app"
                  : "none",
            music_level: ["low", "same", "only"].includes(String(t.music_level)) ? String(t.music_level) : "low",
            vertical: t.vertical === true,
            transitions: t.transitions === true,
          };
          title = `(Edited) ${title || "Video"}`;
        } else if (type === "greet") {
          if (!mine(t.overlay)) return json({ error: "The wish picture is missing" }, 400);
          const src = (t.source ?? {}) as Record<string, unknown>;
          let source: Record<string, unknown>;
          if (src.kind === "upload") {
            if (!mine(src.path)) return json({ error: "Upload the video first" }, 400);
            source = { kind: "upload", path: src.path };
          } else if (src.kind === "saved") {
            const table = src.table === "videos" ? "videos" : "downloads";
            const row = await ownedRow(table, String(src.id ?? ""), me, "id,status");
            if (row.status !== "done") throw new HttpError(400, "The video is not ready (or has expired).");
            source = { kind: "saved", src: `saved://${table}/${src.id}` };
          } else if (src.kind === "photos") {
            const photos = (Array.isArray(src.photos) ? src.photos : []).slice(0, 10);
            if (!photos.length || !photos.every(mine)) return json({ error: "Upload the photos first" }, 400);
            source = { kind: "photos", photos };
          } else {
            const queries = (Array.isArray(src.queries) ? src.queries : [])
              .map((q: unknown) => String(q).slice(0, 60))
              .slice(0, 4);
            source = { kind: "app", queries, count: Math.min(6, Math.max(2, Number(src.count) || 4)) };
          }
          tool = {
            type,
            overlay: t.overlay,
            source,
            music: t.music !== false,
            keep_sound: t.keep_sound !== false,
            seconds: Math.min(6, Math.max(2, Number(t.seconds) || 3)),
          };
          title = `(Greeting) ${String(t.name ?? "Wishes").slice(0, 80)}`;
        } else if (type === "photo_reel") {
          const photos = (Array.isArray(t.photos) ? t.photos : []).slice(0, 10);
          if (photos.length < 2 || !photos.every(mine)) return json({ error: "Upload 2 to 10 photos first" }, 400);
          const lines = String(t.lines ?? "").trim().slice(0, 300);
          const voice = ["none", "ai_male", "ai_female"].includes(String(t.voice)) ? String(t.voice) : "none";
          // music: "app" (made here), "freesound" (admin only), "own" (an uploaded file), "none"
          let music = t.music === false ? "none" : ["app", "freesound", "own", "none"].includes(String(t.music)) ? String(t.music) : "app";
          if (music === "freesound" && !me.isAdmin) music = "app";
          if (music === "own" && !mine(t.music_file)) return json({ error: "Upload the music first" }, 400);
          tool = {
            type,
            photos,
            lines,
            voice,
            music,
            music_file: music === "own" ? t.music_file : null,
            seconds: Math.min(6, Math.max(2, Number(t.seconds) || 3)),
            add_logo: t.add_logo !== false,
            logo_pos: LOGO_POSITIONS.includes(String(t.logo_pos)) ? String(t.logo_pos) : "top_right",
          };
          title = `(Product reel) ${lines.split("\n")[0]?.slice(0, 80) || "Photos"}`;
        } else return json({ error: "Unknown tool" }, 400);

        const jobId = crypto.randomUUID();
        await takeQuota(me, "download", jobId);
        const { error } = await db.from("downloads").insert({
          id: jobId,
          user_id: me.userId,
          url,
          platform: "tool",
          kind,
          title: title.trim().slice(0, 300),
          tool,
        });
        if (error) {
          await giveBackQuota(jobId);
          throw error;
        }
        await logActivity(me, `tool_${type}`, { id: jobId });
        const err = await dispatch(jobId, "download.yml");
        if (err) {
          await db.from("downloads").update({ status: "error", error: err }).eq("id", jobId);
          return json({ error: err }, 502);
        }
        return json({ id: jobId });
      }

      case "list_downloads": {
        let q = db
          .from("downloads")
          .select(
            "id,url,platform,kind,status,progress,progress_pct,error,title,storage,size_bytes,duration_sec,start_sec,end_sec,dub,tool,keep,folder,backed_up_at,created_at,user_id",
          )
          .order("created_at", { ascending: false })
          .limit(100);
        if (!me.isAdmin) q = q.eq("user_id", me.userId).gte("created_at", userCutoff());
        else {
          if (body.kept === true) q = q.eq("keep", true);
          if (typeof body.folder === "string" && body.folder) q = q.eq("folder", body.folder.slice(0, 40));
        }
        const { data, error } = await q;
        if (error) throw error;
        const names = me.isAdmin ? await userNames() : {};
        const items = (data ?? []).map(({ user_id, ...rest }) => ({
          ...rest,
          owner: me.isAdmin ? (user_id ? names[user_id] ?? "?" : null) : null,
        }));
        return json({ items });
      }

      case "download_link": {
        const d = await ownedRow("downloads", id, me);
        if (d.status !== "done" || !d.file_path) return json({ error: "File is not available" }, 400);
        await logActivity(me, "download_file", { id, title: d.title, size: d.size_bytes ?? 0 });
        if (d.storage === "github") return json({ url: d.file_path, needs_github_login: true });
        const ext = d.file_path.split(".").pop() || (d.kind === "audio" ? "mp3" : d.kind === "image" ? "png" : "mp4");
        const name = shortName(d.title, d.kind === "audio" ? "audio" : d.kind === "image" ? "photo" : "video", id);
        const { data: s, error: e2 } = await db.storage
          .from("downloads")
          .createSignedUrl(d.file_path, 3600, { download: `${name}.${ext}` });
        if (e2) throw e2;
        return json({ url: s.signedUrl, needs_github_login: false });
      }

      // a Hindi transcript of a downloaded video / audio (from the stored file, or else from its link)
      case "download_transcript": {
        const d = await ownedRow("downloads", id, me, "id,status,kind,url,title,storage,file_path,platform");
        if (d.status !== "done") return json({ error: "The download is not ready" }, 400);
        if (d.kind !== "video" && d.kind !== "audio") return json({ error: "Only a video or audio can be written out" }, 400);
        let src = "";
        if (d.storage === "supabase" && d.file_path) src = `upload://downloads/${d.file_path}`;
        else if (/^https?:\/\//.test(String(d.url ?? ""))) src = String(d.url);
        if (!src) return json({ error: "This file is not available any more" }, 400);
        const jobId = crypto.randomUUID();
        await takeQuota(me, "transcript", jobId);
        const { error } = await db.from("transcripts").insert({
          id: jobId,
          url: src,
          platform: src.startsWith("upload://") ? "other" : (d.platform ?? "other"),
          title: String(d.title ?? "").slice(0, 200) || "Downloaded video",
          user_id: me.userId,
        });
        if (error) {
          await giveBackQuota(jobId);
          throw error;
        }
        await logActivity(me, "transcript_from_download", { id: jobId, download: d.id });
        const err = await dispatch(jobId);
        if (err) {
          await db.from("transcripts").update({ status: "error", error: err }).eq("id", jobId);
          return json({ error: err }, 502);
        }
        return json({ id: jobId });
      }

      case "delete_download": {
        const d = await ownedRow("downloads", id, me, "id,title,storage,file_path");
        if (d.storage === "supabase" && d.file_path) await db.storage.from("downloads").remove([d.file_path]);
        const { error } = await db.from("downloads").delete().eq("id", id);
        if (error) throw error;
        await logActivity(me, "download_delete", { id, title: d.title });
        return json({ ok: true });
      }

      case "retry_download": {
        const row = await ownedRow("downloads", id, me, "id,user_id");
        if (row.user_id) await takeQuota(me, "download", id);
        const { error } = await db
          .from("downloads")
          .update({ status: "pending", error: null, progress: null, updated_at: new Date().toISOString() })
          .eq("id", id);
        if (error) throw error;
        await logActivity(me, "download_retry", { id });
        const err = await dispatch(id, "download.yml");
        if (err) {
          await db.from("downloads").update({ status: "error", error: err }).eq("id", id);
          return json({ error: err }, 502);
        }
        return json({ ok: true });
      }

      default:
        return json({ error: "Unknown action" }, 400);
    }
  } catch (e) {
    if (e instanceof HttpError) return json({ error: e.message }, e.status);
    console.error(e);
    return json({ error: "Server error: " + (e as Error).message }, 500);
  }
});
