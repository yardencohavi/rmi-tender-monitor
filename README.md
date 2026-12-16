# RMI tender monitor

Checks the Israel Land Authority (רשות מקרקעי ישראל) tenders API every 30 minutes and emails
newly published tender results (winners and winning amounts). Runs for free on GitHub Actions; no
server, database or local computer needed.

By default only results are emailed. New tenders are still tracked (so their results are caught
later), and emails about them can be turned on by setting the repository variable
`NOTIFY_NEW_TENDERS` to `true` (Settings → Secrets and variables → Actions → Variables).

## How it works

Each run (`monitor.py`):

1. Downloads the full tender list from RMI's public API (`SearchApi/Search`, ~10,700 tenders, ~4.6 MB).
   The response is validated (a list of at least 5,000 well-formed records); a bad response never
   overwrites the saved state.
2. Compares it with the saved state, keyed by `MichrazID`:
   - **New tender**: an ID that was never seen before.
   - **Results candidate**: a tender whose status (`StatusMichraz`) changed to 5 (discussed by the
     tenders committee) or 6 (awaiting lottery / plot selection).
3. For each results candidate, fetches the tender details (`MichrazDetailsApi/Get`). Results count as
   published only when a lot lists a winner (`ShemZoche`) or winning amount (`SchumZchiya`). Candidates
   without winners are rechecked every run for up to 45 days.
4. Sends one Hebrew email with all new events (results only, unless `NOTIFY_NEW_TENDERS` is on),
   then marks them as sent.
5. Saves the state to the `state` branch.

On the very first run there is no saved state, so all existing tenders are recorded as the baseline
and no email is sent.

### Status codes (`StatusMichraz`)

From RMI's lookup table (`GeneralTablesApi`, table 237):

| Code | Meaning |
|---|---|
| 1 | מפורסם (published) |
| 2 | פתוח להגשת הצעות (open for bids) |
| 3 | טרם הוכרזו זוכים (winners not yet announced) |
| 4 | נדחה/מוקפא (rejected / frozen) |
| 5 | נדון בוועדת מכרזים (discussed by the tenders committee) |
| 6 | ממתין להגרלה/בחירת מגרשים (awaiting lottery / plot selection) |
| 7 | בוטל (cancelled) |

### Why the full list is downloaded every run

The API supports filters, but none is safe for change detection: publication dates are often earlier
than when a tender appears, status filters can't tell results from cancellations, and the committee
date (`VaadaDate`) does not mean results were published. The search must send `"ActiveMichraz": null`;
`false` silently drops all active tenders. One 4.6 MB request every 30 minutes is a light load, and
details are fetched only for tenders that change status, with a pause between requests.

### State

`state/state.json` on the `state` branch holds:

- `tenders`: last known status per tender (entries are never deleted, so a tender that briefly
  disappears from the API isn't reported as new again).
- `awaiting_results`: tenders in a result status whose winners aren't listed yet.
- `pending_notifications`: detected events not yet emailed, each with its detection time.
- `sent`: every delivered event and when it was delivered (prevents duplicates).
- `consecutive_failures`, `failure_alert_sent`, `baseline_at`, `last_success_at`.

The branch holds a single force-pushed commit to stay small; all history lives inside the file.

### Reliability

- API requests: 4 attempts with exponential backoff (5s, 10s, 20s), 90-second read timeout,
  SSL verification on (via `truststore`, which also works behind corporate TLS proxies).
- Email: 3 attempts. If delivery fails, events stay pending with their original detection time and
  are retried next run, and the run is marked as failed.
- After 3 consecutive failed checks, one error email is sent (retried if it can't be sent). It resets
  after the next successful check.
- Runs never overlap (`concurrency` group); a failed check or failed delivery fails the workflow run,
  so it shows in red in the Actions tab and GitHub emails the repo owner.

## Setup

### 1. Gmail App Password

1. Turn on 2-Step Verification for the sending Gmail account.
2. Create an app password at <https://myaccount.google.com/apppasswords>.

Never paste the app password anywhere except GitHub Secrets. If it leaks, delete it there and create
a new one.

### 2. GitHub Secrets

```bash
gh secret set EMAIL_SENDER      # sending Gmail address
gh secret set EMAIL_PASSWORD    # the 16-character app password
gh secret set EMAIL_RECIPIENT   # one or more addresses, comma-separated: a@gmail.com,b@gmail.com
```

Or in the repo: Settings → Secrets and variables → Actions → New repository secret.

### 3. Schedule

GitHub's built-in `schedule` trigger is unreliable (runs are often late or skipped, and for this repo
it didn't start at all on the first day), so the workflow is triggered by
[cron-job.org](https://cron-job.org) at minutes 4 and 34 of every hour (Asia/Jerusalem). The
workflow's own `schedule` stays as a backup; runs are queued, so the two never overlap.

The cron-job.org job sends:

- `POST https://api.github.com/repos/yardencohavi/rmi-tender-monitor/actions/workflows/monitor.yml/dispatches`
- Headers: `Accept: application/vnd.github+json`, `Authorization: Bearer <token>`,
  `X-GitHub-Api-Version: 2022-11-28`, `Content-Type: application/json`
- Body: `{"ref":"main"}` (a successful call returns HTTP 204)

The token is a fine-grained personal access token limited to this repository with only
**Actions: Read and write**. It is stored only in cron-job.org. Renew it before it expires
(GitHub → Settings → Developer settings → Fine-grained tokens); if it leaks, revoke it there.
cron-job.org emails you if the call fails.

## Testing

Unit tests (mocked API and SMTP, no network):

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests -t .
```

Send a sample results email from GitHub (uses the most recently decided tender and its real
winners, doesn't touch the state):

```bash
gh workflow run monitor.yml -f test_email=true
```

Run a check manually:

```bash
gh workflow run monitor.yml
```

Run locally (uses `state/state.json` in the working directory, which is git-ignored):

```bash
export EMAIL_SENDER=... EMAIL_RECIPIENT=...
read -s EMAIL_PASSWORD && export EMAIL_PASSWORD
.venv/bin/python monitor.py
```

`RMI connectivity check` (`connectivity-check.yml`) is a manual workflow that only checks that the
API is reachable from GitHub's runners.

## Costs and limits

- The repository is public, so GitHub Actions minutes are free and unlimited. A run takes about a
  minute, ~48 runs a day.
- Gmail allows ~500 emails a day from a personal account; this sends a few.
- **GitHub disables scheduled workflows in public repos after 60 days without repository activity.**
  GitHub emails a warning first. To re-enable: Actions tab → RMI tender monitor → Enable workflow, or
  push any commit to `main`.

## Files

| File | Purpose |
|---|---|
| `rmi_api.py` | API client: retries, validation, details, lookups |
| `detector.py` | Detects new tenders and results candidates |
| `state.py` | Loads and atomically saves the state file |
| `notifier.py` | Builds the Hebrew email and sends it through Gmail SMTP |
| `monitor.py` | One full run; `--test-email` sends a sample results email |
| `tests/test_monitor.py` | Unit tests with mock data |
