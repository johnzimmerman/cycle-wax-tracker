"""
Wax Chain Mileage Tracker — Firebase Cloud Functions
"""
import logging
import secrets
import smtplib
import email.mime.multipart
import email.mime.text
from datetime import datetime, timezone
from typing import Optional

import firebase_admin
from firebase_admin import firestore
from firebase_functions import scheduler_fn, https_fn
from firebase_functions.params import SecretParam, StringParam, IntParam
from itsdangerous import URLSafeTimedSerializer, SignatureExpired, BadSignature
import requests

if not firebase_admin._apps:
    firebase_admin.initialize_app()

logger = logging.getLogger(__name__)

# ── Secrets (from Google Secret Manager) ────────────────────────────────────
STRAVA_CLIENT_SECRET = SecretParam("STRAVA_CLIENT_SECRET")
SMTP_PASSWORD = SecretParam("SMTP_PASSWORD")
RESET_SECRET = SecretParam("RESET_SECRET")

# ── Non-secret params (from .env / Firebase Functions environment) ───────────
STRAVA_CLIENT_ID = StringParam("STRAVA_CLIENT_ID")
STRAVA_BIKE_GEAR_ID = StringParam("STRAVA_BIKE_GEAR_ID")
EMAIL_FROM = StringParam("EMAIL_FROM")
EMAIL_TO = StringParam("EMAIL_TO")
SMTP_HOST = StringParam("SMTP_HOST")
SMTP_PORT = IntParam("SMTP_PORT")
SMTP_USER = StringParam("SMTP_USER")
PUBLIC_BASE_URL = StringParam("PUBLIC_BASE_URL")
WARN_THRESHOLD_MI = IntParam("WARN_THRESHOLD_MI")
ALERT_THRESHOLD_MI = IntParam("ALERT_THRESHOLD_MI")
ESCALATION_STEP_MI = IntParam("ESCALATION_STEP_MI")

# ── Constants ────────────────────────────────────────────────────────────────
STRAVA_TOKEN_URL = "https://www.strava.com/oauth/token"
STRAVA_ACTIVITIES_URL = "https://www.strava.com/api/v3/athlete/activities"
METERS_PER_MILE = 1609.344
STATE_COLLECTION = "state"
STATE_DOC_ID = "singleton"
RIDES_COLLECTION = "counted_rides"
RESET_TOKEN_MAX_AGE = 60 * 24 * 3600  # 60 days in seconds


# ── Helpers ──────────────────────────────────────────────────────────────────

def _get_db() -> firestore.Client:
    return firestore.client()


def refresh_strava_token(db: firestore.Client, client_id: str, client_secret: str) -> str:
    """Exchange refresh token for a fresh access token; rotate both tokens in Firestore."""
    state_ref = db.collection(STATE_COLLECTION).document(STATE_DOC_ID)
    state = state_ref.get().to_dict() or {}

    refresh_token = state.get("strava_refresh_token")
    if not refresh_token:
        raise RuntimeError("No Strava refresh token found in Firestore. Run scripts/auth.py first.")

    # Reuse existing access token if it's still valid (with 5-min buffer)
    expires_at = state.get("strava_access_token_expires_at")
    now_epoch = datetime.now(timezone.utc).timestamp()
    if isinstance(expires_at, (int, float)) and expires_at > now_epoch + 300:
        return state["strava_access_token"]

    resp = requests.post(STRAVA_TOKEN_URL, data={
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }, timeout=30)
    resp.raise_for_status()
    data = resp.json()

    state_ref.update({
        "strava_refresh_token": data["refresh_token"],
        "strava_access_token": data["access_token"],
        "strava_access_token_expires_at": data["expires_at"],
    })

    logger.info("Strava token refreshed", extra={
        "refreshed_at": datetime.now(timezone.utc).isoformat(),
        "expires_at": datetime.fromtimestamp(data["expires_at"], tz=timezone.utc).isoformat(),
    })
    return data["access_token"]


def fetch_new_activities(access_token: str, after_epoch: int, gear_id: str) -> list[dict]:
    """Page through Strava activities newer than after_epoch, returning only those on gear_id."""
    matching = []
    page = 1
    while True:
        resp = requests.get(STRAVA_ACTIVITIES_URL, headers={
            "Authorization": f"Bearer {access_token}",
        }, params={
            "after": after_epoch,
            "per_page": 100,
            "page": page,
        }, timeout=30)
        resp.raise_for_status()
        batch = resp.json()
        if not batch:
            break
        for activity in batch:
            if activity.get("gear_id") == gear_id:
                matching.append(activity)
        if len(batch) < 100:
            break
        page += 1
    return matching


