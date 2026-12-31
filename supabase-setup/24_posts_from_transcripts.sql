-- 24: posts written from a transcript (a downloaded or uploaded video). Such a post is an extra post
-- of the day (Post 3, 4, ...), next to the day's 2 posts. Running it twice changes nothing.

alter table public.social_drafts drop constraint if exists social_drafts_slot_check;
alter table public.social_drafts add constraint social_drafts_slot_check check (slot between 1 and 20);

alter table public.social_drafts
  add column if not exists source_transcript_id uuid references public.transcripts(id) on delete set null,
  add column if not exists source_own boolean not null default false;  -- true = own video: its words may be used

-- Check: should show source_transcript_id and source_own
select column_name from information_schema.columns
where table_schema = 'public' and table_name = 'social_drafts' and column_name like 'source_%';
