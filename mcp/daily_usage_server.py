#!/usr/bin/env python3
"""Stdio MCP server exposing AGY Monitor's global daily token usage dashboard."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any

# Ensure sibling modules under mcp/ resolve cleanly regardless of CWD.
MCP_DIR = Path(__file__).resolve().parent
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))

from usage_aggregator import DailyUsageAggregator, resolve_data_dir  # noqa: E402

APP_URI = "ui://agy-monitor/daily-usage.html"
APP_HTML_PATH = MCP_DIR / "daily_usage_app.html"
OPEN_TOOL_NAME = "open_daily_usage"
TOOL_TITLE = "AGY 每日用量"
MIME_TYPE = "text/html;profile=mcp-app"
DEFAULT_PROTOCOL_VERSION = "2025-06-18"


def _fmt_tokens_short(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def _send_message(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _send_result(req_id: Any, result: dict[str, Any]) -> None:
    _send_message({"jsonrpc": "2.0", "id": req_id, "result": result})


def _send_error(req_id: Any, code: int, message: str) -> None:
    _send_message(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": code, "message": message},
        }
    )


def _to_float(val: Any) -> float | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str) and val.strip():
        try:
            return float(val.strip())
        except ValueError:
            return None
    return None


class DailyUsageMcpServer:
    """Stateless JSON-RPC handler backed by a persistent DailyUsageAggregator."""

    def __init__(self, aggregator: DailyUsageAggregator) -> None:
        self.aggregator = aggregator

    def _build_overview_bundle(
        self,
        range_key: str = "30d",
        tz_name: str | None = None,
        force_refresh: bool = False,
        selected_date: str | None = None,
        revalidate_openrouter: bool = False,
    ) -> dict[str, Any]:
        overview = self.aggregator.get_daily_usage(
            range_key=range_key,
            tz_name=tz_name,
            force_refresh=force_refresh,
            revalidate_openrouter=revalidate_openrouter,
        )
        target_date = (
            selected_date.strip()
            if isinstance(selected_date, str) and selected_date.strip()
            else overview["defaultSelectedDate"]
        )
        day_detail = self.aggregator.get_day_detail(target_date, tz_name=tz_name)
        return {
            "overview": overview,
            "dayDetail": day_detail,
        }

    def handle_request(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params")
        if not isinstance(params, dict):
            params = {}

        # Notifications have no id and must not receive a response.
        if req_id is None:
            return

        if method == "initialize":
            protocol_version = params.get("protocolVersion")
            if not isinstance(protocol_version, str) or not protocol_version.strip():
                protocol_version = DEFAULT_PROTOCOL_VERSION
            _send_result(
                req_id,
                {
                    "protocolVersion": protocol_version,
                    "capabilities": {
                        "tools": {},
                        "resources": {},
                    },
                    "serverInfo": {
                        "name": "agy-monitor-daily",
                        "version": "0.2.0",
                    },
                },
            )
            return

        if method == "ping":
            _send_result(req_id, {})
            return

        if method == "tools/list":
            _send_result(
                req_id,
                {
                    "tools": [
                        {
                            "name": OPEN_TOOL_NAME,
                            "title": TOOL_TITLE,
                            "description": "Open the AGY Monitor global daily token usage and cost dashboard.",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "range": {
                                        "type": "string",
                                        "enum": ["7d", "30d", "90d", "all"],
                                        "description": "Optional default time range.",
                                    },
                                    "timeZone": {
                                        "type": "string",
                                        "description": "Optional IANA time zone name.",
                                    },
                                },
                            },
                            "_meta": {
                                "ui": {
                                    "resourceUri": APP_URI,
                                },
                                "com.google.antigravity/ui": {
                                    "entrypoints": [
                                        {"type": "global", "title": TOOL_TITLE},
                                    ]
                                },
                            },
                        },
                        {
                            "name": "get_daily_usage",
                            "title": "Query Daily Token Usage",
                            "description": "Fetch global daily token usage and selected day details for the UI.",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "range": {
                                        "type": "string",
                                        "enum": ["7d", "30d", "90d", "all"],
                                    },
                                    "timeZone": {"type": "string"},
                                    "forceRefresh": {"type": "boolean"},
                                    "selectedDate": {"type": "string"},
                                },
                            },
                            "_meta": {
                                "ui": {
                                    "visibility": ["app"],
                                }
                            },
                        },
                        {
                            "name": "get_day_detail",
                            "title": "Query Day Detail",
                            "description": "Fetch hourly, model, and root-session breakdown for a specific date.",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "date": {"type": "string"},
                                    "timeZone": {"type": "string"},
                                },
                                "required": ["date"],
                            },
                            "_meta": {
                                "ui": {
                                    "visibility": ["app"],
                                }
                            },
                        },
                        {
                            "name": "save_model_pricing",
                            "title": "Save Model Pricing",
                            "description": "Save or reset per-1M token USD pricing for a model and refresh metrics.",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "modelKey": {"type": "string"},
                                    "reset": {"type": "boolean"},
                                    "inputPerM": {"type": "number"},
                                    "cacheWritePerM": {"type": "number"},
                                    "cacheReadPerM": {"type": "number"},
                                    "outputPerM": {"type": "number"},
                                    "range": {"type": "string"},
                                    "timeZone": {"type": "string"},
                                    "selectedDate": {"type": "string"},
                                },
                                "required": ["modelKey"],
                            },
                            "_meta": {
                                "ui": {
                                    "visibility": ["app"],
                                }
                            },
                        },
                        {
                            "name": "sync_openrouter_pricing",
                            "title": "Sync OpenRouter Pricing",
                            "description": "Force refresh public model pricing from OpenRouter and recalculate metrics.",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "range": {"type": "string"},
                                    "timeZone": {"type": "string"},
                                    "selectedDate": {"type": "string"},
                                },
                            },
                            "_meta": {
                                "ui": {
                                    "visibility": ["app"],
                                }
                            },
                        },
                    ]
                },
            )
            return

        if method == "tools/call":
            self._handle_tool_call(req_id, params)
            return

        if method == "resources/list":
            _send_result(
                req_id,
                {
                    "resources": [
                        {
                            "uri": APP_URI,
                            "name": TOOL_TITLE,
                            "description": "Global daily token usage and cost dashboard UI",
                            "mimeType": MIME_TYPE,
                            "_meta": {
                                "ui": {
                                    "prefersBorder": False,
                                }
                            },
                        }
                    ]
                },
            )
            return

        if method == "resources/read":
            uri = params.get("uri")
            if uri != APP_URI:
                _send_error(req_id, -32002, f"Resource not found: {uri}")
                return
            try:
                html_text = APP_HTML_PATH.read_text(encoding="utf-8")
            except OSError as exc:
                _send_error(req_id, -32603, f"Failed to read UI resource: {exc}")
                return
            _send_result(
                req_id,
                {
                    "contents": [
                        {
                            "uri": APP_URI,
                            "mimeType": MIME_TYPE,
                            "text": html_text,
                        }
                    ]
                },
            )
            return

        _send_error(req_id, -32601, f"Method not found: {method}")

    def _handle_tool_call(self, req_id: Any, params: dict[str, Any]) -> None:
        name = params.get("name")
        args = params.get("arguments")
        if not isinstance(args, dict):
            args = {}

        if name == OPEN_TOOL_NAME:
            range_key = args.get("range") if isinstance(args.get("range"), str) else "30d"
            tz_name = args.get("timeZone") if isinstance(args.get("timeZone"), str) else None
            bundle = self._build_overview_bundle(
                range_key=range_key,
                tz_name=tz_name,
                revalidate_openrouter=True,
            )
            ov = bundle["overview"]
            today = ov["today"]
            rt = ov["rangeTotals"]
            summary = (
                f"今日 ({today['date']}) 消耗 {_fmt_tokens_short(today['totalTokens'])} tokens"
                f" (约 ${today['estimatedCostUsd']:.2f}，{today['requestCount']} 次请求)；"
                f"近 {rt['totalDays']} 天累计 {_fmt_tokens_short(rt['totalTokens'])} tokens"
                f" (约 ${rt['estimatedCostUsd']:.2f}，缓存命中率 {rt['cacheHitRate']:.1f}%)。"
            )
            _send_result(
                req_id,
                {
                    "content": [{"type": "text", "text": summary}],
                    "structuredContent": bundle,
                },
            )
            return

        if name == "get_daily_usage":
            range_key = args.get("range") if isinstance(args.get("range"), str) else "30d"
            tz_name = args.get("timeZone") if isinstance(args.get("timeZone"), str) else None
            force_refresh = bool(args.get("forceRefresh", False))
            selected_date = (
                args.get("selectedDate") if isinstance(args.get("selectedDate"), str) else None
            )
            bundle = self._build_overview_bundle(
                range_key=range_key,
                tz_name=tz_name,
                force_refresh=force_refresh,
                selected_date=selected_date,
                revalidate_openrouter=force_refresh,
            )
            _send_result(
                req_id,
                {
                    "content": [
                        {
                            "type": "text",
                            "text": f"Loaded {bundle['overview']['range']} daily usage.",
                        }
                    ],
                    "structuredContent": bundle,
                },
            )
            return

        if name == "get_day_detail":
            date_str = args.get("date") if isinstance(args.get("date"), str) else ""
            tz_name = args.get("timeZone") if isinstance(args.get("timeZone"), str) else None
            if not date_str.strip():
                _send_error(req_id, -32602, "Missing required argument: date")
                return
            detail = self.aggregator.get_day_detail(date_str=date_str, tz_name=tz_name)
            _send_result(
                req_id,
                {
                    "content": [{"type": "text", "text": f"Loaded detail for {detail['date']}."}],
                    "structuredContent": detail,
                },
            )
            return

        if name == "save_model_pricing":
            model_key = args.get("modelKey") if isinstance(args.get("modelKey"), str) else ""
            if not model_key.strip():
                _send_error(req_id, -32602, "Missing required argument: modelKey")
                return
            is_reset = bool(args.get("reset", False))
            if not is_reset:
                r_in = _to_float(args.get("inputPerM"))
                r_cw = _to_float(args.get("cacheWritePerM"))
                r_cr = _to_float(args.get("cacheReadPerM"))
                r_out = _to_float(args.get("outputPerM"))
                if r_in is None or r_cw is None or r_cr is None or r_out is None:
                    _send_error(req_id, -32602, "All 4 rate fields must be valid numbers")
                    return
                rates = {
                    "input": r_in,
                    "cacheWrite": r_cw,
                    "cacheRead": r_cr,
                    "output": r_out,
                }
            else:
                rates = None

            try:
                self.aggregator.save_pricing(model_key=model_key, rates=rates, reset=is_reset)
            except ValueError as exc:
                _send_error(req_id, -32602, str(exc))
                return

            range_key = args.get("range") if isinstance(args.get("range"), str) else "30d"
            tz_name = args.get("timeZone") if isinstance(args.get("timeZone"), str) else None
            selected_date = (
                args.get("selectedDate") if isinstance(args.get("selectedDate"), str) else None
            )
            bundle = self._build_overview_bundle(
                range_key=range_key,
                tz_name=tz_name,
                force_refresh=False,
                selected_date=selected_date,
            )
            _send_result(
                req_id,
                {
                    "content": [{"type": "text", "text": f"Updated pricing for {model_key}."}],
                    "structuredContent": bundle,
                },
            )
            return

        if name == "sync_openrouter_pricing":
            sync_res = self.aggregator.refresh_openrouter_pricing()
            range_key = args.get("range") if isinstance(args.get("range"), str) else "30d"
            tz_name = args.get("timeZone") if isinstance(args.get("timeZone"), str) else None
            selected_date = (
                args.get("selectedDate") if isinstance(args.get("selectedDate"), str) else None
            )
            bundle = self._build_overview_bundle(
                range_key=range_key,
                tz_name=tz_name,
                force_refresh=False,
                selected_date=selected_date,
            )
            status_text = (
                f"Synced {sync_res['modelCount']} models from OpenRouter."
                if sync_res.get("ok")
                else f"OpenRouter sync failed: {sync_res.get('error') or 'unknown error'}"
            )
            _send_result(
                req_id,
                {
                    "content": [{"type": "text", "text": status_text}],
                    "structuredContent": {**bundle, "syncResult": sync_res},
                },
            )
            return

        _send_error(req_id, -32602, f"Unknown tool: {name}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--data-dir", dest="data_dir", default=None)
    known, _unknown = parser.parse_known_args(argv)

    data_dir = resolve_data_dir(known.data_dir)
    aggregator = DailyUsageAggregator(data_dir=data_dir)
    if os.environ.get("AGY_MONITOR_DISABLE_WARMUP") != "1":
        aggregator.start_background_warmup()
    server = DailyUsageMcpServer(aggregator=aggregator)

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            sys.stderr.write(f"Invalid JSON-RPC input: {exc}\n")
            sys.stderr.flush()
            continue

        if not isinstance(msg, dict):
            sys.stderr.write("Ignoring non-object JSON-RPC message\n")
            sys.stderr.flush()
            continue

        try:
            server.handle_request(msg)
        except Exception as exc:  # pragma: no cover - defensive stdio guard
            sys.stderr.write(f"Unhandled MCP server error: {exc}\n")
            sys.stderr.flush()
            req_id = msg.get("id")
            if req_id is not None:
                _send_error(req_id, -32603, f"Internal error: {exc}")


if __name__ == "__main__":
    main()
