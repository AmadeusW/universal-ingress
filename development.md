# Development

## Try it locally

Install dependencies with `npm ci`. Create `.dev.vars` in the repo with two distinct local test tokens.

```dotenv
PEBBLE_SECRET=local-pebble-test
READ_TOKEN=local-read-test
```

Set up the local database and start the Worker.

```sh
npm run db:migrate:local
npm run dev
```

In another terminal, send a sample transcription and check that the response from `/pull` contains `hello`.

```sh
curl --fail http://localhost:8787/hooks/pebble \
  -H 'Authorization: Bearer local-pebble-test' \
  -F transcription=hello
curl --fail 'http://localhost:8787/pull?after=0' \
  -H 'Authorization: Bearer local-read-test'
```

## Deploy

Sign in to Cloudflare and create a D1 database for your deployment.

```sh
npm ci
npx wrangler login
npx wrangler d1 create universal-ingress-db
```

Replace the `database_id` in `wrangler.toml` with the ID Wrangler prints. Set `PEBBLE_SECRET` and `READ_TOKEN` to distinct private values. If you use Twilio, also set its auth token and the public origin of your Worker as `PUBLIC_BASE_URL`, with no trailing slash.

```sh
npx wrangler secret put PEBBLE_SECRET
npx wrangler secret put READ_TOKEN
npm run db:migrate:remote
npm run deploy
```

- In the Index app, set the webhook URL to your Worker's public URL plus `/hooks/pebble` and add the custom header `Authorization: Bearer <PEBBLE_SECRET>`.
- For Twilio, run `npx wrangler secret put TWILIO_AUTH_TOKEN` and `npx wrangler secret put PUBLIC_BASE_URL`, then configure the phone number's incoming-message webhook to send POST requests to your Worker's public URL plus `/hooks/twilio`.

## Write events to Obsidian

Install `uv` to run the watcher with Python 3.12 or later and its dependencies. Add `VAULT_ROOT="$HOME/Documents/My Vault"` to your shell environment, or add `VAULT_ROOT="~/Documents/My Vault"` to the repo’s `.dev.vars`. The environment takes precedence.

Create `Setup/universal-ingress.json` inside the vault with your Worker's endpoints. Use `wss://` for a deployed Worker. It carries WebSocket traffic over TLS, like `https://` does for HTTP. For the local Worker, use `http://localhost:8787/pull` and `ws://localhost:8787/watch`.

```json
{
  "endpoint": "https://your-worker.example.com/pull",
  "watch_endpoint": "wss://your-worker.example.com/watch",
  "last_seq": 0,
  "invoke_hermes": false
}
```

Set `UNIVERSAL_INGRESS_READ_TOKEN` in your environment to the Worker's `READ_TOKEN`, then run `uv run --script watch.py`. The watcher writes to `Daily/` and saves its progress in `last_seq`. Add `--once` to fetch one page and exit. The example disables the built-in Hermes invocation, which otherwise attempts to run on each new event and can act on its contents.

## WebSocket clients

Instead of polling, a watcher can hold a websocket open (same `READ_TOKEN`):
```
GET /watch?after=<last_seq>   Authorization: Bearer <READ_TOKEN>   Upgrade: websocket
```
It first receives the backlog after `after`, then new events as they arrive, each as `{"events": [...]}`
(same shape as `/pull`). Delivery is at-least-once, so the watcher keeps its own `last_seq` and dedupes by `seq`.
Send the text `ping` every ~30s and expect `pong`; on disconnect, reconnect with the latest `last_seq`.

## Everyday
- Run `npm run types` after changing Worker bindings, then run `npm run typecheck`. The first command generates the Cloudflare type declarations and the second checks that the TypeScript code uses them correctly. Run both on a fresh checkout if you want to check code changes.
- `npx wrangler tail`: live logs from the deployed Worker
- Durable Object class changes (add/rename/delete) need a new `[[migrations]]` entry in `wrangler.toml` with a new `tag`; `npm run deploy` applies it
- Schema change: add `migrations/000N_name.sql`, then run both migrate scripts `npm run db:migrate:local && npm run db:migrate:remote`

## Secrets
Set with `npx wrangler secret put <NAME>` (locally, in `.dev.vars`):
- `TWILIO_AUTH_TOKEN`: your Twilio auth token
- `PEBBLE_SECRET`: bearer token the Index app sends to `/hooks/pebble`
- `READ_TOKEN`: bearer token for the local watcher (`/pull` and `/watch`). Keep it separate from the ingest secrets so a leaked webhook secret can't read your notes.
- `PUBLIC_BASE_URL`: the public origin, for example `https://ingest.example.com`. The Worker appends the request path and query string to reconstruct the full URL Twilio signed.

## Caveats
- Cursor, not acks. The watcher stores the last `seq` it wrote and asks for `after=<seq>`. A crash mid-write replays from the last cursor, so vault writes should be idempotent (`watch.py` names attachments with the source and external ID).
- Delivery is at-least-once. Watchers must skip any `seq` they have already handled.
- Draining. `/pull` returns at most 500 events (100 by default) per call. `watch.py --once` makes a single call, so a backlog larger than 100 takes several runs. `/watch` drains everything on connect.
- Twilio URL must match exactly. Signature verification uses the URL as configured in the Twilio console, including any query string. If it fails in testing, check this first.
- Raw payloads. Twilio bodies are stored as the form-encoded string Twilio sent. The watcher currently writes that form-encoded string into the daily note. Pebble audio is dropped; only the text fields are stored.
- Verify against current docs. D1 and Durable Object APIs change quickly. Check binding syntax and types against the Cloudflare docs before deploying.
