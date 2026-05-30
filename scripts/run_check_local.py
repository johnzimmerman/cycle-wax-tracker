"""
Run the mileage check against real Firestore without deploying.

Usage:
    python scripts/run_check_local.py
    python scripts/run_check_local.py --dry-run          # skip email, restore Firestore state
    python scripts/run_check_local.py --lookback-days 90 # override lookback window
    python scripts/run_check_local.py --debug            # show raw Strava activities

Requires env vars (or functions/.env + functions/.env.local):
    STRAVA_CLIENT_ID, STRAVA_CLIENT_SECRET, STRAVA_BIKE_GEAR_ID
    EMAIL_FROM, EMAIL_TO, SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD
    PUBLIC_BASE_URL, RESET_SECRET
    WARN_THRESHOLD_MI (default 180), ALERT_THRESHOLD_MI (default 200),
    ESCALATION_STEP_MI (default 25)
"""
import argparse
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import _env  # noqa: F401 — loads functions/.env and functions/.env.local

# Add functions/ to path so we can import main
sys.path.insert(0, str(Path(__file__).parent.parent / "functions"))

import firebase_admin
from firebase_admin import firestore
import main as tracker


def _require(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        sys.exit(f"Error: environment variable {name} is required")
    return value


def _init_firebase():
    if not firebase_admin._apps:
        firebase_admin.initialize_app()
    return firestore.client()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Skip email and restore Firestore state after run (truly non-destructive)",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Print raw Strava activities and their gear IDs before filtering",
    )
    parser.add_argument(
        "--lookback-days",
        type=int,
        default=None,
        metavar="N",
        help="Look back N days instead of using last_check_at from Firestore",
    )
    args = parser.parse_args()

    config = {
        "strava_client_id": _require("STRAVA_CLIENT_ID"),
        "strava_client_secret": _require("STRAVA_CLIENT_SECRET"),
        "strava_bike_gear_id": _require("STRAVA_BIKE_GEAR_ID"),
        "warn_threshold_mi": int(os.environ.get("WARN_THRESHOLD_MI", "180")),
        "alert_threshold_mi": int(os.environ.get("ALERT_THRESHOLD_MI", "200")),
        "escalation_step_mi": int(os.environ.get("ESCALATION_STEP_MI", "25")),
    }

    db = _init_firebase()
    state_ref = db.collection(tracker.STATE_COLLECTION).document(tracker.STATE_DOC_ID)

    # Save original last_check_at so --dry-run can restore it
    original_state = state_ref.get().to_dict() or {}
    original_last_check_at = original_state.get("last_check_at")

    # Override last_check_at if --lookback-days was given
    if args.lookback_days is not None:
        override_epoch = int(datetime.now(timezone.utc).timestamp()) - args.lookback_days * 86400
        override_dt = datetime.fromtimestamp(override_epoch, tz=timezone.utc)
        state_ref.set({"last_check_at": override_dt}, merge=True)
        print(f"  Overriding lookback to {args.lookback_days} days ago ({override_dt.strftime('%Y-%m-%d')})")

    if args.debug:
        cur_state = state_ref.get().to_dict() or {}
        last_check_at = cur_state.get("last_check_at")
        if last_check_at and hasattr(last_check_at, "timestamp"):
            after_epoch = int(last_check_at.timestamp())
        elif isinstance(last_check_at, (int, float)):
            after_epoch = int(last_check_at)
        else:
            after_epoch = int(datetime.now(timezone.utc).timestamp()) - 90 * 86400

        access_token = tracker.refresh_strava_token(
            db, config["strava_client_id"], config["strava_client_secret"]
        )
        after_dt = datetime.fromtimestamp(after_epoch, tz=timezone.utc).strftime("%Y-%m-%d")
        print(f"  Looking back to epoch {after_epoch} ({after_dt})")
        print(f"  Filtering for gear_id = {config['strava_bike_gear_id']!r}")

        import requests as _req
        resp = _req.get(tracker.STRAVA_ACTIVITIES_URL, headers={
            "Authorization": f"Bearer {access_token}",
        }, params={"after": after_epoch, "per_page": 10, "page": 1}, timeout=30)
        resp.raise_for_status()
        activities = resp.json()
        print(f"\n  First {len(activities)} activities from Strava (all gear IDs):")
        print(f"  {'Name':<35} {'gear_id':<15} {'distance_m':>12}")
        print(f"  {'─'*35} {'─'*15} {'─'*12}")
        for a in activities:
            print(f"  {a.get('name', '')[:35]:<35} {str(a.get('gear_id', 'None')):<15} {a.get('distance', 0):>12.0f}")
        print()

    print("Running mileage check against Firestore…")
    result = tracker.run_check(db, config)

    print(f"  Rides added    : {result['rides_added']}")
    print(f"  Miles added    : {result['miles_added']:.2f}")
    print(f"  Previous total : {result['prev_cumulative']:.2f} mi")
    print(f"  New total      : {result['new_cumulative']:.2f} mi")

    if args.dry_run:
        # Restore last_check_at so this run leaves no trace in Firestore
        state_ref.set({"last_check_at": original_last_check_at}, merge=True)
        print("  [DRY RUN] Firestore last_check_at restored to pre-run value")

    thresholds = result["thresholds_to_notify"]
    if not thresholds:
        print("No new thresholds crossed — no email needed.")
        return

    cur_state = state_ref.get().to_dict() or {}
    athlete_id = str(cur_state.get("athlete_id", "unknown"))
    reset_secret = _require("RESET_SECRET")
    public_base_url = _require("PUBLIC_BASE_URL")

    reset_token = tracker.make_reset_token(reset_secret, athlete_id)
    reset_url = f"{public_base_url}/reset?token={reset_token}"

    subject, html_body = tracker.build_email_content(
        result["new_cumulative"],
        thresholds,
        reset_url,
        config["warn_threshold_mi"],
        config["alert_threshold_mi"],
        config["escalation_step_mi"],
    )

    print(f"\nThresholds crossed: {[t['key'] for t in thresholds]}")

    if args.dry_run:
        print(f"\n[DRY RUN] Would send email:")
        print(f"  Subject  : {subject}")
        print(f"  Reset URL: {reset_url}")
        return

    print(f"Sending email to {os.environ.get('EMAIL_TO')}…")
    msg_id = tracker.send_email(
        smtp_host=_require("SMTP_HOST"),
        smtp_port=int(os.environ.get("SMTP_PORT", "587")),
        smtp_user=_require("SMTP_USER"),
        smtp_password=_require("SMTP_PASSWORD"),
        from_addr=_require("EMAIL_FROM"),
        to_addr=_require("EMAIL_TO"),
        subject=subject,
        html_body=html_body,
    )
    print(f"Email sent. Message-ID: {msg_id}")


if __name__ == "__main__":
    main()
