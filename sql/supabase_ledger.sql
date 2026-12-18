-- Apply to the existing Resolty Supabase project through its normal migration workflow.
begin;

create schema if not exists resolty_gateway;

create table if not exists resolty_gateway.requests (
    id text primary key,
    request_key text unique not null,
    fingerprint text not null,
    provider text not null,
    created_at timestamptz not null default clock_timestamp(),
    data jsonb not null
);

create table if not exists resolty_gateway.request_controls (
    request_key text primary key,
    selected_provider text,
    sealed_at timestamptz
);

-- Ledger rows are accessed through the server-only RPC below.
alter table resolty_gateway.requests enable row level security;
alter table resolty_gateway.request_controls enable row level security;
revoke all on table resolty_gateway.requests from public, anon, authenticated, service_role;
revoke all on table resolty_gateway.request_controls from public, anon, authenticated, service_role;

create index if not exists gateway_requests_created on resolty_gateway.requests (created_at);
create index if not exists gateway_requests_provider_created on resolty_gateway.requests (provider, created_at);

create or replace function public.resolty_gateway_ledger(operation text, args jsonb)
returns jsonb
language plpgsql
security definer
set search_path = ''
as $$
declare
    entry jsonb := args->'record';
    prior resolty_gateway.requests%rowtype;
    stamp timestamptz := clock_timestamp();
    start_day timestamptz := date_trunc('day', stamp, 'UTC');
    start_month timestamptz := date_trunc('month', stamp, 'UTC');
    amount numeric;
    result jsonb;
    control resolty_gateway.request_controls%rowtype;
