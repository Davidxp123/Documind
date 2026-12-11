-- =============================================================================
-- DocuMind Schema & Row Level Security (RLS) Policies (Single Source of Truth)
-- Idempotent: safe to run multiple times in Supabase SQL Editor.
-- =============================================================================

create extension if not exists "pgcrypto";

-- 1. SESSIONS TABLE
-- Note: uses `name` to match existing frontend/backend SessionResponse contract.
create table if not exists public.sessions (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users(id) on delete cascade,
  name text not null default 'New Session',
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

-- 2. DOCUMENTS TABLE
create table if not exists public.documents (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users(id) on delete cascade,
  session_id uuid not null references public.sessions(id) on delete cascade,
  filename text not null,
  file_type text,
  size_bytes bigint,
  storage_path text,
  status text not null default 'queued'
    check (status in ('queued','extracting','embedding','analyzing','ready','failed')),
  error text,
  page_count int default 0,
  chunk_count int default 0,
  summary text,
  keywords jsonb default '[]'::jsonb,
  metadata jsonb not null default '{}'::jsonb,
  attempts int not null default 0,
  locked_by text,
  locked_at timestamptz,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

-- Ensure columns exist if upgrading from an older schema.sql
alter table public.documents add column if not exists user_id uuid references auth.users(id) on delete cascade;
alter table public.documents add column if not exists size_bytes bigint;
alter table public.documents add column if not exists storage_path text;
alter table public.documents add column if not exists error text;
alter table public.documents add column if not exists page_count int default 0;
alter table public.documents add column if not exists chunk_count int default 0;
alter table public.documents add column if not exists summary text;
alter table public.documents add column if not exists keywords jsonb default '[]'::jsonb;
alter table public.documents add column if not exists metadata jsonb not null default '{}'::jsonb;
alter table public.documents add column if not exists attempts int not null default 0;
alter table public.documents add column if not exists locked_by text;
alter table public.documents add column if not exists locked_at timestamptz;
alter table public.documents add column if not exists updated_at timestamptz not null default now();

-- 3. MESSAGES TABLE
create table if not exists public.messages (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users(id) on delete cascade,
  session_id uuid not null references public.sessions(id) on delete cascade,
  role text not null check (role in ('user','assistant')),
  content text not null,
  sources jsonb not null default '[]'::jsonb,
  created_at timestamptz not null default now()
);

alter table public.messages add column if not exists user_id uuid references auth.users(id) on delete cascade;

-- 4. INDEXES
create index if not exists idx_sessions_user_updated on public.sessions(user_id, updated_at desc);
create index if not exists idx_documents_user_session on public.documents(user_id, session_id);
create index if not exists idx_documents_status_created on public.documents(status, created_at);
create index if not exists idx_messages_session_created on public.messages(session_id, created_at);

-- 5. ROW LEVEL SECURITY (RLS)
-- Backend uses service_role (bypasses RLS) and filters by verified JWT user_id.
-- RLS protects direct access via the anon key.
alter table public.sessions  enable row level security;
alter table public.documents enable row level security;
alter table public.messages  enable row level security;

drop policy if exists "own sessions"  on public.sessions;
drop policy if exists "own documents" on public.documents;
drop policy if exists "own messages"  on public.messages;

-- Clean up legacy policy names if present
drop policy if exists "Users can view own sessions" on public.sessions;
drop policy if exists "Users can insert own sessions" on public.sessions;
drop policy if exists "Users can update own sessions" on public.sessions;
drop policy if exists "Users can delete own sessions" on public.sessions;
drop policy if exists "Users can view documents in own sessions" on public.documents;
drop policy if exists "Users can insert documents into own sessions" on public.documents;
drop policy if exists "Users can update documents in own sessions" on public.documents;
drop policy if exists "Users can delete documents in own sessions" on public.documents;
drop policy if exists "Users can view messages in own sessions" on public.messages;
drop policy if exists "Users can insert messages into own sessions" on public.messages;
drop policy if exists "Users can update messages in own sessions" on public.messages;
drop policy if exists "Users can delete messages in own sessions" on public.messages;

create policy "own sessions"  on public.sessions  for all to authenticated using (auth.uid() = user_id) with check (auth.uid() = user_id);
create policy "own documents" on public.documents for all to authenticated using (auth.uid() = user_id) with check (auth.uid() = user_id);
create policy "own messages"  on public.messages  for all to authenticated using (auth.uid() = user_id) with check (auth.uid() = user_id);

-- 6. ATOMIC JOB CLAIM RPC FOR DOCUMENT WORKER
create or replace function public.claim_next_document_job(p_worker text, p_stale_after interval default '10 minutes')
returns setof public.documents
language plpgsql security definer set search_path = public as $$
begin
  return query
  update public.documents d
     set status = 'extracting', locked_by = p_worker, locked_at = now(),
         attempts = d.attempts + 1, updated_at = now()
   where d.id = (
     select id from public.documents
      where attempts < 3 and (
            status = 'queued'
         or (status in ('extracting','embedding','analyzing') and locked_at < now() - p_stale_after))
      order by created_at
      for update skip locked
      limit 1)
  returning d.*;
end $$;

revoke all on function public.claim_next_document_job(text, interval) from public, anon, authenticated;
grant execute on function public.claim_next_document_job(text, interval) to service_role;

-- Explicit table & schema grants for service_role and authenticated users
grant usage on schema public to anon, authenticated, service_role;
grant all on table public.sessions, public.documents, public.messages to service_role;
grant select, insert, update, delete on table public.sessions, public.documents, public.messages to authenticated;

-- Reload PostgREST schema cache
notify pgrst, 'reload schema';
