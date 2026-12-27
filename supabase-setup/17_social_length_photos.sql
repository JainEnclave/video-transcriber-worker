-- 17: Posts tab - length range for each profile, and stock photos (Pexels + Pixabay) for each post.
-- Run this BEFORE deploying the new edge function. Running it twice changes nothing.

-- length of a post in characters (the whole post, hashtag included); empty = no rule
alter table public.social_accounts add column if not exists min_chars integer;
alter table public.social_accounts add column if not exists max_chars integer;
update public.social_accounts set min_chars = 2500, max_chars = 2700
where id in ('anahad', 'samay', 'satya') and min_chars is null and max_chars is null;

-- photos found for a post, the one you chose, and how the picture is made
alter table public.social_drafts add column if not exists photos jsonb not null default '[]'::jsonb;
alter table public.social_drafts add column if not exists photo_pick text;
alter table public.social_drafts add column if not exists picture_mode text not null default 'none';
do $$ begin
  alter table public.social_drafts add constraint social_drafts_picture_mode_check
    check (picture_mode in ('none', 'photo', 'photo_line'));
exception when duplicate_object then null; end $$;

-- private bucket for the photos (old ones are removed after 7 days)
insert into storage.buckets (id, name, public, file_size_limit)
values ('social', 'social', false, 10485760)
on conflict (id) do nothing;

-- Check: every value should be true
select
  exists (select 1 from information_schema.columns
          where table_name = 'social_accounts' and column_name = 'max_chars') as length_ready,
  exists (select 1 from information_schema.columns
          where table_name = 'social_drafts' and column_name = 'picture_mode') as photos_ready,
  exists (select 1 from storage.buckets where id = 'social' and not public) as bucket_ready;
