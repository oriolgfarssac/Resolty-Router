-- Run against an isolated database after applying sql/supabase_ledger.sql.
begin;

do $$
begin
    if has_table_privilege('authenticated', 'resolty_gateway.request_controls', 'select')
        or has_table_privilege('service_role', 'resolty_gateway.request_controls', 'insert')
        or has_function_privilege('anon', 'public.resolty_gateway_ledger(text,jsonb)', 'execute') then
        raise exception 'Unexpected direct grants on private request controls';
    end if;
end;
$$;

set local role service_role;

do $$
declare
    entry jsonb := '{"id":"gen-admission-test","key":"admission-test","fingerprint":"test","provider":"openai","admission_version":1,"ceiling":"0.02","upstream_dispatched":false,"execution_status":"accepted"}';
    result jsonb;
begin
    if public.resolty_gateway_ledger('select_processor', '{"key":"missing-admission","provider":"openai"}') <> '"selected"'::jsonb
        or public.resolty_gateway_ledger('select_processor', '{"key":"missing-admission","provider":"google"}') <> '"conflict"'::jsonb then
        raise exception 'A request must retain its selected processor';
    end if;
    for i in 1..2 loop
        if public.resolty_gateway_ledger('seal', '{"key":"missing-admission"}')->>'outcome' <> 'sealed_no_admission' then
            raise exception 'A missing request must be sealed idempotently';
        end if;
    end loop;
    if public.resolty_gateway_ledger('claim', jsonb_build_object('record', entry || '{"key":"missing-admission"}', 'rpm', 100))->>'outcome' <> 'sealed' then
        raise exception 'A late arrival executed after the App could safely release its hold';
    end if;
    result := public.resolty_gateway_ledger('claim', jsonb_build_object('record', entry, 'rpm', 100));
    if result->>'outcome' <> 'claimed'
        or public.resolty_gateway_ledger('seal', '{"key":"admission-test"}')->>'outcome' <> 'sealed_before_dispatch'
        or public.resolty_gateway_ledger('begin_dispatch', '{"id":"gen-admission-test"}') <> 'false'::jsonb then
        raise exception 'An admitted request must be cancellable before dispatch';
    end if;
    result := public.resolty_gateway_ledger('get', '{"id":"gen-admission-test"}');
    if result->'usage'->>'billing_status' <> 'rejected' or result->>'upstream_dispatched' <> 'false' then
        raise exception 'The sealed receipt must provide no-charge evidence';
    end if;

    entry := entry || '{"id":"gen-dispatch-test","key":"dispatch-test"}';
    result := public.resolty_gateway_ledger('claim', jsonb_build_object('record', entry, 'rpm', 100));
    if result->>'outcome' <> 'claimed'
        or public.resolty_gateway_ledger('begin_dispatch', '{"id":"gen-dispatch-test"}') <> 'true'::jsonb
        or public.resolty_gateway_ledger('begin_dispatch', '{"id":"gen-dispatch-test"}') <> 'false'::jsonb
        or public.resolty_gateway_ledger('seal', '{"key":"dispatch-test"}')->>'outcome' <> 'receipt_exists' then
        raise exception 'An upstream dispatch marker must be single-use and block a no-charge seal';
    end if;
    result := public.resolty_gateway_ledger('get_by_key', '{"key":"dispatch-test"}');
    if result <> '{"id":"gen-dispatch-test","fingerprint":"test"}'::jsonb then
        raise exception 'The existing key lookup contract changed';
    end if;
end;
$$;

rollback;
