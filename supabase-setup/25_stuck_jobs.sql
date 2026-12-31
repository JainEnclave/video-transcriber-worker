-- 25) Stuck jobs: a job whose row has not changed for 30 minutes is marked as failed.
--     A running job writes its row every 5 minutes (heartbeat.py), so only a job that GitHub
--     stopped (time limit, cancel, runner lost) or that never started is caught.
--     The credit comes back by itself (the refund triggers on status = 'error').
--     A re-make that got stuck keeps the old video (back to 'done' with a note).
--     Runs by itself every 5 minutes (pg_cron, already used by SQL 18).
--     Safe to run again.

create or replace function public.fail_stale_jobs(p_minutes int default 30)
returns int
language plpgsql
security definer
set search_path = public
as $$
declare
  cutoff timestamptz := now() - make_interval(mins => greatest(p_minutes, 10));
  msg    text := 'Stopped: no progress for ' || greatest(p_minutes, 10) || ' minutes. Please try again.';
  n      int := 0;
  c      int;
begin
  update videos set status = 'done', remake = false, progress = null, progress_pct = null,
         error = 'Re-make stopped (no progress), the old video is kept. Please try again.', updated_at = now()
   where remake and status in ('pending', 'processing') and updated_at < cutoff;
  get diagnostics c = row_count; n := n + c;

  update videos set status = 'error', progress = null, error = msg, updated_at = now()
   where not remake and status in ('pending', 'processing') and updated_at < cutoff;
  get diagnostics c = row_count; n := n + c;

  update transcripts set status = 'error', error = msg, updated_at = now()
   where status in ('pending', 'processing') and updated_at < cutoff;
  get diagnostics c = row_count; n := n + c;

  update transcripts set srt_status = 'error', updated_at = now()
   where srt_status in ('pending', 'processing') and updated_at < cutoff;
  get diagnostics c = row_count; n := n + c;

  update downloads set status = 'error', progress = null, error = msg, updated_at = now()
   where status in ('pending', 'processing') and updated_at < cutoff;
  get diagnostics c = row_count; n := n + c;

  -- posts: only 'posting' (a 'pending' post may be scheduled for later)
  update posts set status = 'error', error = msg, updated_at = now()
   where status = 'posting' and updated_at < cutoff;
  get diagnostics c = row_count; n := n + c;

  update social_drafts set status = 'error', error = msg, updated_at = now()
   where status = 'writing' and updated_at < cutoff;
  get diagnostics c = row_count; n := n + c;

  -- AI answers of the edge function (translate, summary ...)
  update app_state set value = json_build_object('status', 'error', 'error', msg)::text, updated_at = now()
   where key like 'ai:%' and value like '%"running"%' and updated_at < cutoff;
  get diagnostics c = row_count; n := n + c;

  return n;
end;
$$;

revoke all on function public.fail_stale_jobs(int) from public, anon, authenticated;

-- every 5 minutes, inside the database
create extension if not exists pg_cron;
select cron.unschedule('mediora-stuck-jobs') where exists (select 1 from cron.job where jobname = 'mediora-stuck-jobs');
select cron.schedule('mediora-stuck-jobs', '*/5 * * * *', $$ select public.fail_stale_jobs(30); $$);

-- Check: should show the job (active = true) and how many jobs were stuck right now
select jobname, schedule, active from cron.job where jobname = 'mediora-stuck-jobs';
select public.fail_stale_jobs(30) as stuck_jobs_fixed_now;