begin
    if operation = 'claim' then
        -- Serialize admission only. No lock is held while upstream inference runs.
        perform pg_advisory_xact_lock(1717421482, 1);
        stamp := clock_timestamp();
        start_day := date_trunc('day', stamp, 'UTC');
        start_month := date_trunc('month', stamp, 'UTC');
        select * into control from resolty_gateway.request_controls where request_key = entry->>'key';
        if control.sealed_at is not null then
            return '{"outcome":"sealed"}'::jsonb;
        end if;
        if control.selected_provider is not null and control.selected_provider <> entry->>'provider' then
            return '{"outcome":"processor_conflict"}'::jsonb;
        end if;
        select * into prior from resolty_gateway.requests where request_key = entry->>'key';
        if found then
            return jsonb_build_object('id', prior.id, 'outcome',
                case when prior.fingerprint = entry->>'fingerprint' then 'duplicate' else 'conflict' end);
        end if;
        if (select count(*) from resolty_gateway.requests where created_at > stamp - interval '1 minute')
                >= (args->>'rpm')::integer then
            return '{"outcome":"gateway_rate"}'::jsonb;
        end if;
        if args->>'provider_rpm' is not null and
            (select count(*) from resolty_gateway.requests
             where provider = entry->>'provider' and created_at > stamp - interval '1 minute')
                >= (args->>'provider_rpm')::integer then
            return '{"outcome":"provider_rate"}'::jsonb;
        end if;
        if args->>'provider_daily' is not null and
            (select count(*) from resolty_gateway.requests
             where provider = entry->>'provider' and created_at >= start_day)
                >= (args->>'provider_daily')::integer then
            return '{"outcome":"provider_daily"}'::jsonb;
        end if;
        if args->>'monthly_cap' is not null then
            select coalesce(sum(case data->'billing'->>'billing_status'
                when 'actual' then coalesce(data->'billing'->>'provider_cost', data->'billing'->>'cost')::numeric
                when 'rejected' then 0
                else (data->>'ceiling')::numeric end), 0)
            into amount from resolty_gateway.requests
            where provider = entry->>'provider' and created_at >= start_month;
            if amount + (entry->>'ceiling')::numeric > (args->>'monthly_cap')::numeric then
                return '{"outcome":"provider_spend"}'::jsonb;
            end if;
        end if;
        entry := (entry - 'key' - 'fingerprint') ||
                 jsonb_build_object('state', case when entry->>'admission_version' = '1' then 'admitted' else 'running' end,
                                    'created', extract(epoch from stamp));
        insert into resolty_gateway.requests (id, request_key, fingerprint, provider, created_at, data)
        values (entry->>'id', args->'record'->>'key', args->'record'->>'fingerprint', entry->>'provider', stamp, entry);
        return jsonb_build_object('outcome', 'claimed', 'id', entry->>'id');
    elsif operation = 'begin_dispatch' then
        perform pg_advisory_xact_lock(1717421482, 1);
        update resolty_gateway.requests set data = data ||
            '{"state":"running","execution_status":"running","upstream_dispatched":true}'::jsonb
        where id = args->>'id' and data->>'state' = 'admitted' and data->>'admission_version' = '1';
        return to_jsonb(found);
    elsif operation = 'select_processor' then
        perform pg_advisory_xact_lock(1717421482, 1);
        select * into control from resolty_gateway.request_controls where request_key = args->>'key';
        if control.sealed_at is not null then return '"sealed"'::jsonb; end if;
        select * into prior from resolty_gateway.requests where request_key = args->>'key';
        if found then
            if prior.data->>'failure_code' = 'request_sealed' then return '"sealed"'::jsonb; end if;
            return to_jsonb(case when prior.provider = args->>'provider' then 'selected' else 'conflict' end);
        end if;
        if control.selected_provider is not null and control.selected_provider <> args->>'provider' then
            return '"conflict"'::jsonb;
        end if;
        insert into resolty_gateway.request_controls (request_key, selected_provider)
        values (args->>'key', args->>'provider') on conflict do nothing;
        return '"selected"'::jsonb;
    elsif operation = 'seal' then
        perform pg_advisory_xact_lock(1717421482, 1);
        select * into prior from resolty_gateway.requests where request_key = args->>'key';
        if not found then
            insert into resolty_gateway.request_controls (request_key, sealed_at) values (args->>'key', stamp)
            on conflict (request_key) do update set sealed_at = coalesce(resolty_gateway.request_controls.sealed_at, excluded.sealed_at);
            return '{"outcome":"sealed_no_admission"}'::jsonb;
        end if;
        if prior.data->>'state' = 'admitted' and prior.data->>'admission_version' = '1' then
            result := '{"billing_status":"rejected","currency":"USD","cost":null}'::jsonb;
            update resolty_gateway.requests set data = data || jsonb_build_object(
                'state', 'finished', 'execution_status', 'cancelled', 'failure_code', 'request_sealed',
                'billing', result, 'usage', result)
            where id = prior.id;
            return jsonb_build_object('outcome', 'sealed_before_dispatch', 'id', prior.id);
        end if;
        return jsonb_build_object('outcome', case when prior.data->>'failure_code' = 'request_sealed'
            then 'sealed_before_dispatch' else 'receipt_exists' end, 'id', prior.id);
    elsif operation = 'update' then
        -- Serialize spending transitions with admission, including reconciliation.
        perform pg_advisory_xact_lock(1717421482, 1);
        update resolty_gateway.requests set data = data || (args->'changes')
        where id = args->>'id' and data->>'state' = args->>'expected'
        returning data into result;
        if not found then
            select data into result from resolty_gateway.requests where id = args->>'id';
        end if;
        return coalesce(result, 'null'::jsonb);
    elsif operation = 'get' then
        select data into result from resolty_gateway.requests where id = args->>'id';
        return coalesce(result, 'null'::jsonb);
    elsif operation = 'get_by_key' then
        select jsonb_build_object('id', id, 'fingerprint', fingerprint) into result
        from resolty_gateway.requests where request_key = args->>'key';
        return coalesce(result, 'null'::jsonb);
    elsif operation = 'overview' then
        select jsonb_object_agg(provider, stats) into result
        from (
            select provider, jsonb_build_object(
                'spent', coalesce(sum(coalesce(data->'billing'->>'provider_cost', data->'billing'->>'cost')::numeric)
                    filter (where data->'billing'->>'billing_status' = 'actual'), 0)::text,
                'held', coalesce(sum((data->>'ceiling')::numeric)
                    filter (where coalesce(data->'billing'->>'billing_status', '') not in ('actual', 'rejected')), 0)::text,
                'requests', count(*)
            ) as stats
            from resolty_gateway.requests where created_at >= start_month group by provider
        ) snapshots;
        return coalesce(result, '{}'::jsonb);
    end if;
    raise exception 'Invalid gateway ledger operation';
end;
$$;

revoke all on schema resolty_gateway from public, anon, authenticated, service_role;
revoke all on function public.resolty_gateway_ledger(text, jsonb) from public, anon, authenticated;
grant execute on function public.resolty_gateway_ledger(text, jsonb) to service_role;

commit;