def compute_thresholds_to_notify(
    prev_miles: float,
    new_miles: float,
    notifications_sent: list[str],
    warn_mi: int,
    alert_mi: int,
    escalation_step: int,
) -> list[dict]:
    """Return threshold dicts for any newly-crossed thresholds not yet notified."""
    to_notify = []

    if new_miles >= warn_mi and "warn" not in notifications_sent:
        to_notify.append({"key": "warn", "miles": warn_mi, "type": "warning"})

    if new_miles >= alert_mi and "alert" not in notifications_sent:
        to_notify.append({"key": "alert", "miles": alert_mi, "type": "alert"})

    if new_miles >= alert_mi:
        steps = int((new_miles - alert_mi) / escalation_step)
        for i in range(1, steps + 1):
            esc_miles = alert_mi + i * escalation_step
            esc_key = f"esc_{esc_miles}"
            if esc_key not in notifications_sent:
                to_notify.append({"key": esc_key, "miles": esc_miles, "type": "escalation"})

    return to_notify


def build_email_content(
    cumulative_miles: float,
    thresholds: list[dict],
    reset_url: str,
    warn_mi: int,
    alert_mi: int,
    escalation_step: int,
) -> tuple[str, str]:
    """Return (subject, html_body) for a consolidated threshold notification."""
    highest = max(thresholds, key=lambda t: t["miles"])

    if highest["type"] == "warning":
        subject = f"Wax chain: approaching re-wax point ({cumulative_miles:.1f} mi)"
        headline = f"Approaching re-wax point — ~{alert_mi - warn_mi} miles to go"
    elif highest["type"] == "alert":
        subject = f"Wax chain: time to re-wax! ({cumulative_miles:.1f} mi)"
        headline = "Time to re-wax your chain"
    else:
        subject = f"Wax chain: {cumulative_miles:.1f} mi — please re-wax soon"
        headline = f"It's been {cumulative_miles:.1f} miles — please re-wax soon"

    # Next threshold
    if cumulative_miles < warn_mi:
        next_threshold = warn_mi
    elif cumulative_miles < alert_mi:
        next_threshold = alert_mi
    else:
        steps = int((cumulative_miles - alert_mi) / escalation_step) + 1
        next_threshold = alert_mi + steps * escalation_step

    html = f"""<!DOCTYPE html>
<html>
<body style="font-family: sans-serif; max-width: 600px; margin: 0 auto; padding: 20px;">
  <h2 style="color: #e06c00;">{headline}</h2>
  <table style="width: 100%; border-collapse: collapse; margin: 16px 0;">
    <tr>
      <td style="padding: 8px; border: 1px solid #ddd;"><strong>Miles this cycle</strong></td>
      <td style="padding: 8px; border: 1px solid #ddd;">{cumulative_miles:.1f}</td>
    </tr>
    <tr>
      <td style="padding: 8px; border: 1px solid #ddd;"><strong>Next notification at</strong></td>
      <td style="padding: 8px; border: 1px solid #ddd;">{next_threshold} mi</td>
    </tr>
  </table>
  <p>
    <a href="{reset_url}"
       style="display: inline-block; background: #0070f3; color: white; padding: 12px 24px;
              border-radius: 6px; text-decoration: none; font-weight: bold;">
      I've re-waxed — reset the counter
    </a>
  </p>
  <p style="color: #888; font-size: 12px;">
    Clicking the button above takes you to a confirmation page.
    The counter is <strong>not</strong> reset until you click "Confirm" on that page.
  </p>
</body>
</html>"""
    return subject, html


def send_email(
    smtp_host: str,
    smtp_port: int,
    smtp_user: str,
    smtp_password: str,
    from_addr: str,
    to_addr: str,
    subject: str,
    html_body: str,
) -> Optional[str]:
    """Send an HTML email via SMTP/STARTTLS. Returns Message-ID if present."""
    msg = email.mime.multipart.MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = to_addr
    msg.attach(email.mime.text.MIMEText(html_body, "html"))

    with smtplib.SMTP(smtp_host, smtp_port, timeout=30) as server:
        server.ehlo()
        server.starttls()
        server.login(smtp_user, smtp_password)
        server.sendmail(from_addr, [to_addr], msg.as_string())

    return msg.get("Message-ID")


