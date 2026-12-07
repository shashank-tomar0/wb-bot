from sie_sdk import SIEClient

from app.config import Settings


def make_client(settings: Settings) -> SIEClient:
    return SIEClient(
        settings.sie_base_url,
        api_key=settings.sie_api_key.get_secret_value() or None,
        timeout_s=_timeout(settings),
        read_timeout_s=_timeout(settings),
    )


def _timeout(settings: Settings) -> float:
    """Only the webhook modes answer inside Twilio's 15 s window; the poller can wait out a cold model."""
    return (
        settings.sie_timeout_s
        if settings.whatsapp_mode in ("twilio", "twilio_trial")
        else max(settings.sie_timeout_s, 60.0)
    )
