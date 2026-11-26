"""paragone -- the agent-facing door of the live-test campaign.

One tool, ``paragone_verify``, in its own toolset: the read-only ``paragone``
tool stays read-only, and an agent that may read leads is not thereby allowed to
spend model time on them. The tool is a client of paragone's API: selection,
caps, program and containers all live in paragone, and its refusals (HTTP 400)
are returned as they come.
"""

from __future__ import annotations

import json
import logging
from collections import Counter
from typing import Any

from .client import ApiError, ParagoneApi

log = logging.getLogger(__name__)

OPS = ("start", "status", "stop")
MAX_ROWS = 25
REASON_CHARS = 200
_OPTIONS = {
    "limit": {
        "type": "integer",
        "minimum": 1,
        "maximum": 1000,
        "description": "Maximum number of leads tested. Required: it bounds the spend.",
    },
    "jobs": {"type": "integer", "minimum": 1, "description": "Simultaneous runs."},
    "incomplete": {"type": "boolean", "description": "Also test INCOMPLETE leads."},
    "preset": {"type": "string"},
}

SCHEMA = {
    "name": "paragone_verify",
    "description": (
        "Live-test paragone leads: paragone starts a tester agent container and runs one agent "
        "per lead, the verdict is written to its database. start returns the job at once (an "
        "HTTP 400 says what is missing: agents settings or program_rules.yaml); status reads "
        "the current job, or the runs of a campaign; stop interrupts the campaign in progress. "
        "Only untested SOURCE_REACHED and MIXED leads are selected. This spends model "
        "tokens: start only what the user asked for."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "op": {"type": "string", "enum": list(OPS)},
            "options": {
                "type": "object",
                "description": "start only.",
                "properties": _OPTIONS,
                "required": ["limit"],
                "additionalProperties": False,
            },
            "campaign": {
                "type": "integer",
                "description": "status only: a campaign id (the job's campaign_id) for its runs.",
            },
            "port": {"type": "integer", "description": "paragone API port."},
        },
        "required": ["op"],
    },
}


def _out(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _start_body(options: dict[str, Any]) -> dict[str, Any]:
    unknown = sorted(set(options) - set(_OPTIONS))
    if unknown:
        raise ValueError(f"unknown options {unknown} (admitted: {sorted(_OPTIONS)})")
    limit = options.get("limit")
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ValueError("start requires options.limit, an integer >= 1")
    return {**options, "origin": "tool"}


def _compact(campaign: dict[str, Any]) -> dict[str, Any]:
    """A campaign without its full runs: counts, then the last runs only."""
    runs = campaign["runs"]
    rows = [
        {
            "id": run["id"],
            "lead_id": run["lead_id"],
            "status": run["status"],
            "verdict": run["verdict"],
            "reason": (run["reason"] or "")[:REASON_CHARS],
        }
        for run in runs[-MAX_ROWS:]
    ]
    return {
        "id": campaign["id"],
        "origin": campaign["origin"],
        "preset": campaign["preset"],
        "created_at": campaign["created_at"],
        "runs_total": len(runs),
        "by_status": dict(Counter(run["status"] for run in runs)),
        "by_verdict": dict(Counter(run["verdict"] for run in runs if run["verdict"])),
        "runs_shown": len(rows),
        "runs": rows,
    }


def paragone_verify(args: dict[str, Any], **_kwargs: Any) -> str:
    """Handler for the ``paragone_verify`` tool. Returns JSON, never raises."""
    try:
        op = args.get("op")
        if op not in OPS:
            return _out({"error": f"unknown op {op!r}", "admitted_ops": list(OPS)})
        body = _start_body(args.get("options") or {}) if op == "start" else None
        api = ParagoneApi(args.get("port"))
        if op == "start":
            return _out({"job": api.start_verify(body or {})})
        if op == "stop":
            return _out({"job": api.stop_job()})
        campaign = args.get("campaign")
        if campaign is None:
            return _out(api.jobs())
        if not isinstance(campaign, int) or isinstance(campaign, bool):
            return _out({"error": "`campaign` must be an integer"})
        return _out(_compact(api.campaign(campaign)))
    except (ApiError, ValueError) as error:
        return _out({"error": str(error)})
    except Exception as error:  # the handler contract is: never raise
        log.exception("paragone_verify failed")
        return _out({"error": f"{type(error).__name__}: {error}"})


def register_tools(ctx) -> None:
    """Register ``paragone_verify`` in the ``paragone-verify`` toolset."""
    ctx.register_tool(
        name="paragone_verify",
        toolset="paragone-verify",
        schema=SCHEMA,
        handler=paragone_verify,
        description=SCHEMA["description"],
        emoji="\U0001f9ea",  # test tube
    )
