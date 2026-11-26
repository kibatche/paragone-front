"""paragone -- the agent-facing half: one read-only tool over the local API.

Nine reads (``meta`` ``leads_count`` ``summary`` ``leads`` ``lead`` ``dossier``
``source`` ``duplicates`` ``files``) against ``paragone --serve`` on
``127.0.0.1``. Everything that writes, executes or spends (``/scan``,
``/judge``, ``PUT /config``, ``/lead/:id/human``, ``/lead/:id/open``) and the
judge's own material (``/vocabulary``, ``/analyzers``, ``/tokens``, ``/jobs``,
``/matches``) are absent by design: they belong to Jev and to kbtch_, not to an
agent.

Two guards exist because the raw routes are agent-hostile:

* ``GET /api/source?id=`` returns the WHOLE file (6.1 MB measured on lead 129 of
  the Changi corpus). ``op="source"`` windows it around the sink's line here, in
  the tool, which is why the route is never exposed as-is.
* ``GET /api/leads`` without ``limit`` returns up to 200 rows. This tool applies
  ``limit=10`` when the caller gives none and says so via ``limitApplied``.

Any body that would still blow past ``MAX_BODY_CHARS`` is refused with its
measured size and the parameter to lower, rather than silently truncated into a
half-record the model would read as whole.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Optional

import httpx

from .client import DEFAULT_PORT, TIMEOUT_S, base_url
from .window import window_source

log = logging.getLogger(__name__)

DEFAULT_LIMIT = 10
DEFAULT_AROUND = 20
MAX_BODY_CHARS = 40000

_CLASSES = [
    "CSPT", "XSS", "CODE_EXEC", "OPEN_REDIRECT", "WEB_MESSAGE",
    "COOKIE_INVENTORY", "GRAPHQL_INVENTORY", "HOSTNAME_INVENTORY", "ROBUST_PATH",
    "DOCUMENT_DOMAIN_INVENTORY", "LOCAL_STORAGE_INVENTORY", "SESSION_STORAGE_INVENTORY",
    "WINDOW_NAME_INVENTORY", "SECRET_INVENTORY", "REGEX_MATCH_INVENTORY",
    "REGEX_PATTERN_INVENTORY",
]
_VERDICTS = ["SOURCE_REACHED", "MIXED", "LITERAL_ONLY", "INCOMPLETE", "NAMED_BOUNDARY", "OPAQUE"]
_SCORES = ["HIGH", "MEDIUM", "IN_DEPTH", "REJECT"]
_HUMAN = ["LEAD", "REJECT", "ESCALATE", "CONFIRMED", "DORMANT", "INFO"]
_MASKS = ["showInventory", "showDuplicates", "showLiteral", "showRejected", "showReviewed"]

_LEAD_FILTERS = [
    "class", "kind", "verdict", "score", "analyzer", "human", "unjudged", "q",
    "limit", "offset", *_MASKS,
]
_FILE_FILTERS = ["status", "q", "limit", "offset"]

# op -> (path builder, needs an id, admitted filter names, does it paginate)
_OPS: dict[str, dict[str, Any]] = {
    "meta": {"path": lambda i: "/meta", "id": False, "filters": [], "paged": False},
    "leads_count": {"path": lambda i: "/leads/count", "id": False, "filters": _LEAD_FILTERS, "paged": False},
    "summary": {"path": lambda i: "/summary", "id": False, "filters": [], "paged": False},
    "leads": {"path": lambda i: "/leads", "id": False, "filters": _LEAD_FILTERS, "paged": True},
    "lead": {"path": lambda i: f"/lead/{i}", "id": True, "filters": [], "paged": False},
    "dossier": {"path": lambda i: f"/lead/{i}/dossier", "id": True, "filters": [], "paged": False},
    "duplicates": {"path": lambda i: f"/lead/{i}/duplicates", "id": True, "filters": [], "paged": False},
    "files": {"path": lambda i: "/files", "id": False, "filters": _FILE_FILTERS, "paged": True},
    "source": {"path": lambda i: "/source", "id": True, "filters": [], "paged": False},
}

SCHEMA = {
    "name": "paragone",
    "description": (
        "Read paragone's triage database (static client-side vuln leads from JS bundles) "
        "over the local `paragone --serve` API. Read-only: scanning, judging, human verdicts "
        "and opening the editor are deliberately not here. One paragone process serves ONE "
        "project (its cwd at launch), so call op='meta' first to see which project answers. "
        "A score from the Jev judge is a triage signal, never a proof."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "op": {
                "type": "string",
                "enum": list(_OPS),
                "description": (
                    "meta: project root, db path, api version. "
                    "leads_count: total plus what each default mask hides. "
                    "summary: counts per class and verdict. "
                    "leads: the queue, best first (priority then expectation). "
                    "lead: one lead's full record INCLUDING the complete taint path (large: "
                    "prefer dossier/leads unless you need exact AST positions). "
                    "dossier: the narrativised case sent to the judge, plus verdict legends. "
                    "source: a window of numbered code lines around the sink. "
                    "duplicates: leads folded into this one. "
                    "files: the scanned corpus."
                ),
            },
            "id": {
                "type": "integer",
                "description": "Lead id. Required for op=lead, dossier, duplicates, source.",
            },
            "filters": {
                "type": "object",
                "description": (
                    "Query parameters for the op. leads/leads_count accept class, kind, verdict, "
                    "score, analyzer, human, unjudged, q, limit, offset and the five show* masks; "
                    "files accepts status, q, limit, offset. Any other op "
                    "takes none. The default queue hides inventory, duplicates, literal-only, "
                    "rejected and already-reviewed leads: lift a mask with e.g. showInventory='1'."
                ),
                "properties": {
                    "class": {"type": "string", "enum": _CLASSES},
                    "kind": {"type": "string", "enum": ["impact", "inventory"]},
                    "verdict": {"type": "string", "enum": _VERDICTS},
                    "score": {"type": "string", "enum": _SCORES},
                    "human": {"type": "string", "enum": _HUMAN},
                    "analyzer": {"type": "string"},
                    "unjudged": {"type": "string", "enum": ["0", "1"]},
                    "q": {
                        "type": "string",
                        "description": "Substring of the path, the match, or the reconstructed text.",
                    },
                    "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
                    "offset": {"type": "integer", "minimum": 0},
                    "showInventory": {"type": "string", "enum": ["0", "1"]},
                    "showDuplicates": {"type": "string", "enum": ["0", "1"]},
                    "showLiteral": {"type": "string", "enum": ["0", "1"]},
                    "showRejected": {"type": "string", "enum": ["0", "1"]},
                    "showReviewed": {"type": "string", "enum": ["0", "1"]},
                    "status": {"type": "string", "enum": ["ok", "not_js", "parse_error"]},
                },
                "additionalProperties": False,
            },
            "around": {
                "type": "integer",
                "minimum": 0,
                "maximum": 200,
                "description": f"op=source only: lines of context on each side of the sink (default {DEFAULT_AROUND}).",
            },
            "port": {
                "type": "integer",
                "description": f"Port of the paragone instance to read (default {DEFAULT_PORT}). A second project is a second process on another port.",
            },
        },
        "required": ["op"],
    },
}


def _err(message: str, **extra: Any) -> str:
    payload = {"error": message}
    payload.update(extra)
    return json.dumps(payload, ensure_ascii=False)


def _ok(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _coerce_port(raw: Any) -> int:
    if raw in (None, ""):
        return DEFAULT_PORT
    return int(raw)


def paragone(args: dict[str, Any], **_kwargs: Any) -> str:
    """Handler for the ``paragone`` tool. Returns JSON, never raises."""
    try:
        args = args or {}
        op = str(args.get("op") or "").strip()
        if op not in _OPS:
            return _err(f"unknown op {op!r}", admitted_ops=list(_OPS))
        spec = _OPS[op]

        lead_id = args.get("id")
        if spec["id"]:
            if lead_id in (None, ""):
                return _err(f"op={op!r} requires an integer `id` (a lead id)")
            try:
                lead_id = int(lead_id)
            except (TypeError, ValueError):
                return _err(f"`id` must be an integer, got {args.get('id')!r}")

        filters = args.get("filters") or {}
        if not isinstance(filters, dict):
            return _err("`filters` must be an object")
        admitted = spec["filters"]
        unknown = [k for k in filters if k not in admitted]
        if unknown:
            return _err(
                f"filter(s) {unknown} are not accepted by op={op!r}",
                admitted_filters=admitted,
            )

        params = {k: str(v) for k, v in filters.items() if v not in (None, "")}
        limit_applied = None
        if spec["paged"] and "limit" not in params:
            params["limit"] = str(DEFAULT_LIMIT)
            limit_applied = DEFAULT_LIMIT

        try:
            around = int(args.get("around") or DEFAULT_AROUND)
        except (TypeError, ValueError):
            return _err(f"`around` must be an integer, got {args.get('around')!r}")
        around = max(0, min(around, 200))

        try:
            port = _coerce_port(args.get("port"))
        except (TypeError, ValueError):
            return _err(f"`port` must be an integer, got {args.get('port')!r}")

        if op == "source":
            params["id"] = str(lead_id)
        path = spec["path"](lead_id)

        try:
            response = httpx.get(base_url(port) + path, params=params, timeout=TIMEOUT_S)
        except httpx.ConnectError:
            return _err(
                f"no paragone instance answering on 127.0.0.1:{port}. One process serves one "
                "project: launch it in that project's directory (`paragone --serve`), or point "
                "`port` at the instance that already serves it.",
                port=port,
            )
        except httpx.HTTPError as exc:
            return _err(f"request to paragone failed: {type(exc).__name__}: {exc}", port=port)

        raw = response.text
        try:
            body: Any = json.loads(raw) if raw else None
        except ValueError:
            body = raw

        if op == "source" and response.status_code == 200:
            body = window_source(body, None, around)

        envelope: dict[str, Any] = {"op": op, "status": response.status_code, "body": body}
        if lead_id is not None and spec["id"]:
            envelope["id"] = lead_id
        if limit_applied is not None:
            envelope["limitApplied"] = limit_applied
        if port != DEFAULT_PORT:
            envelope["port"] = port

        out = _ok(envelope)
        if len(out) > MAX_BODY_CHARS:
            hint = {
                "leads": "lower `filters.limit`",
                "files": "lower `filters.limit`",
                "source": "lower `around`",
                "lead": "read op='dossier' instead -- it carries the same story, narrativised",
            }.get(op, "narrow the query")
            return _err(
                f"op={op!r} would return {len(out)} characters, over the {MAX_BODY_CHARS} cap: {hint}",
                op=op,
                chars=len(out),
                cap=MAX_BODY_CHARS,
            )
        return out
    except Exception as exc:  # the handler contract is: never raise
        log.exception("paragone tool failed")
        return _err(f"{type(exc).__name__}: {exc}")


def register_tools(ctx) -> None:
    """Register the single read-only ``paragone`` tool in the ``paragone`` toolset."""
    ctx.register_tool(
        name="paragone",
        toolset="paragone",
        schema=SCHEMA,
        handler=paragone,
        description=SCHEMA["description"],
        emoji="\U0001f50d",  # magnifying glass
    )
