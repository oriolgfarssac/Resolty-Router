-- Auto routing decisions for the Router's durable ledger. NOT APPLIED: apply with the normal migration workflow
-- after review. Until it exists the Router routes without the LLM classifier, and fallbacks stay on one processor.
-- Stores only non-content routing metadata: labels, candidate ids, costs. No prompt text.
begin;

create table if not exists resolty_gateway.route_decisions (
    request_key text primary key,
    fingerprint text not null,
    decision jsonb,
    started_at timestamptz not null default clock_timestamp(),
    classifier_reserved numeric not null default 0,
    classifier_cost numeric,
    reserved_at timestamptz,
    decided_at timestamptz
);
alter table resolty_gateway.route_decisions enable row level security;
revoke all on table resolty_gateway.route_decisions from public, anon, authenticated, service_role;
create index if not exists gateway_route_reserved on resolty_gateway.route_decisions (reserved_at) where reserved_at is not null;

create or replace function public.resolty_gateway_route(operation text, args jsonb)
returns jsonb
language plpgsql
security definer
set search_path = ''
as $$
declare
    route resolty_gateway.route_decisions%rowtype;
    stamp timestamptz := clock_timestamp();
    spent numeric;
    recent integer;
    control resolty_gateway.request_controls%rowtype;
begin
    if operation = 'begin' then
        insert into resolty_gateway.route_decisions (request_key, fingerprint)
        values (args->>'key', args->>'fingerprint') on conflict (request_key) do nothing;
        if found then return '{"outcome":"owner"}'::jsonb; end if;
        select * into route from resolty_gateway.route_decisions where request_key = args->>'key' for update;
        if route.fingerprint <> args->>'fingerprint' then return '{"outcome":"conflict"}'::jsonb; end if;
        if route.decision is not null then return jsonb_build_object('outcome', 'decided', 'decision', route.decision); end if;
        if route.started_at > stamp - make_interval(secs => (args->>'stale_seconds')::numeric) then
            return '{"outcome":"pending"}'::jsonb;
        end if;
        update resolty_gateway.route_decisions set started_at = stamp where request_key = route.request_key;
        return '{"outcome":"owner"}'::jsonb;
    elsif operation = 'reserve' then
        -- One lock serializes the daily cap and rate checks across every Router instance.
        perform pg_advisory_xact_lock(1717421482, 2);
        select count(*) into recent from resolty_gateway.route_decisions where reserved_at > stamp - interval '1 minute';
        if recent >= (args->>'rpm')::integer then return '{"outcome":"rate"}'::jsonb; end if;
        select coalesce(sum(coalesce(classifier_cost, classifier_reserved)), 0) into spent
        from resolty_gateway.route_decisions where reserved_at >= date_trunc('day', stamp, 'UTC');
        if spent + (args->>'ceiling')::numeric > (args->>'daily_cap')::numeric then return '{"outcome":"daily_cap"}'::jsonb; end if;
        update resolty_gateway.route_decisions set classifier_reserved = (args->>'ceiling')::numeric, reserved_at = stamp
        where request_key = args->>'key';
        return '{"outcome":"allowed"}'::jsonb;
    elsif operation = 'finish' then
        select * into route from resolty_gateway.route_decisions where request_key = args->>'key' for update;
        if not found or route.fingerprint <> args->>'fingerprint' then return '{"outcome":"conflict"}'::jsonb; end if;
        update resolty_gateway.route_decisions set
            decision = coalesce(decision, args->'decision'),
            decided_at = coalesce(decided_at, stamp),
            classifier_cost = case when args->>'cost' is not null then (args->>'cost')::numeric
                                   when reserved_at is not null then coalesce(classifier_cost, classifier_reserved)
                                   else classifier_cost end
        where request_key = route.request_key returning * into route;
        return jsonb_build_object('outcome', 'stored', 'decision', route.decision);
    elsif operation = 'get' then
        select * into route from resolty_gateway.route_decisions where request_key = args->>'key';
        return coalesce(route.decision, 'null'::jsonb);
    elsif operation = 'rebind' then
        -- The same lock as admission: a request key moves processor only before anything was admitted.
        perform pg_advisory_xact_lock(1717421482, 1);
        select * into control from resolty_gateway.request_controls where request_key = args->>'key';
        if control.sealed_at is not null then return '"sealed"'::jsonb; end if;
        if exists (select 1 from resolty_gateway.requests where request_key = args->>'key') then return '"conflict"'::jsonb; end if;
        select * into route from resolty_gateway.route_decisions where request_key = args->>'key';
        if route.decision is null or not exists (
            select 1 from jsonb_array_elements(route.decision->'candidates') candidate where candidate->>'provider' = args->>'provider'
        ) then
            return '"conflict"'::jsonb;
        end if;
        insert into resolty_gateway.request_controls (request_key, selected_provider) values (args->>'key', args->>'provider')
        on conflict (request_key) do update set selected_provider = excluded.selected_provider
        where resolty_gateway.request_controls.sealed_at is null;
        return '"selected"'::jsonb;
    end if;
    raise exception 'unknown routing ledger operation';
end;
$$;

revoke all on function public.resolty_gateway_route(text, jsonb) from public, anon, authenticated;
grant execute on function public.resolty_gateway_route(text, jsonb) to service_role;

commit;
