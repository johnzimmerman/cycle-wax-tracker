"""
Wax Chain Mileage Tracker — Firebase Cloud Functions
"""
import hashlib
import hmac
import json
import logging
import secrets
import smtplib
import email.mime.multipart
import email.mime.text
from datetime import datetime, timezone
from typing import Optional

import firebase_admin
from firebase_admin import firestore
from firebase_functions import firestore_fn, https_fn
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
STRAVA_WEBHOOK_VERIFY_TOKEN = SecretParam("STRAVA_WEBHOOK_VERIFY_TOKEN")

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
STRAVA_ACTIVITY_URL = "https://www.strava.com/api/v3/activities/{}"
METERS_PER_MILE = 1609.344
STATE_COLLECTION = "state"
STATE_DOC_ID = "singleton"
RIDES_COLLECTION = "counted_rides"
WEBHOOK_EVENTS_COLLECTION = "webhook_events"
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
def _transact_update_ride_distance(
    transaction,
    db: firestore.Client,
    activity_id: str,
    new_distance_mi: float,
    warn_mi: int,
    alert_mi: int,
    escalation_step: int,
) -> Optional[dict]:
    """
    Atomically adjust cumulative miles when a counted ride's distance changes.
    Returns result dict or None if the ride is not in the current cycle.
    """
    state_ref = db.collection(STATE_COLLECTION).document(STATE_DOC_ID)
    ride_ref = db.collection(RIDES_COLLECTION).document(activity_id)

    state_snap = state_ref.get(transaction=transaction)
    ride_snap = ride_ref.get(transaction=transaction)

    if not ride_snap.exists:
        return None

    state = state_snap.to_dict() if state_snap.exists else {}
    current_cycle_id = state.get("current_cycle_id", 1)
    ride = ride_snap.to_dict()

    if ride.get("cycle_id") != current_cycle_id:
        # Distance correction on a prior-cycle ride doesn't affect the current total
        return None

    old_distance_mi = float(ride.get("distance_miles", 0.0))
    delta = new_distance_mi - old_distance_mi
    if abs(delta) < 0.001:
        return None

    cumulative_miles = float(state.get("cumulative_miles", 0.0))
    notifications_sent = list(state.get("notifications_sent", []))
    new_cumulative = cumulative_miles + delta

    thresholds_to_notify = compute_thresholds_to_notify(
        cumulative_miles, new_cumulative, notifications_sent,
        warn_mi, alert_mi, escalation_step,
    )

    now_ts = datetime.now(timezone.utc)
    transaction.update(ride_ref, {"distance_miles": new_distance_mi})
    new_notifications_sent = notifications_sent + [t["key"] for t in thresholds_to_notify]
    transaction.update(state_ref, {
        "cumulative_miles": new_cumulative,
        "last_check_at": now_ts,
        "notifications_sent": new_notifications_sent,
    })

    return {
        "rides_added": 0,
        "miles_added": delta,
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


# ── Core logic (shared between Cloud Functions and local scripts) ─────────────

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


def handle_activity_update(
    db: firestore.Client,
    activity_id: str,
    access_token: str,
    config: dict,
) -> Optional[dict]:
    """
    Handle an update event for a previously-counted activity.
    Fetches fresh distance from Strava and adjusts cumulative miles if it changed.
    Returns result dict (with thresholds_to_notify) or None if no adjustment was needed.
    """
    resp = requests.get(
        STRAVA_ACTIVITY_URL.format(activity_id),
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=30,
    )
    resp.raise_for_status()
    activity = resp.json()
    new_distance_mi = activity["distance"] / METERS_PER_MILE

    warn_mi = int(config.get("warn_threshold_mi", 180))
    alert_mi = int(config.get("alert_threshold_mi", 200))
    escalation_step = int(config.get("escalation_step_mi", 25))

    txn = db.transaction()
    return _transact_update_ride_distance(
        txn, db, activity_id, new_distance_mi, warn_mi, alert_mi, escalation_step
    )


def _load_function_config() -> dict:
    """Build config dict from environment params (used inside Cloud Functions only)."""
    return {
        "strava_client_id": STRAVA_CLIENT_ID.value,
        "strava_client_secret": STRAVA_CLIENT_SECRET.value,
        "strava_bike_gear_id": STRAVA_BIKE_GEAR_ID.value,
        "warn_threshold_mi": WARN_THRESHOLD_MI.value,
        "alert_threshold_mi": ALERT_THRESHOLD_MI.value,
        "escalation_step_mi": ESCALATION_STEP_MI.value,
        "email_from": EMAIL_FROM.value,
        "email_to": EMAIL_TO.value,
        "smtp_host": SMTP_HOST.value,
        "smtp_port": SMTP_PORT.value,
        "smtp_user": SMTP_USER.value,
        "smtp_password": SMTP_PASSWORD.value,
        "reset_secret": RESET_SECRET.value,
        "public_base_url": PUBLIC_BASE_URL.value,
    }


def _send_threshold_notifications(db: firestore.Client, result: dict, config: dict) -> None:
    """Send email notifications for any crossed thresholds. No-op if none crossed."""
    if not result["thresholds_to_notify"]:
        return

    state = db.collection(STATE_COLLECTION).document(STATE_DOC_ID).get().to_dict() or {}
    athlete_id = str(state.get("athlete_id", "unknown"))

    reset_token = make_reset_token(config["reset_secret"], athlete_id)
    reset_url = f"{config['public_base_url']}/reset?token={reset_token}"

    subject, html_body = build_email_content(
        result["new_cumulative"],
        result["thresholds_to_notify"],
        reset_url,
        int(config["warn_threshold_mi"]),
        int(config["alert_threshold_mi"]),
        int(config["escalation_step_mi"]),
    )

    msg_id = send_email(
        smtp_host=config["smtp_host"],
        smtp_port=int(config["smtp_port"]),
        smtp_user=config["smtp_user"],
        smtp_password=config["smtp_password"],
        from_addr=config["email_from"],
        to_addr=config["email_to"],
        subject=subject,
        html_body=html_body,
    )

    logger.info("Notification email sent", extra={
        "thresholds": [t["key"] for t in result["thresholds_to_notify"]],
        "cumulative": result["new_cumulative"],
        "recipient": config["email_to"],
        "message_id": msg_id,
    })


# ── Cloud Functions ───────────────────────────────────────────────────────────

@https_fn.on_request(
    secrets=[STRAVA_CLIENT_SECRET, STRAVA_WEBHOOK_VERIFY_TOKEN]
)
def strava_webhook(req: https_fn.Request) -> https_fn.Response:
    """
    Strava webhook endpoint. GET handles the subscription challenge; POST verifies
    the event and enqueues it to Firestore, then returns 200 immediately. The heavy
    work runs asynchronously in process_webhook_event so Strava always gets a fast ack.
    """
    if req.method == "GET":
        hub_mode = req.args.get("hub.mode")
        hub_challenge = req.args.get("hub.challenge", "")
        hub_verify_token = req.args.get("hub.verify_token", "")

        if hub_mode != "subscribe" or hub_verify_token != STRAVA_WEBHOOK_VERIFY_TOKEN.value:
            return https_fn.Response("Forbidden", status=403)

        return https_fn.Response(
            json.dumps({"hub.challenge": hub_challenge}),
            content_type="application/json",
            status=200,
        )

    if req.method != "POST":
        return https_fn.Response("Method not allowed", status=405)

    # Verify HMAC-SHA256 signature from Strava
    raw_body = req.get_data()
    signature = req.headers.get("X-Hub-Signature", "")
    expected_sig = "sha256=" + hmac.new(
        STRAVA_CLIENT_SECRET.value.encode(),
        raw_body,
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(signature, expected_sig):
        logger.warning("Webhook signature mismatch — request rejected")
        return https_fn.Response("Forbidden", status=403)

    try:
        payload = json.loads(raw_body) if raw_body else {}
    except (json.JSONDecodeError, ValueError):
        return https_fn.Response("Bad Request", status=400)

    object_type = payload.get("object_type")
    aspect_type = payload.get("aspect_type")
    activity_id = str(payload.get("object_id", ""))

    if object_type != "activity" or aspect_type not in ("create", "update"):
        return https_fn.Response("", status=200)

    # Enqueue the event and acknowledge immediately. Strava expects a response within
    # ~2s; the actual mileage update + email runs in process_webhook_event, triggered
    # by this write. A deterministic doc ID makes duplicate Strava deliveries idempotent:
    # a redelivery overwrites the same doc and does not re-fire the create trigger.
    event_time = payload.get("event_time") or int(datetime.now(timezone.utc).timestamp())
    doc_id = f"{activity_id}_{aspect_type}_{event_time}"
    _get_db().collection(WEBHOOK_EVENTS_COLLECTION).document(doc_id).set({
        "object_id": activity_id,
        "aspect_type": aspect_type,
        "owner_id": payload.get("owner_id"),
        "event_time": event_time,
        "received_at": datetime.now(timezone.utc),
    })

    logger.info("Webhook event enqueued", extra={
        "doc_id": doc_id,
        "aspect_type": aspect_type,
        "activity_id": activity_id,
    })
    return https_fn.Response("", status=200)


@firestore_fn.on_document_created(
    document=WEBHOOK_EVENTS_COLLECTION + "/{eventId}",
    secrets=[STRAVA_CLIENT_SECRET, SMTP_PASSWORD, RESET_SECRET],
)
def process_webhook_event(event: firestore_fn.Event) -> None:
    """
    Background processor for enqueued Strava webhook events. Runs off the request path,
    so it has no 2s deadline. A failed create event self-heals: run_check always catches
    up everything since last_check_at, which only advances when its transaction commits,
    so the next ride re-picks-up anything missed. The counted_rides ledger keeps repeated
    processing idempotent.
    """
    if event.data is None:
        return

    data = event.data.to_dict() or {}
    aspect_type = data.get("aspect_type")
    activity_id = str(data.get("object_id", ""))

    db = _get_db()
    config = _load_function_config()

    if aspect_type == "create":
        result = run_check(db, config)
        _send_threshold_notifications(db, result, config)
        logger.info("Processed activity:create", extra={
            "activity_id": activity_id,
            "rides_added": result["rides_added"],
            "new_cumulative": result["new_cumulative"],
        })
    elif aspect_type == "update":
        access_token = refresh_strava_token(
            db, config["strava_client_id"], config["strava_client_secret"]
        )
        result = handle_activity_update(db, activity_id, access_token, config)
        if result:
            _send_threshold_notifications(db, result, config)
        logger.info("Processed activity:update", extra={
            "activity_id": activity_id,
            "adjusted": result is not None,
            "miles_delta": result["miles_added"] if result else 0,
        })

    # Remove the processed event so the queue collection stays small.
    event.data.reference.delete()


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
