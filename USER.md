# User guide: InfiniCLOUD keep-alive

English | [中文](USER.zh.md)

Read this before your first deployment: from zero to a daily automatic keep-alive with failure
notifications, in about 10 minutes. Design rationale is in [design doc](DESIGN.md).

## Prerequisites

| Need | Note |
|---|---|
| 1 GitHub account | free-plan private repo: 2000 ubuntu runner minutes/month (public unlimited). This workflow has 2 jobs: 3–4 min/day normally (≈100–120 min/month), worst case ~40 min/day (~1200 min/month) with the passcode's three retry rounds — both within quota |
| 1 InfiniCLOUD account | the account to keep alive |
| (optional) WebDAV credentials | needed only for the extra trace of storage use; see [WebDAV probe](#webdav-probe) |

## Deploying to GitHub Actions

### Create the repo and push

```bash
cd infinicloud-keepalive
git remote add origin git@github.com:<your-user>/infinicloud-keepalive.git
git push -u origin main
```

Public or private repo both work — passwords live only in GitHub Secrets (encrypted storage),
never in the repo. Note: on the free plan, private-repo `on: schedule` **never fires**
(official GitHub rule: cron triggers only for public repos or paid plans — not a delay
issue); private repo → click **Run workflow** manually every day; public repo → fully
automatic.

### Configure secrets

Repo page → **Settings → Secrets and variables → Actions → New repository secret**:

| Name | Example | Required |
|---|---|:--:|
| `INFINICLOUD_ACCOUNTS` | `zhangsan:pass1234` (multiple accounts comma-separated: `a:1, b:2`) | required |
| `INFINICLOUD_WEBDAV_URL` | `https://xxx.infini-cloud.net/xxx/` (the WebDAV root from the Apps Connection page) | optional |
| `INFINICLOUD_WEBDAV_USER` | the WebDAV username | optional |
| `INFINICLOUD_WEBDAV_PASS` | the WebDAV password (may differ from the account password) | optional |
| `INFINICLOUD_IMAP_AUTH` | QQ Mail authorization code (16 chars, not the mailbox login password; see [Mail passcode](#mail-passcode)) | required when the server triggers the email passcode |
| `INFINICLOUD_IMAP_USER` | the mailbox that receives the code (= the account email, full address) | required if AUTH is set (missing → startup error) |
| `INFINICLOUD_IMAP_HOST` | default `imap.qq.com:993`; set only for non-QQ mail | optional |

All secrets share the `INFINICLOUD_` prefix, so other services' secrets can be partitioned
by prefix in this repo later. `INFINICLOUD_ACCOUNTS` alone is enough: it then only does
login keep-alive and skips the WebDAV probe automatically.

**Multiple accounts**: put them all in the same `INFINICLOUD_ACCOUNTS`, comma-separated.
Each account uses its own Session and cookie pool; one failure does not affect the others.
The WebDAV probe is global (one WebDAV credential set), corresponding to the primary account.

### Verify once manually

Repo page → **Actions** tab → *InfiniCLOUD Keep Alive* → **Run workflow**. The log ends with:

```text
[your-account] ✓ 登录成功，账号已保活
全部完成
```

### Set up failure notifications (one-time)

- **Mobile app / notification inbox**: on by default; failed runs land in GitHub notifications
- **Email**: bell icon top-right of the repo page → **Customize** → set **Builds** to
  *All activity* in the Email section

After that, nothing to do: the cron runs daily at 02:00 Beijing time; on failure GHA goes
red and the notifications arrive automatically.

## Running locally (debugging)

```bash
pip install -r requirements.txt

# environment variables (INFINICLOUD_ prefix wins; the bare unprefixed names are also read for local runs)
INFINICLOUD_ACCOUNTS="a:1" python3 keep_alive.py

# local config file (config.json is gitignored; passwords never enter the repo)
python3 keep_alive.py --list                 # list accounts
python3 keep_alive.py --accounts a          # run only named accounts
python3 keep_alive.py --no-probe           # skip the WebDAV probe
```

config.json format:

```json
{
  "accounts": [{"id": "a@x.com", "password": "1"}],
  "webdav": {"url": "https://...", "user": "a", "password": "1"},
  "mail": {"host": "imap.qq.com:993", "user": "a@x.com", "auth": "16-char auth code"}
}
```

Unit tests (offline, no network):

```bash
python3 -m unittest discover -s tests -v
```

## WebDAV probe

**Why**: the official 2026-05 announcement handles "long-term inactivity" accounts without
defining what counts as "active". Login is only "opening the door"; a real access to the
storage counts as "use". After a successful login the script sends one `PROPFIND` (read-only;
207 = pass) to the WebDAV root; it creates and modifies no files.

**Where the credentials come from**: log in to the official site → My Page →
**Apps Connection**; it lists the WebDAV URL / username / password (the password may differ
from the account password, and can be changed by you).

## Mail passcode

**Since 2026-12**, InfiniCLOUD login may pop an **email passcode** step after the
account/password submission (Keycloak OTP; the code is delivered to the account's mailbox).
The script fetches this mail via IMAP and submits it back:

1. Log in to QQ Mail (mail.qq.com)
2. **Settings → Account → POP3/IMAP/SMTP service → enable the IMAP service** (SMS verification
   required)
3. Click "generate authorization code" to get a **16-char authorization code** (not the QQ
   password, not the mailbox login password)
4. Put it in `INFINICLOUD_IMAP_AUTH` (locally: `mail.auth` in config.json)

Code-fetch behavior: the login script polls the INBOX's latest 10 mails every 10 s (full
search, newest first, matched to InfiniCLOUD by sender/subject; it does not rely on QQ's
unreliable SINCE filter), up to 600 s; **one IMAP connection is reused for the whole window**
(each poll re-searches and fetches, never re-logs in — QQ rate-limits IMAP logins, and
logging in every round would self-throttle); read-only INBOX, no mail is deleted. When no
authorization code is configured but the server requests a passcode, the script raises a
clear error at step 3 and exits 1.

## Troubleshooting

### By exit code

| Exit code | Meaning | Check first |
|:--:|---|---|
| 1 | One or more accounts failed to log in | the "step N failed" line in the log (table below); first log in manually from a phone browser to confirm whether the flow changed |
| 2 | Login ok, but the WebDAV probe failed | 401 → `INFINICLOUD_WEBDAV_PASS` is wrong; 5xx/timeout → server or network |
| 3 | Configuration error | the `INFINICLOUD_ACCOUNTS` secret is missing or malformed (must be `id:password`) |

### By failure step

The log prints `step N`; currently 5 steps, and step 3 only happens when the server requests the email passcode.

| Step | Symptom | Possible cause |
|:--:|---|---|
| 1 | SSO entry did not land on the login form page | the SSO entry URL changed; or the login page was revised without a password form (check the HTML) |
| 2 | After POSTing the form, neither a 302 nor a passcode page | wrong password; or the form gained new fields / human verification (the log lists the current field names — add them) |
| 3 | the email passcode step failed | 1) `INFINICLOUD_IMAP_AUTH` not set (or AUTH set but USER missing — startup error "auth code set but no mailbox address"); 2) no **new** code mail within 600 s — SMTP delivery of the code mail may lag 5+ minutes (the code itself is valid 15 minutes; the window already accounts for this); if the code was requested repeatedly in a short window, the server may temporarily stop issuing it — wait out the cooldown and re-run; 3) the mail format changed, or the IMAP credentials are wrong (the log lists the inbox subjects) |
| 4 | 302 redirect chain anomaly | chain broken (non-200/30x), over 8 hops, or landed back on the login form |
| 5 | bounced back to the login page | bad credentials or session not established |
| 0 | network error | transient network issue (still failing after retry); GHA runner egress IP throttled |

