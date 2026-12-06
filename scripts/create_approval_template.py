"""Create the owner-approval quick-reply template through Twilio's Content API and print its sid.

Run from the repo root: `uv run python -m scripts.create_approval_template`, then put the printed sid in
TWILIO_APPROVAL_CONTENT_SID.
"""

import sys

from twilio.rest import Client

from app.channels.twilio_messenger import create_approval_template
from app.config import get_settings


def main() -> None:
    settings = get_settings()
    if not settings.twilio_account_sid or not settings.twilio_auth_token:
        sys.exit("Set TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN first.")
    print(create_approval_template(Client(settings.twilio_account_sid, settings.twilio_auth_token.get_secret_value())))


if __name__ == "__main__":
    main()
