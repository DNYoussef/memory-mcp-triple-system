#!/usr/bin/env python3
"""PostToolUse: record recall/edit/save receipts and spool one redacted observation. Never calls the owner.

Receipts live in hook-state (owner_client.put). The observation goes to the local spool; submit_spool.py later turns
a session's spool into ONE memory_store summary per batch, so a tool call never costs an owner call.
"""

import hashlib
import json
import os
import re
import sys

try:  # imported as the src.hooks package (tests, tools)
    from . import owner_client as oc
except ImportError:  # run as a script from the flat installed folder (the hook entries)
    import owner_client as oc

PRIVATE_RE = re.compile(r"<private>.*?</private>", re.DOTALL | re.IGNORECASE)
PRIVATE_OPEN_RE = re.compile(r"<private>.*$", re.DOTALL | re.IGNORECASE)
SECRET_PATTERNS = [
    re.compile(
        r"""(?i)\b([A-Z0-9_]*(?:API[_-]?KEY|TOKEN|SECRET|PASSWORD|PRIVATE[_-]?KEY)[A-Z0-9_]*)\s*[:=]\s*(?:"(?:\\.|[^"\\])*(?:"|$)|'(?:\\.|[^'\\])*(?:'|$)|[^\s,;]+)"""
    ),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"(?i)\b(?:Bearer|Basic|Digest)\s+[A-Za-z0-9+/=._~-]{8,}\b"),
    re.compile(r"(?i)\bAuthorization\s*:\s*.+"),
]
SECRET_KEY_SUBSTRINGS = (
    "APIKEY",
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "PRIVATEKEY",
    "AUTHORIZATION",
    "AUTH",
    "CREDENTIAL",
)
TRAILING_SECRET_PATTERNS = (
    re.compile(r"(?i)\bsk-[A-Za-z0-9_-]*$"),
    re.compile(r"(?i)\b(?:Bearer|Basic|Digest)\s+\S*$"),
)
RETRIEVAL_TOOLS = {
    "mcp__memory-mcp__unified_search",
    "mcp__memory-mcp__context_retrieve",
    "mcp__memory-mcp__hipporag_retrieve",
    "mcp__memory_mcp__unified_search",
    "mcp__memory_mcp__context_retrieve",
    "mcp__memory_mcp__hipporag_retrieve",
}
MEMORY_STORE_TOOLS = {
    "mcp__memory-mcp__memory_store",
    "mcp__memory_mcp__memory_store",
}
EDIT_TOOLS = {"Write", "Edit", "NotebookEdit", "apply_patch"}


def strip_private(text: str) -> str:
    """Remove private tags and common secret tokens before storage."""
    redacted = PRIVATE_RE.sub("[REDACTED]", text)
    redacted = PRIVATE_OPEN_RE.sub("[REDACTED]", redacted)
    redacted = SECRET_PATTERNS[0].sub(lambda m: f"{m.group(1)}=[REDACTED]", redacted)
    for pattern in SECRET_PATTERNS[1:]:
        redacted = pattern.sub("[REDACTED]", redacted)
    for pattern in TRAILING_SECRET_PATTERNS:
        redacted = pattern.sub("[REDACTED]", redacted)
    return redacted


def _looks_like_secret_key(key) -> bool:
    """Bias toward over-redaction for arbitrary field names."""
    if not isinstance(key, str):
        return False
    normalized = re.sub(r"[^A-Z0-9]", "", key.upper())
    return any(word in normalized for word in SECRET_KEY_SUBSTRINGS)


def _redact_structured(obj, budget: int = 500):
    """Build a bounded, redacted preview before Python stringification."""
    if isinstance(obj, str):
        return strip_private(obj[:budget])
    if isinstance(obj, dict):
        result = {}
        remaining = budget
        for key, value in obj.items():
            if isinstance(key, str) and strip_private(key) != key:
                suffix = hashlib.sha256(key.encode("utf-8")).hexdigest()[:8]
                output_key = f"[REDACTED_KEY_{suffix}]"
            else:
                output_key = key
            if isinstance(key, str) and _looks_like_secret_key(key):
                output_value = "[REDACTED]"
            elif remaining > 0:
                output_value = _redact_structured(value, remaining)
            else:
                output_value = "[TRUNCATED]"
            result[output_key] = output_value
            remaining = max(
                0,
                remaining - len(str(output_key)) - len(str(output_value)) - 4,
            )
        return result
    if isinstance(obj, list):
        result = []
        remaining = budget
        for value in obj:
            if remaining > 0:
                output_value = _redact_structured(value, remaining)
            else:
                output_value = "[TRUNCATED]"
            result.append(output_value)
            remaining = max(0, remaining - len(str(output_value)) - 2)
        return result
    return obj


