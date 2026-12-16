# Design: InfiniCLOUD OAuth2 keep-alive

English | [中文](DESIGN.zh.md)

Read this before changing the login flow. It assumes you know the OAuth2 web flow and GitHub
Actions; day-to-day use is in [user guide](USER.md).

This doc records the design trade-offs of the keep-alive script: which parts are
"server-side facts" (change with official revisions) and which are stable design, and which
operational action each failure path maps to. Usage: [user guide](USER.md).

## Goals and non-goals

**Goals**

1. Keep a **successful login session** alive for the kept account (the session cookie never
   expires);
2. Evidence of "activity": one **real access to the storage server per day** (PROPFIND on the
   WebDAV root), not just "opening the door";
3. **Zero resident cost**: no local cron, no Docker, no self-hosted server — it runs on GitHub
   Actions;
4. **Failures must be visible**: any step fails → non-zero exit code → GHA run goes red +
   notification.

**Non-goals**

- No file sync / mount (that is rclone's territory; this repo only does "keep-alive");
- No push notification service (email/WeChat go through GHA's built-in notifications; the
  script stays pure);
- No storing of user files, no writes of any kind (PROPFIND is read-only).

## Why OAuth2 login instead of WebDAV-only

**Core problem**: InfiniCLOUD's WebDAV server **does not verify passwords** (it trusts
existing session credentials), so "periodic WebDAV probes" cannot replace "periodic login" —
after the session expires, a WebDAV probe just gets 401, and 401 does not refresh the session.

**Conclusion**: the atomic action of keep-alive is **one complete OAuth2 login flow** (produces
a new session cookie); the WebDAV PROPFIND is an added "trace of storage use"; only doing both
constitutes complete keep-alive.

Login flow (**server-side facts**; the `SVC` table holds only "entry"-level endpoints, form
details are parsed at runtime):

1. `GET https://infini-cloud.net/en/modules/teracloudsso/` (follow 302) → 200 login form page
   (since 2026-12 the SSO backend is Keycloak: `sso.infinicloud.com/realms/one`; form fields
   `username`/`password` + hidden `rememberMe`/`credentialId`, action carries `session_code`;
   the legacy form fields are `id`/`password`, both parseable)
2. `POST` the parsed form action `{username: account, password: password, hidden/checkbox
   fields kept as-is}`
   → 302 into the authorization redirect chain (legacy behavior)
   → or 200 + email passcode form (`kc-otp-login-form`, added 2026-12)
3. [Only if 2 lands on the passcode form] fetch the verification code from the account's
   mailbox via IMAP and submit it back (IMAP auth code `INFINICLOUD_IMAP_AUTH`; poll every
   10 s, up to 600 s, scan the latest 10 INBOX mails, read-only, never delete)
4. Follow the 302 chain (≤ `MAX_REDIRECTS = 8` hops; a 200 in the chain containing a password
   form = bounced back to the login page; non-200/30x = broken chain)
5. `GET https://infini-cloud.net/en/modules/mypage/usage/`
   → 200 + HTML containing at least one marker of "My Page / Logout / user_id / usage"

**Step 5 is the key design point**: steps 1–4 succeeding only proves "the flow ran" — being
bounced back to the login page also produces a complete 302 chain. Only by requesting a
**protected My Page** and verifying the returned HTML markers can you prove the session was
really established. This step is the safety net for "did the official side change step 2?".

**Passcode generic parsing** (`_find_otp_form` + `_extract_otp_code`): step 3's form location
and code extraction are structural, not text-based — an input with `name="emailCode"`
identifies the passcode form; the code prefers a 6-digit number adjacent to a
passcode/verification/otp keyword, else the sole 6-digit number in the mail (tightened to
6-digit-only in the 2026-12 audit: 4/5/7/8-digit numbers in the same window are more likely
order/tracking numbers, and mis-submission triggers a server cooldown). Mail title/body
revisions only affect the "keyword table", not the flow.

**Form generic parsing** (`_find_login_form`): no hardcoded field names. Find the first
`<form>` containing a `type=password` input; hidden/checkbox/radio/submit values are carried
into the payload as-is; the username/password field names match against the candidate table
(`USERNAME_FIELDS`, `password`); on mismatch, report "form revision" and list the current
input names — adaptation is done from the log alone, no code dive. The 2026-12 Keycloak
migration (`id`→`username`, new SSO domain, new hidden fields) was caught up with **zero code
changes** by this mechanism.

## Failure matrix

Every step failure → `LoginFailed(step, reason)` or `ProbeFailed` → `main` returns with the
exit code → GHA run goes red.

