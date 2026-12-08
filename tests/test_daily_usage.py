"""Unit and integration tests for AGY Monitor's global daily usage MCP server."""

from __future__ import annotations

import gzip
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
MCP_DIR = PROJECT_ROOT / "mcp"
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))

from pricing import (  # noqa: E402
    DEFAULT_RATES,
    OpenRouterPricingIndex,
    estimate_cost,
    fetch_openrouter_pricing,
    format_model_display_name,
    load_custom_pricing,
    parse_openrouter_models_payload,
    reset_custom_pricing,
    resolve_model_pricing,
    save_custom_pricing,
    sync_openrouter_pricing,
)
from protobuf_decoder import (  # noqa: E402
    extract_step_idxs,
    extract_step_start_ms,
    parse_gen_metadata_row,
    parse_proto,
    read_annotation_title,
    read_conversation_sqlite,
    read_conversation_summaries_titles,
)
from usage_aggregator import DailyUsageAggregator  # noqa: E402


def _varint(val: int) -> bytes:
    out = bytearray()
    v = int(val)
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _field_varint(fn: int, val: int) -> bytes:
    return _varint((fn << 3) | 0) + _varint(val)


def _field_bytes(fn: int, payload: bytes) -> bytes:
    return _varint((fn << 3) | 2) + _varint(len(payload)) + payload


def _build_gen_metadata_blob(
    *,
    in_tok: int,
    out_tok: int,
    cache_write: int,
    cache_read: int,
    think_tok: int,
    resp_tok: int,
    step_idxs: list[int],
    model_name: str,
) -> bytes:
    usage = (
        _field_varint(2, in_tok)
        + _field_varint(3, out_tok)
        + _field_varint(4, cache_write)
        + _field_varint(5, cache_read)
        + _field_varint(9, think_tok)
        + _field_varint(10, resp_tok)
    )
    chat = _field_bytes(4, usage) + _field_bytes(21, model_name.encode("utf-8"))
    packed_steps = b"".join(_varint(s) for s in step_idxs)
    return _field_bytes(1, chat) + _field_bytes(2, packed_steps)


def _build_step_meta_blob(epoch_sec: int, nanos: int = 0) -> bytes:
    ts = _field_varint(1, epoch_sec) + _field_varint(2, nanos)
    return _field_bytes(1, ts)


def _write_transcript(
    app_dir: Path,
    conv_id: str,
    lines: list[dict],
) -> Path:
    t_path = app_dir / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    t_path.parent.mkdir(parents=True, exist_ok=True)
    t_path.write_text(
        "\n".join(json.dumps(obj, ensure_ascii=False) for obj in lines) + "\n",
        encoding="utf-8",
    )
    return t_path


def _write_conv_db(
    app_dir: Path,
    conv_id: str,
    gen_rows: list[tuple[int, bytes]],
    step_rows: list[tuple[int, bytes]] | None = None,
) -> Path:
    db_path = app_dir / "conversations" / f"{conv_id}.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB)")
        conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, metadata BLOB)")
        for idx, blob in gen_rows:
            conn.execute("INSERT INTO gen_metadata (idx, data) VALUES (?, ?)", (idx, blob))
        for idx, blob in (step_rows or []):
            conn.execute("INSERT INTO steps (idx, metadata) VALUES (?, ?)", (idx, blob))
        conn.commit()
    finally:
        conn.close()
    return db_path


