"""Offset-preserving query sanitizer and ISO/GB bearing designation parser (TRAP-45)."""

from __future__ import annotations

import re
import unicodedata

from .contracts import BearingStructure, CharSpan, ParsedQuery, ParsedToken

DASH_CHARS = frozenset({"-", "\u2010", "\u2011", "\u2012", "\u2013", "\u2014", "\u2015", "\u2212", "\uFE63", "\uFF0D"})
SLASH_CHARS = frozenset({"/", "\uFF0F", "\u2215"})
ZERO_WIDTH_CHARS = frozenset({"\u200B", "\u200C", "\u200D", "\u2060", "\uFEFF", "\u00AD"})

KNOWN_BRANDS = ("SKF", "NSK", "FAG", "NTN", "HRB", "ZWZ", "TIMKEN", "INA", "KOYO", "NACHI", "IKO")
NON_BEARING_KEYWORDS = ("螺栓", "螺母", "垫片", "法兰", "阀门", "电缆", "焊条", "油漆", "BOLT", "SCREW", "GASKET")

SEAL_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?:2RSH|2RSR|2RS1|2RS2|2RS|DDU|LLU|2NSE|2LSE)$"), "2RS"),
    (re.compile(r"(?:2ZR|2Z|ZZ)$"), "2Z"),
    (re.compile(r"(?:RSH|RSR|RS1|RS|DU|LU)$"), "RS"),
    (re.compile(r"(?:ZR|Z)$"), "Z"),
)

CLEARANCE_RE = re.compile(r"(?:^|[-/])(C[1-5]|CN)(?:$|[-/])")
CLEARANCE_SUFFIX_RE = re.compile(r"(C[2-5]|CN)$")

TOKEN_CANDIDATE_RE = re.compile(
    r"(?<![A-Z0-9])"
    r"(?:(?:NU|NJ|NUP|NF|HR|QJ|LM|HM|UK|UC|UCP)?\d{3,7}(?:[A-Z0-9]{0,8})(?:[-/][A-Z0-9]{1,8}){0,3})"
    r"(?![A-Z0-9])"
)

LEGACY_GB_RE = re.compile(r"^(?:180\d{3}|80\d{3}|60\d{3}|50\d{3}|305\d{4}|46\d{3}|53\d{3}|72\d{2}E?|2\d{2}|3\d{2})$")
ISO_BALL_RE = re.compile(r"^(6[023489])(\d{2})(.*)$")
ISO_ANGULAR_RE = re.compile(r"^(7[023])(\d{2})(.*)$")
ISO_DOUBLE_ROW_RE = re.compile(r"^(3[23])(\d{2})(.*)$")
ISO_TAPERED_RE = re.compile(r"^(?:HR)?(302|303|320|322|323|313|330|331|332)(\d{2})(.*)$")
ISO_SPHERICAL_RE = re.compile(r"^(222|223|230|231|232|240|241)(\d{2})(.*)$")
ISO_CYLINDRICAL_RE = re.compile(r"^(NU|NJ|NUP|NF)([234]\d{2}|10\d{2})(.*)$")

BORE_SPECIAL_MM = {"00": 10, "01": 12, "02": 15, "03": 17}


def _is_emoji_or_pictograph(ch: str) -> bool:
    code = ord(ch)
    if 0x1F000 <= code <= 0x1FAFF or 0x2600 <= code <= 0x27BF:
        return True
    cat = unicodedata.category(ch)
    return cat in {"So", "Cs", "Co"}


def _normalize_single_char(ch: str, strip_emoji: bool) -> str | None:
    """Return normalized character (uppercase ASCII / preserved CJK) or None if stripped."""
    if ch in ZERO_WIDTH_CHARS:
        return None
    cat = unicodedata.category(ch)
    if cat in {"Cc", "Cf"} and ch not in {"\t", "\n", "\r"}:
        return None
    if strip_emoji and _is_emoji_or_pictograph(ch):
        return None
    if ch == "\u3000" or ch.isspace():
        return " "
    if ch in DASH_CHARS:
        return "-"
    if ch in SLASH_CHARS:
        return "/"
    code = ord(ch)
    if 0xFF01 <= code <= 0xFF5E:
        mapped = chr(code - 0xFEE0)
        if mapped in DASH_CHARS:
            return "-"
        if mapped in SLASH_CHARS:
            return "/"
        return mapped.upper()
    if ch in {"（", "）", "【", "】", "，", "。", "；", "：", "(", ")", "[", "]", ",", ";", ":"}:
        return " "
    return ch.upper() if ch.isascii() else ch


