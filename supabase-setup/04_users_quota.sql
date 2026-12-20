-- Phase A: users with their own PIN, daily quota, extra credits, activity log
-- Run once in Supabase Dashboard > SQL Editor (project: AudioVideo Project).
-- Safe to run again. Existing transcripts and videos are NOT changed:
-- they stay with the admin (user_id stays empty).

-- 1) Users (PIN is stored only as a salted hash)
create table if not exists public.app_users (
  id           uuid primary key default gen_random_uuid(),
  name         text not null,
  mobile       text,
  pin_salt     text not null,
  pin_hash     text not null,
  active       boolean not null default true,
  created_at   timestamptz not null default now(),
  last_seen_at timestamptz
);

-- 2) Logged-in devices (token stored as a hash). user_id empty = admin
create table if not exists public.app_sessions (
  token_hash   text primary key,
  user_id      uuid references public.app_users(id) on delete cascade,
  is_admin     boolean not null default false,
  created_at   timestamptz not null default now(),
  last_used_at timestamptz not null default now()
);

-- 3) Wrong-PIN protection
create table if not exists public.login_attempts (
  id         bigserial primary key,
  ip_hash    text not null,
  ok         boolean not null,
  created_at timestamptz not null default now()
);
create index if not exists login_attempts_ip_idx on public.login_attempts (ip_hash, created_at desc);

-- 4) Extra credits given by the admin after payment
create table if not exists public.credits (
  id         uuid primary key default gen_random_uuid(),
  user_id    uuid not null references public.app_users(id) on delete cascade,
  kind       text not null check (kind in ('transcript', 'video')),
  amount     int  not null check (amount > 0),
  valid_till date not null,
  note       text,
  created_at timestamptz not null default now()
);

-- 5) Every transcript / video a user starts (kept after the item itself is deleted)
create table if not exists public.usage (
  id         bigserial primary key,
  user_id    uuid not null references public.app_users(id) on delete cascade,
  kind       text not null check (kind in ('transcript', 'video')),
  job_id     uuid not null,
  source     text not null check (source in ('free', 'credit')),
  credit_id  uuid references public.credits(id) on delete set null,
  refunded   boolean not null default false,   -- job failed: does not count
  created_at timestamptz not null default now()
);
create index if not exists usage_user_idx on public.usage (user_id, kind, created_at desc);
create index if not exists usage_job_idx on public.usage (job_id);
create index if not exists usage_credit_idx on public.usage (credit_id);

-- 6) Activity log (who did what)
create table if not exists public.activity (
  id         bigserial primary key,
  user_id    uuid references public.app_users(id) on delete set null,
  actor      text not null,          -- name at that time ('Admin' for admin)
  action     text not null,
  detail     jsonb,
  created_at timestamptz not null default now()
);
create index if not exists activity_created_idx on public.activity (created_at desc);
create index if not exists activity_user_idx on public.activity (user_id, created_at desc);

-- 7) Owner on jobs (empty = admin, including all existing rows)
alter table public.transcripts add column if not exists user_id uuid references public.app_users(id);
alter table public.videos      add column if not exists user_id uuid references public.app_users(id);
create index if not exists transcripts_user_idx on public.transcripts (user_id, created_at desc);
create index if not exists videos_user_idx on public.videos (user_id, created_at desc);

-- 8) Small key/value table (last cleanup time)
create table if not exists public.app_state (
  key   text primary key,
  value text,
  updated_at timestamptz not null default now()
);

-- Lock everything: only the edge function and worker (server key) can use these
do $$
declare t text;
begin
  foreach t in array array['app_users','app_sessions','login_attempts','credits','usage','activity','app_state'] loop
    execute format('alter table public.%I enable row level security', t);
    execute format('revoke all on public.%I from anon, authenticated', t);
    execute format('grant all on public.%I to service_role', t);
  end loop;
end $$;
grant usage, select on all sequences in schema public to service_role;