class TestProtobufDecoder(unittest.TestCase):
    def test_wire_decode_large_varint_and_gen_metadata(self) -> None:
        large_val = (1 << 35) + 42
        blob = _field_varint(1, large_val)
        fields = parse_proto(blob)
        self.assertEqual(fields[1], large_val)

        packed = b"".join(_varint(x) for x in [1, 3, 7])
        self.assertEqual(extract_step_idxs(packed), [1, 3, 7])
        self.assertEqual(extract_step_idxs(5), [5])

        gen_blob = _build_gen_metadata_blob(
            in_tok=1200,
            out_tok=450,
            cache_write=8000,
            cache_read=24000,
            think_tok=300,
            resp_tok=150,
            step_idxs=[2, 3],
            model_name="gemini-4-neon-high",
        )
        parsed = parse_gen_metadata_row(0, gen_blob)
        self.assertEqual(parsed["inTok"], 1200)
        self.assertEqual(parsed["outTok"], 450)
        self.assertEqual(parsed["cacheWrite"], 8000)
        self.assertEqual(parsed["cacheRead"], 24000)
        self.assertEqual(parsed["thinkTok"], 300)
        self.assertEqual(parsed["respTok"], 150)
        self.assertEqual(parsed["stepIdxs"], [2, 3])
        self.assertEqual(parsed["modelName"], "gemini-4-neon-high")
        self.assertEqual(parsed["ctx"], 33200)

    def test_step_timestamp_and_readonly_sqlite(self) -> None:
        meta = _build_step_meta_blob(1795958874, 500_000_000)
        self.assertEqual(extract_step_start_ms(meta), 1795958874500)

        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp)
            conv_id = "11111111-1111-1111-1111-111111111111"
            gen_blob = _build_gen_metadata_blob(
                in_tok=500,
                out_tok=100,
                cache_write=2000,
                cache_read=1000,
                think_tok=40,
                resp_tok=60,
                step_idxs=[1],
                model_name="gemini-3-flash",
            )
            db_path = _write_conv_db(app_dir, conv_id, [(0, gen_blob)], [(1, meta)])
            res = read_conversation_sqlite(db_path, include_step_timestamps=True)
            self.assertIsNotNone(res)
            self.assertEqual(len(res["validItems"]), 1)
            self.assertEqual(res["validItems"][0]["cacheWrite"], 2000)
            self.assertEqual(res["stepTimestamps"][1], 1795958874500)

    def test_annotation_pbtxt_and_summaries_db_titles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ann_dir = root / "annotations"
            ann_dir.mkdir(parents=True, exist_ok=True)

            p_ascii = ann_dir / "ascii.pbtxt"
            p_ascii.write_text(
                'title:"Daily Usage Slow Loading Diagnosis"  last_user_view_time:{seconds:100}',
                encoding="utf-8",
            )
            self.assertEqual(read_annotation_title(p_ascii), "Daily Usage Slow Loading Diagnosis")

            p_utf8 = ann_dir / "utf8.pbtxt"
            p_utf8.write_text(
                'title:"每日用量面板  \\"重设计\\"\\n"  plan_execute:true',
                encoding="utf-8",
            )
            self.assertEqual(read_annotation_title(p_utf8), '每日用量面板 "重设计"')

            p_octal = ann_dir / "octal.pbtxt"
            # UTF-8 bytes of "测试": E6 B5 8B E8 AF 95 -> \346\265\213\350\257\225
            p_octal.write_bytes(rb'title:"\346\265\213\350\257\225 Title"')
            self.assertEqual(read_annotation_title(p_octal), "测试 Title")

            p_empty = ann_dir / "empty.pbtxt"
            p_empty.write_text('title:""  plan_execute:true', encoding="utf-8")
            self.assertIsNone(read_annotation_title(p_empty))

            p_none = ann_dir / "none.pbtxt"
            p_none.write_text("last_user_view_time:{seconds:100}", encoding="utf-8")
            self.assertIsNone(read_annotation_title(p_none))

            self.assertIsNone(read_annotation_title(ann_dir / "missing.pbtxt"))

            db_path = root / "conversation_summaries.db"
            self.assertEqual(read_conversation_summaries_titles(db_path), {})

            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute(
                    "CREATE TABLE conversation_summaries "
                    "(conversation_id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', preview TEXT NOT NULL DEFAULT '')"
                )
                conn.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?)",
                    ("c1", "Custom  Session  Title", "Preview 1"),
                )
                conn.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?)",
                    ("c2", "", "Legacy Preview Title"),
                )
                conn.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?)",
                    ("c3", "", ""),
                )
                conn.commit()
            finally:
                conn.close()

            titles = read_conversation_summaries_titles(db_path)
            self.assertEqual(
                titles,
                {
                    "c1": ("Custom Session Title", "Preview 1"),
                    "c2": ("", "Legacy Preview Title"),
                },
            )


