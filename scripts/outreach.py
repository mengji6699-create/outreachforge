"""Local lead selection and manual feedback. This program never sends mail."""

import argparse
import csv
import json
import sys
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import gmail

LEVELS = ("procurement", "sales", "customer_service", "technical", "business_manager", "owner")
FEEDBACK = {"human_reply", "auto_reply", "referral", "interest", "rejected", "bounce",
            "delivered", "opened", "no_reply", "delivery_deferred", "bounce_permanent", "dsn_checked"}
HUMAN_REPLY = {"human_reply"}


def email_key(value):
    address = gmail.mailbox(value.strip())
    local, domain = address.rsplit("@", 1)
    return local + "@" + domain.lower()


def company_key(row):
    # Explicit identity or an already verified official website; never a mailbox domain.
    return (row.get("company_key") or row.get("company_id") or "").strip()


def website_key(row):
    try:
        url = urlsplit(row.get("company_url", ""))
    except ValueError:
        return ""
    if url.scheme not in {"http", "https"} or not url.hostname:
        return ""
    return f"website:{url.netloc.lower()}{url.path.rstrip('/')}|{row.get('company', '').casefold()}"


def resolve_language(row, activity):
    if activity.get("language_override"):
        return activity["language_override"], "current_user_override"
    if row.get("language"):
        return row["language"], "contact_or_explicit_row"
    segment = row.get("activity_segment", "")
    if segment and activity.get("language_rules", {}).get(segment):
        return activity["language_rules"][segment], "explicit_activity_segment"
    return activity.get("language", ""), "activity_default"


def _read_leads(leads_path):
    with Path(leads_path).open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if not reader.fieldnames or "email" not in reader.fieldnames:
            raise gmail.MailError("email_column_required")
        if len(reader.fieldnames) != len(set(reader.fieldnames)):
            raise gmail.MailError("duplicate_csv_columns")
        rows = list(reader)
    if any(None in row or any(v is None for v in row.values()) for row in rows):
        raise gmail.MailError("malformed_csv_row")
    rows = [{k: v.strip() for k, v in row.items()} for row in rows]
    return rows


def _company_resolver(rows):
    aliases = defaultdict(set)
    for row in rows:
        if company_key(row) and website_key(row):
            aliases[website_key(row)].add(company_key(row))

    def identity(row):
        if company_key(row):
            return company_key(row)
        site = website_key(row)
        known = aliases[site]
        return next(iter(known)) if len(known) == 1 else ("" if known else site)

    return identity


def _collect_contacts(rows, identity, activity, context_map, result):
    matched_context = set()
    existing = {identity(r) for r in rows if r.get("customer_type") == "existing"}
    ownership = defaultdict(set)
    for row in rows:
        try:
            if identity(row):
                ownership[email_key(row["email"])].add(identity(row))
        except (gmail.MailError, ValueError):
            pass
    buckets = defaultdict(list)
    for row in rows:
        key = identity(row)
        reason = ""
        try:
            address = email_key(row["email"])
        except (gmail.MailError, ValueError):
            address, reason = row["email"], "invalid_mailbox"
        context_key = (key, address)
        if not reason and key and context_key in context_map:
            matched_context.add(context_key)
        level = row.get("contact_level") or (
            "procurement" if row.get("contact_purpose") == "procurement" else ""
        )
        if not reason and not key:
            reason = "company_identity_required"
        if not reason and len(ownership[address]) > 1:
            reason = "conflicting_company_assignment"
        if key and key in existing and activity.get("kind", "cold_outreach") == "cold_outreach":
            result["held"].append({"email": address, "company_key": key,
                                   "reason": "existing_customer_separate"})
            continue
        if not reason and level not in LEVELS:
            reason = "contact_level_unknown"
        if (not reason and level == "business_manager"
                and row.get("business_relevant", "").lower() not in {"true", "yes", "1"}):
            reason = "business_relevance_required"
        expected = "procurement" if level == "procurement" else "referral"
        if (not reason and row.get("contact_purpose")
                and row["contact_purpose"] != expected):
            reason = "contact_purpose_conflict"
        if reason:
            result["unresolved"].append({"email": address, "company_key": key,
                                         "reason": reason, "background": row})
            continue
        language, language_source = resolve_language(row, activity)
        background = {"lead": row}
        if context_key in context_map:
            background["context"] = context_map[context_key]
        buckets[address].append({
            "email": address, "company_key": key, "company": row.get("company", ""),
            "contact_level": level, "contact_purpose": expected, "language": language,
            "language_source": language_source,
            "target_product": row.get("target_product") or activity.get("target_product", ""),
            "customer_type": row.get("customer_type", "unknown"), "background": background,
        })
    return buckets, matched_context


