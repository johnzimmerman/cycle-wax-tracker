"""
Manual reset — bypasses the email link flow.

Use this as a safety valve if email delivery breaks and you need to reset
the counter without clicking a link.

Usage:
    python scripts/force_reset.py
    python scripts/force_reset.py --yes   # skip confirmation prompt
"""
import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import _env  # noqa: F401 — loads functions/.env and functions/.env.local

import firebase_admin
from firebase_admin import firestore


STATE_COLLECTION = "state"
STATE_DOC_ID = "singleton"


def _init_firebase():
    if not firebase_admin._apps:
        firebase_admin.initialize_app()
    return firestore.client()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--yes", action="store_true", help="Skip confirmation prompt")
    args = parser.parse_args()

    db = _init_firebase()
    state_ref = db.collection(STATE_COLLECTION).document(STATE_DOC_ID)
    state = state_ref.get().to_dict() or {}

    current_miles = float(state.get("cumulative_miles", 0.0))
    current_cycle = state.get("current_cycle_id", 1)

    print(f"Current mileage : {current_miles:.2f} mi")
    print(f"Current cycle   : #{current_cycle}")
    print(f"This will reset the counter to 0 and start cycle #{current_cycle + 1}.")

    if not args.yes:
        answer = input("\nAre you sure? (yes/no): ").strip().lower()
        if answer != "yes":
            print("Aborted.")
            sys.exit(0)

    state_ref.update({
        "cumulative_miles": 0.0,
        "current_cycle_id": current_cycle + 1,
        "notifications_sent": [],
    })

    print(f"\nReset complete. Cycle #{current_cycle + 1} started.")
    print(f"Prior cycle mileage cleared: {current_miles:.2f} mi")


if __name__ == "__main__":
    main()