-- 9) Start of today in India time
create or replace function public.ist_today_start() returns timestamptz
language sql stable as $$
  select (date_trunc('day', now() at time zone 'Asia/Kolkata')) at time zone 'Asia/Kolkata'
$$;

-- 10) Quota summary for one user
create or replace function public.quota_summary(p_user uuid, p_free_t int, p_free_v int)
returns jsonb language sql stable security definer set search_path = public as $$
  with today as (
    select kind, count(*) as n from usage
    where user_id = p_user and source = 'free' and not refunded and created_at >= ist_today_start()
    group by kind
  ), cr as (
    select c.kind, sum(greatest(c.amount - coalesce(u.n, 0), 0)) as left_n
    from credits c
    left join (select credit_id, count(*) n from usage where not refunded group by credit_id) u
      on u.credit_id = c.id
    where c.user_id = p_user and c.valid_till >= (now() at time zone 'Asia/Kolkata')::date
    group by c.kind
  )
  select jsonb_build_object(
    'transcript', jsonb_build_object(
      'free_used',  coalesce((select n from today where kind = 'transcript'), 0),
      'free_limit', p_free_t,
      'credits_left', coalesce((select left_n from cr where kind = 'transcript'), 0)),
    'video', jsonb_build_object(
      'free_used',  coalesce((select n from today where kind = 'video'), 0),
      'free_limit', p_free_v,
      'credits_left', coalesce((select left_n from cr where kind = 'video'), 0))
  )
$$;

-- 11) Take one unit: today's free quota first, then the credit that expires first.
--     Returns 'free', 'credit' or 'none'.
create or replace function public.consume_quota(p_user uuid, p_kind text, p_job uuid, p_free int)
returns text language plpgsql security definer set search_path = public as $$
declare
  used int;
  cid uuid;
begin
  perform pg_advisory_xact_lock(hashtext(p_user::text || p_kind));
  -- the same job again (retry): reuse its row
  if exists (select 1 from usage where job_id = p_job and not refunded) then
    return 'free';
  end if;
  delete from usage where job_id = p_job and refunded;

  select count(*) into used from usage
  where user_id = p_user and kind = p_kind and source = 'free' and not refunded
    and created_at >= ist_today_start();
  if used < p_free then
    insert into usage (user_id, kind, job_id, source) values (p_user, p_kind, p_job, 'free');
    return 'free';
  end if;

  select c.id into cid
  from credits c
  where c.user_id = p_user and c.kind = p_kind
    and c.valid_till >= (now() at time zone 'Asia/Kolkata')::date
    and c.amount > (select count(*) from usage u where u.credit_id = c.id and not u.refunded)
  order by c.valid_till, c.created_at
  limit 1;
  if cid is null then
    return 'none';
  end if;
  insert into usage (user_id, kind, job_id, source, credit_id) values (p_user, p_kind, p_job, 'credit', cid);
  return 'credit';
end $$;

-- 12) A failed job gives its unit back
create or replace function public.refund_on_error() returns trigger
language plpgsql security definer set search_path = public as $$
begin
  if new.status = 'error' and old.status is distinct from 'error' then
    update usage set refunded = true where job_id = new.id;
  end if;
  return new;
end $$;

drop trigger if exists transcripts_refund on public.transcripts;
create trigger transcripts_refund after update of status on public.transcripts
  for each row execute function public.refund_on_error();
drop trigger if exists videos_refund on public.videos;
create trigger videos_refund after update of status on public.videos
  for each row execute function public.refund_on_error();

revoke all on function public.quota_summary(uuid, int, int) from public, anon, authenticated;
revoke all on function public.consume_quota(uuid, text, uuid, int) from public, anon, authenticated;
grant execute on function public.quota_summary(uuid, int, int) to service_role;
grant execute on function public.consume_quota(uuid, text, uuid, int) to service_role;

-- Check: should list 7 tables, all with rls_enabled = true
select relname as table_name, relrowsecurity as rls_enabled
from pg_class
where relname in ('app_users','app_sessions','login_attempts','credits','usage','activity','app_state')
  and relnamespace = 'public'::regnamespace
order by relname;
