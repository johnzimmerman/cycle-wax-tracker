"""
One-time Strava OAuth flow.

Usage:
    python scripts/auth.py

Requires these env vars (or a .env file in this directory):
    STRAVA_CLIENT_ID
    STRAVA_CLIENT_SECRET

What it does:
1. Starts a local HTTP listener on localhost:8080.
2. Opens the Strava authorization URL in your browser.
3. Catches the OAuth callback, exchanges the code for tokens.
4. Writes strava_refresh_token, strava_access_token,
   strava_access_token_expires_at, and athlete_id into Firestore
   state/singleton.
"""
import http.server
import os
import sys
import threading
import urllib.parse
import webbrowser
from datetime import datetime, timezone
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).parent.parent / "functions"))
import _env  # noqa: F401 — loads functions/.env and functions/.env.local

import firebase_admin
from firebase_admin import credentials, firestore

STRAVA_AUTH_URL = "https://www.strava.com/oauth/authorize"
STRAVA_TOKEN_URL = "https://www.strava.com/oauth/token"
CALLBACK_PORT = 8080
CALLBACK_PATH = "/callback"
REDIRECT_URI = f"http://localhost:{CALLBACK_PORT}{CALLBACK_PATH}"

STATE_COLLECTION = "state"
STATE_DOC_ID = "singleton"


def _init_firebase():
    if not firebase_admin._apps:
        firebase_admin.initialize_app()
    return firestore.client()


class _CallbackHandler(http.server.BaseHTTPRequestHandler):
    code: str | None = None
    error: str | None = None

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != CALLBACK_PATH:
            self.send_response(404)
            self.end_headers()
            return
        params = urllib.parse.parse_qs(parsed.query)
        if "error" in params:
            _CallbackHandler.error = params["error"][0]
        else:
            _CallbackHandler.code = params.get("code", [None])[0]

        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"""<!DOCTYPE html>
<html><body style="font-family:sans-serif;max-width:480px;margin:60px auto;padding:20px">
<h2>Authorization received</h2>
<p>You can close this tab and return to the terminal.</p>
</body></html>""")

    def log_message(self, *_):
        pass  # suppress access log noise


def main():
    client_id = os.environ.get("STRAVA_CLIENT_ID")
    client_secret = os.environ.get("STRAVA_CLIENT_SECRET")
    if not client_id or not client_secret:
        sys.exit(
            "Error: STRAVA_CLIENT_ID and STRAVA_CLIENT_SECRET must be set "
            "(env vars or functions/.env / functions/.env.local)"
        )

    scope = "activity:read_all"
    auth_url = (
        f"{STRAVA_AUTH_URL}"
        f"?client_id={client_id}"
        f"&redirect_uri={urllib.parse.quote(REDIRECT_URI, safe='')}"
        f"&response_type=code"
        f"&approval_prompt=auto"
        f"&scope={scope}"
    )

    server = http.server.HTTPServer(("localhost", CALLBACK_PORT), _CallbackHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    print(f"Listening for OAuth callback on {REDIRECT_URI}")

    print(f"Opening Strava in your browser…")
    webbrowser.open(auth_url)
    print("(If the browser didn't open, visit this URL manually:)")
    print(f"  {auth_url}\n")

    print("Waiting for callback…", end="", flush=True)
    while _CallbackHandler.code is None and _CallbackHandler.error is None:
        pass
    server.shutdown()
    print(" received.")

    if _CallbackHandler.error:
        sys.exit(f"Strava authorization denied: {_CallbackHandler.error}")

    code = _CallbackHandler.code
    print("Exchanging code for tokens…")
    resp = requests.post(STRAVA_TOKEN_URL, data={
        "client_id": client_id,
        "client_secret": client_secret,
        "code": code,
        "grant_type": "authorization_code",
    }, timeout=30)
    resp.raise_for_status()
    data = resp.json()

    athlete = data.get("athlete", {})
    athlete_id = athlete.get("id")
    athlete_name = f"{athlete.get('firstname', '')} {athlete.get('lastname', '')}".strip()

    print(f"Authenticated as: {athlete_name} (ID {athlete_id})")

    db = _init_firebase()
    state_ref = db.collection(STATE_COLLECTION).document(STATE_DOC_ID)
    state_ref.set({
        "strava_refresh_token": data["refresh_token"],
        "strava_access_token": data["access_token"],
        "strava_access_token_expires_at": data["expires_at"],
        "athlete_id": athlete_id,
    }, merge=True)

    expires_dt = datetime.fromtimestamp(data["expires_at"], tz=timezone.utc)
    print(f"\nTokens written to Firestore state/singleton.")
    print(f"  athlete_id              : {athlete_id}")
    print(f"  access_token expires at : {expires_dt.isoformat()}")
    print(f"\nRun 'python scripts/status.py' to verify.")


if __name__ == "__main__":
    main()
