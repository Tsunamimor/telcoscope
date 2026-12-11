"""LLM-driven incident narrator.

Generates human-readable incident summaries by passing the structured incident
record (anomaly + ranked RCA hypotheses + supporting evidence) to an LLM: a
Claude model via the Anthropic API, or a small open model on the operator's
own machine via Ollama.

Has three modes, configured via ``settings.narrator_mode`` or the ``mode``
argument of ``narrate``:

- ``mock``: returns a deterministic, template-based summary. Used in CI and
  in tests. Nothing leaves the machine.
- ``live``: calls the Anthropic API. Requires ``settings.anthropic_api_key``
  and raises without it, rather than writing mock text where live text was
  asked for.
- ``local``: calls an Ollama server (``settings.ollama_url``, default
  ``http://localhost:11434``) running ``settings.ollama_model``. Nothing
  leaves the operator's network and nothing is billed. Raises with a clear
  message if Ollama isn't running or doesn't have the model.

The mock mode is the default — live and local are opt-in, to avoid surprising
the user with API charges or a slow run waiting on a model.
"""

from __future__ import annotations

import json
import random
import time
from collections.abc import Callable
from datetime import datetime
from functools import lru_cache
from typing import Any, Literal

from loguru import logger

from telcoscope.config import settings

SYSTEM_PROMPT = """\
You are a mobile network operations analyst writing an incident summary for an \
on-call engineer. The engineer is technically literate, knows LTE / 3GPP \
terminology, and will read your summary on a phone at 3 a.m.

Your output must be:
- One paragraph, plain prose, 80–120 words.
- Lead with what happened, then where, then likely cause, then suggested action.
- No bullets, no headers, no greetings, no "I" or "we".
- Cite specific evidence (alarm types, parameter changes, neighbour cells) \
when present.
- Each hypothesis has a confidence_tier. State a "confident" cause plainly, call a "likely" one likely, and say explicitly that an "uncertain" one is uncertain.
"""

Mode = Literal["mock", "live", "local"]
Tier = Literal["confident", "likely", "uncertain"]

# Confidence tiers (BKL-019). Rule confidences start at 0.60-0.90 and are
# scaled by the weakest trigger's strength. On dev (seed 42) 275 of 277 top
# hypotheses name the right rule, yet 131 fell under the old single 0.5
# flag; these bands flag 66 as uncertain, call 100 likely and 111 confident.
UNCERTAIN_BELOW = 0.30
CONFIDENT_FROM = 0.60

_CAUSE_LEAD: dict[Tier, str] = {
    "confident": "Most likely cause",
    "likely": "Likely cause",
    "uncertain": "Possible cause",
}

# Live and local modes: attempts on 429, 5xx (529 overloaded included) and
# timeouts (live: connection errors too) before the error is raised.
MAX_ATTEMPTS = 5
_BACKOFF_BASE_S = 2.0
_BACKOFF_MAX_S = 60.0

# Local mode. A small model on a laptop CPU can take a minute or more per
# narrative, and the first call also loads the model.
_LOCAL_CONNECT_TIMEOUT_S = 5.0
_LOCAL_READ_TIMEOUT_S = 300.0
# Ollama samples even at temperature 0; a fixed seed makes reruns repeat.
LOCAL_SEED = 0
_MAX_OUTPUT_TOKENS = 400


def narrate(incident: dict[str, Any], *, mode: Mode | None = None) -> str:
    """Produce a human-readable incident narrative.

    Parameters
    ----------
    incident:
        Structured incident record. ``narrate.run`` passes ``incident`` (the
        ``analytics.incidents`` row) and ``hypotheses`` (the top-N
        ``analytics.rca_hypotheses`` rows by rank, each with its JSONB
        ``evidence``). The older shape with an ``anomaly`` record and
        hypotheses carrying ``likely_cause`` directly is also accepted. Any
        key may be missing.
    mode:
        ``mock``, ``live`` or ``local``; defaults to ``settings.narrator_mode``.

    Returns:
    -------
    A short paragraph describing the incident for an on-call engineer.
    """
    mode = mode or settings.narrator_mode
    if mode == "mock":
        return _mock_narrate(incident)
    if mode == "live":
        return _live_narrate(incident)
    if mode == "local":
        return _local_narrate(incident)
    raise ValueError(f"unknown narrator mode {mode!r} (expected 'mock', 'live' or 'local')")