def _group_contacts(buckets, result):
    companies = defaultdict(list)
    for address, copies in buckets.items():
        if len({r["company_key"] for r in copies}) > 1:
            reason = "conflicting_company_assignment"
        elif (len({r["contact_level"] for r in copies}) > 1
              or len({r["language"] for r in copies if r["language"]}) > 1):
            reason = "conflicting_duplicate_metadata"
        else:
            reason = ""
        if reason:
            result["unresolved"].append({"email": address, "reason": reason,
                                         "candidates": copies})
            continue
        candidate = next((r for r in copies if r["language"]), copies[0])
        if len(copies) > 1:
            candidate["background"]["duplicate_rows"] = [r["background"]["lead"] for r in copies]
        companies[candidate["company_key"]].append(candidate)
    return companies


def _unresolved_priorities(problems):
    # A disputed higher tier is unresolved, not absent: never downgrade around it.
    unresolved_rank = defaultdict(lambda: len(LEVELS))
    for problem in problems:
        if problem["reason"] not in {"conflicting_duplicate_metadata", "contact_purpose_conflict",
                                     "conflicting_company_assignment"}:
            continue
        options = problem.get("candidates") or [
            {**problem.get("background", {}), "company_key": problem.get("company_key", "")}
        ]
        for option in options:
            key = option["company_key"]
            level = option.get("contact_level")
            rank = LEVELS.index(level) if level in LEVELS else len(LEVELS)
            if option.get("contact_purpose") == "procurement":
                rank = 0
            if key:
                unresolved_rank[key] = min(unresolved_rank[key], rank)
    return unresolved_rank


def _select_contacts(companies, result):
    unresolved_rank = _unresolved_priorities(result["unresolved"])
    for key, candidates in companies.items():
        rank = min(LEVELS.index(r["contact_level"]) for r in candidates)
        if unresolved_rank[key] < rank:
            result["held"].extend({**r, "reason": "higher_priority_unresolved"} for r in candidates)
            continue
        highest = [r for r in candidates if LEVELS.index(r["contact_level"]) == rank]
        result["held"].extend({**r, "reason": "lower_priority"} for r in candidates
                              if LEVELS.index(r["contact_level"]) != rank)
        if len(highest) == 1:
            result["selected"].append(highest[0])
            if not highest[0]["language"]:
                result["language_pending"].append(highest[0]["email"])
        else:
            result["needs_selection"].append({"company_key": key,
                                               "contact_level": LEVELS[rank],
                                               "candidates": highest})
    procurement_companies = {key for key, candidates in companies.items()
                             if any(r["contact_level"] == "procurement" for r in candidates)}
    still_unresolved = []
    for record in result["unresolved"]:
        if (record.get("company_key") in procurement_companies
                and record["reason"] in {"contact_level_unknown", "business_relevance_required"}):
            result["held"].append({**record, "reason": "procurement_already_available"})
        else:
            still_unresolved.append(record)
    result["unresolved"] = still_unresolved


def intake(leads_path, activity=None, contexts=None):
    activity = {} if activity is None else activity
    contexts = {} if contexts is None else contexts
    if not isinstance(activity, dict):
        raise gmail.MailError("invalid_campaign")
    if activity.get("kind", "cold_outreach") not in {"cold_outreach", "maintenance"}:
        raise gmail.MailError("unsupported_campaign_kind")
    if not isinstance(contexts, dict):
        raise gmail.MailError("invalid_context")
    rows = _read_leads(leads_path)
    identity = _company_resolver(rows)
    result = {"status": "ready", "campaign": activity, "selected": [], "held": [],
              "unresolved": [], "needs_selection": [], "language_pending": [],
              "unmatched_context": []}
    context_map = {}
    for entry in contexts.get("contacts", []):
        key = (company_key(entry), email_key(entry["email"]))
        if not key[0] or key in context_map:
            raise gmail.MailError("ambiguous_context_binding")
        context_map[key] = entry
    buckets, matched_context = _collect_contacts(rows, identity, activity, context_map, result)
    companies = _group_contacts(buckets, result)
    _select_contacts(companies, result)
    result["unmatched_context"] = [entry for key, entry in context_map.items()
                                   if key not in matched_context]
    if any(result[k] for k in ("unresolved", "needs_selection", "language_pending",
                               "unmatched_context")):
        result["status"] = "needs_review"
    return result


