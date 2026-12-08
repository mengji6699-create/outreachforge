"""Gmail SMTP sender. Setup is explicit; prepare/status never send mail."""

import argparse
import base64
import getpass
import hashlib
import json
import mimetypes
import os
import re
import smtplib
import ssl
import subprocess
import sys
import tempfile
import uuid
import warnings
from contextlib import contextmanager
from datetime import datetime, timezone
from email import policy
from email.headerregistry import Address
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import format_datetime, make_msgid
from pathlib import Path

from private_files import restrict_owner

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG = Path.home() / ".outreachforge" / "config.json"


class MailError(Exception):
    """Stable, credential-free error code for callers."""


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def private_path(path):
    path = Path(path).resolve()
    if path.is_relative_to(ROOT):
        ignored = subprocess.run(
            ["git", "-C", str(ROOT), "check-ignore", "--quiet", str(path)],
            stdin=subprocess.DEVNULL, capture_output=True, check=False,
        )
        if ignored.returncode != 0:
            raise MailError("runtime_path_not_git_ignored")
    return path


def save_json(path, data):
    path = private_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".mail-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            restrict_owner(Path(temporary))
            json.dump(data, stream, ensure_ascii=False, indent=2)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def mailbox(value):
    if not isinstance(value, str) or any(c in value for c in "\r\n"):
        raise MailError("invalid_mailbox")
    try:
        address = Address(addr_spec=value)
    except (ValueError, IndexError) as error:
        raise MailError("invalid_mailbox") from error
    if not address.username or not address.domain:
        raise MailError("invalid_mailbox")
    return address.addr_spec


def valid_host(value):
    return isinstance(value, str) and bool(re.fullmatch(
        r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+",
        value, re.IGNORECASE))


def load_config(path):
    config = read_json(private_path(path))
    if config.get("mode") not in {"gmail-smtp", "smtp"} or config.get("version") != 1:
        raise MailError("unsupported_config")
    if mailbox(config["sender"]) != config.get("verified_sender"):
        raise MailError("account_not_verified")
    expected = {"ssl": 465, "starttls": 587}
    smtp = config.get("smtp", {})
    if (smtp.get("security") not in expected
            or smtp.get("port") != expected.get(smtp.get("security"))
            or set(smtp) != {"host", "port", "security"}
            or not valid_host(smtp.get("host"))):
        raise MailError("invalid_gmail_smtp_transport")
    if config["mode"] == "gmail-smtp" and smtp["host"] != "smtp.gmail.com":
        raise MailError("invalid_gmail_smtp_transport")
    imap = config.get("imap")
    if imap is not None and (
            set(imap) != {"host", "port", "security"}
            or not valid_host(imap.get("host"))
            or imap.get("security") != "ssl"
            or imap.get("port") != 993):
        raise MailError("invalid_imap_transport")
    private_path(config["password_path"])
    return config


def batch_provider(config):
    """Public channel id of a frozen batch; Gmail keeps its historical id."""
    return "smtp" if config.get("mode") == "smtp" else "gmail_smtp"


def imap_transport(config):
    imap = config.get("imap")
    if isinstance(imap, dict) and valid_host(imap.get("host")) and imap.get("port") == 993:
        return {"host": imap["host"], "port": 993, "security": "ssl"}
    return {"host": "imap.gmail.com", "port": 993, "security": "ssl"}


def normalize_app_password(value):
    """Gmail app passwords stay 16 alphanumerics; other providers use their own code."""
    return normalize_password(value, "smtp.gmail.com")


def normalize_password(value, host="smtp.gmail.com"):
    password = re.sub(r"\s", "", value) if isinstance(value, str) else ""
    if host == "smtp.gmail.com":
        if not re.fullmatch(r"[A-Za-z0-9]{16}", password):
            raise MailError("gmail_app_password_required")
        return password
    if not 6 <= len(password) <= 200 or any(c in password for c in "\r\n\0"):
        raise MailError("smtp_password_required")
    return password


def smtp_password(config):
    if config.get("auth"):
        raise MailError("unsupported_config")
    secret = read_json(private_path(config["password_path"]))
    if secret.get("sender") != config["sender"]:
        raise MailError("credential_binding_mismatch")
    transport = config.get("smtp") or config.get("imap") or {}
    return normalize_password(secret.get("app_password", ""),
                              transport.get("host", "smtp.gmail.com"))