def _mcp_call_succeeded(payload: dict) -> bool:
    """Use structured error bits when present; list-shaped PostToolUse fails open."""
    response = payload.get("tool_response")
    if response is None:
        response = payload.get("tool_output")
    if response is None:
        response = payload.get("tool_result")
    if isinstance(response, dict):
        return not (
            bool(response.get("isError", False)) or response.get("success") is False
        )
    # Live Claude 2.1.251 strips the MCP wrapper and supplies only content.
    # Its text can contain arbitrary recalled/stored words, so scanning it for
    # failure phrases creates false denials. PostToolUse is a nudge, not a
    # security boundary; without a reliable error bit the honest choice is open.
    return True


def _memory_store_succeeded(payload: dict) -> bool:
    """Credit a save only when the repository's fixed success prefix is present."""
    response = payload.get("tool_response")
    if response is None:
        response = payload.get("tool_output")
    if response is None:
        response = payload.get("tool_result")
    if isinstance(response, dict):
        if not _mcp_call_succeeded(payload):
            return False
        content = response.get("content")
        if content is None:
            return True
        response = content
    if isinstance(response, list):
        return any(
            isinstance(block, dict)
            and isinstance(block.get("text"), str)
            and block["text"].startswith("Stored memory: ")
            for block in response
        )
    return _mcp_call_succeeded(payload)


def _result_of(payload: dict):
    for key in ("tool_response", "tool_output", "tool_result"):
        if payload.get(key) is not None:
            return payload[key]
    return ""


def main():
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            return
        payload = json.loads(raw)
    except (json.JSONDecodeError, IOError):
        return
    tool_name = payload.get("tool_name", "")
    session_id = payload.get("session_id", "")
    if not tool_name or not session_id:
        return

    raw_result = _result_of(payload)
    if isinstance(raw_result, dict):
        is_error = bool(raw_result.get("isError", raw_result.get("success") is False))
        result = str(_redact_structured(raw_result))
    elif isinstance(raw_result, list):
        is_error, result = False, str(_redact_structured(raw_result))
    else:
        result = strip_private(str(raw_result))
        is_error = "error" in result.lower()[:200]
    tool_input = payload.get("tool_input", {})
    tool_input = (
        _redact_structured(tool_input) if isinstance(tool_input, (dict, list)) else {}
    )

    try:
        now = oc.now_iso()
        if tool_name in RETRIEVAL_TOOLS and _mcp_call_succeeded(payload):
            marker = oc.get(session_id, "marker")
            if marker:
                oc.put(session_id, f"recall-{marker}", "1")
        edit_ok = tool_name in EDIT_TOOLS and not (
            isinstance(raw_result, dict) and is_error
        )
        if edit_ok:
            oc.put(session_id, "last_edit_at", now)
        elif tool_name in MEMORY_STORE_TOOLS and _memory_store_succeeded(payload):
            oc.put(session_id, "last_save_at", now)
        oc.spool(
            session_id,
            {
                "ts": now,
                "session": session_id,
                "agent": oc.agent_for(payload),
                "project": os.path.basename(payload.get("cwd") or os.getcwd()),
                "tool": tool_name,
                "input": json.dumps(tool_input, ensure_ascii=True)[:300],
                "result": result[:200],
                "error": is_error,
                "file": tool_input.get("file_path", "")
                if isinstance(tool_input, dict)
                else "",
                "edit": edit_ok,
            },
        )
    except OSError as exc:  # never block the client; say so once on stderr
        oc.note(f"post_tool: hook-state write failed ({type(exc).__name__})")


if __name__ == "__main__":
    main()
