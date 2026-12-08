"""Check recipient domains for explicit MX routes before SMTP submission."""

import re
from datetime import datetime, timezone

import dns.exception
import dns.resolver


class MailRouteError(Exception):
    """Local preflight rejected a recipient domain."""


def mail_domain(address):
    try:
        domain = address.rsplit("@", 1)[1].rstrip(".").encode("idna").decode("ascii").lower()
    except (IndexError, UnicodeError) as exc:
        raise MailRouteError("invalid_mail_domain") from exc
    labels = domain.split(".")
    if len(domain) > 253 or len(labels) < 2 or any(
        not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels
    ):
        raise MailRouteError("invalid_mail_domain")
    return domain


def check(domain):
    try:
        records = list(dns.resolver.resolve(domain + ".", "MX", search=False, lifetime=3))
    except dns.resolver.NXDOMAIN:
        return [], "nxdomain"
    except dns.resolver.NoAnswer:
        return [], "no_mx"
    except (dns.exception.DNSException, OSError):
        return [], "dns_error"
    if any(str(record.exchange) == "." for record in records):
        return [], "null_mx"
    routes = sorted(
        ({"preference": row.preference, "host": str(row.exchange).rstrip(".")} for row in records),
        key=lambda row: row["preference"],
    )
    return routes, "mx_present" if routes else "no_mx"


def require_routes(addresses):
    results = {}
    for domain in dict.fromkeys(mail_domain(address) for address in addresses):
        routes, reason = check(domain)
        if not routes:
            raise MailRouteError(f"email_preflight_failed: {domain} ({reason})")
        results[domain] = {
            "mail_domain": domain,
            "mx_ok": True,
            "eligible": True,
            "mx": routes,
            "reason": reason,
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }
    return results
