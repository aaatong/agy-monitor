"""Full-history incremental scanner, half-hour UTC bucket cache, and query engine."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone, tzinfo
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pricing import (
    OPENROUTER_RETRY_COOLDOWN_SEC,
    OPENROUTER_TTL_SEC,
    OpenRouterPricingIndex,
    estimate_cost,
    format_model_display_name,
    is_preferred_model_slug,
    load_custom_pricing,
    load_openrouter_cache,
    normalize_pricing_key,
    reset_custom_pricing,
    resolve_model_pricing,
    save_custom_pricing,
    sync_openrouter_pricing,
)
from protobuf_decoder import (
    get_db_signature,
    read_annotation_title,
    read_conversation_summaries_titles,
    read_conversation_sqlite,
    read_step_timestamps,
)

CACHE_FILENAME = "daily-usage-cache.json"
CACHE_VERSION = 1
TITLE_MAX_LEN = 60
SYNC_THROTTLE_SEC = 1.5
SLOT_SECONDS = 1800
OPENROUTER_REVALIDATE_COOLDOWN_SEC = 30.0

VALID_CONV_ID_RE = re.compile(r"^[0-9a-f-]{8,64}$", re.IGNORECASE)
USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>", re.IGNORECASE)
CHILD_CONV_ID_RE = re.compile(r'"conversation_?[iI]d"\s*:\s*"([0-9a-fA-F-]{8,64})"')
READ_FILE_OUTPUT_RE = re.compile(r"\bShowing lines \d+-\d+ of \d+")
DATE_STR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def resolve_app_data_dir() -> Path:
    """Resolve Antigravity's root app data directory."""
    env_dir = (os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".gemini" / "antigravity"


def resolve_data_dir(explicit_data_dir: str | None = None) -> Path:
    """Resolve persistent plugin data directory (`--data-dir` / `PLUGIN_DATA` / fallback)."""
    for raw in (explicit_data_dir, os.environ.get("PLUGIN_DATA")):
        val = (raw or "").strip()
        if val and "${PLUGIN_DATA}" not in val:
            return Path(val).expanduser()
    return resolve_app_data_dir() / "plugin_data" / "agy-monitor"


_CACHED_LOCAL_IANA_TZ: str | None = None
_DETECTED_LOCAL_IANA = False


def _detect_local_iana_tz() -> str | None:
    """Detect the host's canonical IANA timezone name (e.g. 'Asia/Shanghai')."""
    global _CACHED_LOCAL_IANA_TZ, _DETECTED_LOCAL_IANA
    if _DETECTED_LOCAL_IANA:
        return _CACHED_LOCAL_IANA_TZ

    candidates: list[str] = []
    tz_env = (os.environ.get("TZ") or "").strip()
    if tz_env:
        candidates.append(tz_env[1:] if tz_env.startswith(":") else tz_env)

    etc_tz = Path("/etc/timezone")
    try:
        if etc_tz.is_file():
            txt = etc_tz.read_text(encoding="utf-8", errors="ignore").strip()
            if txt:
                candidates.append(txt)
    except OSError:
        pass

    try:
        resolved = os.path.realpath("/etc/localtime")
        marker = "/zoneinfo/"
        idx = resolved.find(marker)
        if idx != -1:
            iana = resolved[idx + len(marker) :].strip("/")
            if iana:
                candidates.append(iana)
    except OSError:
        pass

    for cand in candidates:
        try:
            ZoneInfo(cand)
            _CACHED_LOCAL_IANA_TZ = cand
            _DETECTED_LOCAL_IANA = True
            return cand
        except (ZoneInfoNotFoundError, ValueError, KeyError):
            continue

    _DETECTED_LOCAL_IANA = True
    _CACHED_LOCAL_IANA_TZ = None
    return None


def _resolve_tz(tz_name: str | None) -> tuple[tzinfo, str]:
    if tz_name and isinstance(tz_name, str) and tz_name.strip():
        cleaned = tz_name.strip()
        try:
            return ZoneInfo(cleaned), cleaned
        except (ZoneInfoNotFoundError, ValueError, KeyError):
            pass

    local_iana = _detect_local_iana_tz()
    if local_iana:
        try:
            return ZoneInfo(local_iana), local_iana
        except (ZoneInfoNotFoundError, ValueError, KeyError):
            pass

    local_tz = datetime.now().astimezone().tzinfo or timezone.utc
    local_name = getattr(local_tz, "key", None) or datetime.now().astimezone().tzname() or "Local"
    return local_tz, str(local_name)


def _to_non_neg_int(val: Any) -> int:
    if isinstance(val, bool):
        return 0
    if isinstance(val, (int, float)) and val > 0:
        return int(round(val))
    return 0


def _round1(value: float) -> float:
    return round(value * 10.0) / 10.0


def _round4(value: float) -> float:
    return round(value, 4)


def _normalize_title(text: str | None) -> str | None:
    if not isinstance(text, str):
        return None
    cleaned = re.sub(r"\s+", " ", text).strip()
    return cleaned or None


def _truncate_title(text: str | None, max_len: int = TITLE_MAX_LEN) -> str | None:
    cleaned = _normalize_title(text)
    if not cleaned:
        return None
    if len(cleaned) <= max_len:
        return cleaned
    return f"{cleaned[: max_len - 1].rstrip()}…"


def _extract_title_from_user_input(content: str) -> str | None:
    match = USER_REQUEST_RE.search(content)
    raw = match.group(1) if match else content
    return _truncate_title(raw)


def _is_likely_non_child_dump(content: str) -> bool:
    if READ_FILE_OUTPUT_RE.search(content):
        return True
    if '"active"' in content and '"recent"' in content and '"transcriptPath"' in content:
        return True
    if '"messages"' in content and '"seq"' in content and '"head"' in content:
        return True
    return False


def _parse_iso_to_ms(ts: Any) -> int:
    if not isinstance(ts, str) or not ts.strip():
        return 0
    s = ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except ValueError:
        return 0


def _file_sig(file_path: Path) -> str | None:
    try:
        st = file_path.stat()
        if not file_path.is_file():
            return None
        return f"{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        return None


def _file_mtime_ms(file_path: Path) -> int:
    try:
        return int(file_path.stat().st_mtime * 1000)
    except OSError:
        return 0


def _parse_transcript(conv_id: str, transcript_path: Path) -> dict[str, Any]:
    title: str | None = None
    latest_model: str | None = None
    child_ids: list[str] = []
    child_seen: set[str] = set()
    turns: list[dict[str, Any]] = []

    try:
        with transcript_path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                maybe_planner = '"PLANNER_RESPONSE"' in line
                maybe_user = title is None and '"USER_INPUT"' in line
                maybe_child = '"GENERIC"' in line and (
                    "conversation_id" in line or "conversationId" in line
                )
                if not (maybe_planner or maybe_user or maybe_child):
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue

                entry_type = obj.get("type")
                if entry_type == "USER_INPUT" and title is None:
                    content = obj.get("content")
                    if isinstance(content, str):
                        title = _extract_title_from_user_input(content)
                elif entry_type == "GENERIC":
                    raw_content = obj.get("content")
                    content = raw_content if isinstance(raw_content, str) else line
                    if _is_likely_non_child_dump(content):
                        continue
                    for match in CHILD_CONV_ID_RE.finditer(content):
                        cid = match.group(1)
                        if cid and cid != conv_id and cid not in child_seen:
                            child_seen.add(cid)
                            child_ids.append(cid)
                elif entry_type == "PLANNER_RESPONSE":
                    in_tok = _to_non_neg_int(obj.get("input_tokens"))
                    cr_tok = _to_non_neg_int(obj.get("cache_read_tokens"))
                    out_tok = _to_non_neg_int(obj.get("output_tokens"))
                    raw_step = obj.get("step_index")
                    step_idx = (
                        int(round(raw_step))
                        if isinstance(raw_step, (int, float)) and not isinstance(raw_step, bool)
                        else len(turns)
                    )
                    raw_model = obj.get("model")
                    turn_model = raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else ""
                    if turn_model:
                        latest_model = turn_model
                    turns.append(
                        {
                            "stepIndex": step_idx,
                            "ts": obj.get("created_at") if isinstance(obj.get("created_at"), str) else "",
                            "model": turn_model,
                            "inTok": in_tok,
                            "crTok": cr_tok,
                            "outTok": out_tok,
                        }
                    )
    except OSError:
        pass

    return {
        "title": title,
        "latestModel": latest_model or "",
        "childIds": child_ids,
        "turns": turns,
    }


def _match_sqlite_items(
    turns: list[dict[str, Any]],
    valid_items: list[dict[str, Any]],
) -> list[dict[str, Any] | None]:
    """3-stage matcher matching session-tree.ts (`enrichTurnsWithSqlite`)."""
    if not valid_items:
        return [None] * len(turns)

    used: set[int] = set()
    matched: list[dict[str, Any] | None] = []
    same_len = len(turns) == len(valid_items)

    for idx, turn in enumerate(turns):
        step_idx = turn["stepIndex"]
        found_idx = -1

        for gi, item in enumerate(valid_items):
            if gi not in used and step_idx in item["stepIdxs"]:
                found_idx = gi
                break

        if found_idx == -1:
            in_tok = turn["inTok"]
            out_tok = turn["outTok"]
            for gi, item in enumerate(valid_items):
                if gi not in used and item["inTok"] == in_tok and item["outTok"] == out_tok:
                    found_idx = gi
                    break

        if found_idx == -1 and same_len and idx not in used:
            found_idx = idx

        if found_idx != -1:
            used.add(found_idx)
            matched.append(valid_items[found_idx])
        else:
            matched.append(None)

    return matched


def _atomic_write_json(target: Path, payload: dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / f".{target.name}.{os.getpid()}.{time.time_ns()}.tmp"
    try:
        serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        with tmp_path.open("w", encoding="utf-8") as fh:
            fh.write(serialized)
            fh.flush()
        os.replace(tmp_path, target)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


class DailyUsageAggregator:
    """Scans all Antigravity conversations, caches 30-min buckets, and serves queries."""

    def __init__(
        self,
        app_data_dir: Path | None = None,
        data_dir: Path | None = None,
        openrouter_fetcher: Callable[[], dict[str, dict[str, float]]] | None = None,
    ) -> None:
        self.app_data_dir = Path(app_data_dir) if app_data_dir is not None else resolve_app_data_dir()
        self.data_dir = Path(data_dir) if data_dir is not None else resolve_data_dir()
        self.brain_dir = self.app_data_dir / "brain"
        self.conversations_dir = self.app_data_dir / "conversations"
        self.summaries_db_path = self.app_data_dir / "conversation_summaries.db"
        self.annotations_dir = self.app_data_dir / "annotations"
        self.cache_path = self.data_dir / CACHE_FILENAME
        self._openrouter_fetcher = openrouter_fetcher

        self._lock = threading.RLock()
        self._sync_lock = threading.Lock()

        self._cache_loaded = False
        self._conversations: dict[str, dict[str, Any]] = {}
        self._conv_version = 0
        self._root_map_version = -1
        self._root_map: dict[str, str] = {}
        self._summaries_db_sig: str | None = None
        self._summary_titles: dict[str, tuple[str, str]] = {}
        self._annotation_title_cache: dict[str, tuple[str, str | None]] = {}
        self._last_sync_mono = 0.0
        self._last_synced_at_iso = ""
        self._last_parsed_count = 0

        self._openrouter_cache_loaded = False
        self._openrouter_syncing = False
        self._openrouter_thread: threading.Thread | None = None
        self._openrouter_models: dict[str, dict[str, float]] = {}
        self._openrouter_index = OpenRouterPricingIndex()
        self._openrouter_fetched_at: str | None = None
        self._openrouter_fetched_ts = 0.0
        self._openrouter_last_error: str | None = None
        self._openrouter_last_fail_mono = 0.0
        self._openrouter_last_attempt_mono = 0.0

    def _run_openrouter_bg(self, force: bool) -> None:
        try:
            self._ensure_openrouter_pricing(force=force, blocking=True, _from_bg=True)
        except Exception:
            pass
        finally:
            with self._lock:
                self._openrouter_syncing = False

    def _ensure_openrouter_pricing(
        self,
        force: bool = False,
        blocking: bool = False,
        revalidate: bool = False,
        _from_bg: bool = False,
    ) -> dict[str, Any]:
        now_ts = time.time()
        now_mono = time.monotonic()

        with self._lock:
            if not self._openrouter_cache_loaded:
                self._openrouter_cache_loaded = True
                cache = load_openrouter_cache(self.data_dir)
                cached_models = cache.get("models") or {}
                if cached_models:
                    self._openrouter_models = cached_models
                    self._openrouter_index = OpenRouterPricingIndex(cached_models)
                self._openrouter_fetched_at = cache.get("fetchedAt")
                self._openrouter_fetched_ts = float(cache.get("fetchedAtTs") or 0.0)

            cache_fresh = (
                bool(self._openrouter_models)
                and self._openrouter_fetched_ts > 0
                and (now_ts - self._openrouter_fetched_ts) < OPENROUTER_TTL_SEC
            )
            recently_revalidated = (
                self._openrouter_last_attempt_mono > 0
                and (now_mono - self._openrouter_last_attempt_mono) < OPENROUTER_REVALIDATE_COOLDOWN_SEC
            )
            if not force and cache_fresh and (not revalidate or recently_revalidated):
                return {
                    "ok": True,
                    "modelCount": len(self._openrouter_models),
                    "fetchedAt": self._openrouter_fetched_at,
                    "error": self._openrouter_last_error,
                    "syncing": self._openrouter_syncing,
                }

            if (
                not force
                and self._openrouter_last_fail_mono > 0
                and (now_mono - self._openrouter_last_fail_mono) < OPENROUTER_RETRY_COOLDOWN_SEC
            ):
                return {
                    "ok": False,
                    "modelCount": len(self._openrouter_models),
                    "fetchedAt": self._openrouter_fetched_at,
                    "error": self._openrouter_last_error,
                    "syncing": self._openrouter_syncing,
                }

            if (
                self._openrouter_fetcher is None
                and os.environ.get("AGY_MONITOR_DISABLE_OPENROUTER_FETCH") == "1"
            ):
                return {
                    "ok": bool(self._openrouter_models),
                    "modelCount": len(self._openrouter_models),
                    "fetchedAt": self._openrouter_fetched_at,
                    "error": self._openrouter_last_error,
                    "syncing": False,
                }

            if not blocking:
                if not self._openrouter_syncing:
                    self._openrouter_syncing = True
                    self._openrouter_last_attempt_mono = now_mono
                    bg_force = force or revalidate
                    t = threading.Thread(
                        target=self._run_openrouter_bg,
                        args=(bg_force,),
                        name="agy-openrouter-sync",
                        daemon=True,
                    )
                    self._openrouter_thread = t
                    t.start()
                return {
                    "ok": bool(self._openrouter_models),
                    "modelCount": len(self._openrouter_models),
                    "fetchedAt": self._openrouter_fetched_at,
                    "error": self._openrouter_last_error,
                    "syncing": self._openrouter_syncing,
                }

            if not _from_bg:
                self._openrouter_syncing = True
                self._openrouter_last_attempt_mono = now_mono

        # Blocking network sync runs outside self._lock
        try:
            res = sync_openrouter_pricing(
                self.data_dir,
                force=force,
                fetcher=self._openrouter_fetcher,
            )
        finally:
            if not _from_bg:
                with self._lock:
                    self._openrouter_syncing = False

        with self._lock:
            models = res.get("models") or {}
            if models or not self._openrouter_models:
                self._openrouter_models = models
                self._openrouter_index = OpenRouterPricingIndex(models)
            self._openrouter_fetched_at = res.get("fetchedAt")
            self._openrouter_fetched_ts = float(res.get("fetchedAtTs") or 0.0)
            self._openrouter_last_error = res.get("error")
            if res.get("ok"):
                self._openrouter_last_fail_mono = 0.0
            else:
                self._openrouter_last_fail_mono = time.monotonic()

            return {
                "ok": bool(res.get("ok")),
                "modelCount": len(self._openrouter_models),
                "fetchedAt": self._openrouter_fetched_at,
                "error": self._openrouter_last_error,
                "syncing": self._openrouter_syncing,
            }

    def refresh_openrouter_pricing(self) -> dict[str, Any]:
        """Force-sync OpenRouter public pricing and return sync status."""
        return self._ensure_openrouter_pricing(force=True, blocking=True)

    def start_background_warmup(self) -> None:
        """Warm disk caches, incremental scan, and OpenRouter rates in a daemon thread."""

        def _warmup() -> None:
            try:
                self.sync(force=False)
                self._ensure_openrouter_pricing(force=False, blocking=False, revalidate=True)
            except Exception:
                pass

        t = threading.Thread(target=_warmup, name="agy-daily-warmup", daemon=True)
        t.start()

    def _refresh_summary_titles(self) -> None:
        sig = get_db_signature(self.summaries_db_path)
        with self._lock:
            if sig is None:
                self._summaries_db_sig = None
                self._summary_titles = {}
                return
            if sig == self._summaries_db_sig:
                return
        loaded = read_conversation_summaries_titles(self.summaries_db_path)
        if loaded is not None:
            with self._lock:
                self._summary_titles = loaded
                self._summaries_db_sig = sig

    def _get_annotation_title(self, conv_id: str) -> str | None:
        pb_path = self.annotations_dir / f"{conv_id}.pbtxt"
        sig = _file_sig(pb_path)
        with self._lock:
            if sig is None:
                self._annotation_title_cache.pop(conv_id, None)
                return None
            cached = self._annotation_title_cache.get(conv_id)
            if cached is not None and cached[0] == sig:
                return cached[1]
        title = read_annotation_title(pb_path)
        with self._lock:
            self._annotation_title_cache[conv_id] = (sig, title)
        return title

    def _get_live_conversation_title(self, conv_id: str) -> str | None:
        ann_title = _normalize_title(self._get_annotation_title(conv_id))
        if ann_title:
            return ann_title
        with self._lock:
            pair = self._summary_titles.get(conv_id)
        if pair:
            db_title, db_preview = pair
            norm_title = _normalize_title(db_title)
            if norm_title:
                return norm_title
            trunc_preview = _truncate_title(db_preview)
            if trunc_preview:
                return trunc_preview
        return None

    def _resolve_conversation_title(
        self,
        conv_id: str,
        fallback_title: str | None = None,
    ) -> str:
        live = self._get_live_conversation_title(conv_id)
        if live:
            return live
        return _normalize_title(fallback_title) or conv_id[:8]

    def _ensure_cache_loaded(self) -> None:
        with self._lock:
            if self._cache_loaded:
                return
            self._cache_loaded = True
            try:
                if not self.cache_path.is_file():
                    return
                raw = json.loads(self.cache_path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict) or raw.get("version") != CACHE_VERSION:
                    return
                convs = raw.get("conversations")
                if isinstance(convs, dict):
                    for cid, entry in convs.items():
                        if isinstance(cid, str) and isinstance(entry, dict):
                            self._conversations[cid] = entry
                    self._conv_version += 1
            except Exception:
                self._conversations = {}

    def _parse_conversation_entry(
        self,
        conv_id: str,
        transcript_path: Path | None,
        db_path: Path | None,
        transcript_sig: str | None,
        db_sig: str | None,
    ) -> dict[str, Any]:
        parsed_tr = (
            _parse_transcript(conv_id, transcript_path)
            if transcript_path is not None and transcript_sig is not None
            else {"title": None, "latestModel": "", "childIds": [], "turns": []}
        )
        turns: list[dict[str, Any]] = parsed_tr["turns"]
        need_step_ts = (len(turns) == 0 and db_sig is not None) or any(
            not t.get("ts") for t in turns
        )
        sql_data = (
            read_conversation_sqlite(db_path, include_step_timestamps=need_step_ts)
            if db_path is not None and db_sig is not None
            else None
        )

        fallback_mtime_ms = (
            _file_mtime_ms(transcript_path)
            if transcript_path is not None and transcript_sig is not None
            else (_file_mtime_ms(db_path) if db_path is not None else int(time.time() * 1000))
        )
        if fallback_mtime_ms <= 0:
            fallback_mtime_ms = int(time.time() * 1000)

        step_timestamps: dict[int, int] = sql_data["stepTimestamps"] if sql_data else {}
        valid_items: list[dict[str, Any]] = sql_data["validItems"] if sql_data else []

        bucket_map: dict[tuple[int, str], dict[str, Any]] = {}
        earliest_ts_ms = 0

        def add_bucket_row(
            ts_ms: int,
            model: str,
            in_tok: int,
            cw_tok: int,
            cr_tok: int,
            out_tok: int,
            think_tok: int,
            resp_tok: int,
        ) -> None:
            nonlocal earliest_ts_ms
            if ts_ms <= 0:
                ts_ms = fallback_mtime_ms
            if earliest_ts_ms == 0 or ts_ms < earliest_ts_ms:
                earliest_ts_ms = ts_ms
            slot = ((ts_ms // 1000) // SLOT_SECONDS) * SLOT_SECONDS
            key = (slot, model or "unknown")
            bucket = bucket_map.get(key)
            if bucket is None:
                bucket = {
                    "slot": slot,
                    "model": model or "unknown",
                    "inTok": 0,
                    "cwTok": 0,
                    "crTok": 0,
                    "outTok": 0,
                    "thinkTok": 0,
                    "respTok": 0,
                    "reqs": 0,
                }
                bucket_map[key] = bucket
            bucket["inTok"] += in_tok
            bucket["cwTok"] += cw_tok
            bucket["crTok"] += cr_tok
            bucket["outTok"] += out_tok
            bucket["thinkTok"] += think_tok
            bucket["respTok"] += resp_tok
            bucket["reqs"] += 1

        if turns:
            matched = _match_sqlite_items(turns, valid_items)
            tried_step_ts = bool(step_timestamps)
            for idx, turn in enumerate(turns):
                g = matched[idx]
                ts_ms = _parse_iso_to_ms(turn.get("ts"))
                if ts_ms <= 0 and g is not None:
                    for s_idx in g.get("stepIdxs", []):
                        if s_idx in step_timestamps:
                            ts_ms = step_timestamps[s_idx]
                            break
                if ts_ms <= 0 and turn["stepIndex"] in step_timestamps:
                    ts_ms = step_timestamps[turn["stepIndex"]]

                if ts_ms <= 0 and need_step_ts and not tried_step_ts and db_path is not None and db_sig is not None:
                    tried_step_ts = True
                    step_timestamps = read_step_timestamps(db_path)
                    if turn["stepIndex"] in step_timestamps:
                        ts_ms = step_timestamps[turn["stepIndex"]]

                model = (
                    turn.get("model")
                    or (g.get("modelName") if g else "")
                    or parsed_tr.get("latestModel")
                    or "unknown"
                )
                add_bucket_row(
                    ts_ms=ts_ms,
                    model=model,
                    in_tok=turn["inTok"],
                    cw_tok=g["cacheWrite"] if g else 0,
                    cr_tok=turn["crTok"],
                    out_tok=turn["outTok"],
                    think_tok=g["thinkTok"] if g else 0,
                    resp_tok=g["respTok"] if g else 0,
                )
        elif valid_items:
            # Orphan SQLite DB without transcript.jsonl
            for g in valid_items:
                ts_ms = 0
                for s_idx in g.get("stepIdxs", []):
                    if s_idx in step_timestamps:
                        ts_ms = step_timestamps[s_idx]
                        break
                add_bucket_row(
                    ts_ms=ts_ms,
                    model=g.get("modelName") or "unknown",
                    in_tok=g["inTok"],
                    cw_tok=g["cacheWrite"],
                    cr_tok=g["cacheRead"],
                    out_tok=g["outTok"],
                    think_tok=g["thinkTok"],
                    resp_tok=g["respTok"],
                )

        buckets = sorted(bucket_map.values(), key=lambda b: (b["slot"], b["model"]))
        title = self._resolve_conversation_title(conv_id, parsed_tr["title"])
        created_at_ms = earliest_ts_ms if earliest_ts_ms > 0 else fallback_mtime_ms

        return {
            "convId": conv_id,
            "title": title,
            "createdAtMs": created_at_ms,
            "transcriptSig": transcript_sig,
            "dbSig": db_sig,
            "childIds": parsed_tr["childIds"],
            "archived": False,
            "buckets": buckets,
        }

    def sync(self, force: bool = False) -> dict[str, Any]:
        """Incrementally discover and parse changed conversations across all history."""
        with self._sync_lock:
            self._ensure_cache_loaded()
            now_mono = time.monotonic()
            with self._lock:
                if (
                    not force
                    and self._last_sync_mono > 0
                    and (now_mono - self._last_sync_mono) < SYNC_THROTTLE_SEC
                ):
                    return {
                        "changed": False,
                        "parsedCount": 0,
                        "activeCount": sum(
                            1 for c in self._conversations.values() if not c.get("archived")
                        ),
                        "archivedCount": sum(
                            1 for c in self._conversations.values() if c.get("archived")
                        ),
                    }

            self._refresh_summary_titles()
            discovered: dict[str, tuple[Path | None, Path | None]] = {}

            if self.brain_dir.is_dir():
                try:
                    for entry in self.brain_dir.iterdir():
                        if not entry.is_dir():
                            continue
                        cid = entry.name
                        if not VALID_CONV_ID_RE.match(cid):
                            continue
                        t_path = entry / ".system_generated" / "logs" / "transcript.jsonl"
                        if t_path.is_file():
                            discovered[cid] = (t_path, None)
                except OSError:
                    pass

            if self.conversations_dir.is_dir():
                try:
                    for entry in self.conversations_dir.iterdir():
                        if not entry.is_file() or entry.suffix != ".db":
                            continue
                        cid = entry.stem
                        if not VALID_CONV_ID_RE.match(cid):
                            continue
                        t_path, _ = discovered.get(cid, (None, None))
                        discovered[cid] = (t_path, entry)
                except OSError:
                    pass

            any_changed = False
            to_parse: list[tuple[str, Path | None, Path | None, str | None, str | None]] = []

            with self._lock:
                prev_map = {
                    cid: (
                        entry.get("transcriptSig"),
                        entry.get("dbSig"),
                        bool(entry.get("archived")),
                    )
                    for cid, entry in self._conversations.items()
                }

            unarchived_cids: list[str] = []
            for cid, (t_path, d_path) in discovered.items():
                t_sig = _file_sig(t_path) if t_path is not None else None
                d_sig = get_db_signature(d_path) if d_path is not None else None
                if t_sig is None and d_sig is None:
                    continue

                prev_info = prev_map.get(cid)
                if prev_info is not None and prev_info[0] == t_sig and prev_info[1] == d_sig:
                    if prev_info[2]:
                        unarchived_cids.append(cid)
                    continue

                to_parse.append((cid, t_path, d_path, t_sig, d_sig))

            parsed_entries: list[tuple[str, dict[str, Any]]] = []
            if len(to_parse) >= 4:
                max_workers = min(8, len(to_parse))
                with ThreadPoolExecutor(max_workers=max_workers) as pool:
                    results = pool.map(
                        lambda item: (
                            item[0],
                            self._parse_conversation_entry(
                                conv_id=item[0],
                                transcript_path=item[1],
                                db_path=item[2],
                                transcript_sig=item[3],
                                db_sig=item[4],
                            ),
                        ),
                        to_parse,
                    )
                    parsed_entries = list(results)
            else:
                for item in to_parse:
                    parsed_entries.append(
                        (
                            item[0],
                            self._parse_conversation_entry(
                                conv_id=item[0],
                                transcript_path=item[1],
                                db_path=item[2],
                                transcript_sig=item[3],
                                db_sig=item[4],
                            ),
                        )
                    )

            parsed_count = len(parsed_entries)
            parsed_cids = {cid for cid, _entry in parsed_entries}
            existing_live_titles: dict[str, str] = {}
            for cid in discovered:
                if cid in parsed_cids:
                    continue
                live_title = self._get_live_conversation_title(cid)
                if live_title:
                    existing_live_titles[cid] = live_title

            cache_snapshot: dict[str, dict[str, Any]] | None = None

            with self._lock:
                for cid in unarchived_cids:
                    if cid in self._conversations and self._conversations[cid].get("archived"):
                        self._conversations[cid]["archived"] = False
                        any_changed = True

                for cid, entry in parsed_entries:
                    self._conversations[cid] = entry
                    any_changed = True

                for cid, live_title in existing_live_titles.items():
                    existing = self._conversations.get(cid)
                    if existing is not None and existing.get("title") != live_title:
                        existing["title"] = live_title
                        any_changed = True

                for cid, entry in self._conversations.items():
                    if cid not in discovered and not entry.get("archived"):
                        entry["archived"] = True
                        any_changed = True

                if any_changed:
                    self._conv_version += 1

                self._last_sync_mono = now_mono
                self._last_synced_at_iso = datetime.now(timezone.utc).isoformat()
                self._last_parsed_count = parsed_count

                active_count = sum(
                    1 for c in self._conversations.values() if not c.get("archived")
                )
                archived_count = sum(
                    1 for c in self._conversations.values() if c.get("archived")
                )
                if any_changed:
                    cache_snapshot = dict(self._conversations)

            if cache_snapshot is not None:
                try:
                    _atomic_write_json(
                        self.cache_path,
                        {
                            "version": CACHE_VERSION,
                            "updatedAt": self._last_synced_at_iso,
                            "conversations": cache_snapshot,
                        },
                    )
                except OSError:
                    pass

            return {
                "changed": any_changed,
                "parsedCount": parsed_count,
                "activeCount": active_count,
                "archivedCount": archived_count,
            }

    def _build_root_map(self) -> dict[str, str]:
        """Resolve each conversationId to its top-level root sessionId (cached by version)."""
        with self._lock:
            if self._root_map_version == self._conv_version:
                return self._root_map

            ordered = sorted(
                self._conversations.values(),
                key=lambda c: int(c.get("createdAtMs") or 0),
            )
            conv_ids = list(self._conversations.keys())
            version_snapshot = self._conv_version

        child_to_parent: dict[str, str] = {}

        def is_ancestor(candidate_ancestor: str, node: str) -> bool:
            seen: set[str] = set()
            cur: str | None = node
            while cur and cur not in seen:
                if cur == candidate_ancestor:
                    return True
                seen.add(cur)
                cur = child_to_parent.get(cur)
            return False

        for parent in ordered:
            parent_id = parent["convId"]
            for child_id in parent.get("childIds") or []:
                if child_id == parent_id or child_id in child_to_parent:
                    continue
                if is_ancestor(child_id, parent_id):
                    continue
                child_to_parent[child_id] = parent_id

        child_to_root: dict[str, str] = {}
        for cid in conv_ids:
            seen: set[str] = set()
            cur = cid
            while cur in child_to_parent and cur not in seen:
                seen.add(cur)
                cur = child_to_parent[cur]
            child_to_root[cid] = cur

        with self._lock:
            if self._conv_version == version_snapshot:
                self._root_map = child_to_root
                self._root_map_version = version_snapshot
        return child_to_root

    def _slot_local_dt(self, slot: int, tz: tzinfo) -> datetime:
        return datetime.fromtimestamp(slot, tz=timezone.utc).astimezone(tz)

    def _pricing_catalog(
        self,
        custom_pricing: dict[str, dict[str, float]],
        convs_snapshot: list[dict[str, Any]] | None = None,
        or_index: OpenRouterPricingIndex | None = None,
    ) -> list[dict[str, Any]]:
        if convs_snapshot is None or or_index is None:
            with self._lock:
                if convs_snapshot is None:
                    convs_snapshot = list(self._conversations.values())
                if or_index is None:
                    or_index = self._openrouter_index

        seen: dict[str, tuple[str, str]] = {}
        for conv in convs_snapshot:
            for b in conv.get("buckets") or []:
                raw_model = str(b.get("model") or "unknown")
                display = format_model_display_name(raw_model)
                pkey = normalize_pricing_key(raw_model)
                if pkey not in seen:
                    seen[pkey] = (display, raw_model)
                else:
                    # Prefer clean slug-like sample model
                    prev_disp, prev_raw = seen[pkey]
                    if is_preferred_model_slug(raw_model, prev_raw):
                        seen[pkey] = (prev_disp, raw_model)

        catalog: list[dict[str, Any]] = []
        for pkey, (display, sample_model) in sorted(seen.items(), key=lambda kv: kv[1][0].lower()):
            resolved = resolve_model_pricing(sample_model, custom_pricing, or_index)
            catalog.append(
                {
                    "pricingKey": resolved["pricingKey"],
                    "modelDisplayName": display,
                    "sampleModel": sample_model,
                    "rates": {
                        "input": resolved["input"],
                        "cacheWrite": resolved["cacheWrite"],
                        "cacheRead": resolved["cacheRead"],
                        "output": resolved["output"],
                    },
                    "source": resolved["source"],
                    "openrouterId": resolved.get("openrouterId"),
                }
            )
        return catalog

    def get_daily_usage(
        self,
        range_key: str = "30d",
        tz_name: str | None = None,
        force_refresh: bool = False,
        revalidate_openrouter: bool = False,
    ) -> dict[str, Any]:
        """Aggregate global daily usage across all conversations for the requested range."""
        sync_info = self.sync(force=force_refresh)
        self._ensure_openrouter_pricing(
            force=False,
            blocking=False,
            revalidate=revalidate_openrouter,
        )
        tz, tz_label = _resolve_tz(tz_name)
        custom_pricing = load_custom_pricing(self.data_dir)

        with self._lock:
            convs_snapshot = list(self._conversations.values())
            or_index = self._openrouter_index
            or_model_count = len(self._openrouter_models)
            or_fetched_at = self._openrouter_fetched_at
            or_last_error = self._openrouter_last_error
            or_syncing = self._openrouter_syncing
            synced_at_iso = self._last_synced_at_iso or datetime.now(timezone.utc).isoformat()
            parsed_in_last_sync = self._last_parsed_count

        now_local = datetime.now(tz)
        today_date = now_local.date()
        today_str = today_date.isoformat()
        tz_offset_min = int((now_local.utcoffset() or timedelta(0)).total_seconds() // 60)

        normalized_range = range_key if range_key in {"7d", "30d", "90d", "all"} else "30d"

        # Aggregate all buckets by (local_date, pricing_key)
        day_totals: dict[str, dict[str, Any]] = {}
        day_models: dict[str, dict[str, dict[str, Any]]] = {}
        pricing_cache: dict[str, dict[str, Any]] = {}

        def get_pricing_for_model(raw_model: str) -> tuple[str, str, dict[str, Any]]:
            if raw_model not in pricing_cache:
                pricing_cache[raw_model] = resolve_model_pricing(
                    raw_model,
                    custom_pricing,
                    or_index,
                )
            p = pricing_cache[raw_model]
            return p["pricingKey"], format_model_display_name(raw_model), p

        earliest_date: date | None = None

        for conv in convs_snapshot:
            for b in conv.get("buckets") or []:
                local_dt = self._slot_local_dt(int(b["slot"]), tz)
                d_obj = local_dt.date()
                d_str = d_obj.isoformat()
                if earliest_date is None or d_obj < earliest_date:
                    earliest_date = d_obj

                in_tok = int(b.get("inTok") or 0)
                cw_tok = int(b.get("cwTok") or 0)
                cr_tok = int(b.get("crTok") or 0)
                out_tok = int(b.get("outTok") or 0)
                think_tok = int(b.get("thinkTok") or 0)
                resp_tok = int(b.get("respTok") or 0)
                reqs = int(b.get("reqs") or 0)
                raw_model = str(b.get("model") or "unknown")

                pkey, display_name, rates = get_pricing_for_model(raw_model)
                cost_usd, savings_usd = estimate_cost(in_tok, cw_tok, cr_tok, out_tok, rates)
                total_tok = in_tok + cw_tok + cr_tok + out_tok

                dtot = day_totals.get(d_str)
                if dtot is None:
                    dtot = {
                        "inputTokens": 0,
                        "cacheWriteTokens": 0,
                        "cacheReadTokens": 0,
                        "outputTokens": 0,
                        "thinkingTokens": 0,
                        "responseTokens": 0,
                        "totalTokens": 0,
                        "requestCount": 0,
                        "estimatedCostUsd": 0.0,
                        "cacheSavingsUsd": 0.0,
                    }
                    day_totals[d_str] = dtot

                dtot["inputTokens"] += in_tok
                dtot["cacheWriteTokens"] += cw_tok
                dtot["cacheReadTokens"] += cr_tok
                dtot["outputTokens"] += out_tok
                dtot["thinkingTokens"] += think_tok
                dtot["responseTokens"] += resp_tok
                dtot["totalTokens"] += total_tok
                dtot["requestCount"] += reqs
                dtot["estimatedCostUsd"] += cost_usd
                dtot["cacheSavingsUsd"] += savings_usd

                dmods = day_models.setdefault(d_str, {})
                mb = dmods.get(pkey)
                if mb is None:
                    mb = {
                        "model": raw_model,
                        "modelDisplayName": display_name,
                        "pricingKey": pkey,
                        "requestCount": 0,
                        "inputTokens": 0,
                        "cacheWriteTokens": 0,
                        "cacheReadTokens": 0,
                        "outputTokens": 0,
                        "thinkingTokens": 0,
                        "responseTokens": 0,
                        "totalTokens": 0,
                        "estimatedCostUsd": 0.0,
                        "cacheSavingsUsd": 0.0,
                        "pricing": {
                            "input": rates["input"],
                            "cacheWrite": rates["cacheWrite"],
                            "cacheRead": rates["cacheRead"],
                            "output": rates["output"],
                        },
                        "pricingSource": rates["source"],
                        "openrouterId": rates.get("openrouterId"),
                    }
                    dmods[pkey] = mb
                elif is_preferred_model_slug(raw_model, mb["model"]):
                    mb["model"] = raw_model

                mb["requestCount"] += reqs
                mb["inputTokens"] += in_tok
                mb["cacheWriteTokens"] += cw_tok
                mb["cacheReadTokens"] += cr_tok
                mb["outputTokens"] += out_tok
                mb["thinkingTokens"] += think_tok
                mb["responseTokens"] += resp_tok
                mb["totalTokens"] += total_tok
                mb["estimatedCostUsd"] += cost_usd
                mb["cacheSavingsUsd"] += savings_usd

        # Determine date window
        if normalized_range == "7d":
            start_date = today_date - timedelta(days=6)
        elif normalized_range == "30d":
            start_date = today_date - timedelta(days=29)
        elif normalized_range == "90d":
            start_date = today_date - timedelta(days=89)
        else:
            if earliest_date is not None and earliest_date <= today_date:
                start_date = earliest_date
            else:
                start_date = today_date - timedelta(days=6)

        num_days = (today_date - start_date).days + 1
        date_list = [(start_date + timedelta(days=i)).isoformat() for i in range(num_days)]

        # Range totals & range model breakdown
        r_in = r_cw = r_cr = r_out = r_think = r_resp = r_reqs = r_active_days = 0
        r_cost = r_savings = 0.0
        range_models: dict[str, dict[str, Any]] = {}

        for d_str in date_list:
            dtot = day_totals.get(d_str)
            if dtot and dtot["totalTokens"] > 0:
                r_active_days += 1
            if dtot:
                r_in += dtot["inputTokens"]
                r_cw += dtot["cacheWriteTokens"]
                r_cr += dtot["cacheReadTokens"]
                r_out += dtot["outputTokens"]
                r_think += dtot["thinkingTokens"]
                r_resp += dtot["responseTokens"]
                r_reqs += dtot["requestCount"]
                r_cost += dtot["estimatedCostUsd"]
                r_savings += dtot["cacheSavingsUsd"]

            for pkey, mb in (day_models.get(d_str) or {}).items():
                rm = range_models.get(pkey)
                if rm is None:
                    rm = {
                        "model": mb["model"],
                        "modelDisplayName": mb["modelDisplayName"],
                        "pricingKey": pkey,
                        "requestCount": 0,
                        "inputTokens": 0,
                        "cacheWriteTokens": 0,
                        "cacheReadTokens": 0,
                        "outputTokens": 0,
                        "thinkingTokens": 0,
                        "responseTokens": 0,
                        "totalTokens": 0,
                        "estimatedCostUsd": 0.0,
                        "cacheSavingsUsd": 0.0,
                        "pricing": mb["pricing"],
                        "pricingSource": mb["pricingSource"],
                        "openrouterId": mb.get("openrouterId"),
                    }
                    range_models[pkey] = rm
                elif is_preferred_model_slug(mb["model"], rm["model"]):
                    rm["model"] = mb["model"]
                rm["requestCount"] += mb["requestCount"]
                rm["inputTokens"] += mb["inputTokens"]
                rm["cacheWriteTokens"] += mb["cacheWriteTokens"]
                rm["cacheReadTokens"] += mb["cacheReadTokens"]
                rm["outputTokens"] += mb["outputTokens"]
                rm["thinkingTokens"] += mb["thinkingTokens"]
                rm["responseTokens"] += mb["responseTokens"]
                rm["totalTokens"] += mb["totalTokens"]
                rm["estimatedCostUsd"] += mb["estimatedCostUsd"]
                rm["cacheSavingsUsd"] += mb["cacheSavingsUsd"]

        model_breakdown: list[dict[str, Any]] = []
        for rm in range_models.values():
            total_in = rm["inputTokens"] + rm["cacheWriteTokens"] + rm["cacheReadTokens"]
            hit_rate = _round1((rm["cacheReadTokens"] / total_in) * 100.0) if total_in > 0 else 0.0
            model_breakdown.append(
                {
                    "model": rm["model"],
                    "modelDisplayName": rm["modelDisplayName"],
                    "pricingKey": rm["pricingKey"],
                    "requestCount": rm["requestCount"],
                    "inputTokens": rm["inputTokens"],
                    "cacheWriteTokens": rm["cacheWriteTokens"],
                    "cacheReadTokens": rm["cacheReadTokens"],
                    "totalInputTokens": total_in,
                    "outputTokens": rm["outputTokens"],
                    "thinkingTokens": rm["thinkingTokens"],
                    "responseTokens": rm["responseTokens"],
                    "totalTokens": rm["totalTokens"],
                    "hitRate": hit_rate,
                    "estimatedCostUsd": _round4(rm["estimatedCostUsd"]),
                    "cacheSavingsUsd": _round4(rm["cacheSavingsUsd"]),
                    "pricing": rm["pricing"],
                    "pricingSource": rm["pricingSource"],
                    "openrouterId": rm.get("openrouterId"),
                }
            )
        model_breakdown.sort(
            key=lambda m: (-m["totalTokens"], -m["requestCount"], m["modelDisplayName"])
        )

        top_models = [m["modelDisplayName"] for m in model_breakdown[:5]]
        top_model_set = set(top_models)

        daily_items: list[dict[str, Any]] = []
        for d_str in date_list:
            dtot = day_totals.get(d_str)
            d_in = dtot["inputTokens"] if dtot else 0
            d_cw = dtot["cacheWriteTokens"] if dtot else 0
            d_cr = dtot["cacheReadTokens"] if dtot else 0
            d_out = dtot["outputTokens"] if dtot else 0
            d_tot = dtot["totalTokens"] if dtot else 0
            d_reqs = dtot["requestCount"] if dtot else 0
            d_cost = dtot["estimatedCostUsd"] if dtot else 0.0
            d_sav = dtot["cacheSavingsUsd"] if dtot else 0.0
            d_tot_in = d_in + d_cw + d_cr
            d_hit = _round1((d_cr / d_tot_in) * 100.0) if d_tot_in > 0 else 0.0

            by_model_map: dict[str, dict[str, Any]] = {}
            for mb in (day_models.get(d_str) or {}).values():
                label = mb["modelDisplayName"] if mb["modelDisplayName"] in top_model_set else "其他模型"
                entry = by_model_map.get(label)
                if entry is None:
                    entry = {
                        "modelDisplayName": label,
                        "totalTokens": 0,
                        "estimatedCostUsd": 0.0,
                        "requestCount": 0,
                    }
                    by_model_map[label] = entry
                entry["totalTokens"] += mb["totalTokens"]
                entry["estimatedCostUsd"] += mb["estimatedCostUsd"]
                entry["requestCount"] += mb["requestCount"]

            by_model_list = [
                {
                    "modelDisplayName": v["modelDisplayName"],
                    "totalTokens": v["totalTokens"],
                    "estimatedCostUsd": _round4(v["estimatedCostUsd"]),
                    "requestCount": v["requestCount"],
                }
                for v in by_model_map.values()
                if v["totalTokens"] > 0
            ]
            by_model_list.sort(key=lambda v: -v["totalTokens"])

            daily_items.append(
                {
                    "date": d_str,
                    "inputTokens": d_in,
                    "cacheWriteTokens": d_cw,
                    "cacheReadTokens": d_cr,
                    "outputTokens": d_out,
                    "totalTokens": d_tot,
                    "requestCount": d_reqs,
                    "cacheHitRate": d_hit,
                    "estimatedCostUsd": _round4(d_cost),
                    "cacheSavingsUsd": _round4(d_sav),
                    "byModel": by_model_list,
                }
            )

        # Today card metrics (independent of selected range, always reflects today + yesterday + prev 7d)
        t_tot = day_totals.get(today_str)
        t_in = t_tot["inputTokens"] if t_tot else 0
        t_cw = t_tot["cacheWriteTokens"] if t_tot else 0
        t_cr = t_tot["cacheReadTokens"] if t_tot else 0
        t_out = t_tot["outputTokens"] if t_tot else 0
        t_think = t_tot["thinkingTokens"] if t_tot else 0
        t_resp = t_tot["responseTokens"] if t_tot else 0
        t_total_in = t_in + t_cw + t_cr
        t_total = t_tot["totalTokens"] if t_tot else 0
        t_reqs = t_tot["requestCount"] if t_tot else 0
        t_cost = t_tot["estimatedCostUsd"] if t_tot else 0.0
        t_sav = t_tot["cacheSavingsUsd"] if t_tot else 0.0
        t_hit = _round1((t_cr / t_total_in) * 100.0) if t_total_in > 0 else 0.0

        yest_str = (today_date - timedelta(days=1)).isoformat()
        y_tot = day_totals.get(yest_str)
        y_tokens = y_tot["totalTokens"] if y_tot else 0
        y_cost = y_tot["estimatedCostUsd"] if y_tot else 0.0

        prev7_tok_sum = 0
        prev7_cost_sum = 0.0
        prev7_active = 0
        for offset in range(1, 8):
            ds = (today_date - timedelta(days=offset)).isoformat()
            dtot = day_totals.get(ds)
            if dtot and dtot["totalTokens"] > 0:
                prev7_tok_sum += dtot["totalTokens"]
                prev7_cost_sum += dtot["estimatedCostUsd"]
                prev7_active += 1
        avg7d_tokens = round(prev7_tok_sum / prev7_active) if prev7_active > 0 else 0
        avg7d_cost = _round4(prev7_cost_sum / prev7_active) if prev7_active > 0 else 0.0

        # Default selected date: today if it has data, else latest active date in range, else today
        default_selected_date = today_str
        if t_total == 0:
            for item in reversed(daily_items):
                if item["totalTokens"] > 0:
                    default_selected_date = item["date"]
                    break

        r_total_in = r_in + r_cw + r_cr
        r_total = r_total_in + r_out
        r_hit = _round1((r_cr / r_total_in) * 100.0) if r_total_in > 0 else 0.0
        daily_avg_tokens = round(r_total / r_active_days) if r_active_days > 0 else 0

        return {
            "range": normalized_range,
            "timeZone": tz_label,
            "timeZoneOffsetMinutes": tz_offset_min,
            "todayDate": today_str,
            "defaultSelectedDate": default_selected_date,
            "syncedAt": synced_at_iso,
            "stats": {
                "scannedConversations": len(convs_snapshot),
                "activeConversations": sync_info["activeCount"],
                "archivedConversations": sync_info["archivedCount"],
                "parsedInLastSync": parsed_in_last_sync,
            },
            "today": {
                "date": today_str,
                "inputTokens": t_in,
                "cacheWriteTokens": t_cw,
                "cacheReadTokens": t_cr,
                "totalInputTokens": t_total_in,
                "outputTokens": t_out,
                "thinkingTokens": t_think,
                "responseTokens": t_resp,
                "totalTokens": t_total,
                "requestCount": t_reqs,
                "cacheHitRate": t_hit,
                "estimatedCostUsd": _round4(t_cost),
                "cacheSavingsUsd": _round4(t_sav),
                "yesterdayTokens": y_tokens,
                "yesterdayCostUsd": _round4(y_cost),
                "avg7dTokens": avg7d_tokens,
                "avg7dCostUsd": avg7d_cost,
            },
            "rangeTotals": {
                "inputTokens": r_in,
                "cacheWriteTokens": r_cw,
                "cacheReadTokens": r_cr,
                "totalInputTokens": r_total_in,
                "outputTokens": r_out,
                "thinkingTokens": r_think,
                "responseTokens": r_resp,
                "totalTokens": r_total,
                "requestCount": r_reqs,
                "activeDays": r_active_days,
                "totalDays": len(date_list),
                "dailyAvgTokens": daily_avg_tokens,
                "cacheHitRate": r_hit,
                "estimatedCostUsd": _round4(r_cost),
                "cacheSavingsUsd": _round4(r_savings),
            },
            "topModels": top_models,
            "daily": daily_items,
            "modelBreakdown": model_breakdown,
            "pricingCatalog": self._pricing_catalog(
                custom_pricing,
                convs_snapshot=convs_snapshot,
                or_index=or_index,
            ),
            "pricingStatus": {
                "source": "openrouter" if or_model_count > 0 else "default",
                "modelCount": or_model_count,
                "fetchedAt": or_fetched_at,
                "lastError": or_last_error,
                "syncing": or_syncing,
            },
        }

    def get_day_detail(
        self,
        date_str: str,
        tz_name: str | None = None,
    ) -> dict[str, Any]:
        """Return hourly, per-model, and merged top-root-session breakdown for one day."""
        self.sync(force=False)
        self._refresh_summary_titles()
        self._ensure_openrouter_pricing(force=False, blocking=False)
        tz, tz_label = _resolve_tz(tz_name)
        if not isinstance(date_str, str) or not DATE_STR_RE.match(date_str.strip()):
            target_date_str = datetime.now(tz).date().isoformat()
        else:
            target_date_str = date_str.strip()

        custom_pricing = load_custom_pricing(self.data_dir)
        root_map = self._build_root_map()

        with self._lock:
            conv_map = dict(self._conversations)
            or_index = self._openrouter_index

        hourly: list[dict[str, Any]] = [
            {"hour": h, "totalTokens": 0, "estimatedCostUsd": 0.0, "requestCount": 0}
            for h in range(24)
        ]
        models_acc: dict[str, dict[str, Any]] = {}
        sessions_acc: dict[str, dict[str, Any]] = {}
        pricing_cache: dict[str, dict[str, Any]] = {}

        d_in = d_cw = d_cr = d_out = d_think = d_resp = d_reqs = 0
        d_cost = d_sav = 0.0

        for cid, conv in conv_map.items():
            root_id = root_map.get(cid, cid)
            root_conv = conv_map.get(root_id, conv)

            for b in conv.get("buckets") or []:
                local_dt = self._slot_local_dt(int(b["slot"]), tz)
                if local_dt.date().isoformat() != target_date_str:
                    continue

                in_tok = int(b.get("inTok") or 0)
                cw_tok = int(b.get("cwTok") or 0)
                cr_tok = int(b.get("crTok") or 0)
                out_tok = int(b.get("outTok") or 0)
                think_tok = int(b.get("thinkTok") or 0)
                resp_tok = int(b.get("respTok") or 0)
                reqs = int(b.get("reqs") or 0)
                raw_model = str(b.get("model") or "unknown")
                total_tok = in_tok + cw_tok + cr_tok + out_tok

                if raw_model not in pricing_cache:
                    pricing_cache[raw_model] = resolve_model_pricing(
                        raw_model,
                        custom_pricing,
                        or_index,
                    )
                rates = pricing_cache[raw_model]
                pkey = rates["pricingKey"]
                display_name = format_model_display_name(raw_model)
                cost_usd, savings_usd = estimate_cost(in_tok, cw_tok, cr_tok, out_tok, rates)

                d_in += in_tok
                d_cw += cw_tok
                d_cr += cr_tok
                d_out += out_tok
                d_think += think_tok
                d_resp += resp_tok
                d_reqs += reqs
                d_cost += cost_usd
                d_sav += savings_usd

                h_idx = local_dt.hour
                hourly[h_idx]["totalTokens"] += total_tok
                hourly[h_idx]["estimatedCostUsd"] += cost_usd
                hourly[h_idx]["requestCount"] += reqs

                mb = models_acc.get(pkey)
                if mb is None:
                    mb = {
                        "model": raw_model,
                        "modelDisplayName": display_name,
                        "pricingKey": pkey,
                        "requestCount": 0,
                        "inputTokens": 0,
                        "cacheWriteTokens": 0,
                        "cacheReadTokens": 0,
                        "outputTokens": 0,
                        "thinkingTokens": 0,
                        "responseTokens": 0,
                        "totalTokens": 0,
                        "estimatedCostUsd": 0.0,
                        "cacheSavingsUsd": 0.0,
                        "pricing": {
                            "input": rates["input"],
                            "cacheWrite": rates["cacheWrite"],
                            "cacheRead": rates["cacheRead"],
                            "output": rates["output"],
                        },
                        "pricingSource": rates["source"],
                        "openrouterId": rates.get("openrouterId"),
                    }
                    models_acc[pkey] = mb
                elif is_preferred_model_slug(raw_model, mb["model"]):
                    mb["model"] = raw_model

                mb["requestCount"] += reqs
                mb["inputTokens"] += in_tok
                mb["cacheWriteTokens"] += cw_tok
                mb["cacheReadTokens"] += cr_tok
                mb["outputTokens"] += out_tok
                mb["thinkingTokens"] += think_tok
                mb["responseTokens"] += resp_tok
                mb["totalTokens"] += total_tok
                mb["estimatedCostUsd"] += cost_usd
                mb["cacheSavingsUsd"] += savings_usd

                sb = sessions_acc.get(root_id)
                if sb is None:
                    sb = {
                        "rootId": root_id,
                        "shortId": root_id[:6],
                        "title": self._resolve_conversation_title(
                            root_id,
                            root_conv.get("title"),
                        ),
                        "activeConvIds": set(),
                        "modelTokens": {},
                        "inputTokens": 0,
                        "cacheWriteTokens": 0,
                        "cacheReadTokens": 0,
                        "outputTokens": 0,
                        "totalTokens": 0,
                        "requestCount": 0,
                        "estimatedCostUsd": 0.0,
                        "cacheSavingsUsd": 0.0,
                        "lastSlotTs": 0,
                        "archived": bool(root_conv.get("archived")),
                    }
                    sessions_acc[root_id] = sb

                sb["activeConvIds"].add(cid)
                sb["modelTokens"][display_name] = sb["modelTokens"].get(display_name, 0) + total_tok
                sb["inputTokens"] += in_tok
                sb["cacheWriteTokens"] += cw_tok
                sb["cacheReadTokens"] += cr_tok
                sb["outputTokens"] += out_tok
                sb["totalTokens"] += total_tok
                sb["requestCount"] += reqs
                sb["estimatedCostUsd"] += cost_usd
                sb["cacheSavingsUsd"] += savings_usd
                slot_ts = int(b["slot"])
                if slot_ts > sb["lastSlotTs"]:
                    sb["lastSlotTs"] = slot_ts

        for h in hourly:
            h["estimatedCostUsd"] = _round4(h["estimatedCostUsd"])

        model_breakdown: list[dict[str, Any]] = []
        for mb in models_acc.values():
            tot_in = mb["inputTokens"] + mb["cacheWriteTokens"] + mb["cacheReadTokens"]
            hit_rate = _round1((mb["cacheReadTokens"] / tot_in) * 100.0) if tot_in > 0 else 0.0
            model_breakdown.append(
                {
                    "model": mb["model"],
                    "modelDisplayName": mb["modelDisplayName"],
                    "pricingKey": mb["pricingKey"],
                    "requestCount": mb["requestCount"],
                    "inputTokens": mb["inputTokens"],
                    "cacheWriteTokens": mb["cacheWriteTokens"],
                    "cacheReadTokens": mb["cacheReadTokens"],
                    "totalInputTokens": tot_in,
                    "outputTokens": mb["outputTokens"],
                    "thinkingTokens": mb["thinkingTokens"],
                    "responseTokens": mb["responseTokens"],
                    "totalTokens": mb["totalTokens"],
                    "hitRate": hit_rate,
                    "estimatedCostUsd": _round4(mb["estimatedCostUsd"]),
                    "cacheSavingsUsd": _round4(mb["cacheSavingsUsd"]),
                    "pricing": mb["pricing"],
                    "pricingSource": mb["pricingSource"],
                    "openrouterId": mb.get("openrouterId"),
                }
            )
        model_breakdown.sort(
            key=lambda m: (-m["totalTokens"], -m["requestCount"], m["modelDisplayName"])
        )

        top_sessions: list[dict[str, Any]] = []
        for sb in sessions_acc.values():
            tot_in = sb["inputTokens"] + sb["cacheWriteTokens"] + sb["cacheReadTokens"]
            hit_rate = _round1((sb["cacheReadTokens"] / tot_in) * 100.0) if tot_in > 0 else 0.0
            ordered_models = [
                name
                for name, _tok in sorted(
                    sb["modelTokens"].items(), key=lambda kv: (-kv[1], kv[0])
                )
            ]
            active_children = [c for c in sb["activeConvIds"] if c != sb["rootId"]]
            top_sessions.append(
                {
                    "rootId": sb["rootId"],
                    "shortId": sb["shortId"],
                    "title": sb["title"],
                    "subagentCount": len(active_children),
                    "models": ordered_models,
                    "primaryModel": ordered_models[0] if ordered_models else "Unknown Model",
                    "inputTokens": sb["inputTokens"],
                    "cacheWriteTokens": sb["cacheWriteTokens"],
                    "cacheReadTokens": sb["cacheReadTokens"],
                    "outputTokens": sb["outputTokens"],
                    "totalTokens": sb["totalTokens"],
                    "requestCount": sb["requestCount"],
                    "cacheHitRate": hit_rate,
                    "estimatedCostUsd": _round4(sb["estimatedCostUsd"]),
                    "cacheSavingsUsd": _round4(sb["cacheSavingsUsd"]),
                    "lastSlotTs": sb["lastSlotTs"],
                    "archived": sb["archived"],
                }
            )
        top_sessions.sort(
            key=lambda s: (-s["totalTokens"], -s["requestCount"], s["title"])
        )

        d_tot_in = d_in + d_cw + d_cr
        d_total = d_tot_in + d_out
        d_hit = _round1((d_cr / d_tot_in) * 100.0) if d_tot_in > 0 else 0.0

        return {
            "date": target_date_str,
            "timeZone": tz_label,
            "totals": {
                "inputTokens": d_in,
                "cacheWriteTokens": d_cw,
                "cacheReadTokens": d_cr,
                "totalInputTokens": d_tot_in,
                "outputTokens": d_out,
                "thinkingTokens": d_think,
                "responseTokens": d_resp,
                "totalTokens": d_total,
                "requestCount": d_reqs,
                "sessionCount": len(sessions_acc),
                "cacheHitRate": d_hit,
                "estimatedCostUsd": _round4(d_cost),
                "cacheSavingsUsd": _round4(d_sav),
            },
            "hourly": hourly,
            "modelBreakdown": model_breakdown,
            "topSessions": top_sessions[:30],
        }

    def save_pricing(
        self,
        model_key: str,
        rates: dict[str, float] | None = None,
        reset: bool = False,
    ) -> dict[str, dict[str, float]]:
        if reset:
            return reset_custom_pricing(self.data_dir, model_key)
        if rates is None:
            raise ValueError("rates required when reset is False")
        return save_custom_pricing(self.data_dir, model_key, rates)
