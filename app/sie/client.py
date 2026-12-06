from sie_sdk import SIEClient

from app.config import Settings


def make_client(settings: Settings) -> SIEClient:
    return SIEClient(
        settings.sie_base_url,
        api_key=settings.sie_api_key.get_secret_value() or None,
        timeout_s=settings.sie_timeout_s,
        read_timeout_s=settings.sie_timeout_s,
    )