### FAQ

- **GHA shows red — is the script broken?** By design: any failure returns a non-zero exit
  code; red = go look at the notification/log; green = all fine.
- **cron did not fire at exactly 02:00?** Public repo: free GHA schedules are delayed
  (minutes to ~30 min late) — irrelevant for keep-alive. **Private + free plan: never
  fires** (official GitHub rule, `on: schedule` only for public repos or paid plans) — run
  **Run workflow** manually daily, or make the repo public.
- **Is the quota enough?** Free private repo: 2000 minutes/month; this workflow ~120
  minutes/month normally (2 jobs, 3–4 min/day), ~1200 minutes/month worst case — both fine.
  Public: unlimited. The quota resets on the 1st.
- **cron may skip repos that have not been pushed for a long time?** Known GitHub behavior:
  schedule tasks on long-inactive repos may be skipped. A manual Run monthly (or a push)
  keeps it alive.
- **Will it be throttled / banned?** The official side handles "inactivity" but makes no
  documented commitment on keep-alive frequency; once a day is gentle. Multi-account runs are
  spaced 2 s apart automatically.
- **Password safety?** Passwords exist only in GitHub Secrets (encrypted) and the local
  gitignored config.json; the repo files themselves can be fully public.
- **The official side changed the authentication system on 2026-07-07** (forced password
  reset), **moved SSO to Keycloak in 2026-12**, and added the **email passcode** step in
  2026-12 (see [Mail passcode](#mail-passcode), `sso.infinicloud.com`). If everything suddenly
  fails, suspect a server-side flow change first; the login form is parsed at runtime, so
  field renames (e.g. `id`→`username`) are followed automatically.

## Routine operations cadence

| Cadence | Action |
|---|---|
| Daily | nothing to do (cron) |
| On a failure notification | read the failing step in the GHA log → handle per the [By failure step](#by-failure-step) table |
| Quarterly | a manual Run to confirm the flow is alive; check the official site for revisions |
| After a major site revision | update the `SVC` table + step markers → run the unit tests → verify with a manual Run |
