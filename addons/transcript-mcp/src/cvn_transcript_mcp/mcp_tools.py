"""Read-only MCP tool schemas, strict parameter validation, and dispatch."""

from __future__ import annotations

import json
from typing import Any

from cvn_transcript_mcp.service import (
    VALID_SEARCH_SOURCE_KINDS,
    VALID_TRANSCRIPT_FORMATS,
    IndexNotReadyError,
    QueryValidationError,
    TranscriptQueryService,
)

READ_ONLY_ANNOTATIONS: dict[str, bool] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}


class ToolValidationError(ValueError):
    """Raised when MCP tool name or arguments fail strict validation (-32602)."""


TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "search_transcripts",
        "description": (
            "Full-text search across indexed Channel Vault NAS subtitle and transcript segments. "
            "Returns ranked snippets with timestamps and YouTube citation URLs."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 300,
                    "description": "Search query text (1 to 300 characters).",
                },
                "channel_id": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 128,
                    "description": "Optional channel ID filter.",
                },
                "video_id": {
                    "type": "string",
                    "pattern": "^[A-Za-z0-9_-]{4,64}$",
                    "description": "Optional video ID filter.",
                },
                "language": {
                    "type": "string",
                    "pattern": "^[A-Za-z0-9_-]{1,32}$",
                    "description": "Optional track language code filter (e.g. en, ko).",
                },
                "source_kind": {
                    "type": "string",
                    "enum": list(VALID_SEARCH_SOURCE_KINDS),
                    "default": "all",
                    "description": (
                        "Filter by subtitle provenance: all, sidecar (manual/auto/unknown), "
                        "transcribed (generated_stt), manual, auto, generated_stt, or unknown."
                    ),
                },
                "date_from": {
                    "type": "string",
                    "pattern": "^\\d{4}-\\d{2}-\\d{2}$",
                    "description": "Optional inclusive upload date lower bound (YYYY-MM-DD).",
                },
                "date_to": {
                    "type": "string",
                    "pattern": "^\\d{4}-\\d{2}-\\d{2}$",
                    "description": "Optional inclusive upload date upper bound (YYYY-MM-DD).",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 25,
                    "default": 10,
                    "description": "Maximum number of hits to return (1..25).",
                },
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 500,
                    "default": 0,
                    "description": "Pagination offset (0..500).",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "annotations": dict(READ_ONLY_ANNOTATIONS),
    },
    {
        "name": "get_video_transcript",
        "description": (
            "Read bounded transcript segments, raw cues, or plain text for a single indexed "
            "video with timestamp filtering and cursor pagination."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "video_id": {
                    "type": "string",
                    "pattern": "^[A-Za-z0-9_-]{4,64}$",
                    "description": "Video identifier.",
                },
                "language": {
                    "type": "string",
                    "pattern": "^[A-Za-z0-9_-]{1,32}$",
                    "description": "Optional track language code.",
                },
                "start_seconds": {
                    "type": "number",
                    "minimum": 0,
                    "description": "Optional start time filter in seconds (>= 0).",
                },
                "end_seconds": {
                    "type": "number",
                    "minimum": 0,
                    "description": "Optional end time filter in seconds (>= start_seconds).",
                },
                "format": {
                    "type": "string",
                    "enum": list(VALID_TRANSCRIPT_FORMATS),
                    "default": "segments",
                    "description": "Output shape: segments, cues, or text.",
                },
                "max_chars": {
                    "type": "integer",
                    "minimum": 500,
                    "maximum": 30000,
                    "default": 12000,
                    "description": "Maximum character budget per page (500..30000).",
                },
                "cursor_seq": {
                    "type": "integer",
                    "minimum": 0,
                    "default": 0,
                    "description": "Pagination cursor sequence number (>= 0).",
                },
            },
            "required": ["video_id"],
            "additionalProperties": False,
        },
        "annotations": dict(READ_ONLY_ANNOTATIONS),
    },
    {
        "name": "list_indexed_channels",
        "description": (
            "List archived channels present in the transcript index with video and "
            "transcript coverage counts."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "maxLength": 200,
                    "description": "Optional case-insensitive filter on title, handle, or ID.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "default": 50,
                    "description": "Maximum channels to return (1..200).",
                },
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "default": 0,
                    "description": "Pagination offset (>= 0).",
                },
            },
            "additionalProperties": False,
        },
        "annotations": dict(READ_ONLY_ANNOTATIONS),
    },
    {
        "name": "list_indexed_videos",
        "description": (
            "List indexed videos and available subtitle tracks with optional channel, "
            "title, language, transcript-presence, and date filters."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "channel_id": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 128,
                    "description": "Optional channel ID filter.",
                },
                "title_query": {
                    "type": "string",
                    "maxLength": 200,
                    "description": "Optional case-insensitive substring match on video title.",
                },
                "language": {
                    "type": "string",
                    "pattern": "^[A-Za-z0-9_-]{1,32}$",
                    "description": "Optional track language filter.",
                },
                "has_transcript": {
                    "type": "boolean",
                    "description": "Optional filter for videos with or without transcripts.",
                },
                "date_from": {
                    "type": "string",
                    "pattern": "^\\d{4}-\\d{2}-\\d{2}$",
                    "description": "Optional inclusive upload date lower bound (YYYY-MM-DD).",
                },
                "date_to": {
                    "type": "string",
                    "pattern": "^\\d{4}-\\d{2}-\\d{2}$",
                    "description": "Optional inclusive upload date upper bound (YYYY-MM-DD).",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "default": 25,
                    "description": "Maximum videos to return (1..100).",
                },
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "default": 0,
                    "description": "Pagination offset (>= 0).",
                },
            },
            "additionalProperties": False,
        },
        "annotations": dict(READ_ONLY_ANNOTATIONS),
    },
    {
        "name": "get_index_status",
        "description": (
            "Report transcript index readiness, schema version, track counts, and latest "
            "indexing run summary without exposing host filesystem paths."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "annotations": dict(READ_ONLY_ANNOTATIONS),
    },
]

