-- 29) Video voice engine + what each job costs.
--     videos.voice_engine: null = automatic (Azure for Hindi AI voices once its key is set),
--     'edge' = the old voice (button "Make with the old voice" on a failed video).
--     job_metrics: letters sent to Azure, requests and time of every job; kept (not auto-deleted)
--     so the month's Azure use and the real cost per job can be read later. Safe to run twice.

alter table public.videos add column if not exists voice_engine text;
do $$ begin
  alter table public.videos add constraint videos_voice_engine_check check (voice_engine is null or voice_engine in ('azure', 'edge'));
exception when duplicate_object then null; end $$;

create table if not exists public.job_metrics (
  id         bigserial primary key,
  kind       text not null,              -- 'video' (later: transcript, reel, ...)
  job_id     uuid,
  user_id    uuid,
  engine     text,                       -- 'azure' / 'edge' / own_recording / own_clone
  chars      integer not null default 0, -- letters sent to Azure
  requests   integer not null default 0, -- Azure requests
  seconds    numeric,                    -- whole job, start to end
  detail     jsonb,
  created_at timestamptz not null default now()
);
create index if not exists job_metrics_time on public.job_metrics (created_at);
alter table public.job_metrics enable row level security;
revoke all on public.job_metrics from anon, authenticated;
grant all on public.job_metrics to service_role;
grant usage, select on sequence public.job_metrics_id_seq to service_role;