# --- mock -------------------------------------------------------------------


def _mock_narrate(incident: dict[str, Any]) -> str:
    """Deterministic, template-based narrative for CI / offline use.

    Follows the system prompt's order (what, where, cause, action) from the
    same fields a live narrative would draw on, so the two are comparable.
    """
    record = _as_dict(incident.get("incident")) or _as_dict(incident.get("anomaly"))
    hypotheses = [h for h in incident.get("hypotheses") or [] if isinstance(h, dict)]
    kpi = record.get("dominant_kpi") or record.get("kpi_name") or "an unspecified KPI"
    tied, detected = _incident_kpis(record, hypotheses)
    if len(tied) > 1:
        kpi = _join(tied)
    cell = record.get("cell_id", "?")
    severity = str(record.get("severity") or "unknown")

    what = f"[MOCK] {severity.title()} {kpi} degradation on cell {cell}"
    if "kpi_value" in record or "baseline" in record:
        what += (
            f" (observed {record.get('kpi_value', '?')}, baseline {record.get('baseline', '?')})"
        )
    start, end = record.get("ts_start"), record.get("ts_end")
    if start and end and _fmt_ts(end) != _fmt_ts(start):
        what += f" from {_fmt_ts(start)} to {_fmt_ts(end)}"
    elif start:
        what += f" at {_fmt_ts(start)}"
    count = record.get("detection_count")
    if count:
        what += f", {count} detection{'' if count == 1 else 's'}"
    also = [k for k in detected if k not in tied]
    if len(tied) > 1 and also:
        what += f"; also detected {_join(also)}"
    sentences = [what + "."]

    if not hypotheses:
        sentences.append("No RCA rule matched, so no clear cause identified.")
        sentences.append("Review recent alarms and configuration changes on the affected element.")
        return " ".join(sentences)

    top = hypotheses[0]
    snapshot = _as_dict(_as_dict(top.get("evidence")).get("rule_snapshot"))
    cause = top.get("likely_cause") or snapshot.get("likely_cause") or "an unnamed cause"
    confidence = _as_float(top.get("confidence"))
    rule = f"{top['rule_id']}, " if top.get("rule_id") else ""
    tier = confidence_tier(confidence)
    sentences.append(f"{_CAUSE_LEAD[tier]}: {cause} ({rule}confidence {confidence:.0%}).")

    cited = _evidence_phrases(top.get("evidence"))
    if cited:
        sentences.append("Evidence: " + "; ".join(cited) + ".")

    actions = [a for a in snapshot.get("suggested_actions") or [] if isinstance(a, str)]
    action = (
        actions[0]
        if actions
        else ("Review recent alarms and configuration changes on the affected element")
    )
    sentences.append(f"Suggested action: {action.rstrip('.')}.")

    if tier == "uncertain":
        sentences.append("Low confidence: treat this cause as a lead, not a diagnosis.")

    others = [
        f"{h.get('rule_id', '?')} ({_as_float(h.get('confidence')):.0%})" for h in hypotheses[1:]
    ]
    if others:
        sentences.append("Other candidates: " + ", ".join(others) + ".")
    return " ".join(sentences)


def confidence_tier(confidence: float) -> Tier:
    """How firmly a narrative states a hypothesis of this confidence."""
    if confidence < UNCERTAIN_BELOW:
        return "uncertain"
    if confidence < CONFIDENT_FROM:
        return "likely"
    return "confident"


