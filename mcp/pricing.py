"""Model display naming, OpenRouter live pricing sync/cache, custom pricing, and cost math."""

from __future__ import annotations

from datetime import datetime, timezone
import gzip
import json
import math
import os
from pathlib import Path
import re
import time
from typing import Any, Callable
import urllib.error
import urllib.request

PRICING_FILENAME = "model-pricing.json"
OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
OPENROUTER_CACHE_FILENAME = "openrouter-pricing-cache.json"
OPENROUTER_CACHE_VERSION = 1
OPENROUTER_TTL_SEC = 86400
OPENROUTER_RETRY_COOLDOWN_SEC = 300
OPENROUTER_TIMEOUT_SEC = 6.0

EFFORT_AND_ROUTING_SUFFIXES = {
    "xhigh",
    "high",
    "medium",
    "low",
    "minimal",
    "thinking",
    "reasoning",
    "tiered",
    "default",
    "standard",
}
OPENROUTER_STRIP_SUFFIXES = EFFORT_AND_ROUTING_SUFFIXES | {"auto"}
RATE_KEYS = ("input", "cacheWrite", "cacheRead", "output")
PREFERRED_VENDORS = (
    "google",
    "anthropic",
    "openai",
    "deepseek",
    "x-ai",
    "meta-llama",
    "qwen",
    "mistralai",
)
_VENDOR_RANK = {v: i for i, v in enumerate(PREFERRED_VENDORS)}

DEFAULT_RATES: dict[str, float] = {
    "input": 1.50,
    "cacheWrite": 1.50,
    "cacheRead": 0.20,
    "output": 8.00,
}


def format_model_display_name(model: str) -> str:
    """Format a model identifier into a concise canonical base name (mirrors models.ts)."""
    trimmed = (model or "").strip()
    if not trimmed or trimmed.lower() == "unknown":
        return "Unknown Model"

    paren_match = re.search(r"\s*\(([^()]+)\)\s*$", trimmed)
    if paren_match:
        candidate_tag = paren_match.group(1).strip().lower()
        if candidate_tag in EFFORT_AND_ROUTING_SUFFIXES:
            trimmed = trimmed[: paren_match.start()].strip()

    without_date = re.sub(r"-\d{8}$", "", trimmed)
    parts = [p for p in re.split(r"[\s_-]+", without_date) if p]
    if not parts:
        return (model or "").strip()

    while len(parts) > 2 and parts[-1].lower() in EFFORT_AND_ROUTING_SUFFIXES:
        parts.pop()

    formatted_parts: list[str] = []
    for part in parts:
        lower = part.lower()
        if re.fullmatch(r"\d+(\.\d+)?", part):
            formatted_parts.append(part)
        elif lower == "gpt":
            formatted_parts.append("GPT")
        elif lower in {"o1", "o3", "o4"}:
            formatted_parts.append(lower)
        else:
            formatted_parts.append(part[0].upper() + part[1:])

    return " ".join(formatted_parts)


def _model_slug_rank(model: str) -> tuple[bool, bool, bool]:
    trimmed = (model or "").strip()
    is_slug = bool(trimmed) and trimmed.lower() != "unknown" and not re.search(r"\s", trimmed)
    tokens = [tok for tok in re.split(r"[\s_-]+", trimmed.lower()) if tok]
    no_routing = is_slug and not any(tok in {"tiered", "default", "standard"} for tok in tokens)
    no_effort = is_slug and not any(tok in EFFORT_AND_ROUTING_SUFFIXES for tok in tokens)
    return (is_slug, no_routing, no_effort)


def is_preferred_model_slug(candidate: str, current: str) -> bool:
    """Return True if candidate is a cleaner/more canonical model slug than current."""
    return _model_slug_rank(candidate) > _model_slug_rank(current)


def normalize_pricing_key(model: str) -> str:
    """Return the canonical display-group key for pricing lookup and persistence."""
    return format_model_display_name(model).lower()


