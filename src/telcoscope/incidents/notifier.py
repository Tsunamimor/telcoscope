"""Send incident notifications to a configurable webhook."""

from __future__ import annotations

import os
from typing import Any
from uuid import uuid4

import httpx
from loguru import logger

_WEBHOOK_URL = os.getenv("INCIDENT_WEBHOOK_URL")

# A response header that only the real endpoint sends. The default is
# webhook-tester's; change it for other endpoints, or set it to an empty
# string to skip the check (Slack, for example, sends nothing distinctive).
_VERIFY_HEADER = os.getenv("INCIDENT_WEBHOOK_VERIFY_HEADER", "X-Wh-Request-Id").strip()

# webhook-tester sends this when it invents a session for an unknown UUID.
_AUTO_CREATED_HEADER = "X-Wh-Created-Automatically"

_PLACEHOLDERS = ("abc123", "example.com", "your-uuid-here")


class WebhookVerificationError(Exception):
    """The configured webhook could not be shown to be the real endpoint."""


def webhook_configured() -> bool:
    """Return True if a webhook URL is set."""
    return bool(_WEBHOOK_URL)


def verify_endpoint() -> None:
    """Ping the webhook and check it identifies itself.

    Catch-all servers answer 2xx on any path, so a 2xx alone doesn't show
    that anyone will see the payload. Does nothing if no webhook is
    configured. Messages omit the URL because it can contain a secret.

    Raises:
        WebhookVerificationError: if the endpoint can't be verified.
    """
    if not _WEBHOOK_URL:
        return

    for placeholder in _PLACEHOLDERS:
        if placeholder in _WEBHOOK_URL.lower():
            logger.warning(
                "INCIDENT_WEBHOOK_URL contains '{}': is it a placeholder copied from docs?",
                placeholder,
            )

    if not _VERIFY_HEADER:
        logger.warning("INCIDENT_WEBHOOK_VERIFY_HEADER is empty: webhook not verified")
        return

    try:
        resp = httpx.post(_WEBHOOK_URL, json={"ping": True, "sentinel": str(uuid4())}, timeout=5.0)
    except Exception as e:
        raise WebhookVerificationError(f"ping failed ({type(e).__name__})") from None

    if not resp.is_success:
        raise WebhookVerificationError(f"ping returned HTTP {resp.status_code}")
    if _AUTO_CREATED_HEADER in resp.headers:
        raise WebhookVerificationError("the session did not exist and was created by the ping")
    if not resp.headers.get(_VERIFY_HEADER):
        raise WebhookVerificationError(
            f"ping returned HTTP {resp.status_code} without a {_VERIFY_HEADER} header; fix "
            "INCIDENT_WEBHOOK_URL, or set INCIDENT_WEBHOOK_VERIFY_HEADER to a header your "
            "endpoint sends (empty to skip this check)"
        )


def notify(incident: dict[str, Any]) -> bool:
    """POST an incident to the configured webhook. Returns True on success.

    If no webhook URL is set (common in CI and local dev), skip silently
    and return False — the caller can treat that as 'not yet notified'
    and the row stays available for re-notification once a URL is set.
    """
    if not _WEBHOOK_URL:
        logger.debug("notifier.skipped (no INCIDENT_WEBHOOK_URL)")
        return False

    payload = {
        "incident_id": str(incident["incident_id"]),
        "cell_id": incident["cell_id"],
        "severity": incident["severity"],
        "ts_start": incident["ts_start"].isoformat(),
        "ts_end": incident["ts_end"].isoformat(),
        "detection_count": incident["detection_count"],
        "methods": incident["methods"],
        "dominant_kpi": incident.get("dominant_kpi"),
    }

    # Failures log only the status or exception type: httpx error messages
    # contain the URL, which can be a secret.
    try:
        resp = httpx.post(_WEBHOOK_URL, json=payload, timeout=5.0)
    except Exception as e:
        error = type(e).__name__
    else:
        if resp.is_success:
            logger.info("notifier.sent incident_id={}", payload["incident_id"])
            return True
        error = f"HTTP {resp.status_code}"

    logger.warning("notifier.failed incident_id={} error={}", payload["incident_id"], error)
    return False