def make_reset_token(secret: str, athlete_id: str) -> str:
    s = URLSafeTimedSerializer(secret)
    return s.dumps({"athlete_id": str(athlete_id), "nonce": secrets.token_hex(16)})


def verify_reset_token(secret: str, token: str) -> dict:
    """Raises SignatureExpired or BadSignature on failure."""
    s = URLSafeTimedSerializer(secret)
    return s.loads(token, max_age=RESET_TOKEN_MAX_AGE)


# ── Firestore transactions ────────────────────────────────────────────────────

@firestore.transactional
def _transact_check_and_update(
    transaction,
    db: firestore.Client,
    activities: list[dict],
    now_ts: datetime,
    warn_mi: int,
    alert_mi: int,
    escalation_step: int,
) -> dict:
    """Atomically read state, deduplicate rides, write new rides, update state."""
    state_ref = db.collection(STATE_COLLECTION).document(STATE_DOC_ID)
    state_snap = state_ref.get(transaction=transaction)
    state = state_snap.to_dict() if state_snap.exists else {}

    current_cycle_id = state.get("current_cycle_id", 1)
    cumulative_miles = float(state.get("cumulative_miles", 0.0))
    notifications_sent = list(state.get("notifications_sent", []))

    miles_added = 0.0
    rides_to_count = []

    for activity in activities:
        activity_id = str(activity["id"])
        ride_ref = db.collection(RIDES_COLLECTION).document(activity_id)
        ride_snap = ride_ref.get(transaction=transaction)
        if ride_snap.exists and ride_snap.to_dict().get("cycle_id") == current_cycle_id:
            continue
        distance_mi = activity["distance"] / METERS_PER_MILE
        miles_added += distance_mi
        rides_to_count.append((activity_id, activity, distance_mi))

    new_cumulative = cumulative_miles + miles_added
    thresholds_to_notify = compute_thresholds_to_notify(
        cumulative_miles, new_cumulative, notifications_sent,
        warn_mi, alert_mi, escalation_step,
    )

    for activity_id, activity, distance_mi in rides_to_count:
        ride_ref = db.collection(RIDES_COLLECTION).document(activity_id)
        transaction.set(ride_ref, {
            "cycle_id": current_cycle_id,
            "start_date": activity.get("start_date"),
            "distance_miles": distance_mi,
            "counted_at": now_ts,
        })

    new_notifications_sent = notifications_sent + [t["key"] for t in thresholds_to_notify]
    update_data = {
        "cumulative_miles": new_cumulative,
        "last_check_at": now_ts,
        "notifications_sent": new_notifications_sent,
    }
    if state_snap.exists:
        transaction.update(state_ref, update_data)
    else:
        transaction.set(state_ref, {**update_data, "current_cycle_id": 1})

    return {
        "rides_added": len(rides_to_count),
        "miles_added": miles_added,
        "prev_cumulative": cumulative_miles,
        "new_cumulative": new_cumulative,
        "thresholds_to_notify": thresholds_to_notify,
        "athlete_id": str(state.get("athlete_id", "")),
        "last_check_at_prev": state.get("last_check_at"),
    }


@firestore.transactional
def _transact_reset(transaction, state_ref, token_nonce: str) -> tuple[str, int, float]:
    """Zero the mileage counter. Returns (status, new_cycle_id, prior_miles)."""
    state_snap = state_ref.get(transaction=transaction)
    state = state_snap.to_dict() if state_snap.exists else {}

    old_cycle_id = state.get("current_cycle_id", 1)
    prior_miles = float(state.get("cumulative_miles", 0.0))
    consumed = list(state.get("consumed_reset_tokens", []))

    if token_nonce in consumed:
        return "already_reset", old_cycle_id, prior_miles

    new_cycle_id = old_cycle_id + 1
    transaction.update(state_ref, {
        "cumulative_miles": 0.0,
        "current_cycle_id": new_cycle_id,
        "notifications_sent": [],
        "consumed_reset_tokens": consumed + [token_nonce],
    })
    return "reset", new_cycle_id, prior_miles


# ── Core check logic (shared between Cloud Function and local scripts) ────────

