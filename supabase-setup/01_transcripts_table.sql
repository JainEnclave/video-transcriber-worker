-- Video Transcriber: Phase 1 table
-- Run once in Supabase Dashboard > SQL Editor (project: AudioVideo Project).
-- Safe to run again: it only creates things that do not exist yet.

create table if not exists public.transcripts (
  id          uuid primary key default gen_random_uuid(),
  url         text not null,
  platform    text not null default 'other'
              check (platform in ('youtube', 'facebook', 'instagram', 'other')),
  title       text,
  status      text not null default 'pending'
              check (status in ('pending', 'processing', 'done', 'error')),
  transcript  text,
  error       text,
  created_at  timestamptz not null default now(),
  updated_at  timestamptz not null default now()
);

create index if not exists transcripts_created_at_idx
  on public.transcripts (created_at desc);

-- Locked down: browser keys (anon / authenticated) get NO access.
-- Only the edge function and the GitHub worker (service role key) can read/write.
alter table public.transcripts enable row level security;
revoke all on public.transcripts from anon, authenticated;
grant all on public.transcripts to service_role;

-- Check: should return one row with rls_enabled = true
select relname as table_name, relrowsecurity as rls_enabled
from pg_class
where oid = 'public.transcripts'::regclass;