PROVIDERS = {
    "gmail": {
        "mode": "gmail-smtp",
        "smtp": {"host": "smtp.gmail.com", "port": 465, "security": "ssl"},
        "imap": {"host": "imap.gmail.com", "port": 993, "security": "ssl"},
    },
    "163": {
        "mode": "smtp",
        "smtp": {"host": "smtp.163.com", "port": 465, "security": "ssl"},
        "imap": {"host": "imap.163.com", "port": 993, "security": "ssl"},
    },
    "126": {
        "mode": "smtp",
        "smtp": {"host": "smtp.126.com", "port": 465, "security": "ssl"},
        "imap": {"host": "imap.126.com", "port": 993, "security": "ssl"},
    },
    "qq": {
        "mode": "smtp",
        "smtp": {"host": "smtp.qq.com", "port": 465, "security": "ssl"},
        "imap": {"host": "imap.qq.com", "port": 993, "security": "ssl"},
    },
}


@contextmanager
def smtp_session(config, password):
    """Authenticate over verified TLS; cleanup cannot turn acceptance into a retry."""
    connection = None
    try:
        smtp = config["smtp"]
        context = ssl.create_default_context()
        try:
            if smtp["security"] == "ssl":
                connection = smtplib.SMTP_SSL(smtp["host"], smtp["port"], timeout=30, context=context)
            else:
                connection = smtplib.SMTP(smtp["host"], smtp["port"], timeout=30)
                connection.ehlo()
                connection.starttls(context=context)
                connection.ehlo()
        except (ssl.SSLError, smtplib.SMTPNotSupportedError) as error:
            raise MailError("smtp_tls_failed") from error
        except (OSError, smtplib.SMTPException) as error:
            raise MailError("smtp_connection_failed") from error
        try:
            connection.login(config["sender"], password)
        except smtplib.SMTPAuthenticationError as error:
            raise MailError("smtp_authentication_failed") from error
        except (OSError, smtplib.SMTPException) as error:
            raise MailError("smtp_connection_failed") from error
        yield connection
    finally:
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass  # No retry or change of a persisted DATA result on cleanup failure.


def configure_smtp(config_path, sender, app_password, security="ssl", replace=False,
                   provider="gmail"):
    """Prove AUTH before saving a separate private credential file; never send."""
    config_path = private_path(config_path)
    if config_path.exists() and not replace:
        raise MailError("configuration_exists_use_replace")
    profile = PROVIDERS.get(provider)
    if profile is None:
        raise MailError("unsupported_provider")
    if security not in {"ssl", "starttls"}:
        raise MailError("invalid_gmail_smtp_transport")
    sender = mailbox(sender.strip())
    smtp = {**profile["smtp"], "port": 465 if security == "ssl" else 587,
            "security": security}
    password = normalize_password(app_password, smtp["host"])
    config = {"version": 1, "mode": profile["mode"], "provider": provider,
              "sender": sender, "verified_sender": sender, "python": sys.executable,
              "smtp": smtp, "imap": dict(profile["imap"])}
    with smtp_session(config, password):
        pass  # AUTH only: no MAIL FROM, RCPT TO or DATA.
    password_path = config_path.parent / f"smtp-password-{uuid.uuid4().hex}.json"
    config_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    save_json(password_path, {"sender": sender, "app_password": password})
    config["password_path"] = str(password_path)
    save_json(config_path, config)
    return {"status": "configured", "mode": config["mode"], "provider": provider,
            "sender": sender, "email_sent": False}


def check_connection(config_path):
    config = load_config(config_path)
    with smtp_session(config, smtp_password(config)):
        pass
    return {"status": "authenticated_not_sent", "mode": config["mode"],
            "provider": config.get("provider", "gmail"),
            "sender": config["sender"], "email_sent": False}


def accepted_receipt(provider, receipt):
    """Validate saved receipts, including read-only historical batches."""
    if provider in {"gmail_smtp", "smtp"}:
        return (receipt.get("smtp_code") == 250 and bool(receipt.get("rfc_message_id"))
                and not receipt.get("message_id") and not receipt.get("thread_id"))
    return provider == "gmail_api" and bool(receipt.get("message_id"))


