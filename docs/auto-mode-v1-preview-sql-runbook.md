# Auto Mode v1: SQL runbook for the founder Preview

Preview and production share one Supabase project. Run these steps yourself in the Supabase SQL editor. Both files are additive: they don't change existing rows, balances, grants on existing columns, or manual chat.

Tested on 2026-12-17 on **real PostgreSQL 17.12** (UTF-8 cluster) after all 50 App migrations. Both files apply, and every SQL suite passes except `workspace_stripe_credits.sql`. That suite is stale since `20261213200000_credit_fee_deducted.sql`, not a database fault: see the end of this file.

## Before you start
```sql
-- Both must return a name: the Router ledger base and the latest App migration before Auto.
select to_regclass('resolty_gateway.ledger_events') is not null or to_regnamespace('resolty_gateway') is not null as router_ledger_schema;
select to_regclass('public.reply_timings') as reply_timings;
```
If either is null, apply the missing earlier migrations first.

## Step 1: Router ledger for Auto decisions
Run the full file **`resolty-router/sql/auto_routing.sql`** (one transaction, `begin` … `commit`).

It creates:
- `resolty_gateway.route_decisions`: RLS on, no grants, and no prompt text;
- `public.resolty_gateway_route(text, jsonb)`: security definer, executable by `service_role` only.

Verify:
```sql
select to_regclass('resolty_gateway.route_decisions') as route_decisions;
select has_function_privilege('service_role', 'public.resolty_gateway_route(text, jsonb)', 'execute') as service_role_can_route,
       has_function_privilege('authenticated', 'public.resolty_gateway_route(text, jsonb)', 'execute') as authenticated_can_route;
```
Expect a name, `true`, then `false`.

## Step 2: App Auto tables, settings and limit backstop
Run the full file **`resolty/supabase/migrations/20261220090000_auto_mode.sql`** (one transaction).

It creates:
- `auto_model_preferences`;
- `workspaces.auto_cost_ceiling_microueur`, nullable, default null, which means no limit;
- `auto_routing_decisions`;
- `set_auto_preferences` and `set_workspace_auto_ceiling`;
- the trigger `usage_events_auto_cost_ceiling`. It only checks rows with `selection_mode = 'auto'`, so manual replies are untouched.

Verify:
```sql
select to_regclass('public.auto_model_preferences') as preferences, to_regclass('public.auto_routing_decisions') as decisions;
select has_column_privilege('authenticated', 'public.workspaces', 'auto_cost_ceiling_microueur', 'select') as ceiling_readable;
select tgname, tgenabled from pg_trigger where tgname = 'usage_events_auto_cost_ceiling';
select count(*) filter (where auto_cost_ceiling_microueur is not null) as workspaces_with_limit from public.workspaces;
select relrowsecurity from pg_class where oid in ('public.auto_model_preferences'::regclass, 'public.auto_routing_decisions'::regclass);
```
Expect:
- two names;
- `true`;
- one trigger row with `O`;
- `0`, because no existing workspace gets a limit;
- RLS `true` twice.

## After both steps
1. Redeploy nothing. The Preview picks up the new tables on the next request.
2. On the Preview, as a founder: send one Auto message, then open `/internal/auto`. The decision is listed and the classifier is `cpu`, or `llm` only when unsure.

## Rollback (reverse order; nothing else depends on these objects)
App first:
```sql
begin;
drop trigger if exists usage_events_auto_cost_ceiling on public.usage_events;
drop function if exists public.enforce_auto_cost_ceiling();
drop function if exists public.set_auto_preferences(uuid, text[], text[]);
drop function if exists public.set_workspace_auto_ceiling(uuid, bigint);
drop table if exists public.auto_routing_decisions;
drop table if exists public.auto_model_preferences;
alter table public.workspaces drop column if exists auto_cost_ceiling_microueur;
commit;
```
Then the Router:
```sql
begin;
drop function if exists public.resolty_gateway_route(text, jsonb);
drop table if exists resolty_gateway.route_decisions;
commit;
```

What still works if rollback runs while the Preview is live:
- Manual chat is unaffected.
- Auto fails closed: "Auto settings couldn't be checked. Choose a model", returned as 503.
- The Router routes CPU-only without its ledger.
- The founder page asks for the migration.

## Note: `workspace_stripe_credits.sql` (stale test, not applied anywhere)
It fails identically on PGlite and on real PostgreSQL 17, at the first `checkout.session.completed` event, with `amount_mismatch`.

Cause:
- Since `20261213200000_credit_fee_deducted.sql`, a €100.00 payment at a 15% fee stores €85.00 credit plus €15.00 fee, so the Stripe subtotal must be 10,000 cents.
- The test still sends the old fee-on-top subtotal of 11,500.

The function is right and the test fixture needs updating. No migration or data change is involved.
