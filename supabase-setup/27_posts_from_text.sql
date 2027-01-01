-- 27) Posts tab: a post from the admin's own text (written or pasted). The text is kept with the post
--     while it is in the app (it goes with the post: posted, or 11 PM). Running it twice changes nothing.

alter table public.social_drafts add column if not exists source_text text;

-- Check: should show source_text
select column_name from information_schema.columns
where table_schema = 'public' and table_name = 'social_drafts' and column_name = 'source_text';
