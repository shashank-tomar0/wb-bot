from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    sie_api_key: SecretStr = SecretStr("")
    sie_base_url: str = "https://api.superlinked.com"
    sie_extract_model: str = "fastino/gliner2-large-v1"
    sie_stt_model: str = "openai/whisper-large-v3-turbo"
    sie_embed_model: str = "BAAI/bge-m3"
    # Twilio drops a webhook after 15 s; trial mode answers inside that request, so cap each SIE call well below it.
    sie_timeout_s: float = 10.0
    sie_rerank_model: str = "Qwen/Qwen3-Reranker-0.6B"

    twilio_account_sid: str = ""
    twilio_auth_token: SecretStr = SecretStr("")
    twilio_whatsapp_from: str = "whatsapp:+14155238886"
    twilio_approval_content_sid: str = ""
    public_base_url: str = ""
    # "twilio": push messages through the REST API. "twilio_trial": the account may only reply to inbound messages, so
    # every outgoing message is held in the store and returned as the TwiML reply to that phone's next message.
    # "twilio_poll": the trial account can neither push nor receive webhooks, but the REST API can list inbound messages.
    # A poller reads them every `poll_interval_s`; replies and owner prompts are shown in the web chat (/chat) and dashboard.
    whatsapp_mode: str = "twilio"
    poll_interval_s: float = 4.0

    admin_token: SecretStr = SecretStr("")  # required for onboarding, statement upload and dashboard

    business_id: str = "biz_001"
    owner_phone: str = ""
    database_path: str = "data/wb.sqlite3"


def get_settings() -> Settings:
    return Settings()
