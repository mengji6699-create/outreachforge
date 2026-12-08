import json
import smtplib
import sys
from email import policy
from email.parser import BytesParser
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import gmail


@pytest.fixture
def smtp(monkeypatch):
    receipts = []
    connection = SimpleNamespace(login=lambda sender, password: None, close=lambda: None)

    def send(sender, recipients, wire):
        receipts.append((sender, recipients, BytesParser(policy=policy.SMTP).parsebytes(wire)))
        return {}

    connection.sendmail = send
    monkeypatch.setattr(smtplib, "SMTP_SSL", lambda *args, **kwargs: connection)
    return connection, receipts


def prepare(tmp_path, smtp):
    path = tmp_path / "config.json"
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"messages": [
        {"to": "buyer@example.test", "bcc": ["copy@example.test"],
         "subject": "A specific product", "text": "Approved body."},
        {"to": "second@example.test", "subject": "A second product", "text": "Second body."},
    ]}), encoding="utf-8")
    gmail.configure_smtp(path, "sender@example.test", "abcdefghijklmnop")
    batch = gmail.prepare(path, manifest)
    assert batch["status"] == "prepared_not_sent"
    assert not smtp[1]
    return path, batch


def test_frozen_batch_checks_approval_and_is_only_submitted_once(tmp_path, smtp, monkeypatch):
    path, batch = prepare(tmp_path, smtp)
    from dns import resolver

    monkeypatch.setattr(resolver, "resolve", lambda *a, **k: [
        SimpleNamespace(exchange="mx.example.test.", preference=10),
    ])
    batch_id = batch["batch_id"]
    with pytest.raises(gmail.MailError, match="approval_or_payload_mismatch"):
        gmail.send(path, batch_id, "0" * 64)
    assert not smtp[1]
    result = gmail.send(path, batch_id, batch["sha256"])
    assert result["status"] == "channel_accepted"
    assert len(smtp[1]) == 2
    sender, recipients, message = smtp[1][0]
    assert sender == "sender@example.test"
    assert recipients == ["buyer@example.test", "copy@example.test"]
    assert message["Bcc"] is None
    assert message.get_content().strip() == "Approved body."
    saved = json.loads(Path(result["result_path"]).read_text(encoding="utf-8"))
    assert saved["messages"][0]["rfc_message_id"] == str(message["Message-ID"])
    with pytest.raises(gmail.MailError, match="already_attempted"):
        gmail.send(path, batch_id, batch["sha256"])
    assert len(smtp[1]) == 2


def test_null_mx_blocks_batch_before_any_submission(tmp_path, smtp, monkeypatch):
    path, batch = prepare(tmp_path, smtp)
    from dns import resolver

    monkeypatch.setattr(resolver, "resolve", lambda *a, **k: [
        SimpleNamespace(exchange=".", preference=0),
    ])
    with pytest.raises(gmail.MailError, match="email_preflight_failed"):
        gmail.send(path, batch["batch_id"], batch["sha256"])
    assert not smtp[1]
    assert not list((path.parent / "outbox").glob("*.state.json"))


def test_uncertain_smtp_stops_remaining_messages_and_survives_retry(tmp_path, smtp, monkeypatch):
    path, batch = prepare(tmp_path, smtp)
    from dns import resolver

    def disconnect(sender, recipients, wire):
        smtp[1].append(recipients)
        raise smtplib.SMTPServerDisconnected("lost after submission")

    monkeypatch.setattr(smtp[0], "sendmail", disconnect)
    monkeypatch.setattr(resolver, "resolve", lambda *a, **k: [
        SimpleNamespace(exchange="mx.example.test.", preference=10),
    ])
    result = gmail.send(path, batch["batch_id"], batch["sha256"])
    assert [row["status"] for row in result["messages"]] == ["unknown", "not_sent"]
    with pytest.raises(gmail.MailError, match="already_attempted"):
        gmail.send(path, batch["batch_id"], batch["sha256"])
    assert smtp[1] == [["buyer@example.test", "copy@example.test"]]