def _with_tiers(incident: dict[str, Any]) -> dict[str, Any]:
    """The incident with each dict hypothesis given its ``confidence_tier``."""
    hypotheses = [
        {**h, "confidence_tier": confidence_tier(_as_float(h.get("confidence")))}
        if isinstance(h, dict)
        else h
        for h in incident.get("hypotheses") or []
    ]
    return {**incident, "hypotheses": hypotheses} if hypotheses else incident


def _incident_kpis(
    record: dict[str, Any], hypotheses: list[dict[str, Any]]
) -> tuple[list[str], list[str]]:
    """(KPIs tied for dominant_kpi, every KPI detected), dominant first.

    From the incident record if it has them, else from the first
    hypothesis evidence that does (the RCA engine records both). Empty
    when neither has them.
    """
    sources = [record, *(_as_dict(h.get("evidence")) for h in hypotheses)]
    source = next((s for s in sources if s.get("tied_kpis") or s.get("detected_kpis")), {})
    tied = [str(k) for k in source.get("tied_kpis") or []]
    detected = [str(k) for k in source.get("detected_kpis") or []]
    return tied, detected


def _join(items: list[str]) -> str:
    """``a``, ``a and b``, ``a, b and c``."""
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _evidence_phrases(evidence: Any) -> list[str]:
    """One phrase per trigger in a hypothesis's evidence."""
    if isinstance(evidence, list):  # older shape: ready-made strings
        return [str(e) for e in evidence]
    triggers = _as_dict(evidence).get("triggers") or []
    return [_trigger_phrase(t) for t in triggers if isinstance(t, dict)]


def _trigger_phrase(t: dict[str, Any]) -> str:
    """Describe one trigger's evidence, tolerating missing fields."""
    kind = t.get("type")
    if kind == "concurrent_fm_alarm":
        where = f" on eNB {t['enb_id']}" if t.get("enb_id") is not None else ""
        if t.get("matched_cell_id") is not None:
            where = f" on cell {t['matched_cell_id']}"
        when = f" raised {_fmt_ts(t['raised_at'])}" if t.get("raised_at") else ""
        return f"{t.get('severity', '?')} {t.get('alarm_type', 'alarm')}{where}{when}"
    if kind == "recent_cm_change":
        phrase = f"{t.get('parameter', 'a parameter')} changed"
        if "old_value" in t or "new_value" in t:
            phrase += f" from {t.get('old_value', '?')} to {t.get('new_value', '?')}"
        if t.get("matched_cell_id") is not None:
            phrase += f" on cell {t['matched_cell_id']}"
        if t.get("changed_by"):
            phrase += f" by {t['changed_by']}"
        if t.get("changed_at"):
            phrase += f" at {_fmt_ts(t['changed_at'])}"
        return phrase
    if kind == "neighbour_cell_anomaly":
        ids = ", ".join(str(c) for c in t.get("neighbour_cell_ids") or [])
        count = t.get("neighbour_cell_count", "?")
        total = t.get("neighbour_cells_total")
        phrase = f"{count} of {total}" if total is not None else f"{count}"
        phrase += " other cells on the eNB anomalous"
        return phrase + (f" (cells {ids})" if ids else "")
    if kind == "kpi_pattern":
        change = t.get("pct_change")
        phrase = f"{t.get('kpi', 'a KPI')} {t.get('direction', 'change')}"
        if isinstance(change, int | float):
            phrase += f" of {abs(change):.1f}%"
        if "baseline_value" in t and "current_value" in t:
            phrase += f" ({_fmt_num(t['baseline_value'])} to {_fmt_num(t['current_value'])})"
        return phrase
    return f"{kind or 'unknown'} trigger"


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _fmt_num(value: Any) -> str:
    return f"{value:.1f}" if isinstance(value, int | float) else str(value)