def status(config_path):
    if not Path(config_path).is_file():
        return {"status": "not_configured"}
    config = load_config(config_path)
    smtp_password(config)
    return {"status": "ready", "mode": config["mode"],
            "provider": config.get("provider", "gmail"), "sender": config["sender"],
            "smtp": config["smtp"], "imap": config.get("imap"),
            "python": config["python"], "email_sent": False}


def digest(value):
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def file_part(value, base):
    path = (base / value).resolve()
    if not path.is_file():
        raise MailError("attachment_not_found")
    data = path.read_bytes()
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    main, sub = mime.split("/", 1)
    return path, data, main, sub


def build_message(sender, item, base):
    allowed = {"from", "to", "subject", "text", "html", "cc", "bcc",
               "attachments", "inline_images", "context"}
    if not isinstance(item, dict) or set(item) - allowed:
        raise MailError("unsupported_message_fields")
    subject, text = item.get("subject"), item.get("text")
    if (not isinstance(subject, str) or not subject.strip()
            or any(c in subject for c in "\r\n")
            or not isinstance(text, str) or not text.strip()):
        raise MailError("subject_and_plain_text_required")
    if item.get("from", sender) != sender:
        raise MailError("sender_mismatch")
    context = item.get("context", {})
    if not isinstance(context, dict):
        raise MailError("invalid_business_context")
    message = EmailMessage(policy=policy.SMTP)
    message["From"], message["To"] = sender, mailbox(item["to"])
    preview = {"sender": sender, "to": mailbox(item["to"]), "subject": subject,
               "text": text, "html": item.get("html"), "cc": [], "bcc": [],
               "attachments": [], "inline_images": [],
               "language": context.get("language", ""),
               "contact_purpose": context.get("contact_purpose", "")}
    for name in ("cc", "bcc"):
        values = item.get(name, [])
        if not isinstance(values, list):
            raise MailError("cc_bcc_must_be_lists")
        preview[name] = [mailbox(value) for value in values]
        if values:
            message[name.capitalize()] = ", ".join(preview[name])
    message["Subject"] = subject
    message["Date"] = format_datetime(datetime.now(timezone.utc))
    message["Message-ID"] = make_msgid(domain=sender.rsplit("@", 1)[1])
    message.set_content(text)
    if item.get("html"):
        message.add_alternative(item["html"], subtype="html")
    html_part = message.get_payload()[-1] if item.get("html") else None
    used_cids = set()
    for image in item.get("inline_images", []):
        cid = image["cid"]
        if (not item.get("html") or not isinstance(cid, str)
                or not re.fullmatch(r"[A-Za-z0-9_.@-]+", cid) or cid in used_cids
                or f"cid:{cid}" not in item["html"]):
            raise MailError("invalid_inline_cid")
        used_cids.add(cid)
        path, data, main, sub = file_part(image["path"], base)
        html_part.add_related(
            data, maintype=main, subtype=sub, cid=f"<{cid}>",
            filename=path.name, disposition="inline",
        )
        preview["inline_images"].append({"path": str(path), "cid": cid,
                                          "sha256": hashlib.sha256(data).hexdigest()})
    for attachment in item.get("attachments", []):
        path, data, main, sub = file_part(attachment, base)
        message.add_attachment(data, maintype=main, subtype=sub, filename=path.name)
        preview["attachments"].append({"path": str(path), "name": path.name,
                                       "sha256": hashlib.sha256(data).hexdigest()})
    raw = message.as_bytes()
    if len(raw) > 25 * 1024 * 1024:
        raise MailError("message_too_large")
    return {"preview": preview, "raw": base64.urlsafe_b64encode(raw).decode("ascii"),
            "context": context}


def require_selected_smtp(config_path, sender):
    """A saved project choice also protects direct CLI previews; old batches stay bound."""
    path = Path(config_path).with_name("sending-selection.json")
    if not path.exists():
        return  # Legacy standalone callers explicitly select their own configuration.
    try:
        selected = read_json(private_path(path))["selection"]
        if selected["channel"] != "gmail_smtp" or selected["sender"].casefold() != sender.casefold():
            raise MailError("email_channel_mismatch")
    except (KeyError, TypeError, ValueError) as exc:
        raise MailError("email_selection_invalid") from exc


