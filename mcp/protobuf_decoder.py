"""Zero-dependency protobuf wire-format decoder and read-only SQLite helper."""

from __future__ import annotations

from pathlib import Path
import re
import sqlite3
from typing import Any

ProtoValue = int | bytes
ProtoFields = dict[int, ProtoValue]

PBTXT_TITLE_RE = re.compile(rb'(?:^|[\s{])title\s*:\s*"((?:[^"\\]|\\.)*)"')
_PBTXT_CHAR_ESCAPES = {
    ord("a"): 7,
    ord("b"): 8,
    ord("f"): 12,
    ord("n"): 10,
    ord("r"): 13,
    ord("t"): 9,
    ord("v"): 11,
    ord("\\"): 92,
    ord('"'): 34,
    ord("'"): 39,
    ord("?"): 63,
}


def parse_proto(buf: bytes | bytearray | memoryview) -> ProtoFields:
    """Decode a raw protobuf wire-format buffer into a dict keyed by field number."""
    out: ProtoFields = {}
    if not buf:
        return out

    data = bytes(buf)
    n = len(data)
    i = 0
    while i < n:
        tag = 0
        shift = 0
        while i < n:
            b = data[i]
            i += 1
            tag |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
        fn = tag >> 3
        wt = tag & 7
        if fn <= 0 or fn > 10000:
            break

        if wt == 0:
            val = 0
            s = 0
            while i < n:
                b = data[i]
                i += 1
                val += (b & 0x7F) << s
                if not (b & 0x80):
                    break
                s += 7
            out[fn] = val
        elif wt == 2:
            length = 0
            s = 0
            while i < n:
                b = data[i]
                i += 1
                length |= (b & 0x7F) << s
                if not (b & 0x80):
                    break
                s += 7
            if length < 0 or i + length > n:
                break
            out[fn] = data[i : i + length]
            i += length
        elif wt == 1:
            if i + 8 > n:
                break
            out[fn] = data[i : i + 8]
            i += 8
        elif wt == 5:
            if i + 4 > n:
                break
            out[fn] = data[i : i + 4]
            i += 4
        else:
            break

    return out


def _get_bytes(fields: ProtoFields | None, fn: int) -> bytes | None:
    if not fields:
        return None
    v = fields.get(fn)
    return v if isinstance(v, (bytes, bytearray)) else None


def _get_submap(fields: ProtoFields | None, fn: int) -> ProtoFields | None:
    raw = _get_bytes(fields, fn)
    return parse_proto(raw) if raw is not None else None


def _get_num(fields: ProtoFields | None, fn: int) -> int:
    if not fields:
        return 0
    v = fields.get(fn)
    return v if isinstance(v, int) and v >= 0 else 0


def _get_str(fields: ProtoFields | None, fn: int) -> str:
    raw = _get_bytes(fields, fn)
    if not raw:
        return ""
    return raw.decode("utf-8", errors="replace").strip()


def extract_step_idxs(raw: ProtoValue | None) -> list[int]:
    """Extract step indices from either a single varint or a packed varint buffer."""
    if isinstance(raw, int):
        return [raw] if raw >= 0 else []
    if not isinstance(raw, (bytes, bytearray)) or len(raw) == 0:
        return []

    out: list[int] = []
    n = len(raw)
    i = 0
    while i < n:
        val = 0
        s = 0
        while i < n:
            b = raw[i]
            i += 1
            val += (b & 0x7F) << s
            if not (b & 0x80):
                break
            s += 7
        if val >= 0:
            out.append(val)
    return out


def parse_gen_metadata_row(idx: int, data: bytes | bytearray | memoryview) -> dict[str, Any]:
    """Decode a `gen_metadata` row's protobuf `data` blob."""
    top = parse_proto(data)
    chat = _get_submap(top, 1)
    usage = _get_submap(chat, 4)
    planner = _get_submap(top, 3)

    in_tok = _get_num(usage, 2)
    out_tok = _get_num(usage, 3)
    cache_write = _get_num(usage, 4)
    cache_read = _get_num(usage, 5)
    think_tok = _get_num(usage, 9)
    resp_tok = _get_num(usage, 10)
    step_idxs = extract_step_idxs(top.get(2))
    max_step_idx = max(step_idxs) if step_idxs else -1
    model_name = _get_str(chat, 21) or _get_str(chat, 19) or _get_str(planner, 28)

    return {
        "idx": int(idx),
        "inTok": in_tok,
        "outTok": out_tok,
        "cacheWrite": cache_write,
        "cacheRead": cache_read,
        "ctx": in_tok + cache_write + cache_read,
        "stepIdxs": step_idxs,
        "maxStepIdx": max_step_idx,
        "modelName": model_name,
        "thinkTok": think_tok,
        "respTok": resp_tok,
    }


def extract_step_start_ms(meta_buf: bytes | bytearray | memoryview | None) -> int:
    """Extract step start timestamp in milliseconds from `steps.metadata` protobuf."""
    if not meta_buf:
        return 0
    meta = parse_proto(meta_buf)
    ts = _get_submap(meta, 1)
    if not ts:
        return 0
    sec = _get_num(ts, 1)
    nanos = _get_num(ts, 2)
    return sec * 1000 + nanos // 1_000_000 if sec > 0 else 0