def _fmt_ts(value: Any) -> str:
    """``2026-12-01 04:00 UTC`` for datetimes and ISO strings; else as is."""
    if isinstance(value, str):
        text = value
        try:
            value = datetime.fromisoformat(text)
        except ValueError:
            return text
    if isinstance(value, datetime):
        suffix = " UTC" if value.utcoffset() is not None and not value.utcoffset() else ""
        return value.strftime("%Y-%m-%d %H:%M") + suffix
    return str(value)


# --- live -------------------------------------------------------------------


def _live_narrate(incident: dict[str, Any], *, sleep: Callable[[float], None] = time.sleep) -> str:
    """Live call to the Anthropic API, retrying with backoff on 429 and 5xx."""
    if not settings.anthropic_api_key:
        raise RuntimeError(
            "Live narration needs ANTHROPIC_API_KEY; unset NARRATE_MODE to use mock mode"
        )
    import anthropic

    client = _client(settings.anthropic_api_key)
    user_content = _format_incident_for_prompt(_with_tiers(incident))

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            message = client.messages.create(
                model=settings.anthropic_model,
                max_tokens=_MAX_OUTPUT_TOKENS,
                temperature=0,
                system=SYSTEM_PROMPT,
                messages=[{"role": "user", "content": user_content}],
            )
            break
        except (
            anthropic.RateLimitError,
            anthropic.InternalServerError,
            anthropic.OverloadedError,
            anthropic.APIConnectionError,
        ) as e:
            if attempt == MAX_ATTEMPTS:
                raise
            response = getattr(e, "response", None)
            retry_after = response.headers.get("retry-after") if response is not None else None
            delay = _backoff(attempt, retry_after)
            logger.warning(
                "{} (attempt {}/{}), retrying in {:.1f}s",
                type(e).__name__,
                attempt,
                MAX_ATTEMPTS,
                delay,
            )
            sleep(delay)

    if message.stop_reason == "max_tokens":
        logger.warning("Narrative hit max_tokens and may be cut off")
    parts = [b.text for b in message.content if b.type == "text"]
    return "".join(parts).strip()


def _backoff(attempt: int, retry_after: str | None) -> float:
    """The server's ``retry-after`` if given, else exponential with jitter."""
    try:
        if retry_after is not None:
            return min(float(retry_after), _BACKOFF_MAX_S)
    except ValueError:
        pass
    return min(_BACKOFF_BASE_S * 2.0 ** (attempt - 1) + random.uniform(0, 1), _BACKOFF_MAX_S)


@lru_cache(maxsize=1)
def _client(api_key: str) -> Any:
    """One client per key; ``_live_narrate`` does the retries."""
    from anthropic import Anthropic

    return Anthropic(api_key=api_key, max_retries=0)


# --- local (Ollama) -----------------------------------------------------------


def _local_narrate(incident: dict[str, Any], *, sleep: Callable[[float], None] = time.sleep) -> str:
    """Call Ollama's chat API, retrying with backoff on 429, 5xx and timeouts.

    Fails at once, with what to do, when Ollama isn't running or doesn't
    have the model: retrying cannot fix either.
    """
    import httpx

    model = settings.ollama_model
    body = {
        "model": model,
        "stream": False,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": _format_incident_for_prompt(_with_tiers(incident))},
        ],
        "options": {"temperature": 0, "seed": LOCAL_SEED, "num_predict": _MAX_OUTPUT_TOKENS},
    }
    url = _ollama_url("/api/chat")
    client = _http_client()

    for attempt in range(1, MAX_ATTEMPTS + 1):
        retry_after = None
        try:
            response = client.post(url, json=body)
        except httpx.ConnectError as e:
            raise RuntimeError(_not_running(e)) from e
        except httpx.TimeoutException as e:
            failure = f"{type(e).__name__} after {_LOCAL_READ_TIMEOUT_S:.0f}s"
            error: Exception = e
        else:
            status = response.status_code
            if status < 300:
                return _local_text(response)
            if status == 404:
                raise RuntimeError(
                    f"Ollama at {settings.ollama_url} has no model {model!r} "
                    f"({_ollama_error(response)}); run `ollama pull {model}` or set OLLAMA_MODEL"
                )
            if status != 429 and status < 500:
                raise RuntimeError(
                    f"Ollama rejected the request ({status}): {_ollama_error(response)}"
                )
            failure = f"HTTP {status}: {_ollama_error(response)}"
            error = httpx.HTTPStatusError(failure, request=response.request, response=response)
            retry_after = response.headers.get("retry-after")
        if attempt == MAX_ATTEMPTS:
            raise RuntimeError(f"Ollama failed {MAX_ATTEMPTS} times; last: {failure}") from error
        delay = _backoff(attempt, retry_after)
        logger.warning(
            "Ollama {} (attempt {}/{}), retrying in {:.1f}s", failure, attempt, MAX_ATTEMPTS, delay
        )
        sleep(delay)
    raise AssertionError("unreachable")  # the loop returns or raises


