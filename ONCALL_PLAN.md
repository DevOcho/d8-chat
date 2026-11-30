# On-Call Paging Plan

Status (2026-10-10): **Built, all four phases (backend).** Web pager is live; the
mobile *app* still has to implement Phase 4's client side against the API
documented in `MOBILE_WEBSOCKET_API_DOCS.md` §6. Not yet deployed to prod.

### Shipped: where things live

| Piece | Location |
|---|---|
| Models | `app/models.py`: `UserGroup`, `OnCallSchedule`, `OnCallScheduleMember`, `OnCallOverride`, `EscalationPolicy`, `EscalationLevel`, `Incident`, `IncidentPage`, `IncidentEvent` |
| Migrations | `0006_uptime_bot.py` (bot + channel), `0007_oncall.py` (tables + default rotation/policy), `0008_incident_open_unique.py` (one open incident per monitor) |
| Core logic | `app/services/oncall_service.py` (rotation math, escalation, ticker, Uptime Kuma handling) |
| Groups / SSO sync | `app/groups.py`, `app/sso.py` (`groups_claim`) |
| Webhook + mobile API | `app/blueprints/api_v1.py` (`/integrations/uptime-kuma`, `/oncall/*`) |
| Web endpoints | `app/blueprints/oncall.py` (ack, resolve, active pages, test page) |
| Admin UI | `app/blueprints/admin_oncall.py`, `templates/admin/oncall*.html` |
| Web pager | `static/js/pager.js`, overlay in `chat.html`, card `partials/incident_card.html` |
| Push | `push_service.send_page` / `send_page_cleared` |
| Tests | `tests/test_oncall.py` |

### Production setup checklist
1. Set `UPTIME_KUMA_WEBHOOK_KEY` (a random 32+ char secret) in the prod env, and
   `UPTIME_KUMA_CHANNEL` if it shouldn't be `devops-uptime`.
2. Run `auto migrate d8-chat` / `./smalls.py migrate` (0006, 0007 and 0008). The deploy pipeline's migrate Job does this.
3. In Authentik, create groups **`devops-lead`** (Robert), **`director`**
   (Emilio), and **`ceo`** (Kenny). The default `profile` scope mapping already
   sends `groups` in the ID token. Group membership syncs **at each SSO login**,
   so each person must log out and back in once after being added.
   To let someone manage on-call without making them a workspace admin, add
   them to **`oncall-admin`** (Authentik, or the Groups field in the admin
   user editor; rename with `ONCALL_ADMIN_GROUP`). They get Admin → On-Call
   and can acknowledge/resolve any incident, and nothing else in Admin.
4. Admin → On-Call → DevOps Primary: add the rotation members in order.
5. Everyone in the chain: profile → Notifications → **Test my pager**.
6. In Uptime Kuma, add a Webhook notification (URL, `application/json`,
   Additional Headers `{"Authorization": "Bearer <key>"}`) and apply it to the
   monitors. Keep Telegram on until the mobile app ships Phase 4.

## Goal

Uptime Kuma posts monitor events into **#devops-uptime**. A **DOWN** event opens an
incident and pages the on-call engineer with an aggressive, looping alarm. If nobody
acknowledges within 10 minutes it escalates: on-call engineer → team lead → director →
CEO. Anyone in the chain can acknowledge to stop the paging. An **UP** event for the
same monitor auto-resolves the incident.

Uptime Kuma keeps sending to Telegram in parallel until mobile paging (Phase 4) ships.

## Settled decisions

1. **Only Uptime Kuma DOWN events page.** Human messages in #devops-uptime never page,
   including `@channel` / `@here` (the app supports those two; there is no `@all`).
   Those keep their existing mention behavior (sound + desktop notification + badge).
   PENDING and MAINTENANCE heartbeats never page.
2. **Escalation is cumulative.** Every level that has been paged keeps ringing until
   someone acknowledges. Level 1 is expected to engage; reaching level 2+ means
   something is wrong.
3. **After the last level (CEO), keep ringing everyone paged so far** until someone
   acknowledges. Prod is down; nobody gets dropped.
4. **Weekly rotation**, handing off **Monday 08:00 Atlantic** (`America/Santo_Domingo`,
   UTC-4, no DST). Business hours and after hours page the same way. Vacations are
   handled with **overrides** (see "Rotation and vacations").
   **If nobody is on call**, the page starts at the **director**, then escalates to
   the CEO.
