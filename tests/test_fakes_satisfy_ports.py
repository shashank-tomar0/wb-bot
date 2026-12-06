from app import ports
from tests import fakes


def test_fakes_implement_every_port_method():
    pairs = [
        (ports.PaymentExtractor, fakes.FakeExtractor),
        (ports.Transcriber, fakes.FakeTranscriber),
        (ports.InvoiceMatcher, fakes.FakeMatcher),
        (ports.Messenger, fakes.FakeMessenger),
        (ports.Store, fakes.FakeStore),
        (ports.DecisionEngine, fakes.FakeDecisionEngine),
        (ports.ReplyWriter, fakes.FakeReplyWriter),
    ]
    for proto, fake in pairs:
        wanted = {m for m in vars(proto) if not m.startswith("_")}
        missing = wanted - set(dir(fake))
        assert not missing, f"{fake.__name__} missing {missing}"
