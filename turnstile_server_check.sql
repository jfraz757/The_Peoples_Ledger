-- Server-side Cloudflare Turnstile check for the public submission forms (People's Ledger).
--
-- Why: the Turnstile widget in index.html only checks in the browser. Anyone can skip the
-- page and POST straight to /rest/v1/submissions with the publishable key. This moves the
-- check into the database: forms call public.submit_listing(p, turnstile_token), which
-- asks Cloudflare to verify the token and only then inserts the row.
--
-- Prerequisite: the widget's SECRET key stored in Supabase Vault under the exact name
--   turnstile_secret_key
-- (Dashboard > Integrations > Vault > Add new secret). Never put it in this file or the repo.
--
-- Run in the SQL Editor of THIS project only (ursmecdpgtqckacyhnko), in two steps.
-- Rollback for step 1: drop function public.submit_listing(jsonb, text);
--                      drop function public.verify_turnstile(text);

-- ─── STEP 1: run now (changes nothing for visitors until the forms switch over) ───

create extension if not exists http with schema extensions;

create or replace function public.verify_turnstile(token text)
returns void
language plpgsql
security definer
set search_path = public, extensions
as $$
declare
  secret text;
  resp   extensions.http_response;
  body   jsonb;
begin
  if token is null or length(token) < 20 or length(token) > 4096 then
    raise exception 'turnstile: missing or malformed token';
  end if;

  select decrypted_secret into secret
  from vault.decrypted_secrets
  where name = 'turnstile_secret_key'
  limit 1;
  if secret is null then
    raise exception 'turnstile: secret not configured';
  end if;

  perform extensions.http_set_curlopt('CURLOPT_TIMEOUT_MS', '8000');
  resp := extensions.http_post(
    'https://challenges.cloudflare.com/turnstile/v0/siteverify',
    'secret=' || extensions.urlencode(secret) || '&response=' || extensions.urlencode(token),
    'application/x-www-form-urlencoded');

  if resp.status <> 200 then
    raise exception 'turnstile: verification service returned %', resp.status;
  end if;

  body := resp.content::jsonb;
  if coalesce((body ->> 'success')::boolean, false) is not true then
    -- error-codes never contain the secret; "invalid-input-response" means a bad/used token,
    -- "invalid-input-secret" means the Vault secret is wrong.
    raise exception 'turnstile: verification failed %', coalesce(body ->> 'error-codes', '[]');
  end if;

  -- One widget serves two sites; only accept tokens issued on this one.
  if coalesce(body ->> 'hostname', '') not in ('thepeoplesledger.net', 'www.thepeoplesledger.net') then
    raise exception 'turnstile: token was issued for a different site';
  end if;
end;
$$;

-- Internal only: callable by the submit function, not by visitors.
revoke all on function public.verify_turnstile(text) from public, anon, authenticated;

create or replace function public.submit_listing(p jsonb, turnstile_token text)
returns void
language plpgsql
security definer
set search_path = public, extensions
as $$
declare
  r public.submissions;
begin
  if p is null or jsonb_typeof(p) <> 'object' or octet_length(p::text) > 20000 then
    raise exception 'submission: invalid payload';
  end if;

  r := jsonb_populate_record(null::public.submissions, p);
  if coalesce(btrim(r.business_name), '') = '' or coalesce(r.submission_type, '') not in ('new', 'update') then
    raise exception 'submission: business name and submission type are required';
  end if;

  perform public.verify_turnstile(turnstile_token);

  -- Explicit column list: visitors can set only what the forms collect. status is forced to
  -- pending, and certification_type is deliberately absent (it may only come from a certifier).
  insert into public.submissions (
    submission_type, business_name, address, phone, website, services_products,
    minority_type, industry, kentucky_based, update_notes, submitter_name, submitter_email, status)
  values (
    r.submission_type, r.business_name, r.address, r.phone, r.website, r.services_products,
    r.minority_type, r.industry, r.kentucky_based, r.update_notes, r.submitter_name, r.submitter_email,
    'pending');
end;
$$;

revoke all on function public.submit_listing(jsonb, text) from public;
grant execute on function public.submit_listing(jsonb, text) to anon, authenticated;

notify pgrst, 'reload schema';

-- Readiness check (expected: 12, true, true):
select
  (select count(*) from information_schema.columns
    where table_schema = 'public' and table_name = 'submissions'
      and column_name in ('submission_type','business_name','address','phone','website',
        'services_products','minority_type','industry','kentucky_based','update_notes',
        'submitter_name','submitter_email')) as form_columns_found_of_12,
  exists (select 1 from vault.secrets where name = 'turnstile_secret_key') as secret_stored,
  exists (select 1 from pg_extension where extname = 'http') as http_ready;


-- ─── STEP 2: run only AFTER the forms use submit_listing and a real test submission works ───
-- (Steps 1 and 2 applied 2026-12-07; a direct POST to /rest/v1/submissions now returns 401 / 42501.)
-- Closes the direct route, so every submission must pass Turnstile on the server.
--
--   revoke insert on public.submissions from anon, authenticated;
--
-- Verify (expected: false, false):
--   select has_table_privilege('anon', 'public.submissions', 'INSERT'),
--          has_table_privilege('authenticated', 'public.submissions', 'INSERT');