class TestPricing(unittest.TestCase):
    def test_display_name_parity(self) -> None:
        self.assertEqual(format_model_display_name("gemini-4-neon-high"), "Gemini 4 Neon")
        self.assertEqual(format_model_display_name("gemini-4-neon-xhigh"), "Gemini 4 Neon")
        self.assertEqual(format_model_display_name("Gemini 4 Neon Xhigh"), "Gemini 4 Neon")
        self.assertEqual(
            format_model_display_name("gemini-4-hydrogen-tiered-high"),
            "Gemini 4 Hydrogen",
        )
        self.assertEqual(
            format_model_display_name("Gemini 4 Hydrogen Tiered (High)"),
            "Gemini 4 Hydrogen",
        )
        self.assertEqual(
            format_model_display_name("gemini-4-hydrogen-tiered"),
            "Gemini 4 Hydrogen",
        )
        self.assertEqual(
            format_model_display_name("Gemini 3.8 Flash (Medium)"),
            "Gemini 3.8 Flash",
        )
        self.assertEqual(
            format_model_display_name("gemini-3.5-flash-lite-low"),
            "Gemini 3.5 Flash Lite",
        )
        self.assertEqual(format_model_display_name("claude-sonnet-4-20250514"), "Claude Sonnet 4")
        self.assertEqual(format_model_display_name("gpt-4.1"), "GPT 4.1")
        self.assertEqual(format_model_display_name("o4-mini"), "o4 Mini")
        self.assertEqual(format_model_display_name("unknown"), "Unknown Model")

    def test_openrouter_parsing_priority_and_cache(self) -> None:
        sample_payload = {
            "data": [
                {
                    "id": "google/gemini-4-neon",
                    "pricing": {
                        "prompt": "0.000003",
                        "completion": "0.000015",
                        "input_cache_read": "0.00000015",
                    },
                },
                {
                    "id": "google/gemini-4-neon:batch",
                    "pricing": {
                        "prompt": "0.0000015",
                        "completion": "0.0000075",
                        "input_cache_read": "0.000000075",
                    },
                },
                {
                    "id": "google/gemini-4-hydrogen:free",
                    "pricing": {"prompt": "0", "completion": "0"},
                },
                {
                    "id": "google/gemini-4-hydrogen",
                    "pricing": {
                        "prompt": "0.0000015",
                        "completion": "0.0000075",
                        "input_cache_read": "0.000000075",
                    },
                },
                {
                    "id": "anthropic/claude-sonnet-4",
                    "pricing": {
                        "prompt": "0.000003",
                        "completion": "0.000015",
                        "input_cache_read": "0.0000003",
                        "input_cache_write": "0.00000375",
                    },
                },
                {
                    "id": "anthropic/claude-3.7-sonnet",
                    "pricing": {
                        "prompt": "0.000003",
                        "completion": "0.000015",
                        "input_cache_read": "0.0000003",
                        "input_cache_write": "0.00000375",
                    },
                },
                {
                    "id": "google/gemini-3-pro-preview",
                    "pricing": {
                        "prompt": "0.000002",
                        "completion": "0.000012",
                        "input_cache_read": "0.0000002",
                    },
                },
                {
                    "id": "google/gemini-3.8-flash",
                    "pricing": {
                        "prompt": "0.00000075",
                        "completion": "0.00000375",
                        "input_cache_read": "0.000000075",
                    },
                },
                {
                    "id": "openai/o4-mini",
                    "pricing": {
                        "prompt": "0.0000011",
                        "completion": "0.0000044",
                        "input_cache_read": "0.000000275",
                    },
                },
                {
                    "id": "openrouter/auto",
                    "pricing": {"prompt": "-1", "completion": "-1"},
                },
            ]
        }

        parsed = parse_openrouter_models_payload(sample_payload)
        self.assertIn("google/gemini-4-neon", parsed)
        self.assertNotIn("google/gemini-4-neon:batch", parsed)
        self.assertNotIn("google/gemini-4-hydrogen:free", parsed)
        self.assertNotIn("openrouter/auto", parsed)
        # Omitted input_cache_write defaults to input rate
        self.assertEqual(parsed["google/gemini-4-neon"]["cacheWrite"], 3.0)
        self.assertEqual(parsed["google/gemini-4-neon"]["cacheRead"], 0.15)
        self.assertEqual(parsed["google/gemini-4-neon"]["output"], 15.0)

        index = OpenRouterPricingIndex(parsed)

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)

            # Without OpenRouter or custom, NO builtin table exists -> falls back to default
            no_or = resolve_model_pricing("gemini-4-neon-high", {}, None)
            self.assertEqual(no_or["source"], "default")
            self.assertEqual(no_or["input"], DEFAULT_RATES["input"])

            # With OpenRouter index, slug matching resolves canonical OpenRouter models
            neon = resolve_model_pricing("gemini-4-neon-high", {}, index)
            self.assertEqual(neon["source"], "openrouter")
            self.assertEqual(neon["openrouterId"], "google/gemini-4-neon")
            self.assertEqual(neon["input"], 3.0)
            self.assertEqual(neon["cacheRead"], 0.15)
            self.assertEqual(neon["output"], 15.0)

            hydro = resolve_model_pricing("gemini-4-hydrogen-medium", {}, index)
            self.assertEqual(hydro["source"], "openrouter")
            self.assertEqual(hydro["openrouterId"], "google/gemini-4-hydrogen")
            self.assertEqual(hydro["input"], 1.5)
            self.assertEqual(hydro["cacheRead"], 0.075)
            self.assertEqual(hydro["output"], 7.5)

            sonnet = resolve_model_pricing("claude-sonnet-4-20250514", {}, index)
            self.assertEqual(sonnet["openrouterId"], "anthropic/claude-sonnet-4")
            self.assertEqual(sonnet["cacheWrite"], 3.75)

            sonnet37 = resolve_model_pricing("claude-3-7-sonnet", {}, index)
            self.assertEqual(sonnet37["openrouterId"], "anthropic/claude-3.7-sonnet")

            g3 = resolve_model_pricing("gemini-3-pro-high", {}, index)
            self.assertEqual(g3["openrouterId"], "google/gemini-3-pro-preview")

            o4 = resolve_model_pricing("o4-mini", {}, index)
            self.assertEqual(o4["openrouterId"], "openai/o4-mini")

            # Display-formatted names (with spaces/parentheses) & multi-suffix variants
            hydro_disp = resolve_model_pricing("Gemini 4 Hydrogen (Medium)", {}, index)
            self.assertEqual(hydro_disp["source"], "openrouter")
            self.assertEqual(hydro_disp["openrouterId"], "google/gemini-4-hydrogen")

            g38_disp = resolve_model_pricing("Gemini 3.8 Flash (Medium)", {}, index)
            self.assertEqual(g38_disp["source"], "openrouter")
            self.assertEqual(g38_disp["openrouterId"], "google/gemini-3.8-flash")
            self.assertEqual(g38_disp["input"], 0.75)

            tiered_disp = resolve_model_pricing("Gemini 4 Hydrogen Tiered (High)", {}, index)
            self.assertEqual(tiered_disp["source"], "openrouter")
            self.assertEqual(tiered_disp["openrouterId"], "google/gemini-4-hydrogen")

            tiered_slug = resolve_model_pricing("gemini-4-hydrogen-tiered-high", {}, index)
            self.assertEqual(tiered_slug["source"], "openrouter")
            self.assertEqual(tiered_slug["openrouterId"], "google/gemini-4-hydrogen")

            xhigh_slug = resolve_model_pricing("gemini-4-neon-xhigh", {}, index)
            self.assertEqual(xhigh_slug["source"], "openrouter")
            self.assertEqual(xhigh_slug["openrouterId"], "google/gemini-4-neon")
            self.assertEqual(xhigh_slug["pricingKey"], "gemini 4 neon")

            o4_disp = resolve_model_pricing("o4 (Mini)", {}, index)
            self.assertEqual(o4_disp["openrouterId"], "openai/o4-mini")

            # Custom overrides OpenRouter (both canonical & legacy effort key); reset restores OpenRouter
            save_custom_pricing(
                data_dir,
                "gemini 4 neon (high)",
                {"input": 10.0, "cacheWrite": 12.0, "cacheRead": 1.0, "output": 30.0},
            )
            custom = resolve_model_pricing("gemini-4-neon-xhigh", load_custom_pricing(data_dir), index)
            self.assertEqual(custom["source"], "custom")
            self.assertEqual(custom["input"], 10.0)
            self.assertEqual(custom["openrouterId"], "google/gemini-4-neon")

            cost, savings = estimate_cost(100_000, 200_000, 1_000_000, 50_000, custom)
            self.assertAlmostEqual(cost, 5.9, places=6)
            self.assertAlmostEqual(savings, 8.6, places=6)

            reset_custom_pricing(data_dir, "gemini 4 neon")
            after_reset = resolve_model_pricing(
                "gemini-4-neon-high",
                load_custom_pricing(data_dir),
                index,
            )
            self.assertEqual(after_reset["source"], "openrouter")

            # Sync cache hit & stale-cache fallback on fetch failure
            calls = 0

            def ok_fetcher() -> dict[str, dict[str, float]]:
                nonlocal calls
                calls += 1
                return parsed

            res1 = sync_openrouter_pricing(data_dir, force=False, fetcher=ok_fetcher)
            self.assertTrue(res1["ok"])
            self.assertEqual(calls, 1)

            res2 = sync_openrouter_pricing(data_dir, force=False, fetcher=ok_fetcher)
            self.assertTrue(res2["ok"])
            self.assertTrue(res2["fromCache"])
            self.assertEqual(calls, 1)

            def failing_fetcher() -> dict[str, dict[str, float]]:
                raise RuntimeError("network down")

            res3 = sync_openrouter_pricing(data_dir, force=True, fetcher=failing_fetcher)
            self.assertFalse(res3["ok"])
            self.assertIn("network down", res3["error"])
            self.assertEqual(res3["modelCount"], len(parsed))

    def test_fetch_openrouter_gzip_decoding(self) -> None:
        raw_json = json.dumps(
            {
                "data": [
                    {
                        "id": "google/gemini-4-neon",
                        "pricing": {
                            "prompt": "0.000003",
                            "completion": "0.000015",
                            "input_cache_read": "0.00000015",
                        },
                    }
                ]
            }
        ).encode("utf-8")
        gz_bytes = gzip.compress(raw_json)

        class _FakeResp:
            headers = {"Content-Encoding": "gzip"}

            def read(self) -> bytes:
                return gz_bytes

            def __enter__(self) -> "_FakeResp":
                return self

            def __exit__(self, *args: object) -> None:
                return None

        with mock.patch("urllib.request.urlopen", return_value=_FakeResp()):
            models = fetch_openrouter_pricing(timeout_sec=2.0)

        self.assertIn("google/gemini-4-neon", models)
        self.assertEqual(models["google/gemini-4-neon"]["input"], 3.0)
        self.assertEqual(models["google/gemini-4-neon"]["output"], 15.0)


