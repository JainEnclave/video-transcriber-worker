-- 18: Posts tab - the morning posts are started by Supabase itself at 9:00 India time (GitHub's own
-- schedule came hours late), and the length of the long profiles becomes 2700-3000 characters
-- (the app and the worker allow 10% less or more). Run AFTER deploying the new edge function.
-- Running it twice changes nothing. Claude gives you a ready copy with your project address filled in;
-- in this public copy YOUR-PROJECT-REF stands for it.

-- when the morning job last started the worker (so it starts at most once in 20 minutes)
create table if not exists public.social_cron (
  id      integer primary key default 1 check (id = 1),
  last_at timestamptz
);
alter table public.social_cron enable row level security;
revoke all on public.social_cron from anon, authenticated;
grant all on public.social_cron to service_role;

-- new length for the three long profiles (only where it is still the old 2500-2700)
update public.social_accounts set min_chars = 2700, max_chars = 3000, updated_at = now()
where id in ('anahad', 'samay', 'satya') and min_chars = 2500 and max_chars = 2700;

-- Supabase's own clock: 9:01 and, in case the first start failed, 9:31 India time (03:31 / 04:01 UTC).
-- It only asks the edge function; the edge function writes only the day's missing posts.
create extension if not exists pg_cron;
create extension if not exists pg_net;

select cron.schedule('mediora-posts-0901', '31 3 * * *', $$
  select net.http_post(
    url := 'https://YOUR-PROJECT-REF.supabase.co/functions/v1/bright-api',
    body := '{"action":"cron_social"}'::jsonb,
    headers := '{"Content-Type":"application/json"}'::jsonb
  );
$$);
select cron.schedule('mediora-posts-0931', '1 4 * * *', $$
  select net.http_post(
    url := 'https://YOUR-PROJECT-REF.supabase.co/functions/v1/bright-api',
    body := '{"action":"cron_social"}'::jsonb,
    headers := '{"Content-Type":"application/json"}'::jsonb
  );
$$);

-- Check: should show the two morning jobs and the new length
select jobname, schedule, active from cron.job where jobname like 'mediora-posts-%' order by jobname;
select id, min_chars, max_chars from public.social_accounts order by sort;