def prepare(config_path, manifest_path, *, expected_sender=None):
    config = load_config(config_path)
    smtp_password(config)
    if expected_sender is None:
        require_selected_smtp(config_path, config["sender"])
    elif mailbox(expected_sender.strip()).casefold() != config["sender"].casefold():
        raise MailError("prepared_account_mismatch")
    manifest_path = Path(manifest_path).resolve()
    items = read_json(manifest_path)["messages"]
    return _freeze_messages(config_path, config, items, manifest_path.parent)


def prepare_messages(config_path, messages, base):
    """Freeze structured caller input directly in the native outbox; never connect or send."""
    config = load_config(config_path)
    smtp_password(config)
    require_selected_smtp(config_path, config["sender"])
    return _freeze_messages(config_path, config, messages, Path(base).resolve())


def _freeze_messages(config_path, config, items, base):
    if not isinstance(items, list) or not items:
        raise MailError("messages_required")
    batch_id = uuid.uuid4().hex
    batch = {"version": 1, "batch_id": batch_id, "sender": config["sender"],
             "messages": [build_message(config["sender"], item, base)
                          for item in items]}
    batch.update(provider=batch_provider(config), smtp=config["smtp"])
    batch["sha256"] = digest(batch)
    path = Path(config_path).resolve().parent / "outbox" / f"{batch_id}.json"
    save_json(path, batch)
    return {"status": "prepared_not_sent", "batch_id": batch_id,
            "provider": batch["provider"],
            "sha256": batch["sha256"], "preview_path": str(path),
            "messages": [m["preview"] for m in batch["messages"]]}


def send(config_path, batch_id, approved_sha256):
    if not re.fullmatch(r"[0-9a-f]{32}", batch_id):
        raise MailError("invalid_batch_id")
    config = load_config(config_path)
    directory = Path(config_path).resolve().parent / "outbox"
    batch = read_json(private_path(directory / f"{batch_id}.json"))
    claimed = batch.pop("sha256")
    if not approved_sha256 or approved_sha256 != claimed or digest(batch) != claimed:
        raise MailError("approval_or_payload_mismatch")
    if batch.get("provider") not in {"gmail_smtp", "smtp"}:
        raise MailError("legacy_batch_read_only")
    if batch["batch_id"] != batch_id or batch["sender"] != config["sender"]:
        raise MailError("prepared_account_mismatch")
    if batch.get("smtp") != config["smtp"]:
        raise MailError("prepared_transport_mismatch")
    state_path = private_path(directory / f"{batch_id}.state.json")
    if state_path.exists():
        raise MailError("already_attempted_check_saved_result")
    return send_smtp(config, batch, claimed, state_path)


