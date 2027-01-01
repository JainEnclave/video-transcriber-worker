-- 28) Transcript language: 'hindi' (as before, the default) or 'original' (as spoken, in its own
--     language and script; source_lang then holds the language's name). The SRT file has its own
--     choice (srt_language). Only new transcripts; old ones stay 'hindi'. Running it twice is fine.

alter table public.transcripts add column if not exists language text not null default 'hindi';
alter table public.transcripts add column if not exists srt_language text;

do $$ begin
  alter table public.transcripts add constraint transcripts_language_check check (language in ('hindi', 'original'));
exception when duplicate_object then null; end $$;
do $$ begin
  alter table public.transcripts add constraint transcripts_srt_language_check
    check (srt_language is null or srt_language in ('hindi', 'original'));
exception when duplicate_object then null; end $$;

-- Check: should show language and srt_language
select column_name from information_schema.columns
where table_schema = 'public' and table_name = 'transcripts' and column_name in ('language', 'srt_language');