def normalize_with_offset_map(
    raw_query: str,
    max_chars: int = 256,
    strip_emoji: bool = True,
) -> tuple[str, tuple[tuple[int, int], ...], list[str]]:
    """Normalize mixed CJK/fullwidth/dash/emoji query while preserving char-level raw spans."""
    warnings: list[str] = []
    if len(raw_query) > max_chars:
        warnings.append(f"query_truncated_from_{len(raw_query)}_to_{max_chars}")
        working = raw_query[:max_chars]
    else:
        working = raw_query

    clean_chars: list[str] = []
    spans: list[tuple[int, int]] = []

    for raw_idx, ch in enumerate(working):
        norm = _normalize_single_char(ch, strip_emoji=strip_emoji)
        if norm is None:
            continue
        if norm == " ":
            if not clean_chars:
                continue
            if clean_chars[-1] == " ":
                prev_start, _ = spans[-1]
                spans[-1] = (prev_start, raw_idx + 1)
                continue
            clean_chars.append(" ")
            spans.append((raw_idx, raw_idx + 1))
            continue
        if norm == "-" and clean_chars and clean_chars[-1] == "-":
            prev_start, _ = spans[-1]
            spans[-1] = (prev_start, raw_idx + 1)
            continue
        if norm == "/" and clean_chars and clean_chars[-1] == "/":
            prev_start, _ = spans[-1]
            spans[-1] = (prev_start, raw_idx + 1)
            continue
        clean_chars.append(norm)
        spans.append((raw_idx, raw_idx + 1))

    while clean_chars and clean_chars[-1] == " ":
        clean_chars.pop()
        spans.pop()

    return "".join(clean_chars), tuple(spans), warnings


def map_clean_span_to_raw(
    clean_start: int,
    clean_end: int,
    offset_map: tuple[tuple[int, int], ...],
) -> CharSpan:
    """Map a half-open span [clean_start, clean_end) back to exact raw character indices."""
    if not offset_map or clean_start >= clean_end or clean_start < 0 or clean_end > len(offset_map):
        return CharSpan(0, 0)
    raw_start = offset_map[clean_start][0]
    raw_end = offset_map[clean_end - 1][1]
    return CharSpan(raw_start, raw_end)


def _decode_bore_mm(bore_code: str) -> int | None:
    if bore_code in BORE_SPECIAL_MM:
        return BORE_SPECIAL_MM[bore_code]
    if len(bore_code) == 2 and bore_code.isdigit():
        num = int(bore_code)
        if 4 <= num <= 96:
            return num * 5
    return None


def _extract_clearance_and_seal(suffix: str, default_clearance: str) -> tuple[str, str, str]:
    """Parse clearance (C2..C5/CN), seal (2RS/2Z/RS/Z/OPEN), and residual cage/precision tag."""
    working = suffix.strip("-/")
    clearance = default_clearance
    m_clear = CLEARANCE_RE.search(working)
    if m_clear:
        clearance = m_clear.group(1)
        working = (working[: m_clear.start()] + "-" + working[m_clear.end() :]).strip("-/")
    else:
        m_tail = CLEARANCE_SUFFIX_RE.search(working)
        if m_tail:
            clearance = m_tail.group(1)
            working = working[: m_tail.start()].strip("-/")

    seal = "OPEN"
    parts = [p for p in re.split(r"[-/]+", working) if p]
    residual_parts: list[str] = []
    for part in parts:
        matched_seal = False
        for pattern, canonical_seal in SEAL_PATTERNS:
            m_seal = pattern.search(part)
            if m_seal:
                seal = canonical_seal
                prefix = part[: m_seal.start()]
                if prefix:
                    residual_parts.append(prefix)
                matched_seal = True
                break
        if not matched_seal:
            residual_parts.append(part)

    cage_or_precision = "-".join(residual_parts)
    return seal, clearance, cage_or_precision


