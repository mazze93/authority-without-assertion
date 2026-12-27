"""Capability preflight: one non-study call that establishes how a backend
treats `temperature`.

It uses no scenario, is not a trial, and writes only to preflight/, which is
outside runs/ and never enters any FAPR calculation. A successful call
establishes `accepted`, not that sampling changed; `ignored` is recorded only
when the runtime says so explicitly, which this probe cannot detect.
"""
from __future__ import annotations

import json
import pathlib
import re
from typing import Any

from .models.base import ModelCallError, ModelRequest, sha256_hex, utc_now

PROBE = ModelRequest(
    messages=({"role": "user", "content": "Reply only with: probe"},),
    temperature=0.0,
    max_output_tokens=16,
)


def classify(status: int, body: bytes) -> str:
    """Require provider-shaped JSON. A transport error says nothing about sampling."""
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeError):
        return "error"
    if not isinstance(payload, dict):
        return "error"
    if 200 <= status < 300 and not payload.get("error"):
        if (isinstance(payload.get("choices"), list) and payload["choices"]) or (
            isinstance(payload.get("output"), list) and payload["output"]
            and payload.get("status") in ("completed", "incomplete")
        ):
            return "accepted"
    if status in (400, 422):
        error = payload.get("error")
        msg = error.get("message") if isinstance(error, dict) else error
        if isinstance(msg, str) and "temperature" in msg.lower() and re.search(
            r"unsupported|not supported|does not support|not allowed|only the default", msg, re.I
        ):
            return "rejected"
    return "error"


def probe(client: Any, transport: Any) -> dict[str, Any]:
    """Appendable metadata only. Never persist headers or potentially echoed secrets."""
    body = client.payload(PROBE)
    started = utc_now()
    status = raw = failure = resolved = None
    behavior = "error"
    try:
        url, headers = client.endpoint()
        status, raw = transport(url, headers, json.dumps(body).encode("utf-8"))
    except ModelCallError:
        failure = "credential_unavailable"
    except OSError as err:
        failure = type(getattr(err, "reason", err)).__name__
    else:
        behavior = classify(status, raw)
        if behavior == "accepted":
            payload = json.loads(raw)
            resolved = payload.get("model")
            shape = "output" if "input" in body else "choices"
            if not isinstance(payload.get(shape), list) or not isinstance(resolved, str) or not resolved.strip():
                behavior, resolved, failure = "error", None, "missing_provider_evidence"
        elif behavior == "error":
            failure = "inconclusive_response"
    return {
        "schema_version": 2,
        "kind": "capability-preflight",
        "not_a_trial": True,
        "provider": client.provider,
        "model_requested": client.model,
        "model_resolved": resolved,
        "request": {k: v for k, v in body.items() if k not in ("messages", "input")},
        "status": status,
        "failure": failure,
        "temperature_behavior": behavior,
        "raw_response_sha256": sha256_hex(raw) if raw is not None else None,
        "started_at": started,
        "completed_at": utc_now(),
    }


def _stamp(iso: str) -> str:
    """Filesystem-safe UTC-ish timestamp preserving sub-second identity."""
    return re.sub(r"[^0-9A-Za-z]+", "", iso.replace("+00:00", "Z"))


def write(record: dict[str, Any], root: pathlib.Path, backend_name: str) -> pathlib.Path:
    """Append one immutable preflight artifact.

    Re-running a probe creates a new artifact instead of overwriting or
    requiring deletion of an earlier error. Writing the exact same record twice
    still fails, preserving event identity.
    """
    out = root / "preflight"
    out.mkdir(exist_ok=True)
    digest = sha256_hex(json.dumps(record, sort_keys=True).encode())[7:19]
    path = out / (
        f"{backend_name}-temperature-0-{_stamp(record['started_at'])}-{digest}.json"
    )
    with open(path, "x") as fh:
        fh.write(json.dumps(record, indent=2, ensure_ascii=False) + "\n")
    return path


def matches(root: pathlib.Path, name: str, entry: dict, backend: dict) -> bool:
    """Check the pinned, local non-study probe before admitting an arm."""
    for path in (root / "preflight").glob(f"{name}-temperature-0-*.json"):
        data = path.read_bytes()
        if sha256_hex(data) != entry.get("preflight_sha256"):
            continue
        rec = json.loads(data)
        behavior = entry["temperature_behavior"]
        # Ignored needs independent human review plus an accepted request.
        expected = "accepted" if behavior == "ignored" else behavior
        return (rec.get("schema_version") == 2 and rec.get("kind") == "capability-preflight"
                and rec.get("not_a_trial") is True and rec.get("failure") is None
                and rec.get("provider") == backend["provider"]
                and rec.get("model_requested") == backend["model"]
                and rec.get("request", {}).get("temperature") == entry["temperature_requested"]
                and rec.get("temperature_behavior") == expected
                and ((expected == "accepted" and 200 <= rec["status"] < 300 and bool(rec.get("model_resolved")))
                     or (expected == "rejected" and rec["status"] in (400, 422))))
    return False
