-- Feeder schema — Supabase Postgres + pgvector
-- Dims locked: Cohere embed-english-v3.0 = 1024
-- No RLS (demo). App filters by user_id.

create extension if not exists vector;
create extension if not exists pg_trgm;

create table if not exists feed_items (
  id uuid primary key default gen_random_uuid(),
  user_id text,                          -- null = shared catalog
  author_id text,
  workspace_key text,
  source_type text not null check (source_type in (
    'x_post', 'synthetic_post', 'user_post',
    'digest', 'explainer_video', 'voice_brief',
    'activity', 'compose_cta'
  )),
  title text not null,
  body_md text not null default '',
  media jsonb not null default '{}'::jsonb,
  provenance jsonb not null default '{"ai_generated": false}'::jsonb,
  content_hash text not null,
  topic_key text,
  embedding vector(1024),
  quality_score real not null default 0.5,
  engagement jsonb not null default '{}'::jsonb,
  created_at timestamptz not null default now(),
  constraint feed_items_content_hash_uidx unique (content_hash)
);

create index if not exists feed_items_created_at_idx
  on feed_items (created_at desc);

create index if not exists feed_items_user_id_idx
  on feed_items (user_id);

create index if not exists feed_items_workspace_key_idx
  on feed_items (workspace_key);

create index if not exists feed_items_source_type_idx
  on feed_items (source_type);

create index if not exists feed_items_topic_key_idx
  on feed_items (topic_key);

create index if not exists feed_items_embedding_hnsw
  on feed_items
  using hnsw (embedding vector_cosine_ops)
  with (m = 16, ef_construction = 64);

-- Unique x_post_id when present (partial)
create unique index if not exists feed_items_x_post_id_uidx
  on feed_items ((provenance->>'x_post_id'))
  where provenance->>'x_post_id' is not null
    and provenance->>'x_post_id' <> '';

create table if not exists query_fingerprints (
  id uuid primary key default gen_random_uuid(),
  user_id text not null,
  workspace_key text,
  raw_context_hash text,
  embedding vector(1024),
  topic_key text,
  slate_item_ids uuid[],
  created_at timestamptz not null default now()
);

create index if not exists query_fingerprints_user_idx
  on query_fingerprints (user_id, created_at desc);

create index if not exists query_fingerprints_embedding_hnsw
  on query_fingerprints
  using hnsw (embedding vector_cosine_ops)
  with (m = 16, ef_construction = 64);

create table if not exists impressions (
  id bigserial primary key,
  user_id text not null,
  item_id uuid not null references feed_items(id) on delete cascade,
  query_id uuid,
  position int,
  created_at timestamptz not null default now()
);

create index if not exists impressions_user_created_idx
  on impressions (user_id, created_at desc);

create table if not exists feedback (
  id bigserial primary key,
  user_id text not null,
  item_id uuid not null references feed_items(id) on delete cascade,
  action text not null,
  created_at timestamptz not null default now()
);

create index if not exists feedback_user_item_idx
  on feedback (user_id, item_id);

-- ANN match for catalog retrieval (app also filters user/workspace in SQL)
create or replace function match_feed_items(
  query_embedding vector(1024),
  match_threshold float default 0.55,
  match_count int default 50,
  filter_workspace text default null,
  filter_user text default null
)
returns table (
  id uuid,
  title text,
  body_md text,
  source_type text,
  media jsonb,
  provenance jsonb,
  topic_key text,
  workspace_key text,
  user_id text,
  author_id text,
  quality_score real,
  engagement jsonb,
  created_at timestamptz,
  similarity float
)
language sql stable
as $$
  select
    fi.id,
    fi.title,
    fi.body_md,
    fi.source_type,
    fi.media,
    fi.provenance,
    fi.topic_key,
    fi.workspace_key,
    fi.user_id,
    fi.author_id,
    fi.quality_score,
    fi.engagement,
    fi.created_at,
    (1 - (fi.embedding <=> query_embedding))::float as similarity
  from feed_items fi
  where fi.embedding is not null
    and (1 - (fi.embedding <=> query_embedding)) > match_threshold
    and (
      filter_workspace is null
      or fi.workspace_key is null
      or fi.workspace_key = filter_workspace
    )
    and (
      -- shared catalog OR caller's personal items
      fi.user_id is null
      or (filter_user is not null and fi.user_id = filter_user)
    )
  order by fi.embedding <=> query_embedding
  limit match_count;
