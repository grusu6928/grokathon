-- Jam multiplayer schema — shared agent planes + stream events
-- Applied by FeedStore._ensure_schema when jams table is missing.

create extension if not exists pgcrypto;

create table if not exists jams (
  id text primary key,
  host_plane_id text,
  token_hash text not null,
  title text,
  status text not null default 'active',
  workspace_json jsonb not null default '{}'::jsonb,
  created_at timestamptz not null default now(),
  expires_at timestamptz,
  ended_at timestamptz
);

create table if not exists planes (
  id text primary key,
  jam_id text not null references jams(id) on delete cascade,
  origin text not null,
  display_name text,
  role text not null,
  local_session_id text,
  status text not null default 'connecting',
  status_detail text,
  headline text,
  digest_md text,
  last_seq bigint not null default 0,
  last_event_at timestamptz,
  connected_at timestamptz not null default now(),
  seed_json jsonb not null default '{}'::jsonb,
  unique (jam_id, origin)
);

create table if not exists stream_events (
  id bigserial primary key,
  jam_id text not null,
  plane_id text not null,
  seq bigint not null,
  ts double precision,
  kind text not null,
  title text,
  text text,
  payload jsonb not null default '{}'::jsonb,
  content_hash text,
  unique (jam_id, plane_id, seq)
);

create table if not exists jam_digests (
  id uuid primary key default gen_random_uuid(),
  jam_id text not null,
  kind text not null,
  plane_id text,
  body_md text not null,
  model text,
  created_at timestamptz not null default now()
);

create index if not exists stream_events_jam_id_id_idx
  on stream_events (jam_id, id);

create index if not exists planes_jam_id_idx
  on planes (jam_id);

create index if not exists jam_digests_jam_created_idx
  on jam_digests (jam_id, created_at desc);
