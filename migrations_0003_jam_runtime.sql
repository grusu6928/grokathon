-- Durable jam runtime blob (survives Railway restarts).
-- Full jam/plane/event snapshot as JSON for fast hydrate.

create table if not exists jam_runtime (
  jam_id text primary key,
  token_hash text not null,
  payload jsonb not null default '{}'::jsonb,
  status text not null default 'active',
  updated_at timestamptz not null default now()
);

create index if not exists jam_runtime_status_idx on jam_runtime (status, updated_at desc);
