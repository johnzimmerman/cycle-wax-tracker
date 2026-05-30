# Cycle Wax Tracker

A fully serverless Python app on Firebase that tracks miles on a wax-lubed bicycle chain and emails you when it's time to re-wax.

## How it works

1. A scheduled Cloud Function runs daily and polls the Strava API for new rides logged against a specific bike.
2. It accumulates mileage since the last re-wax and sends email notifications at configurable thresholds (default: warn at 180 mi, alert at 200 mi, escalate every 25 mi after that).
3. Every notification email includes a signed two-step reset link — click to confirm, then POST to commit — so email pre-fetchers can't accidentally reset your counter.

No home server, no tunnel, no always-on process. Everything runs as Cloud Functions for Firebase (Python 3.12+).

## Project structure

```
.
├── functions/
│   ├── main.py            # Cloud Functions: scheduled check, reset GET/POST
│   ├── requirements.txt
│   ├── .env.example       # Non-secret config template — copy to .env and fill in
│   └── .gitignore
├── scripts/
│   ├── auth.py            # One-time Strava OAuth flow (writes tokens to Firestore)
│   ├── status.py          # Print current tracker state from Firestore
│   ├── run_check_local.py # Run the daily check locally against live Firestore
│   ├── force_reset.py     # Force a counter reset without the email link
│   └── _env.py            # Loads functions/.env and functions/.env.local
├── firestore.rules
├── firestore.indexes.json
└── firebase.json
```

## Setup

### Prerequisites

- [Firebase CLI](https://firebase.google.com/docs/cli) (`npm install -g firebase-tools`)
- Python 3.12+
- A [Strava API application](https://www.strava.com/settings/api)
- A Gmail account (or other SMTP provider) for sending notifications
- Google Secret Manager enabled in your Firebase project

### 1. Firebase project

```bash
firebase login
firebase projects:create YOUR_PROJECT_ID
firebase use YOUR_PROJECT_ID
```

### 2. Environment config

```bash
cp functions/.env.example functions/.env
# Edit functions/.env with your Strava client ID, gear ID, email addresses, etc.

# Create functions/.env.local for local development secrets (gitignored):
# STRAVA_CLIENT_SECRET=...
# SMTP_PASSWORD=...
# RESET_SECRET=...  # python -c "import secrets; print(secrets.token_hex(32))"
```

In production, secrets go into Google Secret Manager:

```bash
echo -n "your-strava-secret" | gcloud secrets create STRAVA_CLIENT_SECRET --data-file=-
echo -n "your-smtp-password" | gcloud secrets create SMTP_PASSWORD --data-file=-
echo -n "your-reset-secret"  | gcloud secrets create RESET_SECRET --data-file=-
```

### 3. Strava OAuth (one time)

```bash
cd scripts
pip install -r requirements.txt
python auth.py
```

This opens a browser, completes the OAuth flow, and writes the refresh token into Firestore.

### 4. Deploy

```bash
cd functions
pip install -r requirements.txt
firebase deploy --only functions,firestore
```

### 5. Verify

```bash
python scripts/status.py    # check Firestore state
python scripts/run_check_local.py  # run the daily check manually
```

## Configuration

All non-secret config lives in `functions/.env` (committed) and `functions/.env.example` (template):

| Variable | Description | Default |
|---|---|---|
| `STRAVA_CLIENT_ID` | Your Strava app client ID | — |
| `STRAVA_BIKE_GEAR_ID` | Strava gear ID of the bike to track | — |
| `EMAIL_FROM` / `EMAIL_TO` | Sender and recipient addresses | — |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_USER` | SMTP server config | `smtp.gmail.com:587` |
| `PUBLIC_BASE_URL` | Base URL for reset links | Cloud Functions URL |
| `WARN_THRESHOLD_MI` | Miles to send early warning | `180` |
| `ALERT_THRESHOLD_MI` | Miles to send primary alert | `200` |
| `ESCALATION_STEP_MI` | Miles between escalation emails past the alert | `25` |

Secrets (`STRAVA_CLIENT_SECRET`, `SMTP_PASSWORD`, `RESET_SECRET`) are pulled from Google Secret Manager in production and from `functions/.env.local` locally.

## License

MIT