def send_smtp(config, batch, claimed, state_path):
    from mail_routes import MailRouteError, require_routes

    addresses = [address for item in batch["messages"]
                 for address in [item["preview"]["to"], *item["preview"].get("cc", []),
                                 *item["preview"].get("bcc", [])]]
    envelope = {address.casefold() for address in addresses}
    for event_path in state_path.parent.glob("*.feedback/*.json"):
        event = read_json(private_path(event_path))
        if event.get("kind") not in {"bounce", "bounce_permanent", "rejected"}:
            continue
        old_id = event.get("batch_id", "")
        if not re.fullmatch(r"[0-9a-f]{32}", old_id):
            raise MailError("feedback_binding_mismatch")
        old = read_json(private_path(state_path.parent / f"{old_id}.json"))
        if event.get("sha256") != old["sha256"]:
            raise MailError("feedback_binding_mismatch")
        target = event.get("recipient") or old["messages"][event["message_index"] - 1]["preview"]["to"]
        if target.casefold() in envelope:
            raise MailError("email_suppressed")
    try:
        checks = require_routes(addresses)
    except MailRouteError as error:
        raise MailError(str(error)) from error
    state = {"batch_id": batch["batch_id"], "sha256": claimed, "status": "pending",
             "provider": batch["provider"],
             "deliverability_checks": checks,
             "messages": [{"to": m["preview"]["to"], "status": "not_sent"}
                          for m in batch["messages"]]}
    # Failed TLS/AUTH has not submitted mail and must not consume the batch.
    with smtp_session(config, smtp_password(config)) as connection:
        try:
            descriptor = os.open(state_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError as error:
            raise MailError("already_attempted_check_saved_result") from error
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            restrict_owner(state_path)
            json.dump(state, stream, ensure_ascii=False, indent=2)
        for index, item in enumerate(batch["messages"]):
            record = state["messages"][index]
            preview = item["preview"]
            recipients = [preview["to"], *preview["cc"], *preview["bcc"]]
            message = BytesParser(policy=policy.SMTP).parsebytes(
                base64.urlsafe_b64decode(item["raw"]))
            del message["Bcc"]  # Bcc travels in the envelope, never in delivered headers.
            wire = message.as_bytes()
            rfc_message_id = str(message["Message-ID"]).strip()
            record.update(status="pending", attempted_at_utc=datetime.now(timezone.utc).isoformat(),
                          rfc_message_id=rfc_message_id)
            save_json(state_path, state)
            try:
                refused = connection.sendmail(config["sender"], recipients, wire)
                accepted = [address for address in recipients if address not in refused]
                record.update(status="unknown" if refused else "channel_accepted",
                              smtp_code=250, rfc_message_id=rfc_message_id,
                              delivery="not_verified")
                if refused:
                    record.update(error_type="smtp_partial_rejection", accepted_recipients=accepted,
                                  refused_recipients={a: v[0] for a, v in refused.items()})
            except smtplib.SMTPRecipientsRefused as error:
                record.update(status="failed", error_type="SMTPRecipientsRefused",
                              refused_recipients={a: v[0] for a, v in error.recipients.items()})
            except smtplib.SMTPResponseException as error:
                record.update(status="failed", smtp_code=error.smtp_code,
                              error_type=type(error).__name__)
            except Exception as error:
                record.update(status="unknown", error_type=type(error).__name__)
            state["status"] = record["status"]
            save_json(state_path, state)
            if record["status"] != "channel_accepted":
                break
    return {**state, "result_path": str(state_path)}


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status")
    commands.add_parser("check-connection")
    smtp_setup = commands.add_parser("configure-gmail-smtp")
    smtp_setup.add_argument("--sender", required=True)
    smtp_setup.add_argument("--security", choices=("ssl", "starttls"), default="ssl")
    smtp_setup.add_argument("--replace", action="store_true")
    provider_setup = commands.add_parser("configure-smtp")
    provider_setup.add_argument("--provider", choices=tuple(PROVIDERS), default="gmail")
    provider_setup.add_argument("--sender", required=True)
    provider_setup.add_argument("--security", choices=("ssl", "starttls"), default="ssl")
    provider_setup.add_argument("--replace", action="store_true")
    prepare_parser = commands.add_parser("prepare")
    prepare_parser.add_argument("--manifest", required=True, type=Path)
    send_parser = commands.add_parser("send")
    send_parser.add_argument("--batch", required=True)
    send_parser.add_argument("--approved-sha256", required=True)
    args = parser.parse_args()
    try:
        if args.command == "status":
            result = status(args.config)
        elif args.command == "check-connection":
            result = check_connection(args.config)
        elif args.command in {"configure-gmail-smtp", "configure-smtp"}:
            if private_path(args.config).exists() and not args.replace:
                raise MailError("configuration_exists_use_replace")
            provider = getattr(args, "provider", "gmail")
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                try:
                    password = getpass.getpass("SMTP authorization code (hidden): ")
                except (getpass.GetPassWarning, EOFError) as error:
                    raise MailError("interactive_terminal_required") from error
            result = configure_smtp(args.config, args.sender, password, args.security,
                                    args.replace, provider)
        elif args.command == "prepare":
            result = prepare(args.config, args.manifest)
        else:
            result = send(args.config, args.batch, args.approved_sha256)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if result["status"] in {"failed", "unknown", "not_configured"} else 0
    except Exception as error:
        code = str(error) if isinstance(error, MailError) else type(error).__name__
        print(json.dumps({"status": "not_started", "error": code}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
