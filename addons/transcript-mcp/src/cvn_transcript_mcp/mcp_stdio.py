"""Zero-dependency stdlib JSON-RPC 2.0 MCP stdio server."""

from __future__ import annotations

import json
import sys
from typing import Any, TextIO

from cvn_transcript_mcp import __version__
from cvn_transcript_mcp.mcp_tools import (
    TOOL_DEFINITIONS,
    ToolValidationError,
    dispatch_tool,
)
from cvn_transcript_mcp.service import TranscriptQueryService

SERVER_NAME = "channel-vault-nas-transcript-mcp"
LATEST_PROTOCOL_VERSION = "2025-03-26"
FALLBACK_PROTOCOL_VERSION = "2024-11-05"

JSONRPC_PARSE_ERROR = -32700
JSONRPC_INVALID_REQUEST = -32600
JSONRPC_METHOD_NOT_FOUND = -32601
JSONRPC_INVALID_PARAMS = -32602
JSONRPC_INTERNAL_ERROR = -32603


def _is_valid_id(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, bool):
        return False
    return isinstance(value, (str, int))


def _negotiate_protocol_version(requested: Any) -> str:
    if isinstance(requested, str) and requested.strip():
        return (
            LATEST_PROTOCOL_VERSION
            if requested.strip() >= LATEST_PROTOCOL_VERSION
            else FALLBACK_PROTOCOL_VERSION
        )
    return LATEST_PROTOCOL_VERSION


def _ok_response(msg_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "result": result,
    }


def _error_response(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {
            "code": code,
            "message": message,
        },
    }


class StdioMcpServer:
    """Newline-delimited JSON-RPC 2.0 MCP stdio server over read-only transcript DB."""

    def __init__(
        self,
        service: TranscriptQueryService,
        *,
        stdin: TextIO | None = None,
        stdout: TextIO | None = None,
        stderr: TextIO | None = None,
    ) -> None:
        self.service = service
        self.stdin: TextIO = sys.stdin if stdin is None else stdin
        self.stdout: TextIO = sys.stdout if stdout is None else stdout
        self.stderr: TextIO = sys.stderr if stderr is None else stderr
        self._initialized = False

    def _log_stderr(self, message: str) -> None:
        try:
            self.stderr.write(f"[cvn-transcript-mcp] {message}\n")
            self.stderr.flush()
        except OSError:
            pass

    def handle_message(self, raw_line: str) -> dict[str, Any] | None:
        """Process one newline-delimited JSON-RPC 2.0 message and return response or None."""
        stripped = raw_line.strip()
        if not stripped:
            return None

        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError:
            return _error_response(None, JSONRPC_PARSE_ERROR, "Parse error")

        if not isinstance(payload, dict):
            return _error_response(None, JSONRPC_INVALID_REQUEST, "Invalid Request")

        has_id = "id" in payload
        msg_id = payload.get("id")
        if has_id and not _is_valid_id(msg_id):
            return _error_response(None, JSONRPC_INVALID_REQUEST, "Invalid Request: invalid id")

        if payload.get("jsonrpc") != "2.0":
            return _error_response(
                msg_id if has_id else None,
                JSONRPC_INVALID_REQUEST,
                "Invalid Request: jsonrpc must be '2.0'",
            )

        method = payload.get("method")
        if not isinstance(method, str) or not method:
            return _error_response(
                msg_id if has_id else None,
                JSONRPC_INVALID_REQUEST,
                "Invalid Request: method must be a non-empty string",
            )

        params = payload.get("params")

        # JSON-RPC 2.0 notifications have no "id" member and must not receive a response.
        if not has_id:
            if method == "notifications/initialized":
                self._initialized = True
            return None

        try:
            if method == "initialize":
                if params is not None and not isinstance(params, dict):
                    return _error_response(
                        msg_id,
                        JSONRPC_INVALID_PARAMS,
                        "Invalid params: 'params' must be an object.",
                    )
                requested_version = (
                    params.get("protocolVersion") if isinstance(params, dict) else None
                )
                protocol_version = _negotiate_protocol_version(requested_version)
                return _ok_response(
                    msg_id,
                    {
                        "protocolVersion": protocol_version,
                        "capabilities": {
                            "tools": {
                                "listChanged": False,
                            }
                        },
                        "serverInfo": {
                            "name": SERVER_NAME,
                            "version": __version__,
                        },
                    },
                )

            if method == "ping":
                return _ok_response(msg_id, {})

            if method == "tools/list":
                if params is not None and not isinstance(params, dict):
                    return _error_response(
                        msg_id,
                        JSONRPC_INVALID_PARAMS,
                        "Invalid params: 'params' must be an object.",
                    )
                return _ok_response(msg_id, {"tools": TOOL_DEFINITIONS})

            if method == "tools/call":
                if not isinstance(params, dict):
                    return _error_response(
                        msg_id,
                        JSONRPC_INVALID_PARAMS,
                        "Invalid params: 'params' must be an object.",
                    )
                tool_name = params.get("name")
                if not isinstance(tool_name, str) or not tool_name:
                    return _error_response(
                        msg_id,
                        JSONRPC_INVALID_PARAMS,
                        "Invalid params: 'name' must be a non-empty string.",
                    )
                tool_args = params.get("arguments")
                if tool_args is not None and not isinstance(tool_args, dict):
                    return _error_response(
                        msg_id,
                        JSONRPC_INVALID_PARAMS,
                        "Invalid params: 'arguments' must be a JSON object.",
                    )
                try:
                    result = dispatch_tool(self.service, tool_name, tool_args)
                except ToolValidationError as exc:
                    return _error_response(msg_id, JSONRPC_INVALID_PARAMS, str(exc))
                return _ok_response(msg_id, result)

            return _error_response(
                msg_id,
                JSONRPC_METHOD_NOT_FOUND,
                f"Method not found: {method}",
            )
        except Exception as exc:
            self._log_stderr(f"Unhandled error in {method}: {type(exc).__name__}")
            return _error_response(msg_id, JSONRPC_INTERNAL_ERROR, "Internal error")

    def serve_forever(self) -> int:
        """Read newline-delimited JSON-RPC frames from stdin and write responses to stdout."""
        try:
            for raw_line in self.stdin:
                if not raw_line.strip():
                    continue
                response = self.handle_message(raw_line)
                if response is not None:
                    self.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
                    self.stdout.flush()
        except (BrokenPipeError, KeyboardInterrupt):
            return 0
        return 0


__all__ = [
    "FALLBACK_PROTOCOL_VERSION",
    "JSONRPC_INTERNAL_ERROR",
    "JSONRPC_INVALID_PARAMS",
    "JSONRPC_INVALID_REQUEST",
    "JSONRPC_METHOD_NOT_FOUND",
    "JSONRPC_PARSE_ERROR",
    "LATEST_PROTOCOL_VERSION",
    "SERVER_NAME",
    "StdioMcpServer",
]
