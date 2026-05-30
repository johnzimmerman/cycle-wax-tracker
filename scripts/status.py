"""
Pretty-print current tracker state from Firestore.

Usage:
    python scripts/status.py
"""
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import _env  # noqa: F401 — loads functions/.env and functions/.env.local

import firebase_admin
from firebase_admin import firestore

STATE_COLLECTION = "state"
STATE_DOC_ID = "singleton"
RIDES_COLLECTION = "counted_rides"


def _init_firebase():
    if not firebase_admin._apps:
        firebase_admin.initialize_app()
    return firestore.client()


def _fmt_ts(value) -> str:
    if value is None:
        return "—"
    if hasattr(value, "timestamp"):
        dt = datetime.fromtimestamp(value.timestamp(), tz=timezone.utc)
    elif isinstance(value, (int, float)):
        dt = datetime.fromtimestamp(value, tz=timezone.utc)
    else:
        return str(value)
    return dt.strftime("%Y-%m-%d %H:%M UTC")


def main():
    db = _init_firebase()

    state_snap = db.collection(STATE_COLLECTION).document(STATE_DOC_ID).get()
    if not state_snap.exists:
        print("No state document found. Run scripts/auth.py first.")
        sys.exit(1)

    state = state_snap.to_dict()
    current_cycle_id = state.get("current_cycle_id", 1)

    print("─" * 50)
    print("  Wax Chain Tracker — current state")
    print("─" * 50)
    print(f"  Cumulative miles (this cycle) : {state.get('cumulative_miles', 0.0):.2f} mi")
    print(f"  Current cycle ID              : {current_cycle_id}")
    print(f"  Last check                    : {_fmt_ts(state.get('last_check_at'))}")
    print(f"  Athlete ID                    : {state.get('athlete_id', '—')}")
    print(f"  Notifications sent            : {state.get('notifications_sent', [])}")

    # Access token expiry
    expires_at = state.get("strava_access_token_expires_at")
    print(f"  Strava token expires          : {_fmt_ts(expires_at)}")

    # Count rides in current cycle
    rides = (
        db.collection(RIDES_COLLECTION)
        .where("cycle_id", "==", current_cycle_id)
        .stream()
    )
    ride_list = list(rides)
    print(f"\n  Rides in current cycle        : {len(ride_list)}")
    if ride_list:
        print(f"  {'Activity ID':<20} {'Miles':>8}  {'Date'}")
        print(f"  {'─'*20} {'─'*8}  {'─'*20}")
        for doc in sorted(ride_list, key=lambda d: d.to_dict().get("start_date") or ""):
            r = doc.to_dict()
            print(f"  {doc.id:<20} {r.get('distance_miles', 0):>8.2f}  {r.get('start_date', '—')}")

    print("─" * 50)


if __name__ == "__main__":
    main()
