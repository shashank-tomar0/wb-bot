"""Call each configured SIE model once so the first customer message does not hit a cold model (Twilio waits 15 s)."""

import time

from app.config import get_settings
from app.sie.client import make_client


def main() -> None:
    settings = get_settings()
    client = make_client(settings)
    calls = {
        settings.sie_extract_model: lambda m: client.extract(m, {"text": "15000 for invoice 2234"}, labels=["amount"]),
        settings.sie_embed_model: lambda m: client.encode(m, {"text": "Rajesh Traders"}),
        settings.sie_rerank_model: lambda m: client.score(
            m, {"text": "Rajesh"}, [{"id": "a", "text": "Rajesh Traders"}]
        ),
    }
    for model, call in calls.items():
        start = time.monotonic()
        call(model)
        print(f"{model}: warm in {time.monotonic() - start:.1f}s")


if __name__ == "__main__":
    main()