def _validate_rates(raw: Any) -> dict[str, float] | None:
    if not isinstance(raw, dict):
        return None
    cleaned: dict[str, float] = {}
    for key in RATE_KEYS:
        val = raw.get(key)
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return None
        fval = float(val)
        if not math.isfinite(fval) or fval < 0.0 or fval > 10000.0:
            return None
        cleaned[key] = round(fval, 6)
    return cleaned


def _atomic_write_json(target: Path, payload: dict[str, Any], compact: bool = False) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / f".{target.name}.{os.getpid()}.{time.time_ns()}.tmp"
    try:
        if compact:
            serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        else:
            serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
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


def _load_raw_custom_pricing(data_dir: Path) -> dict[str, dict[str, float]]:
    file_path = data_dir / PRICING_FILENAME
    try:
        if not file_path.is_file():
            return {}
        parsed = json.loads(file_path.read_text(encoding="utf-8"))
        if not isinstance(parsed, dict):
            return {}
        out: dict[str, dict[str, float]] = {}
        for raw_key, raw_rates in parsed.items():
            if not isinstance(raw_key, str) or not raw_key.strip():
                continue
            rates = _validate_rates(raw_rates)
            if rates is not None:
                out[raw_key.strip().lower()] = rates
        return out
    except Exception:
        return {}


def load_custom_pricing(data_dir: Path) -> dict[str, dict[str, float]]:
    """Load user-customized model pricing from `${PLUGIN_DATA}/model-pricing.json`."""
    raw = _load_raw_custom_pricing(data_dir)
    out = dict(raw)
    for k, rates in raw.items():
        norm_key = normalize_pricing_key(k)
        if norm_key not in out and not (norm_key == "unknown model" and k != "unknown"):
            out[norm_key] = rates
    return out


def save_custom_pricing(
    data_dir: Path,
    model_key: str,
    rates: dict[str, float],
) -> dict[str, dict[str, float]]:
    """Persist custom rates for a canonical model key atomically."""
    key = (model_key or "").strip().lower()
    if not key:
        raise ValueError("modelKey must not be empty")
    validated = _validate_rates(rates)
    if validated is None:
        raise ValueError("Pricing rates must be finite numbers between 0 and 10000")

    norm_key = normalize_pricing_key(key)
    canonical_key = key if (norm_key == "unknown model" and key != "unknown") else norm_key

    current = _load_raw_custom_pricing(data_dir)
    for existing in list(current.keys()):
        if existing == key or normalize_pricing_key(existing) == canonical_key:
            del current[existing]
    current[canonical_key] = validated
    _atomic_write_json(data_dir / PRICING_FILENAME, current)
    return current


def reset_custom_pricing(
    data_dir: Path,
    model_key: str,
) -> dict[str, dict[str, float]]:
    """Remove custom rates for a model key so it falls back to OpenRouter/default pricing."""
    key = (model_key or "").strip().lower()
    current = _load_raw_custom_pricing(data_dir)
    if not key:
        return current

    target_norm = normalize_pricing_key(key)
    removed = False
    for existing in list(current.keys()):
        if existing == key or (
            target_norm != "unknown model" and normalize_pricing_key(existing) == target_norm
        ):
            del current[existing]
            removed = True

    if removed:
        _atomic_write_json(data_dir / PRICING_FILENAME, current)
    return current


def _parse_per_token_usd(raw: Any) -> float | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
    elif isinstance(raw, str) and raw.strip():
        try:
            val = float(raw.strip())
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(val) or val < 0.0:
        return None
    per_m = round(val * 1_000_000.0, 6)
    if per_m > 10000.0:
        return None
    return per_m


