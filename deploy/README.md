# Production deployment

Two containers: the VTuber server (`app`) and Caddy, which gets a Let's Encrypt
certificate and proxies HTTPS and WebSocket traffic to it. HTTPS is not
optional: browsers only allow microphone and camera access on secure pages.

```
browser ──https/wss──▶ caddy :443 ──http──▶ app :12393 (not published)
Stripe / Twitch ──────▶ caddy :443 ─────────▶ /billing/webhook, /stream/...
```

## 1. Server prerequisites

- A Linux host with Docker Engine and the Compose plugin.
- A domain whose A/AAAA record points at the host.
- Ports 80 and 443 open (80 is needed for the certificate challenge and the HTTP→HTTPS redirect).

## 2. Get the code and the web frontend

The frontend is a git submodule. The image copies it in at build time, so it must be checked out first:

```sh
git clone <your fork> vtuber && cd vtuber
git submodule update --init --recursive
ls frontend/index.html   # must exist
```

## 3. Secrets: `.env`

```sh
cp .env.example .env
chmod 600 .env
```

Fill in at least `DOMAIN`, `ACME_EMAIL`, `ANTHROPIC_API_KEY`, `AZURE_TTS_KEY` and `AZURE_TTS_REGION`. For paid plans, also set:

- `MONETIZATION_ENABLED=true`
- `JWT_SECRET`, generated with `python -c "import secrets; print(secrets.token_urlsafe(48))"`
- `PUBLIC_BASE_URL=https://<DOMAIN>`
- the four `STRIPE_*` values
- `STREAM_*` and `TWITCH_*` if you stream

Secrets only ever live in `.env`. It is excluded from the Docker image (`.dockerignore`) and from git (`.gitignore`). `conf.yaml` refers to them as `${VAR}`.

## 4. Configuration: `deploy/conf/`

```sh
mkdir -p deploy/conf
cp deploy/conf.production.yaml deploy/conf/conf.yaml
```

`conf.production.yaml` is the default config with these changes:

- the server listens on `0.0.0.0` inside the container;
- the three modes are on;
- Claude is the LLM;
- Azure TTS replaces Edge TTS, which is not licensed for commercial use.

Edit `deploy/conf/conf.yaml` for your character. To use your own Live2D models, characters or backgrounds, put them in `deploy/conf/live2d-models/` (or `characters/`, `backgrounds/`). The container links them in at startup.

## 5. Start

From the repository root:

```sh
docker compose --env-file .env -f deploy/compose.yaml up -d --build
docker compose --env-file .env -f deploy/compose.yaml ps        # app should be "healthy"
docker compose --env-file .env -f deploy/compose.yaml logs -f caddy   # watch the certificate being issued
```

Open `https://<DOMAIN>`. The browser should show a padlock and ask for microphone permission.

## 6. Webhooks

| Service | URL to register | Secret in `.env` |
|---|---|---|
| Stripe | `https://<DOMAIN>/billing/webhook` | `STRIPE_WEBHOOK_SECRET` (`whsec_…`, shown after you add the endpoint) |
| Twitch EventSub | `https://<DOMAIN>/stream/twitch/eventsub` | `TWITCH_EVENTSUB_SECRET` (the `secret` you send when creating each subscription) |
| YouTube / Streamlabs relay | `https://<DOMAIN>/stream/webhook` | `STREAM_WEBHOOK_SECRET` |

**Stripe events to send:**

- `checkout.session.completed`
- `customer.subscription.created`
- `customer.subscription.updated`
- `customer.subscription.deleted`
- `customer.subscription.paused`
- `customer.subscription.resumed`

**Twitch subscription types handled:**

- `channel.follow` (version 2)
- `channel.cheer`
- `channel.subscribe`
- `channel.subscription.message`
- `channel.subscription.gift`
- `channel.raid`

**Relay endpoint.** YouTube and Streamlabs cannot call a webhook themselves, so a small relay (for example a Streamlabs Socket API client) has to forward their events. It signs each request like this:

```
X-Timestamp: <unix seconds>
X-Signature: sha256=<hex HMAC-SHA256(secret, "<timestamp>.<raw body>")>
```

and sends this JSON body. `kind` is one of `follow`, `bits`, `subscription`, `gift_sub`, `donation` (Super Chats and tips) or `raid`:

```json
{"id": "...", "platform": "youtube", "kind": "donation", "viewer": "...", "amount_usd": 5, "message": "..."}
```

## 7. Operations

- **Backups.** Copy the `app_data` volume, which holds accounts, subscriptions and usage. The `caddy_data` volume holds the certificates; losing it means re-issuing them, which is rate-limited.
  ```sh
  docker run --rm -v vtuber_app_data:/d -v "$PWD":/b alpine tar czf /b/app_data.tgz -C /d .
  ```
- **Updates.** `git pull && git submodule update`, then run the `up -d --build` command again.
- **Logs.** Login tokens are removed from both the Caddy and the app access logs.
- **Scale.** This stack runs as a single process. Rate limits are kept in memory and accounts are stored in SQLite, so do not run more than one `app` replica. Moving to Redis and Postgres is the next step if you need to scale out.
