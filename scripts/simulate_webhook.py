"""
Simulate a Strava webhook event locally for testing without deploying.

Runs the webhook handler logic directly in-process against real Firestore,
so no HTTP server or tunnel is needed. Use --dry-run (the default) to preview
results without committing any changes.

Usage:
    python scripts/simulate_webhook.py                           # simulate activity:create, dry run
    python scripts/simulate_webhook.py --no-dry-run             # create event, send email if needed
    python scripts/simulate_webhook.py --aspect-type update --activity-id 12345678
    python scripts/simulate_webhook.py --url https://...        # POST to deployed endpoint instead

Requires env vars (or functions/.env + functions/.env.local):
    STRAVA_CLIENT_ID, STRAVA_CLIENT_SECRET, STRAVA_BIKE_GEAR_ID
    EMAIL_FROM, EMAIL_TO, SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD
    PUBLIC_BASE_URL, RESET_SECRET
    WARN_THRESHOLD_MI (default 180), ALERT_THRESHOLD_MI (default 200),
    ESCALATION_STEP_MI (default 25)

For --url mode, also requires:
    STRAVA_CLIENT_SECRET  (used to sign the simulated webhook payload)
"""
import argparse
import hashlib
import hmac
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import _env  # noqa: F401 — loads functions/.env and functions/.env.local

sys.path.insert(0, str(Path(__file__).parent.parent / "functions"))

import firebase_admin
from firebase_admin import firestore
import main as tracker
import requests as _http


def _require(name):
    value = os.environ.get(name)
    if not value:
        sys.exit(f"Error: environment variable {name} is required")
    return value


def _init_firebase():
    if not firebase_admin._apps:
        firebase_admin.initialize_app()
    return firestore.client()


def _build_config():
    return {
        "strava_client_id": _require("STRAVA_CLIENT_ID"),
        "strava_client_secret": _require("STRAVA_CLIENT_SECRET"),
        "strava_bike_gear_id": _require("STRAVA_BIKE_GEAR_ID"),
        "warn_threshold_mi": int(os.environ.get("WARN_THRESHOLD_MI", "180")),
        "alert_threshold_mi": int(os.environ.get("ALERT_THRESHOLD_MI", "200")),
        "escalation_step_mi": int(os.environ.get("ESCALATION_STEP_MI", "25")),
        "email_from": os.environ.get("EMAIL_FROM", ""),
        "email_to": os.environ.get("EMAIL_TO", ""),
        "smtp_host": os.environ.get("SMTP_HOST", ""),
        "smtp_port": os.environ.get("SMTP_PORT", "587"),
        "smtp_user": os.environ.get("SMTP_USER", ""),
        "smtp_password": os.environ.get("SMTP_PASSWORD", ""),
        "reset_secret": _require("RESET_SECRET"),
        "public_base_url": _require("PUBLIC_BASE_URL"),
    }


def _simulate_create(db, config, dry_run):
    state_ref = db.collection(tracker.STATE_COLLECTION).document(tracker.STATE_DOC_ID)
    original_last_check_at = (state_ref.get().to_dict() or {}).get("last_check_at")

    print("Simulating activity:create…")
    result = tracker.run_check(db, config)

    print(f"  Rides added    : {result['rides_added']}")
    print(f"  Miles added    : {result['miles_added']:.2f}")
    print(f"  Previous total : {result['prev_cumulative']:.2f} mi")
    print(f"  New total      : {result['new_cumulative']:.2f} mi")

    if dry_run:
        state_ref.set({"last_check_at": original_last_check_at}, merge=True)
        print("  [DRY RUN] Firestore last_check_at restored to pre-run value")

    thresholds = result["thresholds_to_notify"]
    if not thresholds:
        print("No new thresholds crossed.")
        return

    if dry_run:
        print(f"\n[DRY RUN] Would send email for thresholds: {[t['key'] for t in thresholds]}")
    else:
        tracker._send_threshold_notifications(db, result, config)
        print(f"Notification email sent for: {[t['key'] for t in thresholds]}")