def get_db_signature(db_path: Path) -> str | None:
    """Compute a fast stat signature covering both `.db` and `-wal` files."""
    try:
        st = db_path.stat()
        if not db_path.is_file():
            return None
        wal_path = Path(f"{db_path}-wal")
        try:
            wst = wal_path.stat()
            wal_sig = f"{wst.st_mtime_ns}:{wst.st_size}"
        except OSError:
            wal_sig = "0:0"
        return f"{st.st_mtime_ns}:{st.st_size}|{wal_sig}"
    except OSError:
        return None


def _connect_readonly(db_path: Path) -> sqlite3.Connection:
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=0.2)


def read_conversation_sqlite(
    db_path: Path,
    include_step_timestamps: bool = False,
) -> dict[str, Any] | None:
    """Read valid `gen_metadata` rows (and optionally step start timestamps) read-only."""
    if not db_path.is_file():
        return None

    conn: sqlite3.Connection | None = None
    try:
        conn = _connect_readonly(db_path)
        rows = conn.execute(
            "SELECT idx, data FROM gen_metadata ORDER BY idx ASC"
        ).fetchall()
        valid_items: list[dict[str, Any]] = []
        for idx, data in rows:
            if not isinstance(data, (bytes, bytearray, memoryview)):
                continue
            parsed = parse_gen_metadata_row(int(idx), data)
            if parsed["ctx"] > 0 or parsed["outTok"] > 0:
                valid_items.append(parsed)

        step_timestamps: dict[int, int] = {}
        if include_step_timestamps:
            step_rows = conn.execute(
                "SELECT idx, metadata FROM steps ORDER BY idx ASC"
            ).fetchall()
            for s_idx, meta_blob in step_rows:
                if isinstance(meta_blob, (bytes, bytearray, memoryview)):
                    ms = extract_step_start_ms(meta_blob)
                    if ms > 0:
                        step_timestamps[int(s_idx)] = ms

        return {
            "validItems": valid_items,
            "stepTimestamps": step_timestamps,
        }
    except (sqlite3.Error, OSError):
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


def read_step_timestamps(db_path: Path) -> dict[int, int]:
    """Read step start timestamps on demand from `steps` table."""
    if not db_path.is_file():
        return {}
    conn: sqlite3.Connection | None = None
    try:
        conn = _connect_readonly(db_path)
        rows = conn.execute("SELECT idx, metadata FROM steps ORDER BY idx ASC").fetchall()
        out: dict[int, int] = {}
        for s_idx, meta_blob in rows:
            if isinstance(meta_blob, (bytes, bytearray, memoryview)):
                ms = extract_step_start_ms(meta_blob)
                if ms > 0:
                    out[int(s_idx)] = ms
        return out
    except (sqlite3.Error, OSError):
        return {}
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


def _unescape_pbtxt_bytes(raw: bytes) -> str:
    """Decode protobuf text-format string escapes (octal, hex, char) into UTF-8 text."""
    out = bytearray()
    n = len(raw)
    i = 0
    while i < n:
        b = raw[i]
        if b != 92 or i + 1 >= n:  # not '\'
            out.append(b)
            i += 1
            continue

        nxt = raw[i + 1]
        if 48 <= nxt <= 55:  # octal \000-\377 (1-3 digits)
            end = min(n, i + 4)
            j = i + 2
            while j < end and 48 <= raw[j] <= 55:
                j += 1
            out.append(int(raw[i + 1 : j], 8) & 0xFF)
            i = j
        elif nxt in (120, 88) and i + 3 < n:  # \xHH or \XHH
            hex_part = raw[i + 2 : i + 4]
            try:
                out.append(int(hex_part, 16))
                i += 4
                continue
            except ValueError:
                out.append(nxt)
                i += 2
        elif nxt in _PBTXT_CHAR_ESCAPES:
            out.append(_PBTXT_CHAR_ESCAPES[nxt])
            i += 2
        else:
            out.append(nxt)
            i += 2

    return out.decode("utf-8", errors="replace")


def read_annotation_title(pbtxt_path: Path) -> str | None:
    """Read `title` from an Antigravity `annotations/<id>.pbtxt` file, if present."""
    try:
        raw = pbtxt_path.read_bytes()
    except OSError:
        return None
    match = PBTXT_TITLE_RE.search(raw)
    if not match:
        return None
    text = _unescape_pbtxt_bytes(match.group(1))
    cleaned = re.sub(r"\s+", " ", text).strip()
    return cleaned or None


def read_conversation_summaries_titles(
    db_path: Path,
) -> dict[str, tuple[str, str]] | None:
    """Read `(title, preview)` pairs keyed by `conversation_id` from `conversation_summaries.db`.

    Returns `{}` when the DB file does not exist, or `None` on transient read/lock errors.
    """
    if not db_path.is_file():
        return {}
    conn: sqlite3.Connection | None = None
    try:
        conn = _connect_readonly(db_path)
        try:
            rows = conn.execute(
                "SELECT conversation_id, title, preview FROM conversation_summaries"
            ).fetchall()
        except sqlite3.OperationalError:
            rows = conn.execute(
                "SELECT conversation_id, title, '' FROM conversation_summaries"
            ).fetchall()

        out: dict[str, tuple[str, str]] = {}
        for cid, title, preview in rows:
            if not cid:
                continue
            clean_title = re.sub(r"\s+", " ", str(title or "")).strip()
            clean_preview = re.sub(r"\s+", " ", str(preview or "")).strip()
            if clean_title or clean_preview:
                out[str(cid)] = (clean_title, clean_preview)
        return out
    except (sqlite3.Error, OSError):
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