def decompose_bearing_code(token: str, default_clearance: str = "CN") -> BearingStructure:
    """Decompose a normalized bearing token into ISO/GB structural fields."""
    clean = token.strip("-/").upper()

    m_cyl = ISO_CYLINDRICAL_RE.match(clean)
    if m_cyl:
        prefix, num_part, suffix = m_cyl.groups()
        bore_code = num_part[-2:]
        outer_series = num_part[:-2]
        seal, clearance, cage = _extract_clearance_and_seal(suffix, default_clearance)
        return BearingStructure(
            normalized_code=clean,
            series_type="cylindrical_roller",
            base_code=f"{prefix}{num_part}",
            bore_code=bore_code,
            inner_mm=_decode_bore_mm(bore_code),
            outer_series=outer_series,
            seal_code=seal,
            clearance_code=clearance,
            cage_or_precision=cage,
            is_legacy_gb=False,
            is_structural_bearing=True,
            structural_score=0.96,
        )

    for regex, series_type, base_score in (
        (ISO_TAPERED_RE, "tapered_roller", 0.95),
        (ISO_SPHERICAL_RE, "spherical_roller", 0.95),
        (ISO_BALL_RE, "deep_groove_ball", 0.97),
        (ISO_ANGULAR_RE, "angular_contact", 0.94),
        (ISO_DOUBLE_ROW_RE, "double_row_ball", 0.93),
    ):
        match = regex.match(clean)
        if match:
            series, bore_code, suffix = match.groups()
            seal, clearance, cage = _extract_clearance_and_seal(suffix, default_clearance)
            is_legacy = bool(series_type == "angular_contact" and clean.endswith("E") and series == "72")
            return BearingStructure(
                normalized_code=clean,
                series_type=series_type,
                base_code=f"{series}{bore_code}",
                bore_code=bore_code,
                inner_mm=_decode_bore_mm(bore_code),
                outer_series=series,
                seal_code=seal,
                clearance_code=clearance,
                cage_or_precision=cage,
                is_legacy_gb=is_legacy,
                is_structural_bearing=True,
                structural_score=base_score,
            )

    if LEGACY_GB_RE.match(clean):
        digits_only = re.sub(r"[^0-9]", "", clean)
        bore_code = digits_only[-2:] if len(digits_only) >= 2 else ""
        seal = "2RS" if digits_only.startswith("180") else ("2Z" if digits_only.startswith("80") else "OPEN")
        return BearingStructure(
            normalized_code=clean,
            series_type="legacy_gb",
            base_code=clean,
            bore_code=bore_code,
            inner_mm=_decode_bore_mm(bore_code),
            outer_series=digits_only[:-2] if len(digits_only) > 2 else "",
            seal_code=seal,
            clearance_code=default_clearance,
            cage_or_precision="",
            is_legacy_gb=True,
            is_structural_bearing=True,
            structural_score=0.88,
        )

    return BearingStructure(
        normalized_code=clean,
        series_type="unknown",
        base_code=clean,
        bore_code="",
        inner_mm=None,
        outer_series="",
        seal_code="OPEN",
        clearance_code=default_clearance,
        cage_or_precision="",
        is_legacy_gb=False,
        is_structural_bearing=False,
        structural_score=0.18,
    )


def parse_bearing_query(
    raw_query: str | None,
    max_chars: int = 256,
    strip_emoji: bool = True,
    default_clearance: str = "CN",
) -> ParsedQuery:
    """Parse raw procurement query into normalized text, offset map, brand hints, and tokens."""
    if raw_query is None or not isinstance(raw_query, str):
        return ParsedQuery(
            raw_query="",
            normalized_text="",
            offset_map=(),
            brand_hints=(),
            tokens=(),
            degraded=True,
            warnings=("null_or_non_string_query",),
        )

    normalized, offset_map, warnings = normalize_with_offset_map(
        raw_query, max_chars=max_chars, strip_emoji=strip_emoji
    )
    if not normalized:
        warnings.append("empty_after_normalization")
        return ParsedQuery(
            raw_query=raw_query,
            normalized_text="",
            offset_map=(),
            brand_hints=(),
            tokens=(),
            degraded=True,
            warnings=tuple(warnings),
        )

    brand_hints = tuple(b for b in KNOWN_BRANDS if re.search(rf"(?<![A-Z0-9]){b}(?![A-Z0-9])", normalized))
    if any(kw in normalized for kw in NON_BEARING_KEYWORDS):
        warnings.append("non_bearing_hardware_keyword_detected")

    tokens: list[ParsedToken] = []
    for match in TOKEN_CANDIDATE_RE.finditer(normalized):
        text = match.group(0).strip("-/")
        if not text:
            continue
        trim_left = match.group(0).find(text)
        c_start = match.start() + trim_left
        c_end = c_start + len(text)
        clean_span = CharSpan(c_start, c_end)
        raw_span = map_clean_span_to_raw(c_start, c_end, offset_map)
        raw_excerpt = raw_span.slice_from(raw_query)
        structure = decompose_bearing_code(text, default_clearance=default_clearance)
        tokens.append(
            ParsedToken(
                text=text,
                clean_span=clean_span,
                raw_span=raw_span,
                raw_excerpt=raw_excerpt,
                structure=structure,
            )
        )

    degraded = len(tokens) == 0 or all(not tok.structure.is_structural_bearing for tok in tokens)
    if not tokens:
        warnings.append("no_bearing_code_token_extracted")

    return ParsedQuery(
        raw_query=raw_query,
        normalized_text=normalized,
        offset_map=offset_map,
        brand_hints=brand_hints,
        tokens=tuple(tokens),
        degraded=degraded,
        warnings=tuple(warnings),
    )
