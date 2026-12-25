# Resolty's own free model

`qwen/qwen3.5-9b:free` is Qwen 3.5 9B (Q6_K) served by llama.cpp on Resolty's GPU server. The Router reaches
it through a Cloudflare Tunnel protected by Cloudflare Access (Service Auth). Members pay nothing. The Router
still records every request and settles it at exactly zero.

## Request path

```
App (Vercel) ── X-Resolty-Subject, budget 0 ──▶ Router (Vercel) ── CF-Access-Client-Id/Secret + Bearer key ──▶
  https://inference.resolty.com (Cloudflare Access) ──tunnel──▶ llama.cpp on the server
```

- The App never calls the server and never holds its credentials.
- Router → server calls: `GET /v1/models` (health; checks the model is loaded), `GET /props` (each slot's context and the
  slot count) and `POST /v1/chat/completions`. Allow these three paths through the tunnel.
- A request without the Access token is refused by Cloudflare with 403, before reaching the server.

## Environment variables (Router Vercel project only)

| Variable | Required | Meaning |
|---|---|---|
| `LOCAL_LLM_URL` | yes | `https://inference.resolty.com/v1` (the trailing `/v1` is optional) |
| `LOCAL_LLM_API_KEY` | yes | llama.cpp's `--api-key`, sent as `Authorization: Bearer …` |
| `LOCAL_LLM_ACCESS_CLIENT_ID` | yes in production | Cloudflare Access service token id (`CF-Access-Client-Id`) |
| `LOCAL_LLM_ACCESS_CLIENT_SECRET` | yes in production | Cloudflare Access service token secret (`CF-Access-Client-Secret`) |
| `LOCAL_LLM_MAX_CONCURRENT` | no (10) | Requests running on the server at once, across every Router instance. Match llama.cpp's `--parallel`. |
| `LOCAL_LLM_MAX_PER_USER` | no (1) | Requests one member may run at once |
| `LOCAL_LLM_QUEUE` | no (20) | Requests that may wait for a slot; beyond it the reply is "busy" (503 `local_capacity_full`) |
| `LOCAL_LLM_QUEUE_SECONDS` | no (20) | How long a request waits for a slot |
| `LOCAL_LLM_DAILY_REQUESTS_PER_USER` | no (none) | Optional daily request quota per member; 0 or unset means none |
| `LOCAL_LLM_DAILY_TOKENS_PER_USER` | no (none) | Optional daily token quota per member; 0 or unset means none |
| `LOCAL_LLM_MAX_OUTPUT_TOKENS` | no (a quarter of the window) | Tokens kept for each reply out of a slot's window (256 to 131072; at least 512 always stay for input). Unset, a reply gets a quarter of the window the server really has: 4,096 of a 16K slot, 1,024 of a 4K one. The catalog publishes it, so the App and Auto size the conversation to the rest. |
| `LOCAL_LLM_TIMEOUT_SECONDS` | no (150) | Deadline for one reply |
| `LOCAL_LLM_HEALTH_SECONDS` | no (15) | How long a health result is trusted |

- Without `LOCAL_LLM_URL` the model is listed as not configured and cannot be chosen.
- In production the Router refuses to start with a URL but no Access token.
- The id and secret must be set together, or not at all.

## Database

Apply `sql/local_capacity.sql` once to the ledger database (the self-hosted Supabase). It creates the slot leases
and daily usage tables and `public.resolty_gateway_local(...)`, which only `service_role` can call.

## llama.cpp

- Serve the model under the id `qwen3.5-9b`.
- Set `--parallel` equal to `LOCAL_LLM_MAX_CONCURRENT`.
- Set `--ctx-size` to 16384 × `--parallel`: llama.cpp divides the context across its slots, and each request
  gets one slot. The catalog's window is 16,384 tokens, so a reply can run to 4,096 tokens (about 3,000 words).
- On a 12 GB card, a q8 KV cache keeps four 16K slots below the memory of ten 4K slots in f16:
  `--parallel 4 --ctx-size 65536 -fa on --cache-type-k q8_0 --cache-type-v q8_0`, with `LOCAL_LLM_MAX_CONCURRENT=4`.
  Fewer slots means more requests wait in the queue at busy times (`LOCAL_LLM_QUEUE`, `LOCAL_LLM_QUEUE_SECONDS`).
- The Router reads `/props` on every health check. When a slot is smaller than the catalog's 16,384 tokens, Auto and the
  catalog use the real slot size and the Router logs `local_window_mismatch`; it also logs when there are fewer slots than
  `LOCAL_LLM_MAX_CONCURRENT`. `/internal/providers` shows both under `resolty.windows`.
- Thinking is turned off per request (`chat_template_kwargs.enable_thinking=false`).

## Logs

- The Router logs timings and token counts: queue, time to first token, tokens per second.
- It never logs prompts or replies.
- `/internal/providers` reports slots in use and requests waiting.