def run_check(db: firestore.Client, config: dict) -> dict:
    """
    Fetch new Strava rides, update mileage, determine notifications needed.
    Returns the result dict from _transact_check_and_update.
    """
    client_id = config["strava_client_id"]
    client_secret = config["strava_client_secret"]
    gear_id = config["strava_bike_gear_id"]
    warn_mi = int(config.get("warn_threshold_mi", 180))
    alert_mi = int(config.get("alert_threshold_mi", 200))
    escalation_step = int(config.get("escalation_step_mi", 25))

    # Read last_check_at before entering the transaction (network call below)
    state = db.collection(STATE_COLLECTION).document(STATE_DOC_ID).get().to_dict() or {}
    last_check_at = state.get("last_check_at")
    if last_check_at and hasattr(last_check_at, "timestamp"):
        after_epoch = int(last_check_at.timestamp())
    elif isinstance(last_check_at, (int, float)):
        after_epoch = int(last_check_at)
    else:
        # First run: go back 90 days
        after_epoch = int(datetime.now(timezone.utc).timestamp()) - 90 * 86400

    access_token = refresh_strava_token(db, client_id, client_secret)
    activities = fetch_new_activities(access_token, after_epoch, gear_id)

    logger.info(f"Fetched {len(activities)} rides on gear {gear_id} since epoch {after_epoch}")

    now_ts = datetime.now(timezone.utc)
    txn = db.transaction()
    result = _transact_check_and_update(
        txn, db, activities, now_ts, warn_mi, alert_mi, escalation_step
    )

    logger.info("Mileage updated", extra={
        "rides_found": len(activities),
        "rides_added": result["rides_added"],
        "miles_added": result["miles_added"],
        "prev_cumulative": result["prev_cumulative"],
        "new_cumulative": result["new_cumulative"],
        "last_check_at_prev": str(result["last_check_at_prev"]),
    })
    return result


# ── Cloud Functions ───────────────────────────────────────────────────────────

@scheduler_fn.on_schedule(
    schedule="every day 03:00",
    timezone="America/Chicago",
    secrets=[STRAVA_CLIENT_SECRET, SMTP_PASSWORD, RESET_SECRET],
)
def check_mileage(event: scheduler_fn.ScheduledEvent) -> None:
    db = _get_db()
    config = {
        "strava_client_id": STRAVA_CLIENT_ID.value,
        "strava_client_secret": STRAVA_CLIENT_SECRET.value,
        "strava_bike_gear_id": STRAVA_BIKE_GEAR_ID.value,
        "warn_threshold_mi": WARN_THRESHOLD_MI.value,
        "alert_threshold_mi": ALERT_THRESHOLD_MI.value,
        "escalation_step_mi": ESCALATION_STEP_MI.value,
    }

    result = run_check(db, config)

    if not result["thresholds_to_notify"]:
        return

    # Re-read athlete_id from state (written by auth.py)
    state = db.collection(STATE_COLLECTION).document(STATE_DOC_ID).get().to_dict() or {}
    athlete_id = str(state.get("athlete_id", "unknown"))

    reset_token = make_reset_token(RESET_SECRET.value, athlete_id)
    reset_url = f"{PUBLIC_BASE_URL.value}/reset?token={reset_token}"

    subject, html_body = build_email_content(
        result["new_cumulative"],
        result["thresholds_to_notify"],
        reset_url,
        int(WARN_THRESHOLD_MI.value),
        int(ALERT_THRESHOLD_MI.value),
        int(ESCALATION_STEP_MI.value),
    )

    msg_id = send_email(
        smtp_host=SMTP_HOST.value,
        smtp_port=int(SMTP_PORT.value),
        smtp_user=SMTP_USER.value,
        smtp_password=SMTP_PASSWORD.value,
        from_addr=EMAIL_FROM.value,
        to_addr=EMAIL_TO.value,
        subject=subject,
        html_body=html_body,
    )

    logger.info("Notification email sent", extra={
        "thresholds": [t["key"] for t in result["thresholds_to_notify"]],
        "cumulative": result["new_cumulative"],
        "recipient": EMAIL_TO.value,
        "message_id": msg_id,
    })


