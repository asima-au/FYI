# Release QA checklist

Run this against a staging deployment with Stripe in **test mode** before going live. `$D` stands for your domain.

## 1. Licensing (blockers for commercial use)

- [ ] **Live2D model.** Every model in use is one you own or are licensed to use commercially.
  - The bundled sample models (Mao, Shizuku) are covered by Live2D's Free Material License. Commercial use is allowed only for individuals and small businesses (latest annual sales under ¥10 million). Above that, they are for internal use only.
  - Record which license applies and keep the attribution.
- [ ] **Live2D Cubism SDK.** Check the Cubism SDK release license for the frontend. The same revenue threshold applies; above it, a publication license agreement is required.
- [ ] **TTS.** `tts_model` is `azure_tts` (or another provider whose terms allow commercial use). It is not `edge_tts`.
- [ ] **Voice.** If a cloned or custom voice is used, there is written consent from the voice owner.
- [ ] **LLM.** Usage complies with the provider's usage policy. The terms of service tell users they are talking to an AI.
- [ ] **Billing pages.** Terms of service, privacy policy and refund policy are linked on the checkout pages (Stripe requires this).

## 2. Deployment and HTTPS

- [ ] `docker compose ... ps`: `app` shows **healthy** and `caddy` is up.
- [ ] `curl -I http://$D` returns 308 to `https://`.
- [ ] `curl -sI https://$D` has a valid certificate and includes `Strict-Transport-Security` and `Permissions-Policy`.
- [ ] Port 12393 is **not** reachable from outside: `curl -m5 http://$D:12393` fails.
- [ ] In Chrome, Firefox and Safari (including iOS Safari), the page asks for microphone permission and voice chat works.
- [ ] Game mode screen share asks for permission, works, and stops when the tab closes.
- [ ] `docker compose restart app`: accounts and subscriptions survive, and certificates are not re-issued.

## 3. Secrets

- [ ] `.env` has permissions 600 and is not in git: `git ls-files .env` prints nothing.
- [ ] The image contains no secrets: `docker compose run --rm --entrypoint sh app -c 'ls -a /app; test ! -e /app/.env && echo OK'`.
- [ ] `docker compose config` shows that `caddy` receives only `DOMAIN` and `ACME_EMAIL`.
- [ ] `deploy/conf/conf.yaml` contains `${...}` placeholders, not literal keys.

## 4. Accounts and authentication

- [ ] Signing up with a short password (under 8 characters) is rejected. A valid signup returns a token.
- [ ] Logging in with the wrong password is rejected, with the same message as for an unknown email.
- [ ] Connecting to `wss://$D/client-ws` without a token, or with a forged or expired one, closes with code **4401**.
- [ ] Hitting `/auth/login` more than `HTTP_RATE_PER_MIN` times in a minute returns 429 with `Retry-After`.

## 5. Billing (Stripe test mode)

Setup: `stripe listen --forward-to https://$D/billing/webhook` (or use the dashboard endpoint).

- [ ] Checkout for Pro with card `4242 4242 4242 4242`: the user becomes `pro` within seconds and `/auth/me` shows it.
- [ ] The upgrade applies mid-session: cook mode is refused before payment and allowed after, without reconnecting.
- [ ] Card `4000 0000 0000 9995` (insufficient funds): the plan does not change.
- [ ] Upgrading from Pro to VIP in the customer portal: the tier becomes `vip`.
- [ ] Cancelling in the portal: the plan drops to `free` when the period ends (or immediately, if you cancel immediately).
- [ ] Re-sending the same event from the Stripe dashboard is ignored as a duplicate, with no double changes.
- [ ] A webhook with a bad signature returns 400: `curl -X POST https://$D/billing/webhook -d '{}'`.
- [ ] `stripe trigger customer.subscription.deleted` for an unknown customer is handled without a 500 error.

## 6. Plan limits

- [ ] Free: chat works. Game and cook modes are refused with an upgrade message, both from the UI and when the AI calls `switch_mode` itself.
- [ ] Free: after 10 minutes of voice in a day, voice input is refused with a clear message and text chat still works.
- [ ] Pro: the vision allowance (300 a day) is decremented per frame. Once it is used up, no frame is sent and `look_at_screen` explains why.
- [ ] Sending more than `WS_MESSAGES_PER_MIN` WebSocket messages in a minute gets "Slow down".
- [ ] Usage resets at UTC midnight.

## 7. Modes

- [ ] Chat ↔ game ↔ cook switching from the UI works, and the AI's persona changes with each mode.
- [ ] Cook: "set a 1 minute timer for pasta" makes the avatar announce it when the timer finishes. Listing and cancelling timers work.
- [ ] Cook: several timers at once, and closing the tab, leave no announcements and no errors in the logs.
- [ ] Game: the commentary reacts to scene changes and does not repeat itself on a static screen.

## 8. Stream events

- [ ] Twitch CLI:
  ```sh
  twitch event trigger cheer -F https://$D/stream/twitch/eventsub -s $TWITCH_EVENTSUB_SECRET
  ```
  The owner's avatar reacts. Repeat for `subscribe`, `gift`, `raid` and `follow`.
- [ ] Twitch CLI `twitch event verify-subscription cheer ...` passes the challenge.
- [ ] Re-sending the same message ID causes no second reaction.
- [ ] An event with a wrong secret or an old timestamp (over 10 minutes) is rejected.
- [ ] A big raid or donation is spoken before a pile of follows (priority queue).
- [ ] The relay endpoint accepts a correctly signed body and rejects a bad signature or an unknown `kind`.
- [ ] Events reach **only** the `STREAM_OWNER_EMAIL` session, and viewers never trigger them.

## 9. Logs and privacy

- [ ] After a login and WebSocket connection, `docker compose logs app caddy | grep -c "token=ey"` returns **0**. The app logs `token=REDACTED`, and the Caddy log omits it.
- [ ] Caddy logs contain no `Authorization` or `Cookie` headers.
- [ ] Chat history and the database are stored only in the named volumes.

## 10. Failure scenarios

- [ ] Stopping the app container makes Caddy return 502, and the healthcheck turns unhealthy. On restart, it recovers by itself.
- [ ] An invalid `ANTHROPIC_API_KEY` shows a user-facing error, the server does not crash, and the key is not echoed.
- [ ] If Stripe is unreachable, checkout returns a 502 with a readable message. Stripe retries the webhooks later, and they are applied then.
- [ ] A burst of 300 stream events: the queue drops the lowest-priority ones, and memory stays flat.
- [ ] A full disk on the `app_data` volume produces errors in the logs, and existing users can still sign in.
