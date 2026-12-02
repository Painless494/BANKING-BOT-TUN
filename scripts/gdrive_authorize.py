"""One-time Google Drive authorisation for the DEDICATED TUN Banking Google account. Run it on your own computer, not on the server.

    GDRIVE_CLIENT_ID=... GDRIVE_CLIENT_SECRET=... python scripts/gdrive_authorize.py

It opens Google's consent page (sign in as the dedicated account), receives the answer on 127.0.0.1, and prints a REFRESH TOKEN once.
Put that in the host's environment as GDRIVE_REFRESH_TOKEN. The scope is drive.file: the bot can only see files and folders it creates.

IMPORTANT: in the Google Cloud console set the OAuth consent screen's publishing status to "In production". While it says "Testing", Google
expires refresh tokens after 7 days and backups would silently stop. (drive.file needs no Google verification.)
"""
import http.server
import json
import os
import sys
import urllib.parse
import urllib.request
import webbrowser

SCOPE = "https://www.googleapis.com/auth/drive.file"


def main() -> int:
    cid, secret = os.environ.get("GDRIVE_CLIENT_ID", ""), os.environ.get("GDRIVE_CLIENT_SECRET", "")
    if not cid or not secret:
        print("Set GDRIVE_CLIENT_ID and GDRIVE_CLIENT_SECRET first (Google Cloud console > APIs & Services > Credentials > OAuth client, type 'Desktop app').")
        return 1
    got = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            got["code"], got["error"] = (q.get("code") or [""])[0], (q.get("error") or [""])[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"You can close this tab and return to the terminal.")

        def log_message(self, *a):
            pass
    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    redirect = f"http://127.0.0.1:{srv.server_address[1]}"
    url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode({
        "client_id": cid, "redirect_uri": redirect, "response_type": "code", "scope": SCOPE, "access_type": "offline", "prompt": "consent"})
    print("Open this address, sign in with the DEDICATED account, and allow access:\n\n" + url + "\n")
    try:
        webbrowser.open(url)
    except Exception:  # noqa: BLE001
        pass
    srv.handle_request()
    if not got.get("code"):
        print("No authorisation received:", got.get("error") or "cancelled")
        return 1
    data = urllib.parse.urlencode({"code": got["code"], "client_id": cid, "client_secret": secret, "redirect_uri": redirect, "grant_type": "authorization_code"}).encode()
    with urllib.request.urlopen(urllib.request.Request("https://oauth2.googleapis.com/token", data=data)) as r:   # noqa: S310
        tok = json.loads(r.read())
    if not tok.get("refresh_token"):
        print("Google returned no refresh token. Revoke the app at https://myaccount.google.com/permissions and run this again.")
        return 1
    print("\nGDRIVE_REFRESH_TOKEN=" + tok["refresh_token"])
    print("\nSet it in the host's environment (never commit it, never post it). Then run scripts/gdrive_selftest.py with the same three variables.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