_ALLOWED_ARGS: dict[str, frozenset[str]] = {
    tool["name"]: frozenset(tool["inputSchema"]["properties"].keys())
    for tool in TOOL_DEFINITIONS
}


def _reject_unknown_keys(tool_name: str, args: dict[str, Any]) -> None:
    allowed = _ALLOWED_ARGS[tool_name]
    unknown = sorted(set(args.keys()) - allowed)
    if unknown:
        raise ToolValidationError(
            f"Unexpected argument(s) for '{tool_name}': {', '.join(unknown)}."
        )


def _arg_or_default(args: dict[str, Any], key: str, default: Any) -> Any:
    if key not in args or args[key] is None:
        return default
    return args[key]


def _make_tool_result(payload: dict[str, Any], *, is_error: bool = False) -> dict[str, Any]:
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(payload, ensure_ascii=False),
            }
        ],
        "structuredContent": payload,
        "isError": is_error,
    }


def dispatch_tool(
    service: TranscriptQueryService,
    name: str,
    arguments: dict[str, Any] | None,
) -> dict[str, Any]:
    """Validate arguments and invoke one of the 5 read-only transcript MCP tools."""
    if not isinstance(name, str) or name not in _ALLOWED_ARGS:
        raise ToolValidationError(f"Unknown tool: {name!r}.")

    if arguments is None:
        args: dict[str, Any] = {}
    elif isinstance(arguments, dict):
        args = arguments
    else:
        raise ToolValidationError("Tool arguments must be a JSON object.")

    _reject_unknown_keys(name, args)

    try:
        if name == "search_transcripts":
            if "query" not in args or args["query"] is None:
                raise ToolValidationError("'query' is required.")
            payload = service.search_transcripts(
                query=args["query"],
                channel_id=args.get("channel_id"),
                video_id=args.get("video_id"),
                language=args.get("language"),
                source_kind=_arg_or_default(args, "source_kind", "all"),
                date_from=args.get("date_from"),
                date_to=args.get("date_to"),
                limit=_arg_or_default(args, "limit", 10),
                offset=_arg_or_default(args, "offset", 0),
            )
        elif name == "get_video_transcript":
            if "video_id" not in args or args["video_id"] is None:
                raise ToolValidationError("'video_id' is required.")
            payload = service.get_video_transcript(
                video_id=args["video_id"],
                language=args.get("language"),
                start_seconds=args.get("start_seconds"),
                end_seconds=args.get("end_seconds"),
                format=_arg_or_default(args, "format", "segments"),
                max_chars=_arg_or_default(args, "max_chars", 12000),
                cursor_seq=_arg_or_default(args, "cursor_seq", 0),
            )
        elif name == "list_indexed_channels":
            payload = service.list_indexed_channels(
                query=args.get("query"),
                limit=_arg_or_default(args, "limit", 50),
                offset=_arg_or_default(args, "offset", 0),
            )
        elif name == "list_indexed_videos":
            payload = service.list_indexed_videos(
                channel_id=args.get("channel_id"),
                title_query=args.get("title_query"),
                language=args.get("language"),
                has_transcript=args.get("has_transcript"),
                date_from=args.get("date_from"),
                date_to=args.get("date_to"),
                limit=_arg_or_default(args, "limit", 25),
                offset=_arg_or_default(args, "offset", 0),
            )
        elif name == "get_index_status":
            payload = service.get_index_status()
        else:  # pragma: no cover - guarded by _ALLOWED_ARGS
            raise ToolValidationError(f"Unknown tool: {name!r}.")
    except QueryValidationError as exc:
        raise ToolValidationError(str(exc)) from exc
    except IndexNotReadyError as exc:
        error_payload = {
            "error": "index_not_ready",
            "message": str(exc),
            "hint": "Run `cvn-transcript index` to build the transcript index database.",
        }
        return _make_tool_result(error_payload, is_error=True)

    return _make_tool_result(payload, is_error=False)


__all__ = [
    "READ_ONLY_ANNOTATIONS",
    "TOOL_DEFINITIONS",
    "ToolValidationError",
    "dispatch_tool",
]