def _preview_update(db, config, activity_id):
    """Read-only preview of what handle_activity_update would do."""
    access_token = tracker.refresh_strava_token(
        db, config["strava_client_id"], config["strava_client_secret"]
    )
    import requests as _req
    resp = _req.get(
        tracker.STRAVA_ACTIVITY_URL.format(activity_id),
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=30,
    )
    resp.raise_for_status()
    activity = resp.json()
    new_distance_mi = activity["distance"] / tracker.METERS_PER_MILE

    state = db.collection(tracker.STATE_COLLECTION).document(tracker.STATE_DOC_ID).get().to_dict() or {}
    ride_snap = db.collection(tracker.RIDES_COLLECTION).document(activity_id).get()

    if not ride_snap.exists:
        print(f"  Activity {activity_id} not found in counted_rides — would be treated as new ride on next create event.")
        return

    ride = ride_snap.to_dict()
    if ride.get("cycle_id") != state.get("current_cycle_id"):
        print(f"  Activity {activity_id} is from a prior cycle — no adjustment needed.")
        return

    old_distance_mi = float(ride.get("distance_miles", 0.0))
    delta = new_distance_mi - old_distance_mi
    cumulative_miles = float(state.get("cumulative_miles", 0.0))
    new_cumulative = cumulative_miles + delta

    print(f"  Old distance   : {old_distance_mi:.2f} mi")
    print(f"  New distance   : {new_distance_mi:.2f} mi")
    print(f"  Delta          : {delta:+.2f} mi")
    print(f"  New total      : {new_cumulative:.2f} mi")

    thresholds = tracker.compute_thresholds_to_notify(
        cumulative_miles,
        new_cumulative,
        list(state.get("notifications_sent", [])),
        config["warn_threshold_mi"],
        config["alert_threshold_mi"],
        config["escalation_step_mi"],
    )
    if thresholds:
        print(f"\n[DRY RUN] Would send email for thresholds: {[t['key'] for t in thresholds]}")
    else:
        print("No new thresholds would be crossed.")


def _simulate_update(db, config, activity_id):
    access_token = tracker.refresh_strava_token(
        db, config["strava_client_id"], config["strava_client_secret"]
    )
    result = tracker.handle_activity_update(db, activity_id, access_token, config)

    if result is None:
        print(f"  Activity {activity_id} is not in the current cycle — no adjustment made.")
        return

    print(f"  Distance delta : {result['miles_added']:+.2f} mi")
    print(f"  Previous total : {result['prev_cumulative']:.2f} mi")
    print(f"  New total      : {result['new_cumulative']:.2f} mi")

    thresholds = result["thresholds_to_notify"]
    if not thresholds:
        print("No new thresholds crossed.")
        return

    tracker._send_threshold_notifications(db, result, config)
    print(f"Notification email sent for: {[t['key'] for t in thresholds]}")


def _simulate_via_http(url, aspect_type, activity_id):
    """POST a signed webhook payload to the given URL (e.g., the deployed function)."""
    client_secret = _require("STRAVA_CLIENT_SECRET")

    payload = {
        "object_type": "activity",
        "aspect_type": aspect_type,
        "object_id": int(activity_id) if activity_id else 0,
        "owner_id": 0,
        "subscription_id": 0,
        "event_time": 0,
    }
    body = json.dumps(payload).encode()
    sig = "sha256=" + hmac.new(client_secret.encode(), body, hashlib.sha256).hexdigest()

    print(f"POSTing {aspect_type} event to {url}…")
    resp = _http.post(url, data=body, headers={
        "Content-Type": "application/json",
        "X-Hub-Signature": sig,
    }, timeout=60)
    print(f"Response: HTTP {resp.status_code}")
    if resp.text:
        print(resp.text)


def main():
    parser = argparse.ArgumentParser(
        description="Simulate a Strava webhook event locally"
    )
    parser.add_argument(
        "--aspect-type",
        choices=["create", "update"],
        default="create",
        help="Event type to simulate (default: create)",
    )
    parser.add_argument(
        "--activity-id",
        default=None,
        metavar="ID",
        help="Strava activity ID — required for --aspect-type update",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Preview without writing to Firestore or sending email (default: on)",
    )
    parser.add_argument(
        "--no-dry-run",
        action="store_false",
        dest="dry_run",
        help="Commit changes and send email if thresholds are crossed",
    )
    parser.add_argument(
        "--url",
        default=None,
        metavar="ENDPOINT",
        help="POST to this URL instead of running in-process (e.g., deployed function URL)",
    )
    args = parser.parse_args()

    if args.url:
        _simulate_via_http(args.url, args.aspect_type, args.activity_id)
        return

    if args.aspect_type == "update" and not args.activity_id:
        parser.error("--activity-id is required for --aspect-type update")

    db = _init_firebase()
    config = _build_config()

    if args.aspect_type == "create":
        _simulate_create(db, config, args.dry_run)
    else:
        print(f"Simulating activity:update for activity {args.activity_id}…")
        if args.dry_run:
            _preview_update(db, config, args.activity_id)
        else:
            _simulate_update(db, config, args.activity_id)


if __name__ == "__main__":
    main()