class TestUsageAggregator(unittest.TestCase):
    def test_cross_day_timezone_subagent_and_cache_retention(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_dir = root / "app"
            data_dir = root / "data"

            root_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
            child_id = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"

            # Root session spans two UTC timestamps that land on 2026-11-28 (UTC) vs 2026-11-29 (Asia/Shanghai)
            # 2026-11-28T17:00:00Z -> 2026-11-29 01:00:00 in Asia/Shanghai
            # 2026-11-29T10:00:00Z -> 2026-11-29 18:00:00 in Asia/Shanghai
            # 2026-11-27T10:00:00Z -> 2026-11-27 18:00:00 in both
            _write_transcript(
                app_dir,
                root_id,
                [
                    {
                        "type": "USER_INPUT",
                        "step_index": 0,
                        "content": "<USER_REQUEST>\n实现每日统计面板\n</USER_REQUEST>",
                    },
                    {
                        "type": "PLANNER_RESPONSE",
                        "step_index": 1,
                        "created_at": "2026-11-27T10:00:00Z",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 1000,
                        "cache_read_tokens": 5000,
                        "output_tokens": 200,
                    },
                    {
                        "type": "GENERIC",
                        "step_index": 2,
                        "content": json.dumps({"conversationId": child_id, "name": "Worker"}),
                    },
                    {
                        "type": "PLANNER_RESPONSE",
                        "step_index": 3,
                        "created_at": "2026-11-28T17:00:00Z",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 2000,
                        "cache_read_tokens": 10000,
                        "output_tokens": 300,
                    },
                ],
            )
            _write_conv_db(
                app_dir,
                root_id,
                [
                    (
                        0,
                        _build_gen_metadata_blob(
                            in_tok=1000,
                            out_tok=200,
                            cache_write=4000,
                            cache_read=5000,
                            think_tok=120,
                            resp_tok=80,
                            step_idxs=[1],
                            model_name="gemini-4-neon-high",
                        ),
                    ),
                    (
                        1,
                        _build_gen_metadata_blob(
                            in_tok=2000,
                            out_tok=300,
                            cache_write=1000,
                            cache_read=10000,
                            think_tok=200,
                            resp_tok=100,
                            step_idxs=[3],
                            model_name="gemini-4-neon-high",
                        ),
                    ),
                ],
            )

            # Child subagent active on 2026-11-29T10:00:00Z
            _write_transcript(
                app_dir,
                child_id,
                [
                    {
                        "type": "USER_INPUT",
                        "step_index": 0,
                        "content": "Subagent task",
                    },
                    {
                        "type": "PLANNER_RESPONSE",
                        "step_index": 1,
                        "created_at": "2026-11-29T10:00:00Z",
                        "model": "claude-sonnet-4-20250514",
                        "input_tokens": 500,
                        "cache_read_tokens": 1500,
                        "output_tokens": 100,
                    },
                ],
            )

            agg = DailyUsageAggregator(
                app_data_dir=app_dir,
                data_dir=data_dir,
                openrouter_fetcher=lambda: {
                    "google/gemini-4-neon": {
                        "input": 3.0,
                        "cacheWrite": 3.0,
                        "cacheRead": 0.15,
                        "output": 15.0,
                    },
                    "anthropic/claude-sonnet-4": {
                        "input": 3.0,
                        "cacheWrite": 3.75,
                        "cacheRead": 0.3,
                        "output": 15.0,
                    },
                },
            )
            sync_res = agg.refresh_openrouter_pricing()
            self.assertTrue(sync_res["ok"])
            usage_sh = agg.get_daily_usage(range_key="all", tz_name="Asia/Shanghai", force_refresh=True)
            self.assertEqual(usage_sh["pricingStatus"]["source"], "openrouter")
            self.assertEqual(usage_sh["pricingStatus"]["modelCount"], 2)
            self.assertEqual(usage_sh["timeZone"], "Asia/Shanghai")
            self.assertEqual(usage_sh["timeZoneOffsetMinutes"], 480)
            by_date_sh = {d["date"]: d for d in usage_sh["daily"]}

            # 2026-11-27 in Shanghai: root step 1 => 1000 + 4000(cw) + 5000 + 200 = 10200
            self.assertEqual(by_date_sh["2026-11-27"]["totalTokens"], 10200)
            self.assertEqual(by_date_sh["2026-11-27"]["cacheWriteTokens"], 4000)

            # 2026-11-29 in Shanghai: root step 3 (2000+1000+10000+300=13300) + child (500+1500+100=2100) = 15400 (counted once!)
            self.assertEqual(by_date_sh["2026-11-29"]["totalTokens"], 15400)
            self.assertEqual(by_date_sh["2026-11-29"]["requestCount"], 2)

            # Same data in UTC splits 2026-11-28T17:00Z onto 2026-11-28
            usage_utc = agg.get_daily_usage(range_key="all", tz_name="UTC", force_refresh=False)
            by_date_utc = {d["date"]: d for d in usage_utc["daily"]}
            self.assertEqual(by_date_utc["2026-11-28"]["totalTokens"], 13300)
            self.assertEqual(by_date_utc["2026-11-29"]["totalTokens"], 2100)

            # Day detail merges child into root session
            detail = agg.get_day_detail("2026-11-29", tz_name="Asia/Shanghai")
            self.assertEqual(detail["totals"]["sessionCount"], 1)
            self.assertEqual(len(detail["topSessions"]), 1)
            sess = detail["topSessions"][0]
            self.assertEqual(sess["rootId"], root_id)
            self.assertEqual(sess["title"], "实现每日统计面板")
            self.assertEqual(sess["subagentCount"], 1)
            self.assertEqual(sess["totalTokens"], 15400)

            # Second sync hits cache (0 parsed)
            second_sync = agg.sync(force=True)
            self.assertEqual(second_sync["parsedCount"], 0)
            self.assertFalse(second_sync["changed"])

            # Removing child from disk preserves archived historical totals via cache
            (app_dir / "brain" / child_id / ".system_generated" / "logs" / "transcript.jsonl").unlink()
            agg2 = DailyUsageAggregator(
                app_data_dir=app_dir,
                data_dir=data_dir,
                openrouter_fetcher=lambda: {},
            )
            usage_after = agg2.get_daily_usage(range_key="all", tz_name="Asia/Shanghai", force_refresh=True)
            by_date_after = {d["date"]: d for d in usage_after["daily"]}
            self.assertEqual(by_date_after["2026-11-29"]["totalTokens"], 15400)
            self.assertEqual(usage_after["stats"]["archivedConversations"], 1)

    def test_nonblocking_background_sync_parallel_cold_scan_and_root_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_dir = root / "app"
            data_dir = root / "data"

            for idx in range(6):
                cid = f"ddddddd{idx}-dddd-dddd-dddd-dddddddddddd"
                _write_transcript(
                    app_dir,
                    cid,
                    [
                        {"type": "USER_INPUT", "step_index": 0, "content": f"Conv {idx}"},
                        {
                            "type": "PLANNER_RESPONSE",
                            "step_index": 1,
                            "created_at": "2026-11-29T12:00:00Z",
                            "model": "gemini-4-neon-high",
                            "input_tokens": 1000,
                            "cache_read_tokens": 0,
                            "output_tokens": 100,
                        },
                    ],
                )

            def slow_fetcher() -> dict[str, dict[str, float]]:
                time.sleep(0.15)
                return {
                    "google/gemini-4-neon": {
                        "input": 3.0,
                        "cacheWrite": 3.0,
                        "cacheRead": 0.15,
                        "output": 15.0,
                    }
                }

            agg = DailyUsageAggregator(
                app_data_dir=app_dir,
                data_dir=data_dir,
                openrouter_fetcher=slow_fetcher,
            )

            t0 = time.monotonic()
            first = agg.get_daily_usage(range_key="7d", force_refresh=True)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.09)
            self.assertEqual(first["stats"]["activeConversations"], 6)
            self.assertTrue(first["pricingStatus"]["syncing"])
            self.assertEqual(first["modelBreakdown"][0]["pricingSource"], "default")
            self.assertIsInstance(first["timeZoneOffsetMinutes"], int)

            # Root map should be cached by version across repeated calls
            rm1 = agg._build_root_map()
            rm2 = agg._build_root_map()
            self.assertIs(rm1, rm2)

            # Wait for background OpenRouter sync thread to complete
            if agg._openrouter_thread is not None:
                agg._openrouter_thread.join(timeout=2.0)

            second = agg.get_daily_usage(range_key="7d", force_refresh=False)
            self.assertFalse(second["pricingStatus"]["syncing"])
            self.assertEqual(second["pricingStatus"]["source"], "openrouter")
            self.assertEqual(second["modelBreakdown"][0]["pricingSource"], "openrouter")

    def test_merges_tiered_suffix_into_canonical_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_dir = root / "app"
            data_dir = root / "data"

            c_tiered = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
            c_clean = "ffffffff-ffff-ffff-ffff-ffffffffffff"
            c_medium = "99999999-9999-9999-9999-999999999999"
            _write_transcript(
                app_dir,
                c_tiered,
                [
                    {"type": "USER_INPUT", "step_index": 0, "content": "Tiered run"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "step_index": 1,
                        "created_at": "2026-11-30T10:00:00Z",
                        "model": "gemini-4-hydrogen-tiered-high",
                        "input_tokens": 100,
                        "cache_read_tokens": 200,
                        "output_tokens": 50,
                    },
                ],
            )
            _write_transcript(
                app_dir,
                c_clean,
                [
                    {"type": "USER_INPUT", "step_index": 0, "content": "Clean run"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "step_index": 1,
                        "created_at": "2026-11-30T11:00:00Z",
                        "model": "gemini-4-hydrogen-high",
                        "input_tokens": 300,
                        "cache_read_tokens": 400,
                        "output_tokens": 100,
                    },
                ],
            )
            _write_transcript(
                app_dir,
                c_medium,
                [
                    {"type": "USER_INPUT", "step_index": 0, "content": "Medium run"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "step_index": 1,
                        "created_at": "2026-11-30T12:00:00Z",
                        "model": "gemini-4-hydrogen-medium",
                        "input_tokens": 50,
                        "cache_read_tokens": 100,
                        "output_tokens": 25,
                    },
                ],
            )

            agg = DailyUsageAggregator(
                app_data_dir=app_dir,
                data_dir=data_dir,
                openrouter_fetcher=lambda: {
                    "google/gemini-4-hydrogen": {
                        "input": 1.5,
                        "cacheWrite": 1.5,
                        "cacheRead": 0.075,
                        "output": 7.5,
                    }
                },
            )
            agg.refresh_openrouter_pricing()
            usage = agg.get_daily_usage(range_key="all", tz_name="Asia/Shanghai", force_refresh=True)
            self.assertEqual(len(usage["modelBreakdown"]), 1)
            entry = usage["modelBreakdown"][0]
            self.assertEqual(entry["modelDisplayName"], "Gemini 4 Hydrogen")
            self.assertIn(entry["model"], {"gemini-4-hydrogen-high", "gemini-4-hydrogen-medium"})
            self.assertEqual(entry["totalTokens"], 1325)

            detail = agg.get_day_detail("2026-11-30", tz_name="Asia/Shanghai")
            self.assertEqual(len(detail["modelBreakdown"]), 1)
            self.assertEqual(detail["modelBreakdown"][0]["modelDisplayName"], "Gemini 4 Hydrogen")
            self.assertIn(detail["modelBreakdown"][0]["model"], {"gemini-4-hydrogen-high", "gemini-4-hydrogen-medium"})
            self.assertEqual(detail["modelBreakdown"][0]["totalTokens"], 1325)
            if agg._openrouter_thread is not None:
                agg._openrouter_thread.join(timeout=2.0)

    def test_stale_while_revalidate_uses_cache_then_updates_in_background(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_dir = root / "app"
            data_dir = root / "data"

            cid = "abababab-abab-abab-abab-abababababab"
            _write_transcript(
                app_dir,
                cid,
                [
                    {"type": "USER_INPUT", "step_index": 0, "content": "SWR check"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "step_index": 1,
                        "created_at": "2026-12-06T08:00:00Z",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 1_000_000,
                        "cache_read_tokens": 0,
                        "output_tokens": 0,
                    },
                ],
            )

            # Pre-seed fresh disk cache with rate = 2.0 / 1M
            from pricing import load_openrouter_cache, save_openrouter_cache

            save_openrouter_cache(
                data_dir,
                {
                    "google/gemini-4-neon": {
                        "input": 2.0,
                        "cacheWrite": 2.0,
                        "cacheRead": 0.2,
                        "output": 10.0,
                    }
                },
            )

            fetch_calls = 0

            def slow_updated_fetcher() -> dict[str, dict[str, float]]:
                nonlocal fetch_calls
                fetch_calls += 1
                time.sleep(0.15)
                return {
                    "google/gemini-4-neon": {
                        "input": 5.0,
                        "cacheWrite": 5.0,
                        "cacheRead": 0.5,
                        "output": 20.0,
                    }
                }

            agg = DailyUsageAggregator(
                app_data_dir=app_dir,
                data_dir=data_dir,
                openrouter_fetcher=slow_updated_fetcher,
            )

            # Opening with revalidate_openrouter=True renders immediately from cached 2.0 rate
            t0 = time.monotonic()
            first = agg.get_daily_usage(
                range_key="all",
                force_refresh=False,
                revalidate_openrouter=True,
            )
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.09)
            self.assertTrue(first["pricingStatus"]["syncing"])
            self.assertEqual(first["pricingStatus"]["source"], "openrouter")
            self.assertAlmostEqual(first["modelBreakdown"][0]["estimatedCostUsd"], 2.0, places=4)

            # Concurrent call while syncing must not spawn a second fetch
            agg.get_daily_usage(range_key="all", force_refresh=False, revalidate_openrouter=True)

            if agg._openrouter_thread is not None:
                agg._openrouter_thread.join(timeout=2.0)

            self.assertEqual(fetch_calls, 1)

            # After background fetch completes, next query reflects updated 5.0 rate & disk cache
            second = agg.get_daily_usage(
                range_key="all",
                force_refresh=False,
                revalidate_openrouter=True,
            )
            self.assertFalse(second["pricingStatus"]["syncing"])
            self.assertAlmostEqual(second["modelBreakdown"][0]["estimatedCostUsd"], 5.0, places=4)
            # Cooldown prevents immediate re-fetch right after completion
            self.assertEqual(fetch_calls, 1)

            disk_cache = load_openrouter_cache(data_dir)
            self.assertEqual(disk_cache["models"]["google/gemini-4-neon"]["input"], 5.0)

    def test_top_sessions_use_conversation_names_and_update_on_rename(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_dir = root / "app"
            data_dir = root / "data"

            c_pbtxt = "11111111-1111-1111-1111-111111111111"
            c_db_title = "22222222-2222-2222-2222-222222222222"
            c_db_prev = "33333333-3333-3333-3333-333333333333"
            c_fallback = "44444444-4444-4444-4444-444444444444"

            for idx, (cid, prompt, tok) in enumerate(
                [
                    (c_pbtxt, "First prompt for pbtxt session", 4000),
                    (c_db_title, "First prompt for db title session", 3000),
                    (c_db_prev, "First prompt for db preview session", 2000),
                    (c_fallback, "First prompt fallback only", 1000),
                ]
            ):
                _write_transcript(
                    app_dir,
                    cid,
                    [
                        {
                            "type": "USER_INPUT",
                            "step_index": 0,
                            "content": f"<USER_REQUEST>\n{prompt}\n</USER_REQUEST>",
                        },
                        {
                            "type": "PLANNER_RESPONSE",
                            "step_index": 1,
                            "created_at": f"2026-12-08T0{idx + 1}:00:00Z",
                            "model": "gemini-4-neon-high",
                            "input_tokens": tok,
                            "cache_read_tokens": 0,
                            "output_tokens": 100,
                        },
                    ],
                )

            ann_dir = app_dir / "annotations"
            ann_dir.mkdir(parents=True, exist_ok=True)
            (ann_dir / f"{c_pbtxt}.pbtxt").write_text(
                'title:"Annotation Session Name"  last_user_view_time:{seconds:100}',
                encoding="utf-8",
            )

            db_path = app_dir / "conversation_summaries.db"
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute(
                    "CREATE TABLE conversation_summaries "
                    "(conversation_id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', preview TEXT NOT NULL DEFAULT '')"
                )
                conn.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?)",
                    (c_pbtxt, "DB Should Lose To Annotation", "Preview"),
                )
                conn.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?)",
                    (c_db_title, "DB Title Session Name", "DB Preview Ignored"),
                )
                conn.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?)",
                    (c_db_prev, "", "DB Preview Session Name"),
                )
                conn.commit()
            finally:
                conn.close()

            agg = DailyUsageAggregator(
                app_data_dir=app_dir,
                data_dir=data_dir,
                openrouter_fetcher=lambda: {},
            )
            detail1 = agg.get_day_detail("2026-12-08", tz_name="Asia/Shanghai")
            titles1 = {s["rootId"]: s["title"] for s in detail1["topSessions"]}
            self.assertEqual(titles1[c_pbtxt], "Annotation Session Name")
            self.assertEqual(titles1[c_db_title], "DB Title Session Name")
            self.assertEqual(titles1[c_db_prev], "DB Preview Session Name")
            self.assertEqual(titles1[c_fallback], "First prompt fallback only")

            # Delayed title generation / rename without modifying transcript.jsonl
            (ann_dir / f"{c_fallback}.pbtxt").write_text(
                'title:"Newly Generated Name"  last_user_view_time:{seconds:200}',
                encoding="utf-8",
            )
            (ann_dir / f"{c_pbtxt}.pbtxt").write_text(
                'title:"Renamed Session Name"  last_user_view_time:{seconds:201}',
                encoding="utf-8",
            )

            # Even within SYNC_THROTTLE_SEC, get_day_detail resolves updated titles immediately
            detail2 = agg.get_day_detail("2026-12-08", tz_name="Asia/Shanghai")
            titles2 = {s["rootId"]: s["title"] for s in detail2["topSessions"]}
            self.assertEqual(titles2[c_fallback], "Newly Generated Name")
            self.assertEqual(titles2[c_pbtxt], "Renamed Session Name")

            # Forced sync updates the persisted daily-usage-cache.json without re-parsing transcripts
            sync_res = agg.sync(force=True)
            self.assertEqual(sync_res["parsedCount"], 0)
            self.assertTrue(sync_res["changed"])

            # Removing annotations & transcript preserves cached conversation name after archival
            (ann_dir / f"{c_fallback}.pbtxt").unlink()
            (
                app_dir / "brain" / c_fallback / ".system_generated" / "logs" / "transcript.jsonl"
            ).unlink()
            agg2 = DailyUsageAggregator(
                app_data_dir=app_dir,
                data_dir=data_dir,
                openrouter_fetcher=lambda: {},
            )
            detail3 = agg2.get_day_detail("2026-12-08", tz_name="Asia/Shanghai")
            titles3 = {s["rootId"]: s["title"] for s in detail3["topSessions"]}
            self.assertEqual(titles3[c_fallback], "Newly Generated Name")

            for inst in (agg, agg2):
                if inst._openrouter_thread is not None:
                    inst._openrouter_thread.join(timeout=2.0)