def read_batch(config_path, batch_id):
    if len(batch_id) != 32 or any(c not in "0123456789abcdef" for c in batch_id):
        raise gmail.MailError("invalid_batch_id")
    directory = gmail.private_path(Path(config_path).resolve().parent / "outbox")
    path = directory / f"{batch_id}.json"
    batch = gmail.read_json(path)
    unsigned = {k: v for k, v in batch.items() if k != "sha256"}
    if batch["batch_id"] != batch_id or gmail.digest(unsigned) != batch["sha256"]:
        raise gmail.MailError("saved_batch_mismatch")
    state_path = directory / f"{batch_id}.state.json"
    state = gmail.read_json(state_path) if state_path.exists() else {
        "messages": [{"to": m["preview"]["to"], "status": "not_sent"}
                     for m in batch["messages"]],
    }
    if state_path.exists() and (
        state.get("batch_id") != batch_id or state.get("sha256") != batch["sha256"]
        or len(state["messages"]) != len(batch["messages"])
        or any(r.get("to") != m["preview"]["to"] for r, m in zip(
            state["messages"], batch["messages"], strict=True))
    ):
        raise gmail.MailError("saved_receipt_mismatch")
    return directory, path, batch, state


def feedback(config_path, batch_id, message_index, kind, evidence, note="", occurred_at=None, recipient=None):
    if kind not in FEEDBACK:
        raise gmail.MailError("unsupported_feedback_kind")
    if not isinstance(evidence, str) or not evidence.strip():
        raise gmail.MailError("feedback_evidence_required")
    directory, _, batch, state = read_batch(config_path, batch_id)
    if not 1 <= message_index <= len(batch["messages"]):
        raise gmail.MailError("invalid_message_index")
    receipt = state["messages"][message_index - 1]
    provider = batch.get("provider", "gmail_api")
    if (receipt["status"] not in {"channel_accepted", "unknown", "pending"}
            or receipt["status"] == "channel_accepted" and not gmail.accepted_receipt(provider, receipt)):
        raise gmail.MailError("attempted_message_required")
    now = datetime.now(timezone.utc)
    when = datetime.fromisoformat(occurred_at.replace("Z", "+00:00")) if occurred_at else now
    if when.tzinfo is None:
        raise gmail.MailError("feedback_timezone_required")
    targets = batch["messages"][message_index - 1]["preview"]
    addresses = [targets["to"], *targets.get("cc", []), *targets.get("bcc", [])]
    if kind in {"bounce", "bounce_permanent", "delivery_deferred", "delivered", "dsn_checked"} and len(addresses) > 1 and not recipient:
        raise gmail.MailError("recipient_required")
    recipient = recipient or receipt["to"]
    if recipient.casefold() not in {a.casefold() for a in addresses}:
        raise gmail.MailError("feedback_recipient_mismatch")
    if kind == "dsn_checked":
        attempted = receipt.get("attempted_at_utc")
        if not attempted:
            raise gmail.MailError("dsn_check_too_early")
        due = datetime.fromisoformat(attempted.replace("Z", "+00:00")) + timedelta(hours=24)
        if now < due or when < due or when > now:
            raise gmail.MailError("dsn_check_too_early")
    event = {"id": uuid.uuid4().hex, "batch_id": batch_id, "sha256": batch["sha256"],
             "message_index": message_index, "message_id": receipt.get("message_id"),
             "kind": kind, "source": "manual", "evidence": evidence.strip(), "note": note,
             "recipient": recipient,
             "occurred_at": when.astimezone(timezone.utc).isoformat(),
             "recorded_at": now.isoformat()}
    if provider in {"gmail_smtp", "smtp"}:
        event.update(provider=provider, rfc_message_id=receipt.get("rfc_message_id"))
    path = directory / f"{batch_id}.feedback" / f"{event['id']}.json"
    gmail.save_json(path, event)
    return {"status": "feedback_saved", "event": event, "result_path": str(path)}