@https_fn.on_request(secrets=[RESET_SECRET])
def reset(req: https_fn.Request) -> https_fn.Response:
    """GET /reset — validate token, show confirmation page. Never mutates state."""
    if req.method != "GET":
        return https_fn.Response("Method not allowed", status=405)

    token = req.args.get("token", "")
    try:
        verify_reset_token(RESET_SECRET.value, token)
    except SignatureExpired:
        return https_fn.Response(
            _error_page("This reset link has expired (links are valid for 60 days)."),
            status=400, content_type="text/html",
        )
    except (BadSignature, Exception):
        return https_fn.Response(
            _error_page("Invalid reset link."),
            status=400, content_type="text/html",
        )

    db = _get_db()
    state = db.collection(STATE_COLLECTION).document(STATE_DOC_ID).get().to_dict() or {}
    cumulative = float(state.get("cumulative_miles", 0.0))

    confirm_url = f"{PUBLIC_BASE_URL.value}/reset_confirm"
    html = f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>Confirm re-wax reset</title>
</head>
<body style="font-family: sans-serif; max-width: 520px; margin: 60px auto; padding: 20px;">
  <h2>Confirm chain re-wax</h2>
  <p>Current cycle mileage: <strong>{cumulative:.1f} mi</strong></p>
  <p>
    Click the button below to confirm you have re-waxed your chain and reset the counter.
    The counter is <strong>not</strong> reset until you click the button.
  </p>
  <form method="POST" action="{confirm_url}">
    <input type="hidden" name="token" value="{token}">
    <button type="submit"
            style="background: #0070f3; color: white; padding: 14px 28px;
                   border: none; border-radius: 6px; font-size: 16px; cursor: pointer;">
      Confirm re-wax &mdash; reset counter
    </button>
  </form>
</body>
</html>"""
    return https_fn.Response(html, content_type="text/html")


@https_fn.on_request(secrets=[RESET_SECRET])
def reset_confirm(req: https_fn.Request) -> https_fn.Response:
    """POST /reset_confirm — validate token, atomically zero counter."""
    if req.method != "POST":
        return https_fn.Response("Method not allowed", status=405)

    token = req.form.get("token", "")
    try:
        payload = verify_reset_token(RESET_SECRET.value, token)
    except SignatureExpired:
        return https_fn.Response(
            _error_page("This reset link has expired."),
            status=400, content_type="text/html",
        )
    except (BadSignature, Exception):
        return https_fn.Response(
            _error_page("Invalid reset link."),
            status=400, content_type="text/html",
        )

    db = _get_db()
    state_ref = db.collection(STATE_COLLECTION).document(STATE_DOC_ID)
    txn = db.transaction()
    token_nonce = payload.get("nonce", token[:16])
    status, new_cycle_id, prior_miles = _transact_reset(txn, state_ref, token_nonce)

    if status == "already_reset":
        logger.info("Reset link replayed (already consumed)", extra={
            "token_fingerprint": token[:8],
        })
        html = """<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><title>Already reset</title></head>
<body style="font-family: sans-serif; max-width: 520px; margin: 60px auto; padding: 20px;">
  <h2>Counter already reset</h2>
  <p>This reset link has already been used. Your mileage counter is currently at 0.</p>
</body>
</html>"""
        return https_fn.Response(html, content_type="text/html")

    logger.info("Counter reset", extra={
        "cycle_id_prev": new_cycle_id - 1,
        "cycle_id_new": new_cycle_id,
        "prior_miles": prior_miles,
        "token_fingerprint": token[:8],
    })

    html = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><title>Counter reset</title></head>
<body style="font-family: sans-serif; max-width: 520px; margin: 60px auto; padding: 20px;">
  <h2 style="color: #00a651;">Counter reset &#10003;</h2>
  <p>Your wax chain mileage counter has been reset.</p>
  <table style="border-collapse: collapse; margin-top: 12px;">
    <tr>
      <td style="padding: 6px 20px 6px 0;"><strong>Miles this cycle (cleared):</strong></td>
      <td>{prior_miles:.1f} mi</td>
    </tr>
    <tr>
      <td style="padding: 6px 20px 6px 0;"><strong>New cycle:</strong></td>
      <td>#{new_cycle_id}</td>
    </tr>
  </table>
  <p style="margin-top: 24px;">Happy riding!</p>
</body>
</html>"""
    return https_fn.Response(html, content_type="text/html")


def _error_page(message: str) -> str:
    return f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><title>Error</title></head>
<body style="font-family: sans-serif; max-width: 520px; margin: 60px auto; padding: 20px;">
  <h2 style="color: #c00;">Error</h2>
  <p>{message}</p>
</body>
</html>"""
