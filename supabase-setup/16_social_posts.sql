-- 16: Posts tab (admin) - 2 new posts a day for each of your Facebook profiles, your approval,
-- then copy-paste. Only new tables; no old table is changed.
-- Run this BEFORE deploying the new edge function.

-- your Facebook profiles: subject, style and where the hashtag goes (all can be changed in the app)
create table if not exists public.social_accounts (
  id           text primary key,
  name         text not null,
  profile_url  text,
  followers    integer,
  hashtag      text,
  hashtag_pos  text not null default 'none' check (hashtag_pos in ('start', 'end', 'none')),
  topics       text,
  style        text,
  use_trends   boolean not null default false,
  active       boolean not null default true,
  sort         integer not null default 0,
  updated_at   timestamptz not null default now()
);

-- the daily posts: ready -> approved (= not posted yet, copy-paste) -> posted, or rejected
create table if not exists public.social_drafts (
  id           uuid primary key default gen_random_uuid(),
  account_id   text not null references public.social_accounts(id) on delete cascade,
  for_date     date not null,
  slot         smallint not null check (slot in (1, 2)),
  body         text,
  card_line    text,
  use_picture  boolean not null default false,
  status       text not null default 'ready'
               check (status in ('writing', 'ready', 'approved', 'posted', 'rejected', 'error')),
  post_link    text,
  error        text,
  created_at   timestamptz not null default now(),
  updated_at   timestamptz not null default now(),
  approved_at  timestamptz,
  posted_at    timestamptz,
  unique (account_id, for_date, slot)
);
create index if not exists social_drafts_date_idx on public.social_drafts (for_date desc);

-- how each post did (views, engagement, comments ...): the top 10 by views of each profile are
-- the examples for the new posts
create table if not exists public.social_stats (
  id              uuid primary key default gen_random_uuid(),
  account_id      text not null references public.social_accounts(id) on delete cascade,
  key             text not null unique,
  post_date       date,
  text            text,
  place           text,
  views           integer,
  viewers         integer,
  engagement      integer,
  comments        integer,
  impressions     integer,
  link            text,
  use_as_example  boolean not null default true,
  source          text,
  draft_id        uuid references public.social_drafts(id) on delete set null,
  created_at      timestamptz not null default now(),
  updated_at      timestamptz not null default now()
);
create index if not exists social_stats_views_idx on public.social_stats (account_id, views desc);

alter table public.social_accounts enable row level security;
alter table public.social_drafts   enable row level security;
alter table public.social_stats    enable row level security;
revoke all on public.social_accounts, public.social_drafts, public.social_stats from anon, authenticated;
grant all on public.social_accounts, public.social_drafts, public.social_stats to service_role;

-- Your profiles and the numbers of their old posts are NOT in this file (this repository is public):
-- run the separate file "16b_social_data.sql" that Claude gave you, after this one.

-- Check (every value should be true, the counts come after 16b)
select
  to_regclass('public.social_accounts') is not null as accounts_ready,
  to_regclass('public.social_drafts')   is not null as drafts_ready,
  to_regclass('public.social_stats')    is not null as stats_ready,
  (select count(*) from public.social_accounts) as profiles,
  (select count(*) from public.social_stats)    as baseline_posts;