def review(config_path, batch_id):
    directory, path, batch, state = read_batch(config_path, batch_id)
    events = defaultdict(list)
    for event_path in (directory / f"{batch_id}.feedback").glob("*.json"):
        event = gmail.read_json(event_path)
        index = event.get("message_index", 0)
        if (event.get("batch_id") != batch_id or event.get("sha256") != batch["sha256"]
                or not 1 <= index <= len(batch["messages"])
                or event.get("kind") not in FEEDBACK
                or (event.get("message_id") is not None
                    and event["message_id"] != state["messages"][index - 1].get("message_id"))
                or (event.get("rfc_message_id") is not None
                    and event["rfc_message_id"] != state["messages"][index - 1].get("rfc_message_id"))):
            raise gmail.MailError("feedback_binding_mismatch")
        events[index].append(event)
    counts = {k: 0 for k in ("channel_accepted", "failed", "unknown", "not_sent",
                              "human_reply", "auto_reply", "referral", "interest", "rejected",
                              "bounce", "delivered", "opened", "no_reply", "delivery_deferred",
                              "bounce_permanent", "dsn_checked")}
    messages = []
    for index, (item, receipt) in enumerate(zip(batch["messages"], state["messages"], strict=True), 1):
        history = sorted(events[index], key=lambda e: (e["occurred_at"], e["recorded_at"]))
        kinds = {e["kind"] for e in history}
        if kinds & HUMAN_REPLY:
            reply_state = "human_reply"
        elif "auto_reply" in kinds:
            reply_state = "auto_reply"
        elif kinds & {"referral", "interest", "rejected"}:
            reply_state = "unknown"
        else:
            reply_state = "no_reply" if "no_reply" in kinds else "not_checked"
        send_status = "unknown" if receipt["status"] == "pending" else receipt["status"]
        if send_status in counts:
            counts[send_status] += 1
        for kind in FEEDBACK - {"human_reply", "no_reply"}:
            counts[kind] += int(kind in kinds)
        counts["human_reply"] += int(reply_state == "human_reply")
        counts["no_reply"] += int(reply_state == "no_reply")
        context = item.get("context", {})
        messages.append({
            "index": index, "to": item["preview"]["to"], "subject": item["preview"]["subject"],
            **{k: context.get(k, "") for k in ("company", "company_key", "campaign_id",
                                               "language", "customer_type", "target_product",
                                               "contact_purpose")},
            "send_status": receipt["status"], "message_id": receipt.get("message_id"),
            "rfc_message_id": receipt.get("rfc_message_id"),
            "reply_state": reply_state, "feedback": history,
        })
    return {"status": "review_ready", "batch_id": batch_id, "sha256": batch["sha256"],
            "sender": batch["sender"], "version_path": str(path), "prepared_count": len(messages),
            "counts": counts, "messages": messages}


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=gmail.DEFAULT_CONFIG)
    commands = parser.add_subparsers(dest="command", required=True)
    intake_parser = commands.add_parser("intake")
    intake_parser.add_argument("--leads", required=True, type=Path)
    intake_parser.add_argument("--campaign", type=Path)
    intake_parser.add_argument("--context", type=Path)
    intake_parser.add_argument("--output", required=True, type=Path)
    feedback_parser = commands.add_parser("feedback")
    feedback_parser.add_argument("--batch", required=True)
    feedback_parser.add_argument("--index", required=True, type=int)
    feedback_parser.add_argument("--kind", required=True, choices=sorted(FEEDBACK))
    feedback_parser.add_argument("--evidence", required=True)
    feedback_parser.add_argument("--note", default="")
    feedback_parser.add_argument("--occurred-at")
    feedback_parser.add_argument("--recipient")
    review_parser = commands.add_parser("review")
    review_parser.add_argument("--batch", required=True)
    review_parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "intake":
            activity = gmail.read_json(args.campaign) if args.campaign else None
            contexts = gmail.read_json(args.context) if args.context else None
            result = intake(args.leads, activity, contexts)
            gmail.save_json(args.output, result)
            result["result_path"] = str(args.output.resolve())
        elif args.command == "feedback":
            result = feedback(args.config, args.batch, args.index, args.kind, args.evidence,
                              args.note, args.occurred_at, args.recipient)
        else:
            result = review(args.config, args.batch)
            if args.output:
                gmail.save_json(args.output, result)
                result["result_path"] = str(args.output.resolve())
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as error:
        code = str(error) if isinstance(error, gmail.MailError) else type(error).__name__
        print(json.dumps({"status": "not_completed", "error": code}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
