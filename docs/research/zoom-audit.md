# Zoom integration audit — Atrium (`atrium-v2`)

**Date:** 2026-08-07
**Scope:** everything between a real Zoom call and Atrium's event bus — RTMS ingest, the Zoom
App panel, the panel WebSocket, webhook routing, and the Team Chat write path.
**Method:** every claim below is either (a) read out of the installed `rtms==1.1.0` source at
`.venv/lib/python3.12/site-packages/rtms/`, (b) executed against that package or against this
repo's aiohttp app, or (c) taken from current Zoom developer documentation with the URL cited.
Anything outside those three buckets is labelled **INFERENCE**.

> **Working-tree caveat.** Another session was editing this repo while the audit ran.
> `src/atrium/web/static/index.html` (md5 `5a090d628b047139488b47e0743e2e13`, mtime 04:21) and
> `styles.css` were rewritten and are uncommitted; `app.js`
> (md5 `ad6e0625ec0265f8ee51af2be1f58ee2`) is unchanged since 2026-07-25. Finding **A1** is a
> consequence of that in-flight rewrite and does **not** reproduce at `HEAD`. Everything else
> reproduces at `HEAD`.

---

## 0. Ground truth

### 0.1 `rtms` 1.1.0 Python SDK — actual API

Read from `rtms/__init__.py` (1922 lines) and `rtms/__init__.pyi`, and probed at runtime.

| Repo usage | Real signature | Verdict |
|---|---|---|
| `_rtms.Client(executor=self._executor)` (`rtms_ingest.py:191`) | `Client(executor: Optional[Executor] = None)` (`__init__.py:915`) | **matches.** The `except TypeError:` fallback at `rtms_ingest.py:192-193` is dead code. |
| `client.join(join_payload)` (`rtms_ingest.py:324`) | `join(meeting_uuid=None, webinar_uuid=None, session_id=None, engagement_id=None, rtms_stream_id=None, server_urls=None, signature=None, timeout=-1, ca=None, client=None, secret=None, poll_interval=10, **kwargs)` — **and** `if isinstance(meeting_uuid, dict): params = dict(meeting_uuid)` (`__init__.py:989-990`) | **matches.** Passing the raw inner webhook payload is the documented pattern (package README, `zoom/rtms-quickstart-py`). Requires `meeting_uuid`, `rtms_stream_id`, `server_urls`, else `ValueError` (`__init__.py:1043-1048`). |
| `client.leave()` | `leave() -> bool` | matches |
| `await _rtms.run_async()` (`rtms_ingest.py:365`) | `async run_async(poll_interval=0.01, stop_on_empty=False, executor=None)` (`__init__.py:1788`) | matches — but see **B2** |
| `_rtms.TranscriptParams()`; `tp.src_language = ENGLISH` | attrs `content_type/contentType`, `src_language/srcLanguage`, `enable_lid/enableLid`. Defaults measured: `content_type=5` (TEXT), `src_language=-1`, **`enable_lid=True`** | matches — but see **B1** |
| `_rtms.TranscriptLanguage.ENGLISH` | `= 9` | exists |
| `_rtms.DeskshareParams()`; `dp.codec=JPG`; `dp.fps=1` | attrs `content_type`, `codec`, `resolution`, `fps`, `data_opt`. Defaults measured: `content_type=3` (RAW_VIDEO), `codec=7` (H264), `resolution=2` (HD), `fps=30`, `data_opt=3` (VIDEO_SINGLE_ACTIVE_STREAM) | matches; the unset fields have sane non-zero defaults |
| `_rtms.VideoCodec.JPG` | `= 5` (also `H264=7`, `PNG=6`, `UNDEFINED=0`) | exists |
| `_rtms.USER_JOIN` / `USER_LEAVE` | `0` / `1` | exists |
| `@client.on_transcript_data` | `on_transcript_data(callback) -> None`, callback `(data: bytes, size: int, timestamp: int, metadata: Metadata)` | matches. Decorator use is the documented quickstart pattern; it returns `None`, so the decorated local name becomes `None` — registration still happens as a side effect. |
| `@client.on_deskshare_data` | same shape, returns `None` | matches |
| `@client.on_active_speaker_event` | `(timestamp:int, user_id:int, user_name:str) -> bool`; auto-subscribes `EVENT_ACTIVE_SPEAKER_CHANGE` | matches |
| `@client.on_user_update` | raw C binding, callback `(op:int, participant: Participant)`; `Participant` exposes **`.id`** and **`.name`** | signature matches, **field names do not** — see **B5** |
| `hasattr(client, "on_event_ex")` → `@client.on_event_ex` | **exists** (`__init__.py:1539`), returns `True`, callback `(event_data: str)` | exists, but see **A3** |
| `metadata.userName` / `metadata.userId` | `Metadata.userName: str`, `.userId: int`, `.startTs`, `.endTs`, `.aiInterpreter` | matches |

Signature generation (`__init__.py:238`): `HMAC-SHA256(secret, f"{client_id},{uuid},{rtms_stream_id}")`.
Atrium lets the SDK generate it by supplying `client`/`secret` in the join dict — correct.

### 0.2 RTMS webhooks — actual payload

Source: <https://developers.zoom.us/docs/api/rtms/events/>

```json
{ "event": "meeting.rtms_started", "event_ts": 1,
  "payload": { "meeting_uuid": "", "operator_id": "", "rtms_stream_id": "",
               "meeting_id": 1, "account_id": "", "is_original_host": true,
               "server_urls": "" } }

{ "event": "meeting.rtms_stopped", "event_ts": 1,
  "payload": { "meeting_uuid": "", "rtms_stream_id": "", "stop_reason": 1 } }

{ "event": "meeting.rtms_interrupted", "event_ts": 1,
  "payload": { "meeting_uuid": "", "rtms_stream_id": "" } }
```

- The payload is **flat** — no `payload.object` wrapper, and the top-level field is `event_ts`,
  not `event_timestamp`. `rtms_ingest.py:170-172` reads `payload["payload"]["meeting_uuid"]` and
  `["rtms_stream_id"]` — **correct**.
- `server_urls` is a **string** (comma-separated when there are several).
- `webinar.rtms_started` carries `webinar_uuid` / `webinar_id`, **not** `meeting_uuid`.
- Fourteen events in the family, including `meeting.rtms_interrupted`,
  `rtms.concurrency_limited`, `rtms.concurrency_near_limit`.