def check_local() -> str | None:
    """Why local mode can't run right now, or None if it can.

    Lets ``make narrate`` stop before touching the database when Ollama
    isn't running or hasn't pulled the model.
    """
    import httpx

    try:
        response = _http_client().get(_ollama_url("/api/tags"))
    except httpx.ConnectError as e:
        return _not_running(e)
    except httpx.HTTPError as e:
        return f"Ollama at {settings.ollama_url} did not answer: {type(e).__name__}"
    if response.status_code >= 300:
        return f"Ollama at {settings.ollama_url} answered HTTP {response.status_code}"
    try:
        models = response.json().get("models") or []
        names = {str(m.get("name")) for m in models if isinstance(m, dict)}
    except (ValueError, AttributeError):
        return f"Ollama at {settings.ollama_url} sent an unexpected model list"
    wanted = settings.ollama_model
    if wanted not in names and f"{wanted}:latest" not in names:
        have = ", ".join(sorted(names)) or "none"
        return (
            f"Ollama at {settings.ollama_url} has no model {wanted!r} (has: {have}); "
            f"run `ollama pull {wanted}` or set OLLAMA_MODEL"
        )
    return None


def _local_text(response: Any) -> str:
    """The narrative from an Ollama chat response; raises if there is none."""
    try:
        data = response.json()
        text = str(data["message"]["content"]).strip()
    except (ValueError, KeyError, TypeError) as e:
        raise RuntimeError(f"Ollama sent an unexpected response: {response.text[:200]!r}") from e
    if not text:
        # Storing "" would mark the incident narrated and hide the failure.
        raise RuntimeError("Ollama returned an empty narrative")
    if data.get("done_reason") == "length":
        logger.warning("Narrative hit the token limit and may be cut off")
    return text


def _ollama_url(path: str) -> str:
    return settings.ollama_url.rstrip("/") + path


def _ollama_error(response: Any) -> str:
    """Ollama's own error message if it sent one, else the start of the body."""
    try:
        return str(response.json().get("error") or response.text[:200])
    except (ValueError, AttributeError):
        return str(response.text[:200])


def _not_running(e: Exception) -> str:
    return (
        f"No Ollama answering at {settings.ollama_url} ({type(e).__name__}); "
        "start it with `ollama serve`, or set OLLAMA_URL"
    )


@lru_cache(maxsize=1)
def _http_client() -> Any:
    """One HTTP client for the run; ``_local_narrate`` does the retries."""
    import httpx

    return httpx.Client(
        timeout=httpx.Timeout(_LOCAL_READ_TIMEOUT_S, connect=_LOCAL_CONNECT_TIMEOUT_S)
    )


def _format_incident_for_prompt(incident: dict[str, Any]) -> str:
    """Render an incident dict into a human-readable prompt block."""
    return (
        "Incident details (JSON):\n\n"
        f"{json.dumps(incident, indent=2, default=str, sort_keys=True)}\n\n"
        "Write the incident summary."
    )