5. **Anyone in the escalation chain can acknowledge.** The chain is every rotation
   member plus every user named on a level. Acknowledging stops paging for everyone.
   Resolution: automatic on the monitor's UP event, or manual via a Resolve button.
6. **Admins manage swaps and time off** (no self-service overrides).
7. **No re-paging** of an incident that's acknowledged but never resolved (for now).
8. **Levels 2-4 target groups**, not hard-coded users: `devops-lead` (Robert),
   `director` (Emilio), `ceo` (Kenny). Groups come from the Authentik `groups`
   claim at SSO login; admins can also set local groups in the user editor.
   Workspace admins can always acknowledge, so an incident can't get stuck.

## Existing building blocks to reuse

| Need | Existing pattern |
|---|---|
| Inbound webhook as a bot user | `POST /api/v1/internal/notify` + `helpdesk-bot` (`app/blueprints/api_v1.py:1564`, migration `0003_helpdesk_channel.py`, `init_db.py:170`) |
| Push a frame to one user, cluster-wide | `chat_manager.send_to_user()` → Redis `user:{id}` |
| Client handling of JSON WS frames | `htmx:wsAfterMessage` handler in `app/static/js/chat.js:2114` (`sound`, `notification`, `presence_update`, …) |
| Interactive widget inside a message, live-updated | Polls: `Poll.message` FK, `message.html:116`, `message_poll_oob_update.html` |
| Audio allowed to play later | First-click audio priming in `chat.js:1457` |
| Backfill after reconnect (pub/sub is at-most-once) | `GET /chat/conversations/<id>/messages/since/<last_id>` (`chat.js:1630`) |
| Background thread per worker | Listener thread start in `app/__init__.py:842` |
| Mobile push | `push_service.send_to_user()` (FCM, iOS via APNs bridge) |
| Admin pages | `admin_bp` + `@admin_required`, nav in `app/templates/admin/layout.html` |
| Audit trail | `app/audit.py` → `AuditLog` |

Runtime constraint: prod runs **gunicorn with 4 gevent workers** (`Dockerfile.prod`),
possibly multiple replicas. Anything timer-based must be safe when every worker runs it.

---

## Phase 1: Uptime Kuma → #devops-uptime (no paging)

Ships on its own; useful immediately next to Telegram.

**Endpoint:** `POST /api/v1/integrations/uptime-kuma`
- Auth: `Authorization: Bearer <UPTIME_KUMA_WEBHOOK_KEY>` via Uptime Kuma's "Additional
  Headers", compared with `hmac.compare_digest`. Unset key → always 401 (same as helpdesk).
- Rate limit `120 per minute` by remote address. CSRF already exempt (api_v1 blueprint).
- Body is Uptime Kuma's native JSON webhook (Request Body = `application/json`):

  ```json
  {
    "heartbeat": {"monitorID": 12, "status": 0, "msg": "timeout of 48000ms exceeded",
                  "time": "2026-10-10 14:31:02.123", "important": true},
    "monitor":   {"id": 12, "name": "Acme site", "url": "https://acme.example", "type": "http"},
    "msg": "[Acme site] [🔴 Down] timeout of 48000ms exceeded"
  }
  ```

  `heartbeat.status`: 0 = DOWN, 1 = UP, 2 = PENDING, 3 = MAINTENANCE. The "Test"
  button in Uptime Kuma sends `heartbeat` and `monitor` as `null` with only `msg`.
  Post it as an info message so the integration can be verified end to end.
- Posts through `chat_service.handle_new_message()` + broadcast +
  `send_notifications_for_new_message()`, exactly like `internal_notify`.

**Message format** (markdown):
- `🔴 **DOWN**: Acme site (https://acme.example): timeout of 48000ms exceeded`
- `🟢 **UP**: Acme site`
- `🟡 **PENDING**` / `🔧 **MAINTENANCE**` posted as plain info

**Provisioning:** migration `0006_uptime_bot.py` + `init_db.py`:
- `uptime-bot` user (no password, workspace member)
- `#devops-uptime` channel + its `Conversation`; bot is a member
- Channel name configurable via `UPTIME_KUMA_CHANNEL` (default `devops-uptime`)

