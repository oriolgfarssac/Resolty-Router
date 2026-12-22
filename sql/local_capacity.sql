-- Slots on Resolty's own inference server, shared by every Router instance (local_capacity.py).
-- Apply to the Resolty Supabase project after sql/supabase_ledger.sql. Server-only: the Router calls the RPC with
-- the service key; no table is readable by anyone else. Subjects are opaque hashes, never user ids.
begin;

create schema if not exists resolty_gateway;

create table if not exists resolty_gateway.local_leases (
    id text primary key check (char_length(id) between 1 and 128),
    subject text not null check (subject ~ '^[a-f0-9]{32,64}$'),
    state text not null check (state in ('queued', 'active')),
    queued_at timestamptz not null default clock_timestamp(),
    expires_at timestamptz not null
);
create index if not exists local_leases_state_queued on resolty_gateway.local_leases (state, queued_at);
create index if not exists local_leases_expires on resolty_gateway.local_leases (expires_at);

-- Daily totals per subject for the optional quotas. Requests count when they get a slot; tokens when they finish.
create table if not exists resolty_gateway.local_usage (
    subject text not null check (subject ~ '^[a-f0-9]{32,64}$'),
    day date not null,
    requests integer not null default 0 check (requests >= 0),
    tokens bigint not null default 0 check (tokens >= 0),
    primary key (subject, day)
);

alter table resolty_gateway.local_leases enable row level security;
alter table resolty_gateway.local_usage enable row level security;
revoke all on table resolty_gateway.local_leases from public, anon, authenticated, service_role;
revoke all on table resolty_gateway.local_usage from public, anon, authenticated, service_role;

create or replace function public.resolty_gateway_local(operation text, args jsonb)
returns jsonb
language plpgsql
security definer
set search_path = ''
as $$
declare
    stamp timestamptz := clock_timestamp();
    today date := (clock_timestamp() at time zone 'UTC')::date;
    lease resolty_gateway.local_leases%rowtype;
    found_lease boolean;
    who text := args->>'subject';
    used resolty_gateway.local_usage%rowtype;
    active_total integer;
    subject_active integer;
    queued_total integer;
    subject_queued integer;
    waiting_ahead boolean;
    place integer;
