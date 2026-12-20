-- Video Transcriber: Phase 2 (script -> video)
-- Run once in Supabase Dashboard > SQL Editor (project: AudioVideo Project).
-- Safe to run again.

-- 1) Video jobs
create table if not exists public.videos (
  id                   uuid primary key default gen_random_uuid(),
  title                text,
  script               text not null default '',
  source_transcript_id uuid references public.transcripts(id) on delete set null,
  format               text not null default 'reel'  check (format in ('reel', 'long')),
  quality              int  not null default 720     check (quality in (720, 1080)),
  voice                text not null default 'ai_male'
                       check (voice in ('ai_male', 'ai_female', 'own_recording', 'own_clone')),
  recording_path       text,              -- file in bucket "recordings" (own_recording)
  ai_images            boolean not null default false,
  subtitles            boolean not null default true,
  non_commercial       boolean not null default false,   -- allows Freesound CC0 music
  status               text not null default 'pending'
                       check (status in ('pending', 'processing', 'done', 'error', 'expired')),
  progress             text,
  error                text,
  storage              text check (storage in ('supabase', 'github')),
  video_path           text,              -- bucket "videos" path, or GitHub release asset URL
  size_bytes           bigint,
  duration_sec         numeric,
  created_at           timestamptz not null default now(),
  updated_at           timestamptz not null default now()
);

create index if not exists videos_created_at_idx on public.videos (created_at desc);

alter table public.videos enable row level security;
revoke all on public.videos from anon, authenticated;
grant all on public.videos to service_role;

-- 2) Private storage buckets (50 MB per file = free plan limit)
insert into storage.buckets (id, name, public, file_size_limit)
values
  ('recordings', 'recordings', false, 52428800),
  ('voice',      'voice',      false, 52428800),
  ('videos',     'videos',     false, 52428800)
on conflict (id) do nothing;

-- Check: should list the table and the three buckets
select 'table' as kind, relname as name, relrowsecurity::text as info
from pg_class where oid = 'public.videos'::regclass
union all
select 'bucket', id, public::text from storage.buckets where id in ('recordings', 'voice', 'videos');
