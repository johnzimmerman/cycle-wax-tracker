"""
Register, list, or delete the Strava webhook subscription.

Usage:
    python scripts/setup_webhook.py              # register new subscription
    python scripts/setup_webhook.py --list       # list existing subscriptions
    python scripts/setup_webhook.py --delete ID  # delete subscription by ID

Requires env vars (from functions/.env + functions/.env.local):
    STRAVA_CLIENT_ID, STRAVA_CLIENT_SECRET
    STRAVA_WEBHOOK_VERIFY_TOKEN
    PUBLIC_BASE_URL  (callback URL is built as PUBLIC_BASE_URL/strava_webhook)
"""
import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import _env  # noqa: F401 — loads functions/.env and functions/.env.local

import requests

STRAVA_SUBSCRIPTIONS_URL = "https://www.strava.com/api/v3/push_subscriptions"


def _require(name):
    value = os.environ.get(name)
    if not value:
        sys.exit(f"Error: environment variable {name} is required")
    return value


def register():
    client_id = _require("STRAVA_CLIENT_ID")
    client_secret = _require("STRAVA_CLIENT_SECRET")
    verify_token = _require("STRAVA_WEBHOOK_VERIFY_TOKEN")
    base_url = _require("PUBLIC_BASE_URL").rstrip("/")
    callback_url = f"{base_url}/strava_webhook"

    print(f"Registering Strava webhook subscription:")
    print(f"  Callback URL : {callback_url}")

    resp = requests.post(STRAVA_SUBSCRIPTIONS_URL, data={
        "client_id": client_id,
        "client_secret": client_secret,
        "callback_url": callback_url,
        "verify_token": verify_token,
    }, timeout=30)

    if resp.status_code == 201:
        data = resp.json()
        print(f"  Subscription ID: {data['id']}")
        print("Subscription created. Save the ID above if you need to delete it later.")
    else:
        print(f"Error {resp.status_code}: {resp.text}")
        sys.exit(1)


def list_subscriptions():
    client_id = _require("STRAVA_CLIENT_ID")
    client_secret = _require("STRAVA_CLIENT_SECRET")

    resp = requests.get(STRAVA_SUBSCRIPTIONS_URL, params={
        "client_id": client_id,
        "client_secret": client_secret,
    }, timeout=30)
    resp.raise_for_status()
    subs = resp.json()

    if not subs:
        print("No active subscriptions.")
        return
    for sub in subs:
        print(f"  ID {sub['id']}  →  {sub['callback_url']}")


def delete_subscription(sub_id):
    client_id = _require("STRAVA_CLIENT_ID")
    client_secret = _require("STRAVA_CLIENT_SECRET")

    resp = requests.delete(f"{STRAVA_SUBSCRIPTIONS_URL}/{sub_id}", data={
        "client_id": client_id,
        "client_secret": client_secret,
    }, timeout=30)

    if resp.status_code == 204:
        print(f"Subscription {sub_id} deleted.")
    else:
        print(f"Error {resp.status_code}: {resp.text}")
        sys.exit(1)


def main():
    parser = argparse.ArgumentParser(description="Manage Strava webhook subscription")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--list", action="store_true", help="List existing subscriptions")
    group.add_argument("--delete", type=int, metavar="ID", help="Delete subscription by ID")
    args = parser.parse_args()

    if args.list:
        list_subscriptions()
    elif args.delete:
        delete_subscription(args.delete)
    else:
        register()


if __name__ == "__main__":
    main()
