"""Offline tests for lead intake, company routing and manual mail review."""

import base64
import csv
import importlib.util
import json
import subprocess
import sys
from email import policy
from email.parser import BytesParser
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


@pytest.fixture
def workflow(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    spec = importlib.util.spec_from_file_location("mail_workflow", SCRIPTS / "outreach.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_leads(tmp_path, rows):
    path = tmp_path / "leads.csv"
    fields = list(dict.fromkeys(key for row in rows for key in row))
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    return path


def lead(level, email=None, **extra):
    return {"company_id": "inn:synthetic-1", "company": "Example Company",
            "email": email or f"{level}@example.com", "contact_level": level,
            "language": "ru", **extra}


@pytest.mark.parametrize("levels,expected", [
    (["owner", "technical", "sales", "procurement", "customer_service"], "procurement"),
    (["owner", "technical", "customer_service", "sales"], "sales"),
    (["business_manager", "technical", "customer_service", "owner"], "customer_service"),
    (["owner", "business_manager", "technical"], "technical"),
    (["owner", "business_manager"], "business_manager"),
    (["owner"], "owner"),
])
def test_company_uses_highest_available_tier_and_holds_lower_tiers(
    workflow, tmp_path, levels, expected,
):
    rows = [lead(level, business_relevant="true") for level in levels]
    result = workflow.intake(write_leads(tmp_path, rows))
    assert [r["email"] for r in result["selected"]] == [f"{expected}@example.com"]
    assert result["selected"][0]["contact_purpose"] == (
        "procurement" if expected == "procurement" else "referral"
    )
    assert len(result["held"]) == len(levels) - 1


def test_technical_user_can_be_a_referral_without_procurement_authority(workflow, tmp_path):
    result = workflow.intake(write_leads(tmp_path, [
        lead("technical", role="Equipment technician",
             notes="Operates the equipment; procurement knowledge and referral ability unknown"),
    ]))
    assert result["status"] == "ready"
    assert result["unresolved"] == []
    assert len(result["selected"]) == 1
    candidate = result["selected"][0]
    assert candidate["email"] == "technical@example.com"
    assert candidate["contact_level"] == "technical"
    assert candidate["contact_purpose"] == "referral"
    assert candidate["background"]["lead"]["role"] == "Equipment technician"


@pytest.mark.parametrize("level,lower", [
    ("procurement", "sales"), ("technical", "business_manager"),
])
def test_same_tier_tie_does_not_select_everyone_or_fall_back(
    workflow, tmp_path, level, lower,
):
    result = workflow.intake(write_leads(tmp_path, [
        lead(level, "one@example.com"), lead(level, "two@example.com"),
        lead(lower, business_relevant="true"),
    ]))
    assert result["selected"] == []
    assert result["status"] == "needs_review"
    assert [r["email"] for r in result["needs_selection"][0]["candidates"]] == [
        "one@example.com", "two@example.com",
    ]
    assert result["held"][0]["email"] == f"{lower}@example.com"


def test_irrelevant_manager_is_excluded_and_unknown_roles_are_not_guessed(workflow, tmp_path):
    result = workflow.intake(write_leads(tmp_path, [
        lead("business_manager", business_relevant="false", role="IT manager"),
        lead("owner"), lead("", "sales-looking@example.com", role="Unknown"),
    ]))
    assert [r["email"] for r in result["selected"]] == ["owner@example.com"]
    assert {r["reason"] for r in result["unresolved"]} == {
        "business_relevance_required", "contact_level_unknown",
    }


def test_same_name_different_legal_entities_are_not_merged(workflow, tmp_path):
    result = workflow.intake(write_leads(tmp_path, [
        lead("procurement", "a@example.com", company_id="inn:1"),
        lead("sales", "b@example.org", company_id="inn:2"),
    ]))
    assert len(result["selected"]) == 2
    assert {r["company_key"] for r in result["selected"]} == {"inn:1", "inn:2"}


def test_company_name_alone_does_not_join_background_or_route_contacts(workflow, tmp_path):
    result = workflow.intake(write_leads(tmp_path, [
        lead("procurement", company_id=""), lead("sales", company_id=""),
    ]))
    assert result["selected"] == []
    assert {r["reason"] for r in result["unresolved"]} == {"company_identity_required"}


def test_verified_website_can_link_rows_without_forcing_new_registry_research(workflow, tmp_path):
    rows = [
        lead("sales", company_id="", company_url="https://example.com/"),
        lead("procurement", company_url="https://EXAMPLE.COM"),
    ]
    result = workflow.intake(write_leads(tmp_path, rows))
    assert [r["email"] for r in result["selected"]] == ["procurement@example.com"]
    assert result["held"][0]["email"] == "sales@example.com"


def test_shared_email_conflicting_company_assignment_is_not_sent_twice(workflow, tmp_path):
    result = workflow.intake(write_leads(tmp_path, [
        lead("procurement", "shared@example.com", company_id="inn:1"),
        lead("sales", "shared@EXAMPLE.COM", company_id="inn:2"),
    ]))
    assert result["selected"] == []
    assert {r["reason"] for r in result["unresolved"]} == {"conflicting_company_assignment"}


def test_unknown_role_does_not_hide_conflicting_company_assignment(workflow, tmp_path):
    result = workflow.intake(write_leads(tmp_path, [
        lead("procurement", "shared@example.com", company_id="inn:1"),
        lead("", "shared@example.com", company_id="inn:2"),
    ]))
    assert result["selected"] == []


def test_known_procurement_does_not_require_researching_lower_unknown_roles(workflow, tmp_path):
    result = workflow.intake(write_leads(tmp_path, [
        lead("procurement"), lead("", "unknown@example.com"),
    ]))
    assert result["status"] == "ready"
    assert result["unresolved"] == []
    assert [r["email"] for r in result["selected"]] == ["procurement@example.com"]


@pytest.mark.parametrize("conflict", ["language", "purpose"])
@pytest.mark.parametrize("higher,lower", [
    ("procurement", "sales"), ("sales", "customer_service"),
    ("procurement", "technical"), ("customer_service", "technical"),
    ("technical", "business_manager"), ("technical", "owner"),
])
def test_unresolved_higher_tier_never_silently_falls_back(
    workflow, tmp_path, conflict, higher, lower,
):
    buyer = lead(higher, "buyer@example.com")
    if conflict == "language":
        buyers = [buyer, {**buyer, "language": "en"}]
    else:
        buyers = [{**buyer, "contact_purpose": "referral" if higher == "procurement"
                   else "procurement"}]
    rows = buyers + [lead(lower, business_relevant="true"),
                     lead("sales", "other@example.net", company_id="inn:other")]
    result = workflow.intake(write_leads(tmp_path, rows))
    assert [r["email"] for r in result["selected"]] == ["other@example.net"]
    assert any(r["email"] == f"{lower}@example.com" and r["reason"] == "higher_priority_unresolved"
               for r in result["held"])


def test_duplicate_csv_email_columns_are_rejected_instead_of_overwriting_addresses(
    workflow, tmp_path,
):
    path = tmp_path / "duplicate-columns.csv"
    path.write_text("email,email,company_id,contact_level,language\n"
                    "buyer@example.com,sales@example.com,inn:1,procurement,en\n")
    with pytest.raises(workflow.gmail.MailError, match="duplicate_csv_columns"):
        workflow.intake(path)


def test_malformed_website_is_reported_without_losing_other_companies(workflow, tmp_path):
    result = workflow.intake(write_leads(tmp_path, [
        lead("procurement"), lead("sales", "bad@example.net", company_id="",
                                  company_url="http://[invalid"),
    ]))
    assert [r["email"] for r in result["selected"]] == ["procurement@example.com"]
    assert result["unresolved"][0]["reason"] == "company_identity_required"


def test_misspelled_campaign_kind_cannot_allow_existing_customers_into_cold_outreach(
    workflow, tmp_path,
):
    path = write_leads(tmp_path, [lead("procurement", customer_type="existing")])
    with pytest.raises(workflow.gmail.MailError, match="unsupported_campaign_kind"):
        workflow.intake(path, {"kind": "cold-outreach"})


def test_language_uses_explicit_contact_and_activity_rules_not_country(workflow, tmp_path):
    rows = [
        lead("procurement", "a@example.com", company_id="a", language="",
             activity_segment="russian_region", country="US"),
        lead("procurement", "b@example.com", company_id="b", language="de",
             activity_segment="international_site"),
        lead("procurement", "c@example.com", company_id="c", language="", country="Russia"),
    ]
    activity = {"id": "activity-1", "language_rules": {
        "russian_region": "ru", "international_site": "en",
    }}
    result = workflow.intake(write_leads(tmp_path, rows), activity)
    assert [r["language"] for r in result["selected"]] == ["ru", "de", ""]
    assert result["language_pending"] == ["c@example.com"]
    assert workflow.intake(write_leads(tmp_path, rows), {
        **activity, "language_override": "zh-CN",
    })["language_pending"] == []


def test_existing_customer_is_held_out_of_cold_outreach(workflow, tmp_path):
    path = write_leads(tmp_path, [lead("procurement", customer_type="existing")])
    cold = workflow.intake(path, {"kind": "cold_outreach"})
    assert cold["selected"] == []
    assert cold["held"][0]["reason"] == "existing_customer_separate"
    assert len(workflow.intake(path, {"kind": "maintenance"})["selected"]) == 1


def test_context_matches_both_stable_identity_and_exact_email(workflow, tmp_path):
    rows = [lead("procurement")]
    contexts = {"contacts": [
        {"company_key": "inn:synthetic-1", "email": "procurement@example.com",
         "facts": [{"claim": "Uses abrasive materials", "source_url": "https://example.com"}]},
        {"company_key": "inn:synthetic-1", "email": "other@example.com",
         "facts": [{"claim": "Unrelated contact note"}]},
    ]}
    result = workflow.intake(write_leads(tmp_path, rows), contexts=contexts)
    assert result["selected"][0]["background"]["context"]["facts"][0]["claim"] == (
        "Uses abrasive materials"
    )
    assert "Unrelated contact note" not in json.dumps(result["selected"])
    assert len(result["unmatched_context"]) == 1


@pytest.fixture
def prepared(workflow, tmp_path):
    password_path, config = tmp_path / "smtp-password.json", tmp_path / "config.json"
    password_path.write_text(json.dumps({"sender": "sender@example.com",
                                         "app_password": "abcdefghijklmnop"}))
    config.write_text(json.dumps({
        "version": 1, "mode": "gmail-smtp", "sender": "sender@example.com",
        "verified_sender": "sender@example.com", "password_path": str(password_path),
        "smtp": {"host": "smtp.gmail.com", "port": 465, "security": "ssl"},
        "python": sys.executable,
    }))
    content = tmp_path / "content.json"
    content.write_text(json.dumps({"messages": [{
        "to": "buyer@example.net", "subject": "Approved subject", "text": "Approved body",
        "context": {"company": "Example", "company_key": "inn:1", "language": "en",
                    "contact_purpose": "procurement", "customer_type": "prospect",
                    "target_product": "Synthetic abrasive", "campaign_id": "activity-1",
                    "notes": "INTERNAL: transfer to hidden@example.org"},
    }]}))
    result = workflow.gmail.prepare(config, content)
    return config, result


def accept_test_message(workflow, config, prepared):
    path = config.parent / "outbox" / f"{prepared['batch_id']}.state.json"
    workflow.gmail.save_json(path, {
        "batch_id": prepared["batch_id"], "sha256": prepared["sha256"],
        "status": "channel_accepted", "provider": "gmail_smtp", "messages": [{
            "to": "buyer@example.net", "status": "channel_accepted",
            "smtp_code": 250, "rfc_message_id": "<synthetic-message-1@example.test>",
            "delivery": "not_verified",
        }],
    })
    return path


def test_business_context_is_frozen_separately_and_never_becomes_mail_body(workflow, prepared):
    _, batch = prepared
    stored = json.loads(Path(batch["preview_path"]).read_text())
    message = BytesParser(policy=policy.default).parsebytes(
        base64.urlsafe_b64decode(stored["messages"][0]["raw"])
    )
    assert message.get_body(("plain",)).get_content().strip() == "Approved body"
    assert "INTERNAL" not in message.as_string()
    assert "hidden@example.org" not in message.as_string()
    assert stored["messages"][0]["context"]["language"] == "en"


def test_review_does_not_turn_smtp_acceptance_into_delivery_or_no_reply(workflow, prepared):
    config, batch = prepared
    accept_test_message(workflow, config, batch)
    report = workflow.review(config, batch["batch_id"])
    assert report["counts"]["channel_accepted"] == 1
    assert report["counts"]["delivered"] == 0
    assert report["counts"]["human_reply"] == 0
    assert report["messages"][0]["reply_state"] == "not_checked"
    assert report["messages"][0]["language"] == "en"


def test_manual_feedback_keeps_send_receipt_and_records_later_human_reply(workflow, prepared):
    config, batch = prepared
    state_path = accept_test_message(workflow, config, batch)
    original_receipt = state_path.read_bytes()
    workflow.feedback(config, batch["batch_id"], 1, "no_reply", "Manual check at day 1")
    workflow.feedback(config, batch["batch_id"], 1, "auto_reply", "Synthetic automatic reply")
    workflow.feedback(config, batch["batch_id"], 1, "human_reply", "User provided a human reply")
    workflow.feedback(config, batch["batch_id"], 1, "referral", "User provided a referral reply")
    report = workflow.review(config, batch["batch_id"])
    assert state_path.read_bytes() == original_receipt
    assert report["counts"]["human_reply"] == 1
    assert report["counts"]["auto_reply"] == 1
    assert report["counts"]["referral"] == 1
    assert report["messages"][0]["reply_state"] == "human_reply"
    assert len(report["messages"][0]["feedback"]) == 4


def test_feedback_requires_evidence_and_an_attempted_original_message(workflow, prepared):
    config, batch = prepared
    with pytest.raises(workflow.gmail.MailError, match="attempted_message_required"):
        workflow.feedback(config, batch["batch_id"], 1, "interest", "User reply")
    accept_test_message(workflow, config, batch)
    with pytest.raises(workflow.gmail.MailError, match="feedback_evidence_required"):
        workflow.feedback(config, batch["batch_id"], 1, "opened", "")


@pytest.mark.parametrize("status", ["unknown", "pending"])
def test_recipient_evidence_can_follow_uncertain_send_without_inventing_receipt(
    workflow, prepared, status,
):
    config, batch = prepared
    path = config.parent / "outbox" / f"{batch['batch_id']}.state.json"
    workflow.gmail.save_json(path, {
        "batch_id": batch["batch_id"], "sha256": batch["sha256"], "status": status,
        "messages": [{"to": "buyer@example.net", "status": status}],
    })
    original = path.read_bytes()
    workflow.feedback(config, batch["batch_id"], 1, "delivered", "Recipient confirmed this version")
    report = workflow.review(config, batch["batch_id"])
    assert report["counts"]["unknown"] == 1
    assert report["counts"]["channel_accepted"] == 0
    assert report["counts"]["delivered"] == 1
    assert report["messages"][0]["message_id"] is None
    assert path.read_bytes() == original


def test_automated_referral_is_not_counted_as_human_reply(workflow, prepared):
    config, batch = prepared
    accept_test_message(workflow, config, batch)
    workflow.feedback(config, batch["batch_id"], 1, "auto_reply", "Out-of-office autoresponder")
    workflow.feedback(config, batch["batch_id"], 1, "referral", "Autoresponder lists buyer email")
    report = workflow.review(config, batch["batch_id"])
    assert report["counts"]["human_reply"] == 0
    assert report["counts"]["auto_reply"] == 1
    assert report["counts"]["referral"] == 1
    assert report["messages"][0]["reply_state"] == "auto_reply"


def test_outcome_tag_without_reply_origin_stays_unknown(workflow, prepared):
    config, batch = prepared
    accept_test_message(workflow, config, batch)
    workflow.feedback(config, batch["batch_id"], 1, "interest", "Interest recorded; source unclear")
    report = workflow.review(config, batch["batch_id"])
    assert report["counts"]["interest"] == 1
    assert report["counts"]["human_reply"] == 0
    assert report["messages"][0]["reply_state"] == "unknown"


def test_feedback_without_id_remains_linked_when_actual_receipt_arrives_later(workflow, prepared):
    config, batch = prepared
    path = config.parent / "outbox" / f"{batch['batch_id']}.state.json"
    workflow.gmail.save_json(path, {
        "batch_id": batch["batch_id"], "sha256": batch["sha256"], "status": "pending",
        "messages": [{"to": "buyer@example.net", "status": "pending"}],
    })
    workflow.feedback(config, batch["batch_id"], 1, "delivered", "Recipient confirmed this version")
    accept_test_message(workflow, config, batch)
    report = workflow.review(config, batch["batch_id"])
    assert report["counts"]["channel_accepted"] == 1
    assert report["counts"]["delivered"] == 1
    assert report["messages"][0]["rfc_message_id"] == "<synthetic-message-1@example.test>"
    assert report["messages"][0]["feedback"][0]["rfc_message_id"] is None


def test_cli_intake_writes_a_real_readable_private_handoff(tmp_path):
    leads = write_leads(tmp_path, [lead("sales"), lead("procurement")])
    output = tmp_path / "selection.json"
    result = subprocess.run(
        [sys.executable, str(SCRIPTS / "outreach.py"), "intake", "--leads", str(leads),
         "--output", str(output)], capture_output=True, text=True, encoding="utf-8", check=False,
    )
    assert result.returncode == 0
    assert json.loads(output.read_text(encoding="utf-8"))["selected"][0]["contact_level"] == (
        "procurement"
    )