$$;

create or replace function find_near_duplicate_items(
  query_embedding vector(1024),
  similarity_threshold float default 0.92,
  max_results int default 5
)
returns table (
  id uuid,
  title text,
  similarity float,
  topic_key text,
  source_type text
)
language sql stable
as $$
  select
    fi.id,
    fi.title,
    (1 - (fi.embedding <=> query_embedding))::float as similarity,
    fi.topic_key,
    fi.source_type
  from feed_items fi
  where fi.embedding is not null
    and (1 - (fi.embedding <=> query_embedding)) >= similarity_threshold
  order by fi.embedding <=> query_embedding
  limit max_results;
$$;

create or replace function find_similar_query_fingerprint(
  query_embedding vector(1024),
  p_user_id text,
  similarity_threshold float default 0.88,
  max_age_minutes int default 30
)
returns table (
  id uuid,
  similarity float,
  slate_item_ids uuid[],
  topic_key text,
  created_at timestamptz
)
language sql stable
as $$
  select
    qf.id,
    (1 - (qf.embedding <=> query_embedding))::float as similarity,
    qf.slate_item_ids,
    qf.topic_key,
    qf.created_at
  from query_fingerprints qf
  where qf.user_id = p_user_id
    and qf.embedding is not null
    and qf.created_at > now() - (max_age_minutes || ' minutes')::interval
    and (1 - (qf.embedding <=> query_embedding)) >= similarity_threshold
  order by qf.embedding <=> query_embedding
  limit 1;
$$;

-- Feeder social/session backend tables (feature/feeder)
-- Stable user prefs, live sessions, live work "moments" for cohort matching via embedding + topic_tokens

create table if not exists feeder_users (
  id text primary key,  -- stable uuid string
  handle text,
  device_ids jsonb default '[]'::jsonb,
  mutes jsonb default '[]'::jsonb,      -- topic tokens
  muted_authors jsonb default '[]'::jsonb,
  boosts jsonb default '[]'::jsonb,
  created_at timestamptz default now()
);

create index if not exists feeder_users_handle_idx on feeder_users (handle);

create table if not exists feeder_sessions (
  id text primary key,
  user_id text not null references feeder_users(id),
  workspace_key text,
  device_id text,
  created_at timestamptz default now(),
  last_seen_at timestamptz default now()
);

create index if not exists feeder_sessions_user_id_idx on feeder_sessions (user_id, last_seen_at desc);
create index if not exists feeder_sessions_last_seen_idx on feeder_sessions (last_seen_at desc);

create table if not exists moments (
  id text primary key,
  user_id text not null references feeder_users(id),
  session_id text references feeder_sessions(id),
  workspace_key text,
  topic_tokens jsonb default '[]'::jsonb,
  prompt_summary text,  -- redacted short summary
  embedding vector(1024),
  mutes jsonb default '[]'::jsonb,
  updated_at timestamptz default now()
);

create index if not exists moments_user_id_idx on moments (user_id, updated_at desc);
create index if not exists moments_session_idx on moments (session_id);
create index if not exists moments_embedding_hnsw
  on moments using hnsw (embedding vector_cosine_ops)
  with (m = 16, ef_construction = 64);
create index if not exists moments_updated_idx on moments (updated_at desc);

-- Extend feedback with optional meta for richer signals (e.g. dismiss reason, tokens)
alter table if exists feedback 
  add column if not exists meta jsonb default '{}'::jsonb;

create index if not exists feedback_meta_gin on feedback using gin (meta);