class TestDailyUsageMcpServerStdio(unittest.TestCase):
    def test_stdio_protocol_tools_and_resources(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_dir = root / "app"
            data_dir = root / "data"
            conv_id = "cccccccc-cccc-cccc-cccc-cccccccccccc"
            _write_transcript(
                app_dir,
                conv_id,
                [
                    {"type": "USER_INPUT", "step_index": 0, "content": "Hello"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "step_index": 1,
                        "created_at": "2026-11-29T12:00:00Z",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 1000,
                        "cache_read_tokens": 2000,
                        "output_tokens": 300,
                    },
                ],
            )

            requests = [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "1.0"},
                    },
                },
                {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                {"jsonrpc": "2.0", "id": 3, "method": "resources/list", "params": {}},
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "resources/read",
                    "params": {"uri": "ui://agy-monitor/daily-usage.html"},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "open_daily_usage", "arguments": {"range": "30d"}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {
                        "name": "get_daily_usage",
                        "arguments": {"range": "7d", "timeZone": "Asia/Shanghai"},
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {
                        "name": "get_day_detail",
                        "arguments": {"date": "2026-11-29", "timeZone": "Asia/Shanghai"},
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 8,
                    "method": "tools/call",
                    "params": {
                        "name": "save_model_pricing",
                        "arguments": {
                            "modelKey": "gemini 4 neon (high)",
                            "inputPerM": 4.0,
                            "cacheWritePerM": 4.0,
                            "cacheReadPerM": 0.4,
                            "outputPerM": 16.0,
                            "range": "7d",
                            "timeZone": "Asia/Shanghai",
                        },
                    },
                },
            ]

            env = dict(os.environ)
            env["ANTIGRAVITY_APP_DATA_DIR"] = str(app_dir)
            env["AGY_MONITOR_DISABLE_OPENROUTER_FETCH"] = "1"
            env["AGY_MONITOR_DISABLE_WARMUP"] = "1"
            proc = subprocess.run(
                [
                    "python3",
                    str(MCP_DIR / "daily_usage_server.py"),
                    f"--data-dir={data_dir}",
                ],
                input="\n".join(json.dumps(r) for r in requests) + "\n",
                text=True,
                capture_output=True,
                env=env,
                check=True,
            )

            self.assertEqual(proc.stderr, "")
            lines = [l for l in proc.stdout.splitlines() if l.strip()]
            self.assertEqual(len(lines), 8)
            resps = {obj["id"]: obj for obj in (json.loads(l) for l in lines)}

            self.assertEqual(resps[1]["result"]["capabilities"], {"tools": {}, "resources": {}})

            tools = {t["name"]: t for t in resps[2]["result"]["tools"]}
            self.assertEqual(
                set(tools.keys()),
                {
                    "open_daily_usage",
                    "get_daily_usage",
                    "get_day_detail",
                    "save_model_pricing",
                    "sync_openrouter_pricing",
                },
            )
            self.assertEqual(
                tools["open_daily_usage"]["_meta"]["com.google.antigravity/ui"]["entrypoints"],
                [{"type": "global", "title": "AGY 每日用量"}],
            )
            for app_only in (
                "get_daily_usage",
                "get_day_detail",
                "save_model_pricing",
                "sync_openrouter_pricing",
            ):
                self.assertEqual(tools[app_only]["_meta"]["ui"]["visibility"], ["app"])

            res_item = resps[3]["result"]["resources"][0]
            self.assertEqual(res_item["mimeType"], "text/html;profile=mcp-app")
            html = resps[4]["result"]["contents"][0]["text"]
            self.assertIn("ui/initialize", html)
            self.assertIn("ui/notifications/initialized", html)

            open_sc = resps[5]["result"]["structuredContent"]
            self.assertIn("overview", open_sc)
            self.assertIn("dayDetail", open_sc)

            get_sc = resps[6]["result"]["structuredContent"]
            self.assertEqual(get_sc["overview"]["range"], "7d")

            detail_sc = resps[7]["result"]["structuredContent"]
            self.assertEqual(detail_sc["totals"]["totalTokens"], 3300)

            price_sc = resps[8]["result"]["structuredContent"]
            neon_cat = next(
                c for c in price_sc["overview"]["pricingCatalog"] if c["pricingKey"] == "gemini 4 neon"
            )
            self.assertEqual(neon_cat["source"], "custom")
            self.assertEqual(neon_cat["rates"]["input"], 4.0)


class TestDailyUsageAppHtml(unittest.TestCase):
    def test_chart_click_stability_and_stale_selection_guards(self) -> None:
        html = (MCP_DIR / "daily_usage_app.html").read_text(encoding="utf-8")

        # CSS prevents accidental text selection while clicking/dragging on the SVG
        self.assertIn("user-select: none;", html)

        # pointerdown must track press state rather than firing triggerQuietRefresh mid-click
        pointerdown_idx = html.find("document.addEventListener(\n        'pointerdown'")
        self.assertNotEqual(pointerdown_idx, -1)
        pointerdown_block = html[pointerdown_idx : pointerdown_idx + 300]
        self.assertIn("isPointerDown = true", pointerdown_block)
        self.assertNotIn("triggerQuietRefresh", pointerdown_block)

        # Deferred quiet-apply & pointer release hooks
        self.assertIn("function flushPendingQuietApply()", html)
        self.assertIn("function schedulePointerRelease()", html)
        self.assertIn("pendingQuietApply", html)
        self.assertIn("window.addEventListener('pointerup', schedulePointerRelease, true)", html)
        self.assertIn("window.addEventListener('pointercancel', schedulePointerRelease, true)", html)

        # Selection sequence & out-of-order day detail response guards
        self.assertIn("function applyBundle(bundle, opts)", html)
        self.assertIn("preserveSelection", html)
        self.assertIn("selectionSeq += 1;", html)
        self.assertIn("const myDaySeq = ++dayDetailRequestSeq;", html)
        self.assertIn("myDaySeq !== dayDetailRequestSeq || state.selectedDate !== dateStr", html)

        # Full-slot hit rect, cached SVG/legend rendering, scroll preservation, and coordinate fallback
        self.assertIn('<rect class="bar-hit"', html)
        self.assertIn("lastChartSvgHtml", html)
        self.assertIn("lastChartLegendHtml", html)
        self.assertIn("shouldScrollChartToEnd", html)
        self.assertIn("function resolveChartDayIdx(e)", html)
        self.assertIn("const idx = resolveChartDayIdx(e);", html)


if __name__ == "__main__":
    unittest.main()
