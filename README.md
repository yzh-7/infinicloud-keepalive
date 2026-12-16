# InfiniCLOUD Keep Alive

English | [中文](README.zh.md)

Read this before deploying to GitHub Actions. It assumes you can use git and the GitHub web UI; design trade-offs and the failure matrix are in [design doc](DESIGN.md), day-to-day operation in [user guide](USER.md).

Automatic keep-alive for InfiniCLOUD accounts: one simulated browser login per day, so the
account is not swept up by the official "long-term inactivity" handling (announced 2026-05),
plus an optional **read-only WebDAV probe** (PROPFIND) as an extra trace of storage use.

> The login flow is a server-side 5-step OAuth2 web behavior (step 3, the mail passcode,
> only happens when the server requests it; the script fetches the code via IMAP; since
> 2026-12 the SSO backend is Keycloak: `sso.infinicloud.com/realms/one`). Endpoints and
> form fields are server-side facts (public reverse-engineering writeups exist, e.g.
> [ikun5200/infini-cloud](https://github.com/ikun5200/infini-cloud)). This repo is an
> **independent rewrite**: the login form is parsed generically at runtime (field names and
> hidden fields follow the SSO implementation automatically), so most official revisions
> need no code changes; in the extreme case you only touch the `SVC` fact table at the top
> of `keep_alive.py`.

## Docs

- [user guide](USER.md) / [user guide (zh)](USER.zh.md) — deployment to day-to-day troubleshooting
- [design doc](DESIGN.md) / [design doc (zh)](DESIGN.zh.md) — flow trade-offs, failure matrix, maintenance checklist
- This file — quick start

## Files

| File | Description |
|---|---|
| `keep_alive.py` | All logic: 5-step OAuth2 login (generic runtime form parsing + IMAP mail-passcode fetch) + optional WebDAV PROPFIND + multi-account |
| `.github/workflows/keep_alive.yml` | Daily run at 02:00 Beijing time (`CRON_TZ: Asia/Shanghai`, cron written directly as `0 2 * * *`) + manual trigger |
| `tests/test_keep_alive.py` | Offline unit tests (74 cases, network mocked, runnable locally) |
| `requirements.txt` | requests / certifi / urllib3 |
| `.gitignore` | Excludes local `config.json` (contains passwords, never committed) |

## Deployment (3 steps)

1. Create a GitHub repo (public or private; secrets live only in GitHub Secrets) and push these files.
   Note: on the free plan, `on: schedule` **never fires in private repos** (official
   GitHub rule: cron triggers only for public repos or paid plans — this is not a delay
   issue). Private repo → click **Run workflow** manually every day; public repo → fully automatic.
2. In the repo, **Settings → Secrets and variables → Actions**, add:

   | Name | Value | Required |
   |------|-------|:---:|
   | `INFINICLOUD_ACCOUNTS` | `your-account:password`; multiple accounts comma-separated `a:1, b:2` | required |
   | `INFINICLOUD_WEBDAV_URL` | the WebDAV root URL noted on My Page → Apps Connection | optional |
   | `INFINICLOUD_WEBDAV_USER` | the WebDAV username | optional |
   | `INFINICLOUD_WEBDAV_PASS` | the WebDAV password (**may differ from the account password**) | optional |
   | `INFINICLOUD_IMAP_AUTH` | QQ Mail authorization code (16 chars, **not the mailbox login password**; how to generate: [mail passcode](USER.md#mail-passcode)) | required when the server requests a passcode |
   | `INFINICLOUD_IMAP_USER` | the mailbox that receives the code (full address, = the account's email) | required if AUTH is set (missing → startup error) |
   | `INFINICLOUD_IMAP_HOST` | default `imap.qq.com:993` | optional |

   All share the `INFINICLOUD_` prefix, so Secrets of other services can be partitioned
   by prefix in this repo later. `INFINICLOUD_ACCOUNTS` alone is enough to run (the
   WebDAV probe is skipped); if the server pops a mail-passcode step during login (since
   2026-12), you must also set `INFINICLOUD_IMAP_AUTH` + `INFINICLOUD_IMAP_USER`,
   otherwise step 3 fails with a clear error.
   **Multiple accounts**: put them all in `INFINICLOUD_ACCOUNTS`, comma-separated; each
   account gets its own Session and fails independently — one failure does not affect the others.
3. **Actions tab → Run workflow once manually**, and confirm the log ends with the final
   success line (`全部完成` — "all done", exit 0). After that, hands off: the cron runs
   automatically every day at 02:00.

## Failure notifications (zero-code tier)

The script returns a non-zero exit code on any failure; the workflow goes red, and then:

- **GitHub notification inbox / mobile app**: works out of the box; failed runs land in notifications
- **Email** (one checkbox): repo page → bell icon top-right → **Customize** →
  set **Builds** in the Email section to *All activity*; GitHub then emails you on every failure
- To push failure reasons to WeChat, extend the script (WxPusher / Bark / DingTalk, pick one)

## Exit codes

| Code | Meaning |
|---|---|
| 0 | All accounts logged in, and the WebDAV probe passed (or is unconfigured) |
| 1 | One or more account logins failed |
| 2 | All logins succeeded but the WebDAV probe failed |
| 3 | Configuration error (no valid account configured) |

## Troubleshooting (the log prints which step failed)

- **Step 1** (SSO entry did not land on the login form page) → the SSO entry URL changed
- **Step 2** (after POSTing the form, neither a 302 nor a passcode page) → wrong password,
  or the form gained a new field / human verification (the log lists the current field names —
  add them accordingly)
- **Step 3** (the mail-passcode step) → IMAP authorization code not configured; or no code
  received/parsed within 600 s
- **Step 4** (302 redirect chain anomaly) → chain broken mid-way / limit exceeded / landed back on the login page
- **Step 5** (bounced back to the login page) → bad credentials or no session established
- **exit 2** → wrong WebDAV credentials or the endpoint is down

Note: the official site shipped a new authentication system on 2026-07-07 (forced password
reset); in 2026-12 the SSO moved to Keycloak and a mail-passcode step was added (see
[mail passcode](USER.md#mail-passcode) for how to generate the authorization code). If it suddenly fails one day,
first open the official site in a phone browser and log in manually to see what changed on the page.

## Local debugging

```bash
pip install -r requirements.txt
# Option 1: environment variables
ACCOUNTS="id:pass" WEBDAV_URL="https://..." WEBDAV_USER="..." WEBDAV_PASS="..." python3 keep_alive.py
# Option 2: config.json (gitignored), then
python3 keep_alive.py --list               # list accounts
python3 keep_alive.py --accounts id1       # keep alive only id1
python3 keep_alive.py --no-probe           # skip the WebDAV probe
```

## Tests

```bash
python3 -m unittest discover -s tests -v    # 74 cases, offline, no network
```

Design trade-offs and which test covers each: [test strategy](DESIGN.md#test-strategy).

## Caveats

- Unofficial script that simulates web login; the official side may change the flow or block datacenter IPs at any time
- Passwords live in GitHub Secrets (encrypted); the repo can be public, but never write passwords into committed files
- Multi-account runs are automatically spaced 2 seconds apart (`INTER_ACCOUNT = 2`) to avoid hammering the server
