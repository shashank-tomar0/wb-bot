from app.config import Settings
from app.sie.client import _timeout


def test_webhook_modes_keep_the_cap_below_twilio_15s():
    assert _timeout(Settings(_env_file=None, whatsapp_mode="twilio")) == 10.0
    assert _timeout(Settings(_env_file=None, whatsapp_mode="twilio_trial")) == 10.0


def test_poll_mode_waits_for_a_cold_model():
    assert _timeout(Settings(_env_file=None, whatsapp_mode="twilio_poll")) == 60.0