def parse_openrouter_models_payload(payload: Any) -> dict[str, dict[str, float]]:
    """Parse `/api/v1/models` JSON payload into USD/1M token rate dicts keyed by model id."""
    if not isinstance(payload, dict):
        return {}
    items = payload.get("data")
    if not isinstance(items, list):
        return {}

    models: dict[str, dict[str, float]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_id = item.get("id")
        if not isinstance(raw_id, str):
            continue
        model_id = raw_id.strip().lower()
        if not model_id or ":" in model_id:
            continue

        pricing = item.get("pricing")
        if not isinstance(pricing, dict):
            continue

        in_rate = _parse_per_token_usd(pricing.get("prompt"))
        out_rate = _parse_per_token_usd(pricing.get("completion"))
        if in_rate is None or out_rate is None:
            continue

        cr_rate = _parse_per_token_usd(pricing.get("input_cache_read"))
        cw_rate = _parse_per_token_usd(pricing.get("input_cache_write"))

        models[model_id] = {
            "input": in_rate,
            "cacheWrite": cw_rate if cw_rate is not None else in_rate,
            "cacheRead": cr_rate if cr_rate is not None else in_rate,
            "output": out_rate,
        }

    return models


def fetch_openrouter_pricing(timeout_sec: float = OPENROUTER_TIMEOUT_SEC) -> dict[str, dict[str, float]]:
    """Fetch public model pricing from OpenRouter `/api/v1/models` (no API key required)."""
    req = urllib.request.Request(
        OPENROUTER_MODELS_URL,
        headers={
            "User-Agent": "agy-monitor/0.2",
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        raw_bytes = resp.read()
        encoding = (resp.headers.get("Content-Encoding") or "").lower()
    if encoding == "gzip" or raw_bytes[:2] == b"\x1f\x8b":
        raw_bytes = gzip.decompress(raw_bytes)
    payload = json.loads(raw_bytes.decode("utf-8"))
    models = parse_openrouter_models_payload(payload)
    if not models:
        raise ValueError("OpenRouter returned empty model pricing payload")
    return models


def load_openrouter_cache(data_dir: Path) -> dict[str, Any]:
    """Load cached OpenRouter model rates from `${PLUGIN_DATA}/openrouter-pricing-cache.json`."""
    empty = {"fetchedAt": None, "fetchedAtTs": 0.0, "models": {}}
    file_path = data_dir / OPENROUTER_CACHE_FILENAME
    try:
        if not file_path.is_file():
            return empty
        raw = json.loads(file_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or raw.get("version") != OPENROUTER_CACHE_VERSION:
            return empty
        raw_models = raw.get("models")
        if not isinstance(raw_models, dict):
            return empty
        models: dict[str, dict[str, float]] = {}
        for mid, r in raw_models.items():
            if not isinstance(mid, str) or not mid.strip():
                continue
            validated = _validate_rates(r)
            if validated is not None:
                models[mid.strip().lower()] = validated
        ts = raw.get("fetchedAtTs")
        fetched_ts = float(ts) if isinstance(ts, (int, float)) and math.isfinite(ts) else 0.0
        fetched_at = raw.get("fetchedAt") if isinstance(raw.get("fetchedAt"), str) else None
        return {
            "fetchedAt": fetched_at,
            "fetchedAtTs": fetched_ts,
            "models": models,
        }
    except Exception:
        return empty


def save_openrouter_cache(data_dir: Path, models: dict[str, dict[str, float]]) -> dict[str, Any]:
    """Persist OpenRouter pricing cache atomically and return metadata."""
    now_ts = time.time()
    fetched_at = datetime.now(timezone.utc).isoformat()
    payload = {
        "version": OPENROUTER_CACHE_VERSION,
        "fetchedAt": fetched_at,
        "fetchedAtTs": now_ts,
        "models": models,
    }
    try:
        _atomic_write_json(data_dir / OPENROUTER_CACHE_FILENAME, payload, compact=True)
    except OSError:
        pass
    return {
        "fetchedAt": fetched_at,
        "fetchedAtTs": now_ts,
        "models": models,
    }


def sync_openrouter_pricing(
    data_dir: Path,
    force: bool = False,
    allow_network: bool = True,
    fetcher: Callable[[], dict[str, dict[str, float]]] | None = None,
) -> dict[str, Any]:
    """Sync OpenRouter pricing with 24h cache and graceful fallback on network failure."""
    cache = load_openrouter_cache(data_dir)
    existing_models: dict[str, dict[str, float]] = cache["models"]
    existing_ts: float = cache["fetchedAtTs"]
    existing_at: str | None = cache["fetchedAt"]

    now_ts = time.time()
    cache_fresh = bool(existing_models) and existing_ts > 0 and (now_ts - existing_ts) < OPENROUTER_TTL_SEC

    if not force and cache_fresh:
        return {
            "ok": True,
            "models": existing_models,
            "fetchedAt": existing_at,
            "fetchedAtTs": existing_ts,
            "modelCount": len(existing_models),
            "fromCache": True,
            "error": None,
        }

    if fetcher is None and os.environ.get("AGY_MONITOR_DISABLE_OPENROUTER_FETCH") == "1":
        allow_network = False

    if not allow_network:
        return {
            "ok": bool(existing_models),
            "models": existing_models,
            "fetchedAt": existing_at,
            "fetchedAtTs": existing_ts,
            "modelCount": len(existing_models),
            "fromCache": True,
            "error": None,
        }

    effective_fetcher = fetcher or fetch_openrouter_pricing
    try:
        models = effective_fetcher()
        saved = save_openrouter_cache(data_dir, models)
        return {
            "ok": True,
            "models": models,
            "fetchedAt": saved["fetchedAt"],
            "fetchedAtTs": saved["fetchedAtTs"],
            "modelCount": len(models),
            "fromCache": False,
            "error": None,
        }
    except Exception as exc:
        return {
            "ok": False,
            "models": existing_models,
            "fetchedAt": existing_at,
            "fetchedAtTs": existing_ts,
            "modelCount": len(existing_models),
            "fromCache": True,
            "error": str(exc),
        }


def _dot_normalize_versions(slug: str) -> str:
    return re.sub(r"(?<=\d)-(?=\d)", ".", slug)


def _strip_variant_suffixes(slug: str) -> str:
    s = re.sub(r"-\d{8}$", "", slug)
    s = re.sub(r"-(preview|latest)$", "", s)
    return _dot_normalize_versions(s)


def _vendor_rank(model_id: str) -> int:
    vendor = model_id.split("/", 1)[0] if "/" in model_id else ""
    return _VENDOR_RANK.get(vendor, len(PREFERRED_VENDORS))


class OpenRouterPricingIndex:
    """Fast normalized lookup index over OpenRouter model rates."""

    def __init__(self, models: dict[str, dict[str, float]] | None = None) -> None:
        self.models: dict[str, dict[str, float]] = models or {}
        self.by_full_id: dict[str, tuple[str, dict[str, float]]] = {}
        self.by_slug: dict[str, tuple[str, dict[str, float]]] = {}
        self.by_norm_slug: dict[str, tuple[str, dict[str, float]]] = {}
        self._build()

    def _build(self) -> None:
        def slug_sort_key(item: tuple[str, dict[str, float]]) -> tuple[int, int, str]:
            mid = item[0]
            return (_vendor_rank(mid), len(mid), mid)

        def norm_sort_key(item: tuple[str, dict[str, float]]) -> tuple[int, int, int, str]:
            mid = item[0]
            slug = mid.split("/", 1)[-1]
            is_ephemeral = 1 if re.search(r"-(preview|latest)$", slug) else 0
            return (is_ephemeral, _vendor_rank(mid), len(mid), mid)

        for mid, rates in sorted(self.models.items(), key=slug_sort_key):
            self.by_full_id[mid] = (mid, rates)
            slug = mid.split("/", 1)[-1]
            if slug not in self.by_slug:
                self.by_slug[slug] = (mid, rates)

        for mid, rates in sorted(self.models.items(), key=norm_sort_key):
            slug = mid.split("/", 1)[-1]
            norm = _strip_variant_suffixes(slug)
            if norm and norm not in self.by_norm_slug:
                self.by_norm_slug[norm] = (mid, rates)


def match_openrouter_model(
    model: str,
    index: OpenRouterPricingIndex | None,
) -> tuple[str, dict[str, float]] | None:
    """Match an Antigravity/local model name or display name against an OpenRouterPricingIndex."""
    if not index or not index.models:
        return None

    raw = (model or "").strip().lower()
    if not raw or raw == "unknown":
        return None

    candidates: list[str] = []

    def add_cand(c: str) -> None:
        cleaned = c.strip("-").strip()
        if cleaned and cleaned not in candidates:
            candidates.append(cleaned)

    def add_with_stripped_suffixes(slug: str) -> None:
        base = re.sub(r"-\d{8}$", "", slug)
        add_cand(base)
        parts = [p for p in base.split("-") if p]
        while len(parts) >= 3 and parts[-1] in OPENROUTER_STRIP_SUFFIXES:
            parts.pop()
            add_cand("-".join(parts))

    add_cand(raw)
    no_vendor = re.sub(r"^[a-z0-9._-]+:\s*", "", raw)
    add_cand(no_vendor)

    tokenized = re.sub(r"[\s_()\[\]]+", "-", no_vendor).strip("-")
    tokenized = re.sub(r"-{2,}", "-", tokenized)
    add_cand(tokenized)

    paren_stripped_raw = re.sub(r"\s*\([^)]*\)", "", no_vendor).strip()
    paren_stripped = re.sub(r"[\s_()\[\]]+", "-", paren_stripped_raw).strip("-")
    paren_stripped = re.sub(r"-{2,}", "-", paren_stripped)

    add_with_stripped_suffixes(tokenized)
    if paren_stripped and paren_stripped != tokenized:
        add_with_stripped_suffixes(paren_stripped)

    for cand in candidates:
        if cand in index.by_full_id:
            return index.by_full_id[cand]
        if cand in index.by_slug:
            return index.by_slug[cand]
        dot_cand = _dot_normalize_versions(cand)
        if dot_cand in index.by_slug:
            return index.by_slug[dot_cand]
        norm_cand = _strip_variant_suffixes(cand)
        if norm_cand in index.by_norm_slug:
            return index.by_norm_slug[norm_cand]

    return None


def resolve_model_pricing(
    model: str,
    custom_pricing: dict[str, dict[str, float]] | None = None,
    openrouter_index: OpenRouterPricingIndex | None = None,
) -> dict[str, Any]:
    """Resolve effective USD/1M token rates: custom > openrouter > default."""
    raw_slug = (model or "").strip().lower()
    pricing_key = normalize_pricing_key(model)
    custom = custom_pricing or {}
    or_match = match_openrouter_model(model, openrouter_index)
    openrouter_id = or_match[0] if or_match else None

    if pricing_key in custom:
        rates = dict(custom[pricing_key])
        return {
            **rates,
            "source": "custom",
            "pricingKey": pricing_key,
            "openrouterId": openrouter_id,
        }
    if raw_slug and raw_slug in custom:
        rates = dict(custom[raw_slug])
        return {
            **rates,
            "source": "custom",
            "pricingKey": pricing_key,
            "openrouterId": openrouter_id,
        }

    if or_match is not None:
        matched_id, or_rates = or_match
        return {
            **or_rates,
            "source": "openrouter",
            "pricingKey": pricing_key,
            "openrouterId": matched_id,
        }

    return {
        **DEFAULT_RATES,
        "source": "default",
        "pricingKey": pricing_key,
        "openrouterId": None,
    }


def estimate_cost(
    in_tok: int,
    cw_tok: int,
    cr_tok: int,
    out_tok: int,
    rates: dict[str, float],
) -> tuple[float, float]:
    """Compute (estimated_cost_usd, cache_savings_usd) for token counts."""
    safe_in = max(0, int(in_tok))
    safe_cw = max(0, int(cw_tok))
    safe_cr = max(0, int(cr_tok))
    safe_out = max(0, int(out_tok))

    rate_in = float(rates.get("input", DEFAULT_RATES["input"]))
    rate_cw = float(rates.get("cacheWrite", rate_in))
    rate_cr = float(rates.get("cacheRead", DEFAULT_RATES["cacheRead"]))
    rate_out = float(rates.get("output", DEFAULT_RATES["output"]))

    estimated = (
        safe_in * rate_in
        + safe_cw * rate_cw
        + safe_cr * rate_cr
        + safe_out * rate_out
    ) / 1_000_000.0
    no_cache = (
        (safe_in + safe_cw + safe_cr) * rate_in + safe_out * rate_out
    ) / 1_000_000.0
    savings = max(0.0, no_cache - estimated)
    return estimated, savings