| Failure point | Exception | Exit code | Typical cause | Fix point |
|:--:|---|:--:|---|---|
| network | `LoginFailed(0)` | 1 | runner egress IP throttled, DNS flap | just re-run; if persistent, check GHA egress IP |
| step 1 | `LoginFailed(1)` | 1 | SSO entry changed; or login page revised without a password form | `SVC["sso_entry"]`; inspect the HTML for the new form |
| step 2 | `LoginFailed(2)` | 1 | wrong credentials; or the form gained new fields / human verification (the log lists the current field names) | check the password; add new fields to the payload |
| step 3 | `LoginFailed(3)` | 1 | IMAP auth code not set; or no code received/parsed within 600 s (mail format changed, IMAP credentials wrong) | generate the auth code per [mail passcode](USER.md#mail-passcode); check today's mail subjects listed in the log |
| step 4 | `LoginFailed(4)` | 1 | redirect chain broken (non-200/30x), over 8 hops, or landed back on the login form | align with the official current flow |
| step 5 | `LoginFailed(5)` | 1 | bounced back to the login page (bad credentials / session invalid) | `oauth_login` step-5 marker list |
| WebDAV | `ProbeFailed` | 2 | 401 = bad credentials; 5xx = server-side | `INFINICLOUD_WEBDAV_PASS` secret / server status |
| config | `SystemExit` | 3 | `INFINICLOUD_ACCOUNTS` unset or malformed | GitHub Secrets |

**Design trade-offs**:

- **A single account's failure does not stop the run**: with multiple accounts, a failure is
  recorded in `failed` and the next account continues; exit only after all accounts finish
  (one log shows the whole picture).
- **Exit codes are three-tiered**, not all 1: distinguishes "login broke" from "WebDAV broke";
  the exit code tells you where to look without reading the whole log.
- **Step 5 unknown markers do not error out**: the HTML marker list goes stale; prefer a
  WARNING for human confirmation over false kills (a false negative costs more than a false
  positive).
- **The passcode is a conditional step**: when the server does not request it, step 3 is
  skipped and IMAP credentials need not be set; when it does request it but nothing is
  configured, a clear error is raised (no silent failure into steps 4/5).

## Deployment model

### Why GitHub Actions instead of local cron

| Dimension | GHA | Local cron / Docker |
|---|---|---|
| Zero resident cost | yes — 2000 free minutes/month (private; public unlimited), this workflow ~3–4 min/day normally (worst ~40) | no — the machine must stay online 24 h |
| Available from multiple devices | yes — the repo can live anywhere; run status viewable from a phone | no — tied to one machine |
| Failure visibility | yes — run goes red + notification inbox/email | you wire up notifications yourself |
| Password safety | yes — stored in Secrets (encrypted) | plaintext in crontab/Dockerfile |
| Timezone | `CRON_TZ: Asia/Shanghai` + `0 2 * * *`, written directly in Beijing time | same |

**Sole cost**: depends on GHA runner egress IPs not being throttled by the official side
(not observed so far).

## Network stack

1. **`LegacyTLSAdapter`**: InfiniCLOUD's CDN nodes have strict OpenSSL configuration; the
   default Python `ssl` context fails the handshake (the upstream project hit the same issue).
   Solution: inject a custom SSL context (SECLEVEL=1, SSLv2/v3 disabled, TLSv1.2 minimum)
   into `HTTPSAdapter` — **only the TLS parameters change; certificate validation is NOT
   disabled** (certifi fallback for macOS without system roots).
2. **Per-account independent `Session` + cookie pool**: accounts never interfere; one
   account's 401/exception does not pollute the next account's connection pool.

**Retry**: `urllib3.Retry(total=3, backoff_factor=1, status_forcelist=(429, 500, 502, 503,
504))`; applies to idempotent GET only — POST (login) is not auto-retried: a successful login
is **at-most-once** semantics, and retrying could create a duplicate session.

## Maintenance checklist

Ordered by "cost of change", highest first:

| What changes | Where in the code | How to notice |
|---|---|---|
| SSO entry / My Page address | `SVC` table (top of file, centralized, only 2 entries) | steps 1/4 fail |
| Login form fields (`_find_login_form` generic parsing, usually **no change needed**) | `USERNAME_FIELDS` candidate table + parser | step 2 fails and the log lists the form field names |
| Email passcode mail format | `_extract_otp_code` keyword table + `OTP_SUBJECT_RE`/`OTP_SENDER_RE` | step 3 times out and lists today's mail subjects |
| IMAP endpoint/credentials | `INFINICLOUD_IMAP_HOST/USER/AUTH` Secrets | step 3 code fetch fails |
| My Page success markers | `oauth_login` step-5 marker list | step 5 logs a WARNING |
| WebDAV credentials | `INFINICLOUD_WEBDAV_*` Secrets | probe returns 401 |

The official site **changed its authentication system on 2026-07-07** (forced password
reset), **moved the SSO backend to Keycloak in 2026-12**, and **added the email passcode
step in 2026-12**, so treat this maintenance checklist as a routine item; generic parsing
reduces most revision cost to "read the log" level.

## Test strategy

| Layer | Tool | Coverage | Cost |
|---|---|---|---|
| Offline unit tests | `unittest` + `unittest.mock` | 74 cases: 200/302 branch per step, login form parsing (Keycloak/legacy/no-password/relative action), passcode form parse / code extraction / IMAP config, redirect chain anomalies, PROPFIND status mapping, `ACCOUNTS` parsing edge cases, exit codes, TLS parameters | 0 (no network) |
| Smoke | GHA manual trigger | real network + real accounts | automatic daily |

**The unit tests mock `requests.Session`, not `requests` itself**: that way the real
construction logic of `new_session()` / `Retry` / `LegacyTLSAdapter` is exercised too; only
the "HTTP happens" step is cut.

## Security model

- Passwords exist **only** in GitHub Secrets (platform-encrypted) and the local gitignored
  `config.json`; the repo code can be fully public.
- The script **does not persist** any password (GHA runners are stateless; a fresh container
  per run).
- The WebDAV PROPFIND is a **read-only** operation: no files, no cost.
- **Multi-account isolation at the code level**: per-account Session/cookie pool; one
  account's failure does not affect the others. But multiple accounts usually share one
  `INFINICLOUD_ACCOUNTS` secret, and **a leak of that secret exposes every account inside** —
  for stronger isolation, split secrets per account, deploy separate repos, and run each with
  `--accounts`.
- **WebDAV probe is https-only**: `probe_webdav` validates the scheme before sending; a
  non-`https://` URL is a direct `ProbeFailed` — Basic credentials never travel in the clear
  (2026-12 audit hardening).
- **The code-fetch keyword window accepts 6 digits only**: order/tracking numbers of other
  lengths are not candidates, preventing mis-submission from triggering a server cooldown
  (2026-12 audit hardening).