begin
    if operation = 'acquire' then
        if args->>'lease' is null or who is null or who !~ '^[a-f0-9]{32,64}$'
            or (args->>'global')::integer not between 1 and 64 or (args->>'per_subject')::integer not between 1 and 8
            or (args->>'queue')::integer not between 0 and 500 or (args->>'lease_seconds')::integer not between 10 and 900
            or (args->>'queue_seconds')::integer not between 1 and 60 then
            raise exception 'Invalid local capacity request';
        end if;
        -- One lock for every slot decision, so instances can never admit more than the limits together.
        perform pg_advisory_xact_lock(1717421482, 2);
        stamp := clock_timestamp();
        delete from resolty_gateway.local_leases where expires_at <= stamp;

        select * into lease from resolty_gateway.local_leases where id = args->>'lease';
        found_lease := found;
        if found_lease and lease.subject <> who then
            raise exception 'Local lease belongs to another subject';
        end if;
        if found_lease and lease.state = 'active' then
            return '{"outcome":"acquired"}'::jsonb;
        end if;

        if not found_lease then
            select * into used from resolty_gateway.local_usage u where u.subject = args->>'subject' and u.day = today;
            if (args->>'daily_requests' is not null and coalesce(used.requests, 0) >= (args->>'daily_requests')::integer)
                or (args->>'daily_tokens' is not null and coalesce(used.tokens, 0) >= (args->>'daily_tokens')::bigint) then
                return '{"outcome":"quota"}'::jsonb;
            end if;
        end if;

        select count(*) into active_total from resolty_gateway.local_leases where state = 'active';
        select count(*) into subject_active from resolty_gateway.local_leases l where l.state = 'active' and l.subject = args->>'subject';
        -- Fair order: an older waiter goes first, unless its own member is already at their limit.
        select exists (
            select 1 from resolty_gateway.local_leases q
            where q.state = 'queued' and q.id <> args->>'lease'
              and (not found_lease or q.queued_at < lease.queued_at)
              and (select count(*) from resolty_gateway.local_leases a where a.state = 'active' and a.subject = q.subject)
                  < (args->>'per_subject')::integer
        ) into waiting_ahead;

        if active_total < (args->>'global')::integer and subject_active < (args->>'per_subject')::integer and not waiting_ahead then
            insert into resolty_gateway.local_leases (id, subject, state, queued_at, expires_at)
            values (args->>'lease', args->>'subject', 'active', stamp, stamp + make_interval(secs => (args->>'lease_seconds')::integer))
            on conflict (id) do update set state = 'active', expires_at = excluded.expires_at;
            insert into resolty_gateway.local_usage (subject, day, requests) values (args->>'subject', today, 1)
            on conflict (subject, day) do update set requests = resolty_gateway.local_usage.requests + 1;
            return '{"outcome":"acquired"}'::jsonb;
        end if;

        if found_lease then
            update resolty_gateway.local_leases set expires_at = stamp + make_interval(secs => (args->>'queue_seconds')::integer)
            where id = lease.id;
            select count(*) + 1 into place from resolty_gateway.local_leases
            where state = 'queued' and queued_at < lease.queued_at;
            return jsonb_build_object('outcome', 'queued', 'position', place);
        end if;

        select count(*) into queued_total from resolty_gateway.local_leases where state = 'queued';
        select count(*) into subject_queued from resolty_gateway.local_leases l where l.state = 'queued' and l.subject = args->>'subject';
        if queued_total >= (args->>'queue')::integer or subject_queued >= (args->>'per_subject')::integer then
            return '{"outcome":"full"}'::jsonb;
        end if;
        insert into resolty_gateway.local_leases (id, subject, state, queued_at, expires_at)
        values (args->>'lease', args->>'subject', 'queued', stamp, stamp + make_interval(secs => (args->>'queue_seconds')::integer));
        return jsonb_build_object('outcome', 'queued', 'position', queued_total + 1);

    elsif operation = 'release' then
        perform pg_advisory_xact_lock(1717421482, 2);
        delete from resolty_gateway.local_leases where id = args->>'lease' returning * into lease;
        if not found then
            return '{"outcome":"missing"}'::jsonb;
        end if;
        if lease.state = 'active' and coalesce((args->>'tokens')::bigint, 0) > 0 then
            insert into resolty_gateway.local_usage (subject, day, tokens)
            values (lease.subject, today, least((args->>'tokens')::bigint, 1000000))
            on conflict (subject, day) do update set tokens = resolty_gateway.local_usage.tokens + excluded.tokens;
        end if;
        return '{"outcome":"released"}'::jsonb;

    elsif operation = 'status' then
        select count(*) filter (where state = 'active'), count(*) filter (where state = 'queued')
        into active_total, queued_total
        from resolty_gateway.local_leases where expires_at > stamp;
        return jsonb_build_object('active', active_total, 'queued', queued_total);

    elsif operation = 'prune' then
        -- Housekeeping: usage older than 90 days has no quota left to enforce.
        perform pg_advisory_xact_lock(1717421482, 2);
        delete from resolty_gateway.local_leases where expires_at <= stamp;
        delete from resolty_gateway.local_usage where day < today - 90;
        return '{"outcome":"pruned"}'::jsonb;
    end if;
    raise exception 'Invalid local capacity operation';
end;
$$;

revoke all on schema resolty_gateway from public, anon, authenticated, service_role;
revoke all on function public.resolty_gateway_local(text, jsonb) from public, anon, authenticated;
grant execute on function public.resolty_gateway_local(text, jsonb) to service_role;

commit;
