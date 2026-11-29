"""OAuth desktop flow. Scopes are deliberately narrow: no permanent delete."""
from __future__ import annotations

import os

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",  # read, label, archive, trash
    "https://www.googleapis.com/auth/gmail.settings.basic",  # create filters
]


class AuthRequired(RuntimeError):
    """Interactive sign-in is needed but the caller (e.g. cron) must not open a browser."""


def get_service(credentials_path: str = "credentials.json", token_path: str = "token.json",
                interactive: bool = True):
    creds = None
    if os.path.exists(token_path):
        creds = Credentials.from_authorized_user_file(token_path, SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not interactive:
                raise AuthRequired(
                    "No valid token. Run `python -m gmail_cleaner scan --limit 1` once by hand to sign in.")
            if not os.path.exists(credentials_path):
                raise FileNotFoundError(
                    f"{credentials_path} not found. Create an OAuth 'Desktop app' client in "
                    "Google Cloud Console and download it as credentials.json."
                )
            flow = InstalledAppFlow.from_client_secrets_file(credentials_path, SCOPES)
            creds = flow.run_local_server(port=0)
        fd = os.open(token_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(creds.to_json())
    return build("gmail", "v1", credentials=creds, cache_discovery=False)
