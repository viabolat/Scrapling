-- Orchestrator staging + final tables and the atomic approve helpers.
-- Run once in the Supabase SQL editor (or via supabase db push).
-- NOTE: uses CREATE TABLE IF NOT EXISTS — if you already have tables named
-- scraped_items_pending / scraped_items, review before running.

create table if not exists scraped_items_pending (
    id uuid primary key default gen_random_uuid(),
    job_id text not null,
    url text not null,
    domain text not null,
    scraped_at timestamptz not null,
    fetch_tier_used text not null,
    data jsonb not null,
    needs_review boolean not null default false,
    review_reason text,
    created_at timestamptz not null default now(),
    -- Duplicate guard: re-running a job against the same pages upserts on
    -- this hash and skips rows that already exist.
    url_hash text generated always as (encode(sha256((domain || '|' || url)::bytea), 'hex')) stored,
    constraint scraped_items_pending_url_hash_key unique (url_hash)
);

create index if not exists scraped_items_pending_job_idx on scraped_items_pending (job_id);
create index if not exists scraped_items_pending_review_idx on scraped_items_pending (needs_review);

create table if not exists scraped_items (
    id uuid primary key,
    job_id text not null,
    url text not null,
    domain text not null,
    scraped_at timestamptz not null,
    fetch_tier_used text not null,
    data jsonb not null,
    created_at timestamptz not null,
    approved_at timestamptz not null default now(),
    url_hash text generated always as (encode(sha256((domain || '|' || url)::bytea), 'hex')) stored,
    constraint scraped_items_url_hash_key unique (url_hash)
);

-- Atomically move approved rows out of staging into production data.
create or replace function approve_pending_items(item_ids uuid[])
returns integer
language plpgsql
security definer
as $$
declare
    moved integer;
begin
    with moved_rows as (
        delete from scraped_items_pending
        where id = any(item_ids)
        returning id, job_id, url, domain, scraped_at, fetch_tier_used, data, created_at
    ), inserted as (
        insert into scraped_items (id, job_id, url, domain, scraped_at, fetch_tier_used, data, created_at)
        select id, job_id, url, domain, scraped_at, fetch_tier_used, data, created_at from moved_rows
        on conflict (url_hash) do nothing
        returning id
    )
    select count(*) into moved from inserted;
    return moved;
end;
$$;

create or replace function approve_pending_items_by_job(p_job_id text)
returns integer
language plpgsql
security definer
as $$
declare
    ids uuid[];
begin
    select array_agg(id) into ids from scraped_items_pending where job_id = p_job_id;
    if ids is null then
        return 0;
    end if;
    return approve_pending_items(ids);
end;
$$;