- RTMS went **GA 2025-06-25** (<https://developers.zoom.us/changelog/rtms/june-25-2025/>) and
  still requires **Zoom Developer Pack credits** on the account in 2026.
- A stream starts three ways (<https://developers.zoom.us/docs/rtms/meetings/getting-started/>):
  automatically on join; on demand via
  `PATCH /v2/live_meetings/{meetingId}/rtms_app/status` `{"action":"start"}`
  (scope `meeting:update:participant_rtms_app_status`); or from a Zoom App via `startRTMS()`.
  All three converge on the same `meeting.rtms_started` webhook.
- RTMS media scopes (<https://developers.zoom.us/docs/rtms/meetings/add-features/>):
  `meeting:read:meeting_audio`, `meeting:read:meeting_video`,
  `meeting:read:meeting_transcript`, `meeting:read:meeting_chat`
  (+ `webinar:read:webinar_*`). There is **no** `rtms:read` scope — start/stop are *event
  subscriptions* in the Marketplace UI. RTMS scopes cannot be marked optional.
- **Chat over RTMS shipped 2026-07-04** (<https://developers.zoom.us/changelog/rtms/july-04-2026/>)
  as wire message type `MEDIA_DATA_CHAT = 18` / media bit `CHAT = 16` — **only over the raw
  WebSocket protocol**. Neither the Node nor the Python SDK exposes a chat callback. See **A3**.

### 0.3 Zoom Apps SDK — actual API

Verified against `@zoom/appssdk@0.16.40` `dist/sdk.d.ts` (8,264 lines) and
<https://appssdk.zoom.us/classes/ZoomSdk.ZoomSdk.html>.

```ts
sendMessageToChat({ message: string })
  : Promise<{ result: { channelId: string; messageId: string }[] }>
```
- **Exists.** Capability `'sendMessageToChat'`. `message` is the **only** parameter — no recipient
  argument of any kind. `result` is an **array**.
- Minimum Zoom desktop client **6.2.5**. Running contexts `inMeeting`, `inChat`, `inMeetingChat`
  — **not `inWebinar`**. Roles: host, co-host, participant, panelist. Guest mode: yes.
  **Desktop only** (no mobile, no web client). Under CMC it posts to the linked Team Chat channel;
  without CMC, to legacy meeting chat; in a sidebar app it opens a channel-picker dialog.
- `sendChatMessage` does **not** exist — zero hits in the whole `.d.ts`. `README.md:161` is right.
- **Not documented anywhere:** any length limit, any OAuth scope requirement, or the behaviour
  when the host has disabled participant chat. (The 1 KB limit that circulates belongs to the
  unrelated `sendMessage` app-messaging API.)

```ts
config({ capabilities: Apis[], version?: '0.14'|'0.14.0'|'0.16'|'0.16.0', timeout?, popoutSize?, size? })
  : Promise<{ runningContext, unsupportedApis: Apis[], clientVersion, browserVersion,
              auth, userAgent, launchContext, product? }>
```
- **A capability the Marketplace app has not enabled does NOT reject `config()`.** It comes back
  in `unsupportedApis`, and the *individual* call later fails with `ZoomApiError 40316`
  ("API hasn't passed marketplace verification"). Verified from the runtime source and from Zoom
  staff at <https://devforum.zoom.us/t/api-hasnt-passed-marketplace-verification/74483>: an API
  must be listed in **both** the Marketplace *Add APIs* list **and** the `capabilities` array.
- `version` is a closed union of exactly four strings; `'0.16.0'` (`app.js:114`) is **valid and
  resolves to the latest 0.16.x patch**. Omitting it defaults to `'0.14'` and logs an
  outdated-SDK warning — so passing it is correct.
- The config token is bound to the app's `openURL`. Change the Home URL and config is invalidated.

```ts
startRTMS()  / stopRTMS()      // desktop client >= 6.4.10
pauseRTMS()  / resumeRTMS()    // >= 6.5.5
getRTMSStatus(): Promise<{ rtmsStatus: { rtmsSessionId: string; displayName: string;
                             status: 'connecting'|'started'|'paused'|'stopped';
                             timestamp: number }[] }>                       // >= 6.5.5
onRTMSStatusChange(h: (e: { rtmsSessionId; displayName;
                            status: 'connecting'|'started'|'paused'|'stopped'|'resumed';
                            timestamp }) => void): void                     // >= 6.5.10
```
- All real, `RTMS` in caps. Contexts `inMeeting`, `inWebinar`. Roles: host, co-host, panelist,
  participant, attendee — **not host-gated at the SDK level**. Guest mode: **no**. Desktop only.
- **The getter and the event have different shapes**: the getter returns `{ rtmsStatus: [...] }`;
  the event is flat and adds `'resumed'`. This is finding **A2**.
- `getRTMSStatus` reports sessions **for the same app only**.
- `startRTMS`/`stopRTMS` must be added under Marketplace *Add APIs* alongside the RTMS user
  scopes (<https://github.com/zoom/zoomapps-advancedsample-react/tree/main/rtms>). Calling without
  enablement returns **40316**.

```ts
getMeetingUUID(): Promise<{ meetingUUID: string; parentUUID?: string }>
getMeetingChatContext(): Promise<{ chatChannelUUID: string }>   // desktop >= 5.17.5, "" if no CMC
```
- Field name `meetingUUID` — `app.js:122` is correct.
- **In a breakout room `meetingUUID` identifies the breakout room**; `parentUUID` links to the
  main meeting.
- Meeting UUIDs are base64-flavoured and may contain `/`, `+`, `=`. They arrive from the webhook
  **raw** — no URL escaping, no double encoding. Double-URL-encoding applies only to REST *paths*,
  and only when the UUID starts with `/` or contains `//`
  (<https://developers.zoom.us/docs/api/using-zoom-apis/>).
- **INFERENCE / unverified:** no Zoom doc states `getMeetingUUID().meetingUUID` is byte-identical
  to the webhook's `meeting_uuid`. Forum evidence is consistent with it and no known-mismatch
  defect exists, but this is load-bearing for Atrium's whole `space_id` scheme — log both and
  compare on first run.
- There is **no SDK API to read in-meeting chat**. `onMessage` is app-to-app broadcast between
  instances of your own app, not user chat. `README.md:54-58` is correct on this point.

Others declared at `app.js:100-113`: `getRunningContext`, `getMeetingContext`
(**host/co-host only**), `getUserContext` (`participantId` deprecated in favour of
`participantUUID`), `onMessage`, `showNotification` — all exist under those exact names.

### 0.4 Zoom App deployment requirements

Source: <https://developers.zoom.us/docs/zoom-apps/create/>,
<https://developers.zoom.us/docs/zoom-apps/security/owasp/>,
<https://developers.zoom.us/docs/zoom-apps/architecture/>,
<https://developers.zoom.us/docs/build-flow/manifests/>

- **Required Marketplace fields:** Home URL (Features → Surface); **OAuth redirect URL** and
  **OAuth allow lists** (Basic Info → OAuth Information, both marked *"(required)"*); Domain
  Allow List (Features → Surface); scope **`zoomapp:inmeeting`** (`zoomapp:inwebinar` for
  webinars).
- **OAuth: install is mandatory, a token is not.** The user must add the app via the Marketplace
  or a generated Authorization URL, and Zoom will hit your redirect URL — there is no non-OAuth
  install path. But rendering the panel needs no token: the client makes a plain `GET` to the Home
  URL and renders the response, with identity in the AES-GCM-encrypted `X-Zoom-App-Context` header
  (<https://developers.zoom.us/docs/zoom-apps/zoom-app-context/>). A token is only needed to call
  the REST API.
- **Domain Allow List must contain `appssdk.zoom.us` and your own tunnel host** (protocol
  excluded, e.g. `abcd-1-2-3-4.ngrok.io`). Verified in Zoom's own samples
  (<https://github.com/zoom/zoomapps-sample-js>,
  <https://github.com/zoom/zoomapps-advancedsample-react>). This is a *content blocker*, separate
  from and additional to CSP.
- **OWASP headers: Zoom checks the presence of exactly four**, verbatim from the OWASP page:
  `Strict-Transport-Security`, `X-Content-Type-Options`, `Content-Security-Policy`,
  `Referrer-Policy`. *"The Zoom client validates all document (MIME type `text/html`) responses
  with a 200 status code for the **presence** of OWASP Secure Headers."* It is a **presence check,
  not a value check** — Zoom specifies no required CSP directives, no `default-src`, no
  `frame-ancestors`. `X-Frame-Options`, `X-XSS-Protection`, `Permissions-Policy` and the
  `Cross-Origin-*` family are **not required and not mentioned**. Zoom's own sample emits
  `X-Frame-Options: SAMEORIGIN` (not `DENY`) and explicitly disables COEP.
- **Your page's own CSP applies.** The panel runs in an embedded **webview** (WebView2/CEF on
  Windows, WKWebView on macOS), not an iframe. `https://appssdk.zoom.us` must be in `script-src`
  if you load the SDK from the CDN, and your own `wss://` origin must be reachable via
  `connect-src` — verified in <https://github.com/zoom/zoomapps-customlayout-js>, which uses
  `'connect-src': ["'self'", \`wss://${redirectHost}\`]`.
- **Zoom PWA (web client) caveat:** the PWA *does* frame the app.
  <https://developers.zoom.us/docs/zoom-apps/guides/pwa/> says verbatim *"Remove X-Frame headers
  from your app configuration"*, naming both `X-Frame-Options "DENY"` and `frame-ancestors 'none'`.
  The PWA also does not send `x-zoom-app-context` (use `getAppContext()`).
- **There is no manifest.json you host and no `zoomapp` CLI.** A Zoom App manifest is a
  Marketplace **import/export artifact** — download your app's config as JSON or create an app
  from one. Keys: `display_information`, `oauth_information`, `developer_information`, `features`
  (`features.production_home_uri`, `features.domain_allow_list[]`,
  `features.in_client_feature.zoom_app_api.zoom_app_apis[]`,
  `oauth_information.{development_redirect_uri, oauth_allow_list[], scopes[]}`).
- **Deeplink format** (<https://developers.zoom.us/docs/zoom-apps/guides/open-zoom-apps-from-native-web-apps/>) —
  not `zoom.us/launch`:
  `https://marketplace.zoom.us/zoomapp/{CLIENT_ID}/context/{meeting|panel}/target/{launch|detail}/deeplink`.
  If the app isn't installed, Zoom opens the overview page instead.
- **Unpublished apps:** beta access is limited to members of the developer's own Zoom account;
  private apps are same-account only. Sharing an authorization URL externally needs Zoom approval;
  the URL is valid 4 weeks + two 4-week extensions, capped at 10 additions (account-level) or 100
  (user-level). Crucially: *"The in-client app flow to add an app is not available for unpublished
  apps"* — testers must install from the Marketplace web portal or an authorization URL, not from
  inside the meeting.

### 0.5 Team Chat / Chatbot API

Source: <https://developers.zoom.us/docs/api/chatbot/>,
<https://developers.zoom.us/docs/api/chatbot/events/>,
<https://developers.zoom.us/docs/integrations/oauth/>,
<https://developers.zoom.us/docs/api/chat/events/>

- **`POST https://api.zoom.us/v2/im/chat/messages` is CURRENT, not deprecated.** The December 2021
  deprecation hit the *legacy IM Chat* endpoints — `GET /v2/im/chat/sessions`,
  `GET /v2/im/users/{userId}/chat/messages`, and `POST /im/**users/me**/chat/messages` — which is
  the near-miss that causes the confusion. Zoom staff on the record: *"the Send Chatbot Message
  endpoint will not be deprecated, and remain as is."*
- **Edit:** `PUT https://api.zoom.us/v2/im/chat/messages/{message_id}`, scope `imchat:bot`.
  Required: `robot_jid`, `account_id`, `content`. **`to_jid` is not a parameter on PUT at all.**
  `user_jid` is optional on PUT but **required on POST** (developers report a 500 without it).
- **Threading field is `reply_to`** — *"The unique identifier of the parent message…"*.
  `reply_main_message_id` belongs to the **different**, user-level Send Chat Message API.
- **Token grant is `client_credentials`, not `account_credentials`.** Zoom publishes an explicit
  grant-type-per-app-type table: Server-to-Server → `account_credentials`; General (User
  Authorization) → `authorization_code`; **General (Chatbot) → `client_credentials`**.
  ```
  POST https://zoom.us/oauth/token?grant_type=client_credentials
  Authorization: Basic base64(client_id:client_secret)
  → {"access_token": "...", "expires_in": 3600, "scope": "imchat:bot", "api_url": "https://api.zoom.us"}
  ```
  **A Server-to-Server OAuth app cannot send chatbot messages** — S2S apps cannot enable the Team
  Chat chatbot feature at all, and an S2S token fails against `/v2/im/chat/messages` with error
  7010. You need a **General app** with **Chat** enabled on the Surface tab and **Team Chat
  Subscription** activated, at which point `imchat:bot` becomes selectable. No refresh flow —
  re-request hourly.
- **Scope: `imchat:bot`, unchanged.** There is **no granular equivalent**;
  `team_chat:write:chatbot_message` and `imchat:bot:write` appear in no Zoom documentation.
- **`attachments` with `img_url` is still supported.** Keys: `type`, `resource_url`, `img_url`,
  `ext`, `size`, `information: {title:{text}, description:{text}}`. Note: the *live* Zoom docs page
  for attachments currently emits `"ImageProvider_url"` in its example — that is a docs-pipeline
  corruption, confirmed by Zoom's own sample <https://github.com/zoom/unsplash-chatbot>
  (`'img_url': ...`). **Atrium's `img_url` is correct; do not "fix" it to match the docs page.**
  Whether `img_url` must be publicly fetchable is **not documented** — every official example uses
  a public HTTPS CDN. **INFERENCE:** something server-side fetches it, so a tunnel URL should work
  but a `localhost` one will not.
- Body item types: `message`, `actions`, `fields`, `select`, `attachments`, `section`.
  `actions` items are `{text, value, style}` with `style ∈ Primary|Default|Danger|Disabled`.
- **Interactivity events:** `bot_notification` (slash command), `interactive_message_actions`
  (button), `interactive_message_select` (dropdown), `interactive_message_fields_editable`,
  `interactive_message_editable`, `bot_installed`, `team_chat.app_mention`,
  `team_chat.link_shared`. The button value is at **`payload.actionItem.value`**, and chatbot
  events put everything **directly under `payload` in camelCase — there is no `payload.object`
  wrapper** (unlike every other Zoom webhook family). `payload` also carries `toJid`,
  `channelName`, `userId`, `userJid`, `userName`, `messageId`, `robotJid`, `accountId`.
  `server.py:145` and `server.py:169-171` match this exactly — **correct**.
- **Team Chat message event is `chat_message.sent`**, payload nested under `payload.object`:
  `{id, type ("to_contact"|"to_channel"), message, channel_id, channel_name, date_time, timestamp,
  session_id, contact_email, contact_id}`. Scopes `chat_message:read` /
  `chat_message:read:admin`, granular `team_chat:read:user_message` / `:admin`. There are two
  parallel event families (legacy `chat_message.*` and granular `team_chat.*_message_*`);
  subscribe to one or you will double-process.
- **In-meeting chat has a different event: `meeting.chat_message_sent`** (plus the `webinar.`
  twin). Payload nests under `payload.object.chat_message.{message_id, message_content,
  sender_name, sender_type, sender_context, recipient_type, recipient_context, date_time,
  file_ids}`. It is gated behind the account setting **"Enable in-meeting chat DLP integration"**
  (Zoom KB0081500), which the KB itself says requires contacting Zoom Support, **plus** per-app
  allow-listing by client ID. Multiple unresolved failure reports as of July 2026. **Not a
  dependable path on a short timeline.**
- **CMC → `chat_message.sent`: STRONGLY INFERRED, not officially stated.** Zoom KB0058605 says
  in-meeting chats appear in the CMC Team Chat group *"as they are sent in the meeting"*; the
  Meetings API exposes `settings.continuous_meeting_chat.{enable, channel_id, ...}` (scheduled and
  recurring meetings only — types 2, 3, 8; **not PMI or instant meetings**); the Apps SDK exposes
  `getMeetingChatContext() → {chatChannelUUID}`. But neither events reference mentions the other
  subsystem. `README.md:69-71` states this as fact — it is not. **Cheap to settle:** read
  `settings.continuous_meeting_chat.channel_id` for the meeting, then check whether inbound
  `chat_message.sent` events carry a matching `object.channel_id` with `type: "to_channel"`. If
  they do, this path needs only ordinary Team Chat scopes — no DLP, no support ticket.

---

## A. Confirmed breakages

Each of these will demonstrably fail on a real call.

### A1 — The panel is completely dead: `index.html` and `app.js` no longer share a DOM contract

*(working tree only; does not reproduce at `HEAD`)*

`index.html` was rewritten; `app.js` was not. Six of the seven element IDs `app.js` looks up no
longer exist:

```
JS ids MISSING from HTML : btn-start-atrium, connection-banner, feed-empty,
                           heard-line, rtms-dot, work-line
HTML ids UNUSED by JS    : app, banner, btn-power, btn-transcript, btn-transcript-close,
                           composer, composer-input, composer-send, empty, heard,
                           heard-speaker, heard-text, phase-count, phase-dot, phase-text,
                           power-label, transcript-empty, transcript-list, transcript-panel
```
Only `feed` survives. The failure cascades to a total outage:

- `app.js:98` — `const banner = document.getElementById('connection-banner')` → `null`.
- `app.js:118` — `banner.hidden = true` → `TypeError: Cannot set properties of null`, caught at
  `app.js:128`.
- `app.js:130` — the catch block runs `banner.hidden = false`, which **throws again, uncaught**.
- `initZoom()` therefore rejects. The bootstrap IIFE is `await initZoom(); connectWs();`
  (`app.js:606-609`), so **`connectWs()` never runs**. No WebSocket, no feed, no proposals, no
  chat posting.

Secondary damage in the same rewrite:
- `app.js:141-142` (`rtms-dot`, `btn-start-atrium`) and `app.js:75`/`:80` (`heard-line`,
  `work-line`) dereference `null`, so `renderPipeline` would throw on every pipeline message even
  if the socket did connect.
- The new `<form id="composer">` (`index.html:83-89`) has **no JS handler**. Pressing Enter or
  clicking send performs a default form submission — a `GET` to `/` — which **reloads the panel**.
- `#btn-transcript`, `#btn-transcript-close`, and the `li[data-example]` items are unwired.

### A2 — `getRTMSStatus()` response shape is wrong; the RTMS toggle never reflects reality

`src/atrium/web/static/app.js:143`

```js
const active = !!(status && (status.status === 'started' || status.isActive === true));
```
The real response is `{ rtmsStatus: [ { rtmsSessionId, displayName, status, timestamp } ] }`.
Neither `status.status` nor `status.isActive` exists on it, so `active` is **always `false`** on
the initial read (`app.js:125-126`):

- The dot always renders inactive and the pill always says "RTMS off" at panel open.
- The button always reads "Start Atrium" even when RTMS is already streaming — which it will be
  whenever the account is configured for automatic start. Clicking it calls `startRTMS()` against
  an already-running stream.
- `'resumed'` is never handled, so after `pauseRTMS`/`resumeRTMS` the UI reports RTMS off.

The `onRTMSStatusChange` path (`app.js:124`) *is* correct — that event is flat and does carry
`.status`. Only the getter is mis-shaped.

Related: if `onRTMSStatusChange` or `getRTMSStatus` rejects (client older than 6.5.10 / 6.5.5, or
API not enabled → 40316), the catch at `app.js:128` fires **after** `app.js:119` already enabled
the button, and `updateRtmsStatus` — the only place `btn.onclick` is ever assigned (`app.js:148`)
— never runs. The button is enabled and completely inert, with no error shown.

### A3 — In-meeting chat is never read from RTMS; the handler is dead code

`src/atrium/ingest/rtms_ingest.py:286-313`

`on_event_ex` does not deliver chat. Verified three ways:

1. `rtms/__init__.py:1360-1362` — the raw callback is invoked from `event_dispatcher`, which only
   receives *event-update* JSON. Its `event_type` values come from `EventType`:
   `UNDEFINED, FIRST_PACKET_TIMESTAMP, ACTIVE_SPEAKER_CHANGE, PARTICIPANT_JOIN, PARTICIPANT_LEAVE,
   SHARING_START, SHARING_STOP, MEDIA_CONNECTION_INTERRUPTED, PARTICIPANT_VIDEO_ON,
   PARTICIPANT_VIDEO_OFF, USER_ANSWERED, USER_END, USER_HOLD, USER_UNHOLD`. **No chat event.**
2. The string `chat` appears exactly twice in all 1922 lines of `rtms/__init__.py`: the
   `MEDIA_TYPE_CHAT` import and its `__all__` entry. There is **no `on_chat_data`, no
   `ChatParams`, no `set_chat_params`.** Same for the Node SDK.
3. `on_event_ex` (`rtms/__init__.py:1539-1553`) never calls `subscribe_event()`. It only sees
   events some *other* typed callback subscribed to. In Atrium the only subscription is
   `EVENT_ACTIVE_SPEAKER_CHANGE` (auto-subscribed by `on_active_speaker_event`,
   `rtms_ingest.py:263`), whose JSON is `{event_type, timestamp, user_id, user_name}`.

So `evt_data.get("content") or evt_data.get("message")` (`rtms_ingest.py:296`) is empty on every
invocation and the handler returns immediately. **`Source.MEETING_CHAT` is never produced from
RTMS.** Chat *is* available over RTMS at the protocol level (`MEDIA_DATA_CHAT = 18`, shipped
2026-07-04) — but only to a raw WebSocket client. `README.md:121-122` ("RTMS streams transcript,
in-meeting chat and screenshare") is wrong as written for the Python SDK.

### A4 — `meeting.rtms_interrupted` leaks the client forever

`src/atrium/ingest/rtms_ingest.py:159-163`

```python
if "rtms_started" in event_name: ...
elif "rtms_stopped" in event_name: ...
```
`meeting.rtms_interrupted` is a real, documented event. It matches neither branch. `server.py:141`
routes it here (`"rtms" in event`) and it is silently dropped, so the `rtms.Client` stays in
`self._clients` and `self._space_ids` and is never `leave()`d — the C SDK handle and its poll slot
leak, and `_on_meeting_state(space_id, False)` never fires. Same for `rtms.concurrency_limited` and
`rtms.concurrency_near_limit`.

### A5 — `join()` failure is invisible; the success log lies

`src/atrium/ingest/rtms_ingest.py:324` and `:329`

`Client.join()` only stores params and hands the client to the event loop, returning `True`
unconditionally (`rtms/__init__.py:992-1015`). The real work happens later on the loop thread in
`_do_alloc_and_join` (`rtms/__init__.py:1017-1085`), and when it raises,
`EventLoop._drain_pending` (`rtms/__init__.py:642-657`) logs and swallows it.

Atrium then logs `"RTMS client joined meeting %s (stream %s)"` unconditionally and reports the
meeting live via `_on_meeting_state(space_id, True)`. Every real failure mode — bad signature,
revoked scope, exhausted Developer Pack credits, error 2310, missing `server_urls` — presents as a
successful join followed by permanent silence. No `on_join_confirm`, `on_leave`, or
`on_media_connection_interrupted` handler is registered, so there is no other signal either.

### A6 — Duplicate `meeting.rtms_started` produces two clients on one meeting

Zoom fires two `rtms_started` webhooks with the **same `meeting_uuid` but different
`rtms_stream_id`** when a development and a production app share one event-subscription endpoint
(<https://devforum.zoom.us/t/two-meeting-rtms-started-webhooks-fire-per-meeting/143978>).

`rtms_ingest.py:180` dedupes on `stream_id`, so both are accepted, and `rtms_ingest.py:183` maps
both to the **same `space_id`**. Every utterance is then published to the bus twice: the detector
sees a doubled transcript, `_heard_counts` double-counts, and duplicate action items are proposed.
Conversely, `_handle_rtms_stopped` for one stream fires `_on_meeting_state(space_id, False)` while
the other is still live.

### A7 — Panel reconnect re-posts up to 50 messages into the live meeting chat

`src/atrium/surfaces/panel.py:74-92` buffers **every** broadcast message (`buf.append(message)`,
line 81), and `_replay_to` (`panel.py:60-70`) replays the whole 50-message buffer to each newly
registered socket. The buffer is untyped — it includes `{"type":"result","postToChat":true,…}` and
`{"type":"chat",…}`.

On the client, `renderChat` (`app.js:358-368`) calls `postToMeetingChat` **unconditionally**, and
`renderResult` (`app.js:558-560`) calls it whenever `msg.postToChat` is set. `postToMeetingChat`
calls `zoomSdk.sendMessageToChat` (`app.js:566`).

The WebSocket reconnects automatically on every close with exponential backoff
(`app.js:180-186`). So one dropped socket — a laptop sleeping, Wi-Fi roaming, a tunnel hiccup, a
server restart — **re-posts every buffered result and chat message into the live meeting chat**.
There is no idempotency key; `{"type":"chat_sent"}` is only logged (`panel.py:166-167`).

### A8 — Every participant with the panel open posts the same message again

Same code path. `PanelHub.broadcast` fans out to every socket registered for the space
(`panel.py:85-90`), and each panel independently calls `sendMessageToChat`. Two participants with
the panel open means every result appears **twice** in meeting chat; five means five times. The
panel is per-user, but the posting decision is made per-panel rather than by an elected leader.

### A9 — `post_chat_message` reports success when nothing was posted

`src/atrium/agent/tools.py:151-162` → `orchestrator.py:510-517` → `panel.py:342-350`

`PanelSurface.send_chat_message` broadcasts to `self._sockets.get(space_id, set())` and returns
`None` whether or not any socket exists, swallowing every exception. The tool then returns
`"Posted to the meeting chat."`. With zero panels connected — the default state, since nobody has
to open the app — the agent is told its message landed and moves on.

### A10 — Team Chat question buttons are no-ops

`src/atrium/surfaces/teamchat.py:248` emits `{"value": f"choice:{task_id}:{i}:{c}"}`.
`server.py:169-176` partitions on the first `:`, yielding `action="choice"` and
`target="{task_id}:{i}:{c}"`. `Orchestrator.handle_panel_action` (`orchestrator.py:389-403`)
handles `cancel`, `stop`, `edit`, `approve`, `deny`, `answer` — **there is no `choice` branch**, so
the click is dropped. Even with one added, `target` is a mangled composite, not a task id.

### A11 — The Team Chat OAuth grant type is wrong; every send will fail

`src/atrium/surfaces/teamchat.py:60-67`

```python
params={"grant_type": "account_credentials", "account_id": s.zoom_account_id},
auth=(s.zoom_client_id, s.zoom_client_secret),
```
That is the **Server-to-Server** grant. The Chatbot API requires
**`grant_type=client_credentials`** with HTTP Basic auth of the *chatbot (General) app's* client
id and secret, and no `account_id` on the token request. A Server-to-Server app cannot enable the
Team Chat chatbot feature at all, so it can never obtain `imchat:bot`; an S2S token against
`/v2/im/chat/messages` fails with error **7010**.

This propagates into the repo's documentation: `.env.example:16-17` and `README.md:74-79` both
instruct the operator to create a **Server-to-Server OAuth app**. That app type cannot host a
chatbot. It must be a **General app** with Chat enabled on the Surface tab and Team Chat
Subscription activated.

### A12 — Wrong threading field on chatbot messages

`src/atrium/surfaces/teamchat.py:93-95` sets `body["reply_main_message_id"]`. The chatbot API's
threading parameter is **`reply_to`**. `reply_main_message_id` belongs to the different,
user-level Send Chat Message API. `create_thread` (`teamchat.py:384-386`) returns the parent
message id and `Orchestrator` threads every follow-up through it (`orchestrator.py:319`,
`:458-459`), so **every threaded reply will post unthreaded** — questions, approvals, artifacts,
and results all detach from their proposal.

### A13 — Chatbot send is missing a required field; edit sends a rejected one

- `teamchat.py:87-92` (`_send`) omits **`user_jid`**, which the POST endpoint documents as
  required; developers report a **500** without it.
- `teamchat.py:119-124` (`_edit`) includes **`to_jid`**, which the `PUT` endpoint does not accept
  as a parameter at all.

`_edit` swallows failures at debug level (`teamchat.py:132-135`), so countdown edits will fail
silently rather than surfacing.

### A14 — The entire Team Chat write path is inert with the current `.env`

`settings.py:79-81` gates `team_chat_enabled` on `ZOOM_CLIENT_ID`, `ZOOM_CLIENT_SECRET`, and
`ZOOM_ACCOUNT_ID`. Measured against the repo's `.env`:

```
ZM_RTMS_CLIENT            SET      ZOOM_ACCOUNT_ID           EMPTY
ZM_RTMS_SECRET            SET      ZOOM_CLIENT_ID            EMPTY
ZM_RTMS_WEBHOOK_SECRET    SET      ZOOM_CLIENT_SECRET        EMPTY
ATRIUM_PUBLIC_URL         SET      ZOOM_BOT_JID              EMPTY
                                   ZOOM_DEFAULT_CHANNEL_JID  EMPTY
```
`__main__.py:128-132` therefore installs a `NullSurface`, so nothing in **A10–A13** is currently
observable — but nothing in `README.md:74-109` ("Path B runbook — fastest route to a real call")
works either.

### A15 — `chat_message.sent` sender fields do not exist; the bot-echo guard never fires

`src/atrium/ingest/teamchat_ingest.py:41-55`

The documented `chat_message.sent` payload is
`payload.object.{id, type, message, channel_id, channel_name, date_time, timestamp, session_id,
contact_email, contact_id}`. Atrium reads `obj.get("sender")`, `obj.get("sender_jid")`,
`obj.get("user_jid")`, and `obj.get("sender_display_name")` — **none of which are in that
payload**. Result: `sender_jid` is `""`, `speaker` is `"unknown"`, `speaker_id` is `None`, and the
bot-echo guard at `teamchat_ingest.py:52-55` (`sender_jid == bot_jid`) can never match, so the bot
is free to react to its own posts. Only `message` and `channel_id` resolve correctly. The
orchestrator's separate text-based echo guard (`orchestrator.py:156-161`) partially covers the
loop, but speaker attribution is lost entirely.

### A16 — In-meeting chat webhooks would be dropped even if enabled

`server.py:143` routes on `event.startswith("chat_message")`. The in-meeting chat event is
**`meeting.chat_message_sent`**, which does not start with `chat_message`, so it falls through to
the `log.debug("ignoring zoom event %s")` branch at `server.py:148`. Its payload is also nested
one level deeper (`payload.object.chat_message.{message_content, sender_name, …}`) than
`teamchat_ingest.py:34-36` expects. So the DLP-gated in-meeting path is unreachable in both
routing and parsing.

### A17 — One webhook secret cannot verify two Zoom apps

`server.py:132-138` picks a single verifier (`rtms or teamchat`) and both implementations use
`zm_rtms_webhook_secret` (`rtms_ingest.py:136-139`, `teamchat_ingest.py:22-25`). Zoom's Secret
Token is **per Marketplace app**, and this deployment now needs at least two apps — one General app
carrying the Zoom App panel and RTMS, and one General app carrying the chatbot. Whichever app is
not the one whose token is in `ZM_RTMS_WEBHOOK_SECRET` will have every webhook rejected with 401 at
`server.py:138`, including its `endpoint.url_validation` handshake — which `_url_validation`
(`server.py:156-163`) also signs with the same single secret, so that subscription will never
validate.

### A18 — `/artifacts/` accepts glob metacharacters, defeating the task id as a capability token

`src/atrium/web/server.py:213`

```python
for task_dir in root.rglob(safe_task):
```
`safe_task = Path(task_id).name` strips directory separators but **not** `*`, `?`, or `[...]`.
`rglob` interprets them. Executed against the real app:

```
GET /artifacts/task_deadbeef/secret.txt   -> 200 'TOP SECRET AGENT OUTPUT'
GET /artifacts/%2A/secret.txt             -> 200 'TOP SECRET AGENT OUTPUT'   <-- no task id needed
GET /artifacts/nope/secret.txt            -> 404
```
The endpoint is unauthenticated and served from the same public tunnel Zoom must reach, and
artifact URLs are posted into meeting chat, so the origin is not secret. Anyone who can reach it
can fetch any file under `workspace_root` by filename alone. The `relative_to(root)` containment
check (`server.py:217-220`) still holds, so this is not arbitrary filesystem traversal — but the
unguessable task id was the only access control and it is bypassable.

### A19 — Webinars land in a space the panel never subscribes to

`rtms_ingest.py:160` matches `webinar.rtms_started` via the substring check. That payload has
`webinar_uuid`, not `meeting_uuid`, so `rtms_ingest.py:172-173` falls back to
`space_id = rtms_stream_id`, which can never equal the panel's `getMeetingUUID()`. The join itself
succeeds (`_do_alloc_and_join` accepts `webinar_uuid`), so transcript flows into a space with no
subscriber. Independently, `sendMessageToChat` is not supported in the `inWebinar` running context,
so the write path is unavailable there regardless.

---

## B. Likely breakages

Evidence and a concrete test for each.

### B1 — Transcript language auto-detection is probably still on

`rtms_ingest.py:195-199` sets `tp.src_language = ENGLISH` but leaves `enable_lid` at its measured
default of **`True`**. LID is *language identification* — the auto-detect pass the README warns
costs ~30 s (`README.md:163`). Zoom's own handshake example is
`{"content_type": 5, "src_language": 9, "enable_lid": true}`, i.e. the two are independent knobs.

**Test:** log the wall-clock delta between the first `on_active_speaker_event` and the first
`on_transcript_data` callback, with and without `tp.enable_lid = False`.

### B2 — The RTMS poll loop runs on the aiohttp event-loop thread

`rtms_ingest.py:365` awaits `rtms.run_async()`, which builds an `EventLoop` and runs
`EventLoop.run_async` (`rtms/__init__.py:708-742`). That coroutine calls `_drain_pending()` and
`_poll_all()` **inline**, yielding only `await asyncio.sleep(0.01)` between cycles:

- `_do_alloc_and_join` — SDK init, `alloc()`, and the blocking C `join()` (TLS + signalling
  handshake against `server_urls`) — executes **on the asyncio loop thread**, stalling the webhook
  endpoint and every panel WebSocket for its duration.
- Only the four `on_*_data` callbacks are executor-wrapped (`rtms/__init__.py:1157-1177`).
  `on_active_speaker_event`, `on_user_update`, and `on_event_ex` bypass `_wrap_callback` entirely
  and run inline on the loop thread.

This contradicts the module docstrings at `rtms_ingest.py:5-9` and `bus.py:3-9`, both of which
assert callbacks run on "the SDK's own internal poll threads". The correct model for a co-hosted
aiohttp server is a dedicated `rtms.EventLoop().start()` background thread (or `EventLoopPool`),
not `run_async()` on the serving loop.

**Test:** instrument `time.perf_counter()` around `poll()`; watch for `heartbeat=30` WebSocket
timeouts on `/ws/panel` and webhook latency spikes at the moment of join.

### B3 — Deskshare frames may not be whole JPEGs

`rtms_ingest.py:245-261` assumes one `on_deskshare_data` callback delivers one complete JPEG
(`frame = bytes(data[:size])`, SHA-256 dedup, then straight into the agent's vision attachments as
`image/jpeg` at `orchestrator.py:571-579`). The parameter defaults are fine (RAW_VIDEO / HD /
VIDEO_SINGLE_ACTIVE_STREAM) and Atrium's overrides to `JPG` and `fps=1` are valid — but the SDK
does not document whether frames arrive whole or fragmented, and `client.enable_deskshare(True)` is
never called.

**Test:** write the first 20 frames to disk and confirm each opens as a valid JPEG; if not, add
reassembly keyed on the metadata timestamps, and try `enable_deskshare(True)`.

### B4 — `getMeetingUUID()` vs webhook `meeting_uuid` is unverified, and breakouts definitely break

Everything about Atrium's routing hangs on `space_id` from the webhook matching the `?space=` the
panel connects with (`app.js:166` ↔ `server.py:180`). URL encoding is not the problem —
`encodeURIComponent` and aiohttp's decoding round-trip `/`, `+`, `=` correctly. But:

- Byte-identity of the two values is **not documented by Zoom** (§0.3).
- In a breakout room `getMeetingUUID()` returns the **breakout room's** UUID. A panel opened in a
  breakout subscribes to a space RTMS never publishes to. `parentUUID` is available and unused.

**Test:** log both values raw at first join and assert equality; open the panel inside a breakout
room and check the socket's `space` query parameter.

### B5 — Participant join/leave logs always show an empty name

`rtms_ingest.py:276-278` reads `participant.userName` / `participant.user_name`. The `Participant`
class exposes **`.id`** and **`.name`** (`rtms/__init__.pyi:31-36`), so both `getattr`s miss and
`name` is always `""`. Debug-only today, but the same wrong field names will bite if participant
data is ever used for anything real. `on_participant_event` is the documented Python API here;
`on_user_update` is an undocumented raw C binding.

### B6 — `zoomSdk.config()` failures are invisible

`app.js:100-115` never reads `configResponse.unsupportedApis`. Because `config()` degrades per-API
rather than rejecting, an API missing from the Marketplace *Add APIs* list produces no startup
signal at all — just a 40316 rejection later, at the moment it matters, swallowed by
`console.error` (`app.js:154`, `:159`) or `console.warn` (`app.js:574`).

**Test:** log `unsupportedApis` and surface it in the panel banner.

### B7 — Chatbot countdown edits will hit rate limits

`orchestrator.py:342-362` ticks the countdown **once per second**, and
`TeamChatSurface.update_proposal_countdown` (`teamchat.py:196-232`) issues an HTTP `PUT` per tick.
At the documented default of 30 s that is 30 chatbot API calls per proposal, per space, on an
endpoint with published per-app rate limits. Currently masked because `.env` sets
`ATRIUM_VETO_SECONDS=0`, which also means the countdown UI never renders at all.

### B8 — Transcript timestamp semantics

Zoom documents RTMS event timestamps as Unix **milliseconds**, and `Metadata.startTs`/`endTs` say
the same. `_normalize_rtms_ts` (`rtms_ingest.py:38-58`) only corrects values that are *too large*.
If the data-callback `timestamp` ever turns out to be stream-relative (a small number),
`_last_event_ts_ms` (`window.py:31`) lands far in the past and `should_detect` (`window.py:36-62`)
returns `True` on every single utterance — detection fires continuously.

**Test:** log the raw `timestamp` argument for the first ten transcript callbacks.

### B9 — CMC may not deliver in-meeting messages as `chat_message.sent`

`README.md:69-71` asserts that with continuous meeting chat enabled, in-meeting chat *is* a Team
Chat channel and therefore Path B "still delivers results into the live call". Zoom's KB says CMC
carries in-meeting chats into the group *"as they are sent"*, and the Meetings API and Apps SDK
both expose the channel — but **no Zoom documentation connects CMC to the `chat_message.sent`
webhook**, and the two events references never mention each other. Note also that CMC is only
available on scheduled and recurring meetings (types 2, 3, 8) — **not PMI, not instant meetings**,
which is exactly what a quick demo call tends to use.

**Test:** read `settings.continuous_meeting_chat.channel_id` for the meeting, then check whether
inbound `chat_message.sent` events carry a matching `object.channel_id` with `type: "to_channel"`.

---

## C. Missing pieces

Required for a working Zoom App deployment and absent from the repo.

1. **There is no Zoom App at all yet — no OAuth install route.** The router registers only
   `/healthz`, `/webhook/zoom`, `/ws/panel`, `/artifacts/{task_id}/{filename}`, `/`, `/static/`,
   `/styles.css`, `/app.js` (`server.py:67-76`). Zoom requires an **OAuth redirect URL** and an
   **OAuth allow list** as mandatory Marketplace fields, and the only way to install a Zoom App is
   through that flow. Without a handler the install dead-ends and the panel can never be added to
   a meeting. (Rendering the panel afterwards needs no token — Zoom just `GET`s the Home URL and
   passes `X-Zoom-App-Context` — so the redirect handler can be minimal.)
2. **No `zoomapp:inmeeting` scope anywhere in the repo or README.** It is required for a Zoom App
   on Meetings (`zoomapp:inwebinar` for webinars).
3. **No domain allow list documented.** It must contain `appssdk.zoom.us` (because
   `index.html:11` loads the SDK from that CDN) and the tunnel host, protocol excluded. This is a
   separate content blocker from CSP; getting the CSP right is not sufficient.
4. **No Marketplace manifest is version-controlled.** Zoom supports exporting an app's entire
   configuration as JSON (<https://developers.zoom.us/docs/build-flow/manifests/>) — Home URL,
   domain allow list, `zoom_app_apis[]`, redirect URI, scopes. Nothing in the tree references any
   of it; `grep -riIl "manifest|deeplink|oauth/authorize|redirect_uri|zoomapp"` across all
   `.py/.js/.html/.json/.md/.toml` returns **zero** files. Export the manifest into
   `docs/` so provisioning is reproducible and drift is detectable.
5. **No deep link.** The format is
   `https://marketplace.zoom.us/zoomapp/{CLIENT_ID}/context/{meeting|panel}/target/{launch|detail}/deeplink`.
   Nothing generates or documents one, so there is no way to tell a collaborator "click this to
   open Atrium in the call" — and for an unpublished app the in-client add flow is unavailable, so
   a link is the only practical path.
6. **`rtms` is not installed by the documented install command.** `pyproject.toml:23` puts it in
   the optional `zoom` extra; `README.md:43` says `uv pip install -e ".[dev]"`. On a clean machine
   that leaves `_rtms = None` (`rtms_ingest.py:35`) and RTMS is skipped with a single `log.info`
   (`rtms_ingest.py:167`, `:357`) — silent by default.
7. **No RTMS scope list anywhere.** `README.md:115-119` says "RTMS scopes" without naming them.
   The strings are in §0.2.
8. **No RTMS connection observability.** No `on_join_confirm`, `on_leave`,
   `on_media_connection_interrupted`, or `on_sharing_event` handler is registered, and `/healthz`
   (`server.py:90-107`) reports only `rtms_enabled` — a config flag, not a connection state.
   There is no way to answer "is RTMS actually attached right now?".
9. **No test covers the RTMS SDK interaction.** `tests/test_ingest.py` covers signature
   verification, deskshare dedup, and the missing-module import guard. `_handle_rtms_started` —
   client construction, param setup, callback registration, `join()` — has **zero** coverage. All
   158 tests pass with the whole path untested. Nothing tests the Team Chat HTTP bodies either,
   which is why **A11–A13** survived.
10. **`RtmsIngest` has no `close()`.** The `ThreadPoolExecutor` (`rtms_ingest.py:128`) is never
    shut down, and `on_meeting_state` is never wired (`__main__.py:146` constructs
    `RtmsIngest(bus, settings)` with no callback), so that parameter is dead.
11. **No Team Chat credentials, and the ones documented are for the wrong app type.** See **A11**
    and **A14**.
12. **Tunnel URL churn is unautomated.** The `config()` token is bound to the app's `openURL`, so a
    new ngrok/cloudflared URL requires updating the Marketplace Home URL, the domain allow list,
    the OAuth redirect URL, the event-subscription URL, **and** `ATRIUM_PUBLIC_URL` — five places,
    no script.
13. **`latest_frames()` is dead code.** `rtms_ingest.py:147-149` maintains `_deskshare_buffers`
    that nothing reads; the orchestrator keeps its own `_frames` (`orchestrator.py:141-144`).

**Not a missing piece — the security headers are already compliant.** Zoom checks the *presence*
of exactly four headers: `Strict-Transport-Security`, `X-Content-Type-Options`,
`Content-Security-Policy`, `Referrer-Policy`. `_OWASP_HEADERS` (`server.py:27-41`) sets all four,
and the measured `GET /` response carries all four. Zoom specifies no required CSP directives or
values, so the current policy passes; functionally it also does the right thing —
`script-src` allows `https://appssdk.zoom.us`, `connect-src` covers the panel's own `wss://`, and
`img-src` allows `https:` so artifact images render. The absent `X-Frame-Options`,
`Permissions-Policy` and `Cross-Origin-*` headers are **not** required by Zoom, and adding
`X-Frame-Options: DENY` or `frame-ancestors 'none'` would actively **break the Zoom PWA**, which
frames the app and whose docs say to remove exactly those.

---

## D. Provisioning checklist

Starting state: `.env` has `ZM_RTMS_CLIENT`, `ZM_RTMS_SECRET`, `ZM_RTMS_WEBHOOK_SECRET`, and
`ATRIUM_PUBLIC_URL` set; no Team Chat credentials.

### Step 0 — Fix the blockers first

Nothing below is testable until **A1** is resolved: either revert the uncommitted
`index.html`/`styles.css` rewrite, or finish it by rewriting `app.js` against the new DOM. Then fix
**A2** (`getRTMSStatus` shape) so the toggle reflects reality, and **A5** so a failed join is
visible. Fix **A7** and **A8** before anyone else joins the call, or the meeting chat gets spammed.

### Step 1 — Install the SDK the README omits

```bash
uv pip install -e ".[dev,zoom]"     # NOT ".[dev]" — that skips rtms entirely
python -c "import rtms; print(rtms.TranscriptLanguage.ENGLISH)"   # expect 9
```

### Step 2 — One public HTTPS origin

```bash
cloudflared tunnel --url http://localhost:8080     # or: ngrok http 8080
```
Set `ATRIUM_PUBLIC_URL` to the HTTPS URL it prints. This one origin serves the panel, the webhook,
and artifact images, so it must match the Marketplace Home URL exactly. Use a **named tunnel with
a stable hostname** — otherwise you redo steps 3–4 on every restart (see C12).

### Step 3 — The existing RTMS app

The `ZM_RTMS_*` values came from an existing Marketplace app. Open it and confirm:

- **Scopes** — `meeting:read:meeting_transcript` is the minimum. Add
  `meeting:read:meeting_chat`, `meeting:read:meeting_audio`, `meeting:read:meeting_video` only if
  you will use them; RTMS scopes cannot be marked optional, so each one widens the review surface.
  Add `meeting:update:participant_rtms_app_status` only for the REST start/stop path.
- **Event subscriptions** → `https://<tunnel>/webhook/zoom`, subscribed to **RTMS Started** and
  **RTMS Stopped**. Add **RTMS Interrupted** only after **A4** is fixed; until then it is a leak.
- **Secret Token** must equal `ZM_RTMS_WEBHOOK_SECRET`. `endpoint.url_validation` is already
  implemented (`server.py:156-163`) and will validate immediately.
- **Developer Pack credits** — still required in 2026. Without them, `meeting.rtms_started` arrives
  with the connection fields stripped, or `startRTMS()` returns 40316 / the backend returns 2310.
  On 2310, per-App-ID enablement usually needs Zoom staff action via the developer forum — budget
  days, not hours.
- Do **not** point a second (dev) app's event subscription at the same URL, or you hit **A6**.

### Step 4 — Add the Zoom App (panel) feature to that same app

This is the part that does not exist yet and is required for anything to be *written* back into
the call. Keeping it on the RTMS app avoids the two-secret problem (**A17**) for now.

1. **Basic Info → OAuth Information**: set the **OAuth redirect URL** (e.g.
   `https://<tunnel>/oauth/redirect`) and add the tunnel host to the **OAuth allow list**. Both
   are required fields. **You must add a route to serve that path** — the repo has none (C1). It
   can be minimal: accept the `code`, exchange or discard it, and redirect to `/`.
2. **Scopes**: add **`zoomapp:inmeeting`**.
3. **Features → Surface**: set the **Home URL** to `https://<tunnel>/` — exactly
   `ATRIUM_PUBLIC_URL`. Enable the **In-meeting** surface.
4. **Domain Allow List**: add `appssdk.zoom.us` **and** your tunnel host (protocol excluded, e.g.
   `abcd-1-2-3-4.ngrok.io`). This is a separate content blocker from CSP.
5. **Add APIs** (Features → Zoom App SDK / Surface): every capability in `app.js:100-115` must be
   listed here *and* in the `capabilities` array, or it fails at call time with 40316 —
   `getRunningContext`, `getMeetingUUID`, `getMeetingContext`, `getUserContext`,
   `sendMessageToChat`, `showNotification`, `startRTMS`, `stopRTMS`, `getRTMSStatus`,
   `onRTMSStatusChange`, `onMessage`. Trim the list to what you actually call —
   `getMeetingContext` (host/co-host only), `showNotification`, and `onMessage` are declared but
   never used.
6. **Security headers**: nothing to do. `server.py:27-41` already emits all four headers Zoom
   checks for. Do **not** add `X-Frame-Options: DENY` or `frame-ancestors 'none'` — that breaks the
   Zoom PWA.
7. **Client version floor**: `sendMessageToChat` needs Zoom desktop **6.2.5+**,
   `startRTMS`/`stopRTMS` **6.4.10+**, `getRTMSStatus` **6.5.5+**, `onRTMSStatusChange`
   **6.5.10+**. Everyone on the test call needs **6.5.10 or newer**, and all of these are
   **desktop-only** — the panel's RTMS controls and chat posting do not work from the web client
   or mobile.
8. **Install it**: unpublished apps cannot be added from inside a meeting. Install from the
   Marketplace web portal (or a generated Authorization URL). Anyone else on the call who needs
   the panel must be on your Zoom account, or added under the beta-sharing flow, and must install
   before the meeting. Then hand them the deeplink:
   `https://marketplace.zoom.us/zoomapp/{CLIENT_ID}/context/meeting/target/launch/deeplink`.
9. **Export the manifest** (Build Flow → Manifests) into `docs/` so this is reproducible.

### Step 5 — Team Chat (optional; unblocks the persistent write path)

Only needed for results that outlive the call. Skipping it leaves `NullSurface` in place, which is
harmless — the panel path is independent. If you do it, **A11–A13 must be fixed first or nothing
will send.**

1. Create a **General app** — **not** Server-to-Server. Enable **Chat** on the Surface tab and
   activate **Team Chat Subscription**; that is what makes the `imchat:bot` scope selectable.
   Record its bot JID, client id, client secret, account id, and the target channel JID into
   `ZOOM_BOT_JID`, `ZOOM_CLIENT_ID`, `ZOOM_CLIENT_SECRET`, `ZOOM_ACCOUNT_ID`,
   `ZOOM_DEFAULT_CHANNEL_JID`. Update `.env.example:16-17` and `README.md:74-79`, which currently
   say Server-to-Server.
2. **Fix the token call** (`teamchat.py:60-67`):
   ```
   POST https://zoom.us/oauth/token?grant_type=client_credentials
   Authorization: Basic base64(client_id:client_secret)
   ```
   No `account_id` parameter. Scope comes back as `imchat:bot`. No refresh flow — re-request
   hourly (the existing 60-second expiry margin at `teamchat.py:56` is fine).
3. **Fix the message bodies**: rename `reply_main_message_id` → **`reply_to`**
   (`teamchat.py:95`); add **`user_jid`** to the POST body (`teamchat.py:87-92`); drop `to_jid`
   from the PUT body (`teamchat.py:119-124`). Leave `img_url` alone (`teamchat.py:340`) — it is
   correct, despite the live docs page showing `ImageProvider_url`.
4. **Fix A17 before adding the second event subscription.** That app has its own Secret Token and
   `server.py:132-138` can only verify one. Add e.g. `ZOOM_TEAMCHAT_WEBHOOK_SECRET`, give
   `TeamChatIngest` its own secret, and try both verifiers before rejecting — otherwise the
   chatbot's subscription will not even pass `endpoint.url_validation`.
5. **Fix A15** — read the sender from `contact_email` / `contact_id`, and re-implement the
   bot-echo guard against something that actually exists in the payload.
6. **Fix A10** — add a `choice` branch and stop packing three values into one `:`-delimited
   string.
7. Subscribe to **`chat_message.sent`** (scopes `chat_message:read` or `:admin`), and to the
   chatbot interactivity events (`interactive_message_actions` et al., already handled correctly at
   `server.py:145`). Pick **one** of the two parallel event families — legacy `chat_message.*` or
   granular `team_chat.*_message_*` — or you will double-process every message.
8. If you want in-meeting chat as an input: enable **continuous meeting chat** and use a
   **scheduled** meeting (CMC does not work on PMI or instant meetings), then run the test in
   **B9**. Do **not** plan on `meeting.chat_message_sent` — it needs a DLP support ticket plus
   per-app allow-listing, and would be dropped by `server.py:143` anyway (**A16**).

### Step 6 — Run and verify, in this order

```bash
PYTHONPATH=src python -m atrium
```

1. `curl https://<tunnel>/healthz` → `rtms_enabled: true`.
2. Open the app's panel in a real meeting from the **desktop** client (6.5.10+). Confirm the
   WebSocket connects (`panel connected for space <uuid>` in the log) and that the `space` query
   parameter is a real meeting UUID, **not** `dev-space` — `dev-space` means `getMeetingUUID()`
   failed and nothing downstream will route (`app.js:14`, `:135`).
3. Log `configResponse.unsupportedApis`. It must be empty; anything in it is an API missing from
   *Add APIs*.
4. Trigger RTMS (host toggle, `startRTMS()` from the panel, or account-level automatic start) and
   confirm a `meeting.rtms_started` webhook arrives. **Log the raw `meeting_uuid` next to
   `getMeetingUUID().meetingUUID` and confirm they are byte-identical** — this is unverified and
   load-bearing (§0.3, **B4**).
5. Speak, and confirm `transcript [...] <name>: <text>` appears in the log within a few seconds. A
   long delay points at **B1** (`enable_lid`); total silence after a "joined" line points at **A5**
   (the join actually failed).
6. Only then test the write path: let a task complete and confirm exactly **one** message reaches
   meeting chat — not one per panel (**A8**) and not a burst on reconnect (**A7**).

---

## Sources

**Zoom RTMS**
<https://developers.zoom.us/docs/api/rtms/events/> ·
<https://developers.zoom.us/docs/rtms/data-types/> ·
<https://developers.zoom.us/docs/rtms/media-parameter-definition/> ·
<https://developers.zoom.us/docs/rtms/meetings/getting-started/> ·
<https://developers.zoom.us/docs/rtms/meetings/add-features/> ·
<https://developers.zoom.us/docs/rtms/sdk/> ·
<https://developers.zoom.us/changelog/rtms/june-25-2025/> (GA) ·
<https://developers.zoom.us/changelog/rtms/july-04-2026/> (chat media) ·
<https://github.com/zoom/rtms> · <https://zoom.github.io/rtms/py/> ·
<https://github.com/zoom/rtms-samples> ·
<https://devforum.zoom.us/t/two-meeting-rtms-started-webhooks-fire-per-meeting/143978> ·
<https://devforum.zoom.us/t/meeting-rtms-started-webhook-missing-websocket-url-stream-id/141905>

**Zoom Apps SDK and Zoom App deployment**
`@zoom/appssdk@0.16.40` `dist/sdk.d.ts` (read directly) ·
<https://appssdk.zoom.us/classes/ZoomSdk.ZoomSdk.html> ·
<https://appssdk.zoom.us/types/ZoomSdkTypes.Apis.html> ·
<https://developers.zoom.us/docs/zoom-apps/create/> ·
<https://developers.zoom.us/docs/zoom-apps/security/owasp/> ·
<https://developers.zoom.us/docs/zoom-apps/architecture/> ·
<https://developers.zoom.us/docs/zoom-apps/zoom-app-context/> ·
<https://developers.zoom.us/docs/zoom-apps/guides/pwa/> ·
<https://developers.zoom.us/docs/zoom-apps/guides/open-zoom-apps-from-native-web-apps/> ·
<https://developers.zoom.us/docs/build-flow/manifests/> ·
<https://developers.zoom.us/docs/distribute/sharing-private-and-beta-apps/> ·
<https://developers.zoom.us/docs/api/using-zoom-apis/> (UUID encoding) ·
<https://devforum.zoom.us/t/api-hasnt-passed-marketplace-verification/74483> (error 40316) ·
<https://github.com/zoom/zoomapps-sample-js> · <https://github.com/zoom/zoomapps-customlayout-js> ·
<https://github.com/zoom/zoomapps-advancedsample-react>

**Zoom Team Chat / Chatbot**
<https://developers.zoom.us/docs/api/chatbot/> ·
<https://developers.zoom.us/docs/api/chatbot/events/> ·
<https://developers.zoom.us/docs/integrations/oauth/> (grant-type table) ·
<https://developers.zoom.us/docs/api/chat/events/> ·
<https://developers.zoom.us/docs/chat/customizing-messages/attachment/> (note: this page's example
currently emits a corrupted `ImageProvider_url`) ·
<https://developers.zoom.us/docs/platform/announcements/> (Dec 2021 IM Chat deprecation) ·
<https://github.com/zoom/unsplash-chatbot> · Zoom KB0081500 (in-meeting chat DLP) ·
Zoom KB0058605 (continuous meeting chat)

**Local**
`.venv/lib/python3.12/site-packages/rtms/__init__.py` and `__init__.pyi` (v1.1.0) ·
this repo at `atrium-v2`, working tree as of 2026-08-07 04:22.

> The doc path `developers.zoom.us/docs/zoom-apps/js-sdk/reference/` referenced in the audit brief
> returns 404. The live Apps SDK reference is `appssdk.zoom.us`.