**Config:** `UPTIME_KUMA_WEBHOOK_KEY`, `UPTIME_KUMA_CHANNEL` in `config.py`,
`example.env`, and `.auto/deployment.yaml` (dev value); a real secret in prod.

**Uptime Kuma setup:** Settings → Notifications → Setup Notification → Type
**Webhook** → Post URL `https://<chat-host>/api/v1/integrations/uptime-kuma` →
Request Body `application/json` → Additional Headers
`{"Authorization": "Bearer <key>"}` → apply to the monitors.

**Tests:** auth (missing/wrong key), each status, test-notification payload, malformed
body, missing channel/bot.

---

## Phase 2: Schedules and escalation policy (admin)

### Models (migration `0007_oncall.py`)

| Model | Fields |
|---|---|
| `OnCallSchedule` | `name`, `timezone` (e.g. `America/Chicago`), `handoff_weekday` (0=Mon), `handoff_time` (e.g. 09:00), `rotation_start` (a handoff instant the rotation is anchored to) |
| `OnCallScheduleMember` | `schedule`, `user`, `position` |
| `OnCallOverride` | `schedule`, `start_at`, `end_at`, `user` (**nullable** = time off with no cover), `reason`, `created_by` |
| `EscalationPolicy` | `name`, `channel` (#devops-uptime), `no_oncall_start_level` (default: the director's level) |
| `EscalationLevel` | `policy`, `level` (1..n), `delay_minutes` (after the previous level fired; L1 = 0), `target_schedule` (nullable FK), `target_user` (nullable FK); exactly one target set |

Default policy for #devops-uptime:

| Level | Target | Fires at |
|---|---|---|
| 1 | Schedule "DevOps primary" (current on-call) | +0 min |
| 2 | Team lead (user) | +10 min |
| 3 | Director (user) | +20 min |
| 4 | CEO (user) | +30 min |

New models go in `init_db.py` `ALL_MODELS` and the `tests/conftest.py` table list;
bump `smalls_version` in `config.ini`.

### Who is on call at time *t*

```
override = most recently created override with start_at <= t < end_at
if override exists: return override.user          # may be None (time off, no cover)
members = schedule members ordered by position (active users only)
if not members: return None
weeks = number of handoff boundaries between rotation_start and t   # computed in the schedule's timezone, so DST is handled
return members[weeks % len(members)]
```

Editing the roster re-anchors `rotation_start` to the current week's handoff and rotates
the list so **the person on call this week doesn't change mid-week**. The admin UI shows
a preview of the next weeks before saving.

### Rotation and vacations

The rotation never shifts. Overrides patch specific windows on top of it.

Example: rotation Alice → Bob → Carol (Carol is the team lead), Monday 09:00 handoff.

| Week of | Rotation says | Bob is on vacation Nov 9–16: options |
|---|---|---|
| Nov 2 | Alice | |
| Nov 9 | Bob | **A. Swap:** Carol takes Nov 9 and Bob takes Nov 16. Two overrides; everyone still does equal turns. **B. Cover:** Alice covers Nov 9. One override; Alice does an extra week. **C. No cover:** override with nobody, so that week pages the director first, then the CEO. |
| Nov 16 | Carol | (swap: Bob) |
| Nov 23 | Alice | |

UI helpers: **"Swap weeks with…"** (creates both overrides) and **"Time off"** (pick a
cover or leave nobody). Partial-week overrides work too (e.g. one evening).

### Admin UI (`/admin/oncall`)
- Schedule: roster order (drag or up/down), timezone, handoff day/time, overrides list,
  **"On call now"** and a **next 8 weeks** preview with overrides applied.
- Escalation policy: levels, targets, delays, no-on-call start level.
- New "On-Call" entry in `admin/layout.html`. All changes go through `audit()`.

Small extra: an "On call" badge next to the current on-call engineer's name in the
sidebar/profile.

---

## Phase 3: Incidents, escalation engine, web pager

### Models (migration `0008_incidents.py`)

| Model | Fields |
|---|---|
| `Incident` | `policy`, `dedupe_key` (`uptime-kuma:<monitor_id>`), `title`, `source_url`, `state` (`triggered` / `acknowledged` / `resolved`), `current_level`, `next_escalation_at`, `last_page_sent_at`, `acknowledged_by`, `acknowledged_at`, `resolved_by` (null = auto), `resolved_at`, `message` (FK to the DOWN message) |
| `IncidentPage` | `incident`, `user`, `level`, `paged_at`: who is being rung. Drives "my active pages". |
| `IncidentEvent` | `incident`, `kind` (`triggered`, `paged`, `escalated`, `acknowledged`, `resolved`, `repeat_down`), `user`, `details`: the timeline |

### Webhook behavior (extends Phase 1)
- **DOWN:** if an open incident (triggered or acknowledged) has the same `dedupe_key`,
  record `repeat_down` and don't page again (covers Uptime Kuma's "resend every N
  checks"). Otherwise create the incident, attach it to the DOWN message, and fire level 1.
- **UP:** resolve the open incident for that monitor, clear everyone's alarm, update the
  card, and post `🟢 UP: Acme site (down 6m, acknowledged by Bob)`.
- **PENDING / MAINTENANCE:** message only.

### Escalation rules

```
fire_level(incident, n):
    targets = users resolved for level n            # schedule → on-call now; user → that user if active
    if level n targets a schedule and targets is empty:
        jump to policy.no_oncall_start_level         # nobody on call → director, then CEO
    new = targets − users already paged on this incident
    if new is empty and n is not the last level:
        fire_level(incident, n + 1) right away      # e.g. team lead is on call this week, so L2 adds nobody
    create IncidentPage rows for `new`, send them the page
    next_escalation_at = now + level[n+1].delay_minutes, or null at the last level
```

Everyone with an `IncidentPage` row keeps ringing until the incident leaves `triggered`.

When the team lead is the on-call engineer, level 2 adds nobody, so the director is
paged at +10 minutes instead of +20. Change this if the team lead should still get the
second 10 minutes.

### Engine (multi-worker safe)
- An `oncall_ticker` thread per worker, started beside the listener in `create_app()`,
  ticks every ~15s inside an app context (same DB cleanup as `background.py`).
- Escalation is a compare-and-set, so exactly one worker wins each step:
  `UPDATE incident SET current_level = n+1 … WHERE id = ? AND state = 'triggered'
   AND current_level = n AND next_escalation_at <= now`. Only the winner calls `fire_level`.
- **Re-send:** about every 60s (also compare-and-set on `last_page_sent_at`) re-send the
  page frame to everyone paged. Pub/sub can drop frames; this makes delivery self-healing.
- State lives in the DB, so a worker restart or deploy loses nothing.
- Core logic is a pure function `run_escalations(now)` so tests can pass in a time.

### Acknowledge / resolve
- `POST /oncall/incidents/<id>/ack`: allowed for anyone in the chain (all rotation
  members + level users). `triggered → acknowledged`, sends `page_cleared` to everyone
  paged, updates the card in the channel through an out-of-band swap, posts
  `✅ Acknowledged by Bob`.
- `POST /oncall/incidents/<id>/resolve`: same permission; manual resolve.
- `GET /oncall/pages/active`: the caller's incidents still `triggered`. Called on page
  load and after every WebSocket reconnect so a missed frame can't silence a page.

### Web pager (client)
- New JSON frames: `{"type": "page", "incident": {...}}` and
  `{"type": "page_cleared", "incident_id": N}`, handled next to `sound` and
  `notification` in `chat.js`.
- **PagerManager:**
  - Full-screen red modal listing the active incidents, each with **Acknowledge** and
    a link to the message.
  - A loud two-tone siren built with the Web Audio API that loops until cleared. No
    audio file to license, and it ignores the user's notification-sound preference.
  - Flashing tab title and favicon.
  - Desktop `Notification` with `requireInteraction: true`.
  - **Acknowledge silences this device first**, before the request. If it fails (lost
    connection, server error) the page stays up, silenced here only. The server never
    heard, so escalation carries on, and its next re-send (~60s, only once back online)
    rings again. Added 2026-11-15 after a page couldn't be stopped when the wifi dropped.
  - **The mobile app stays silent until the page ends**, including from the
    notification's Acknowledge button. FCM delivers re-sends even when the phone can't
    reach the server, so on 2026-11-26 (VPN down) the phone rang every minute after an
    Acknowledge that never got through. The tap isn't queued; Acknowledge stays on screen.
- Pages ignore presence (busy/away) and `exclude_channel`. Viewing #devops-uptime
  doesn't silence a page.
- Incident card in the DOWN message (rendered like polls in `message.html`): state
  pill, who's been paged, Acknowledge/Resolve buttons, live-updated.
- **"Test my pager"** in the user menu (and "Send test page to…" for admins): sends a
  `page` frame with `test: true` to verify the siren and notifications on that machine.
  No incident row is created.
- A small banner when audio isn't unlocked yet ("Click anywhere to enable on-call
  alerts") for on-call users.

### Known web limitation
A web page can only ring someone whose d8-chat tab is open with the computer awake.
Escalation covers that, but the phone is the real pager, so Telegram stays on until
Phase 4.

### Tests
Schedule resolution (rotation, overrides, no cover, DST week, roster re-anchor),
`fire_level` (cumulative, skip duplicate level, no-on-call jump), ticker compare-and-set
(two simulated workers, one escalation), dedupe of repeat DOWNs, UP auto-resolve,
acknowledgement permissions, and active pages after reconnect.

---

## Phase 4: Mobile

- API (Bearer token): `GET /api/v1/oncall/incidents/active`,
  `POST /api/v1/oncall/incidents/<id>/ack`, `POST /api/v1/oncall/incidents/<id>/resolve`,
  `GET /api/v1/oncall/schedule` (who's on call, my upcoming weeks).
- WebSocket: `page` / `page_cleared` events in `api_data`.
- FCM: pages go out as **high priority** with incident data and **skip** the
  `PUSH_ACTIVE_MAX_AGE` "active on web" check. Re-send on the same ~60s cadence
  until acknowledged.
- Android: a dedicated high-importance notification channel with an alarm sound; consider a
  full-screen intent.
- iOS: playing through silent / Do Not Disturb needs Apple's **Critical Alerts**
  entitlement. Apple reviews it manually and it takes weeks, so **apply early**.
- Document in `MOBILE_WEBSOCKET_API_DOCS.md`. Then turn off Telegram.

---

## Website leads (D8), 2026-11-12

Kenny: "Outage-style paging, all SDRs first, escalate to me. The ka-ching sound
needs to play more than once, like every 5 seconds for the first 60 and then
every 10 seconds after that, until they click the acknowledge like our outage
stuff works now. Then if they haven't done that after ~15 minutes it escalates
to me."

- **Trigger.** D8 (new-d8 `marketing/lead_alerts.py`) already posts every
  website form fill it takes in to `#website-leads` through
  `POST /api/v1/internal/notify`. It now adds a `page`:
  `{"key": "d8-lead:<website lead id>", "title", "details", "url"}`. The
  message is posted as `d8-bot` ("D8") and, when the channel has an active
  policy, opens an incident (`source` `d8`, dedupe key `d8:<key>`) through the
  same `trigger_incident` an Uptime Kuma DOWN uses. A repeat key while that
  incident is open is posted but pages nobody new. No policy, or paging
  switched off: posted only.
- **Policy "Website leads"** (migration `0012`, `init_db.py`): level 1 group
  `sdr` at once, level 2 group `ceo` 15 minutes later, no schedule. Escalation,
  cumulative ringing, the minute re-send, acknowledge permissions and the
  admin fallback are the outage engine's, unchanged. With nobody in `sdr`,
  level 1 adds nobody and the CEO is paged at once. Admins change levels and
  delays in Admin → On-Call.
- **Alarm per policy.** `EscalationPolicy.alarm`: `siren` (every existing
  policy) or `ka-ching`, chosen in the policy's settings and sent on every
  incident (`alarm`). The ka-ching is original and synthesized like the siren
  (a filtered-noise "ka", then a bell of inharmonic partials), not a recording
  and not anyone's game sound. It plays at 0, 5, ... 60 s, then every 10 s,
  scheduled up to 3 minutes ahead on the audio clock so a background tab
  whose timers are throttled to once a minute still rings on time. A new lead
  starts the fast minute again. Outage and lead pages together play both.
  (Since 2026-11-24 it is a recording, every 6 seconds with no slow-down: see
  "Accept and Reject" below.)
- **The lead's page in D8** is `source_url`; the pager shows "Open the lead in
  D8" for it. Follow-up posts (escalated, acknowledged) come from the bot
  that opened the incident, so a lead's thread is D8's. A lead card has no
  Resolve button: acknowledging is the end of it.
- **Test my pager** rings once per alarm the user can be paged with, so an SDR
  hears the ka-ching.
- **Phones** get the page push as for an outage, with `alarm` in its data and
  a "💰" title. The mobile app plays its pager sound for both until it adds a
  ka-ching (see `MOBILE_WEBSOCKET_API_DOCS.md` §6).

Production setup:
1. Run migration `0012` (the deploy's migrate Job does).
2. In Authentik, create group **`sdr`** with every SDR (Kenny is already in
   **`ceo`**). Membership syncs at each SSO login.
3. Add the SDRs (and anyone who should see leads) to `#website-leads`. Paging
   doesn't need channel membership; reading the post does.
4. Everyone in the chain: profile → Notifications → **Test my pager**.
5. D8 needs `HELPDESK_CHAT_INTERNAL_URL` / `_KEY` (the same
   `INTERNAL_NOTIFY_KEY` as here) and `WEBSITE_LEADS_CHAT_CHANNEL` matching
   `WEBSITE_LEADS_CHANNEL` (both default to `website-leads`).

## Interview day (the website), 2026-11-13

Kenny: "the intern (or any tech candidate) finishes the test, we want the
graders to be notified ... 'hey! Please grade this technical interview:
[link]', and they grade it and then when both graders are done, they
immediately take the candidate to a conference room and review the work. Then
they tell the HR Recruiter if the next round should start ... this is
synchronized in person stuff that needs alerts." On the alert: ring until
acknowledged, escalating to the engineering manager, but "more subtle than the
devops one", with a sound "more like an alarm clock and less like a siren".

- **Who sends it.** The interview platform never calls out (its network
  policy keeps it offline), and the website already polls its events, so the
  website relays each step of the day to `#interview-day` through
  `POST /api/v1/internal/notify`, as D8 does for leads (posted as `d8-bot`,
  `source` `d8`, the same dedupe). The steps and their wording are the
  website's: a finished exercise pages its two graders, both passing pages
  them to take the candidate to the interview, a split pages the
  tie-breakers, and a result pages the HR person who booked the visit.
- **`page.to`: who to page.** A list of 1 to 10 emails. D8-Chat matches them
  to active users (case does not matter) and pages exactly them as the
  incident's first level, in place of the policy's own; the policy's later
  levels escalate as usual. The answer adds `unmatched`, the emails that
  matched nobody. A request whose `to` matches nobody pages the policy's first
  level instead, so a step is never silently dropped. One page per person
  (the website keys them `...:<email>`), so each acknowledges their own.
  Anyone paged may acknowledge (`user_in_chain` already counts every paged
  user). Without `to`, a page request works as before.
- **Policy "Interview day"** (migration `0013`, `init_db.py`), on a
  **private** channel because its posts name candidates: level 1 group `hr`
  (only reached when `to` names nobody known), level 2 group
  `engineering-manager` 10 minutes later.
- **The chime** (`alarm` `chime`): two soft pairs of sine beeps at 988 Hz,
  quieter than the ka-ching, at 0, 10, ... 60 s, then every 20 s, scheduled on
  the audio clock like the ka-ching (one scheduler serves both). When only
  chimes ring, the pager is a **banner in the corner** ("You're needed"), not
  the red full-screen takeover, and it doesn't pulse; an outage or a lead
  ringing at the same time brings the full screen back. Its link reads
  "Open".
- **Phones** get one ordinary notification per page (`send_to_user`, data
  `type` `page_notice`, opening the channel), not the pager push, and not again
  with each minute's re-send. The pager push is for the siren and the
  ka-ching (`PAGER_PUSH_ALARMS`).
- **Test my pager** also chimes for anyone in a chime policy's channel, since
  a page request can name them there without any level reaching them.

Production setup:
1. Run migration `0013` (the deploy's migrate Job does).
2. In Authentik, create groups **`hr`** and **`engineering-manager`**.
3. Add HR, the graders, the engineering managers and the director to the
   private `#interview-day`. The graders' D8-Chat emails must be the ones the
   interview platform knows them by.
4. Everyone on it: profile, Notifications, **Test my pager**.
5. The website needs this D8-Chat's notify URL and `INTERNAL_NOTIFY_KEY`, and
   its channel setting matching `INTERVIEW_DAY_CHANNEL` (default
   `interview-day`). The production website runs on its own droplet: check it
   can reach `/api/v1/internal/notify`.

## Directed pages: D8's "accept the lead" rotation, 2026-11-23

D8 is taking website-lead routing over: it pages ONE SDR, gives them 5 minutes
to accept the lead in D8, then stops that page and pages the next SDR, and
finally the CEO. D8 drives the escalation, so D8-Chat must only ring whoever
each request names, and let D8 stop a page.

- **`page.escalate`** (on `POST /api/v1/internal/notify`, optional, default
  `true`, which is everything above). `false` needs `to` (400 without it, or
  when `escalate` isn't a boolean; `null` counts as absent). Only the people
  `to` names are paged, and nothing more ever: no level of the channel's
  policy fires for that incident (it never gets a `next_escalation_at`, so the
  ticker never escalates it), and there is no "page the admins when nobody
  was paged" fallback. The page still repeats every minute until it stops,
  and `key` dedupes while it is open, as for any page. The timeline's
  `triggered` row says "no escalation (D8 escalates)".
- **Which channels page.** With `escalate: false` the named people are paged
  whether or not the channel has a policy: D8 decides who rings, the policy
  only picks the alarm (`#website-leads`' "Website leads" policy plays the
  ka-ching; a channel with no policy plays the default siren, and a policy
  with no levels is enough to choose one). Two cases page nobody and only
  post, answering `incident_id: null`: the policy's **Paging enabled** is
  switched off (the admins' kill switch keeps meaning "nobody is paged"), and
  `to` matches no active user (`unmatched` lists the emails; there is nobody
  to ring and no escalation to fall back on, so D8 should move on to its next
  person straight away).
- **`POST /api/v1/internal/page/resolve`**: D8 stops a page. Same
  `X-Internal-Key` secret and rate limit (120 per minute per IP) as notify.
  Body `{"key": "<the page key>", "reason": "accepted" | "expired" |
  "rejected" | "cancelled", "by": "<email>"?}`; `key` is the `page.key` D8
  sent (the same dedupe, `d8:<key>`). It resolves the open incident for that
  key like any resolve: `page_cleared` to everyone paged on every socket and
  the cleared push to their phones (`✅ <title>: Expired in D8`), and the card
  updates live, reading "Accepted in D8 by Sam", "Expired in D8" and so on in
  place of "Resolved automatically". The timeline's `resolved` row records
  `reason` and `by`; `by` is also `resolved_by` when it is an active user's
  email (case does not matter), and an unknown email is only recorded. Nothing
  is posted in the channel. Answers `200 {"resolved": true}`, or
  `200 {"resolved": false}` when no incident for the key is open (already
  resolved, never paged, or paged nobody), so retries are harmless; 400 for a
  bad key, reason or `by`; 401 without the secret. It resolves acknowledged
  incidents too, and works for escalating pages (`cancelled` stops the
  "Website leads" escalation before the CEO is paged).
- **One key for the whole rotation works.** Once D8 resolves a page, the
  same `key` opens a new incident on the next notify, so D8 can page SDR 1,
  resolve `expired`, page SDR 2 with the same key, and so on. A distinct key
  per step works too.
- **Acknowledge is not accept.** The pager's Acknowledge button only silences
  that person's pager (and posts "Acknowledged" in the channel); it does not
  tell D8. The SDR accepts in D8 (`page.url` is the pager's "Open the lead in
  D8" link), and D8 resolves the page then; an acknowledged page D8 never
  hears about runs out like any other and D8 resolves it `expired`. (Since
  2026-11-24, with `D8_LEAD_RESPONSE_URL` set, a lead page has Accept and
  Reject instead: see the next section.)

## Accept and Reject: answering D8's lead offers in D8-Chat, 2026-11-24

**Background.** D8 offers each website lead to one SDR at a time and pages
that person here (a directed page, previous section). Until now the pager and
the channel's incident card offered only Acknowledge, which silences the
pager without telling D8; the lead is accepted on D8's own offer page. In
Kenny's walkthrough he pressed Acknowledge, the offer ran out, and the lead
moved on to the next person. Kenny approved this change on 2026-11-24.

A **lead page** is an incident with `source` `d8` and the `ka-ching` alarm
(`oncall_service.is_lead_page`). A **lead offer** is a lead page D8 sent with
`"offer": true` in the page request (`oncall_service.is_lead_offer`): D8
offered the lead to the person paged. D8 sends it on every offer page, and
never on its two other lead pages: "wrote in again" to the SDR who has the
lead (key `d8-lead:<id>`) and a failed website intake to the CEO
(`d8-lead-failed:<id>`). Outages and the interview day's chime pages (also
`source` `d8`) are unchanged.

- **`page.offer`** on `POST /api/v1/internal/notify`: optional, a boolean
  (anything else is a 400; `null` counts as absent; absent means false). It
  is kept on the incident (`Incident.offer`, migration `0015`). Keys the page
  request doesn't know are ignored, as before.
- **Accept and Reject replace Acknowledge** on a lead offer, on the ringing
  screen, on the incident card and in the desktop notification's wording,
  when `D8_LEAD_RESPONSE_URL` is set (the incident's `lead_response` is
  true). Accept is one tap. Reject asks "Reject this lead? It goes to the
  next person." in the app's confirm dialog (raised above the pager while it
  rings). Pressing either stops the sound on that screen at once. Every other
  lead page, and every lead page without the setting, keeps Acknowledge and
  the "Open the lead in D8" link; the accept and reject routes answer 400 for
  them without calling D8.
- **Only someone the page was sent to** (an `IncidentPage` row) may answer:
  not the other SDRs, and not admins (who can still acknowledge anything).
- **D8-Chat's server sends the answer to D8**
  (`POST /oncall/incidents/<id>/accept|reject` calls
  `app/services/lead_response.py`): `POST {D8_LEAD_RESPONSE_URL}` with
  `X-Internal-Key: <INTERNAL_NOTIFY_KEY>` and
  `{"key": "<the page key D8 sent>", "email": "<the person's email>",
  "action": "accept" | "reject"}`, allowing D8 5 seconds. What D8 answers,
  and what happens:
  - `200 {"ok": true, "status": "accepted" | "rejected", "lead_url"}`:
    D8-Chat resolves that incident itself (reason `accepted` or `rejected`,
    `by` the person), so the page stops on every screen at once and the card
    reads "Accepted in D8 by Sam". D8 also calls `page/resolve`; whichever
    arrives second finds nothing open. A toast says how it went; after Accept
    it stays up with an "Open the lead in D8" link to `lead_url`.
  - `403 not_yours`, `404 unknown_offer` or `409 offer_closed` (as
    `{"error": <code>}`; a 404 without the code is a wrong URL, not this):
    there is nothing left for this person to answer, so D8-Chat acknowledges
    the incident without posting in the channel, the page stops, and the
    toast says why (D8's `message` for a 409, when it sends one).
  - Anything else (a 401 for a wrong key, a 5xx, no answer in 5 seconds, no
    connection, an answer it can't read): D8 never took the answer, so the
    page rings again with the reason and the person can try again.
  - The answer to a page that is already resolved is not sent.
- **Green, not red.** A lead's ringing screen is green (Bootstrap's success
  colour) with a slower pulse and the heading "Someone wants to talk to us";
  the card's Paging badge and border are green. An outage ringing at the same
  time makes the screen red. For a lead offer the desktop notification's
  fallback text says "Open D8-Chat to accept or reject".
- **A recorded ka-ching.** `app/static/audio/ka-ching.mp3` (credit in
  `app/static/audio/README.md`) is fetched and decoded into Web Audio, so it
  is scheduled on the audio clock like the synthesized sound; the synthesized
  ka-ching stays as the fallback when the file can't load or decode. It plays
  every 6 seconds until the lead is answered or the page stops, without the
  old slow-down after the first minute. The siren and the chime keep their
  schedules.
- **Not changed.** The mobile app still acknowledges (and its push body still
  says "acknowledge").
- **Local development.** `.auto/deployment.yaml` sets
  `D8_LEAD_RESPONSE_URL=http://new-d8/api/d8-chat/lead-offers/respond` (the
  new-d8 service in the cluster); `example.env` documents it.

## Open questions
None blocking. Possible follow-ups: self-service swaps, re-paging stale
acknowledged incidents, a Telegram/SMS fallback channel, and a pager on admin pages
(today it only rings on the chat page).
