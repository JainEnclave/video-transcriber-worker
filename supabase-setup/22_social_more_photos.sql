-- 22: up to 3 photos for a post. The first stays in photo_pick / photo_crop; the 2nd and 3rd are in
-- photo_more as [{"path": "...", "crop": {...} or null}]. Posts made before keep their one photo.
-- Running it twice changes nothing.

alter table public.social_drafts add column if not exists photo_more jsonb not null default '[]'::jsonb;

-- Check: should show photo_more
select column_name from information_schema.columns
where table_schema = 'public' and table_name = 'social_drafts' and column_name = 'photo_more';
