"""Controlled beam search with length normalization and cycle/duplicate blocking (TRAP-49)."""

from __future__ import annotations

import math
from dataclasses import dataclass

from bearing_query_hub.alias_lexicon.contracts import LexiconSnapshot
from bearing_query_hub.iso_parser.contracts import BearingStructure, ParsedToken

from .contracts import ExpansionPlan, RewriteCandidate, RewriteStep


@dataclass(frozen=True)
class _BeamState:
    current_code: str
    path: tuple[RewriteStep, ...]
    visited: frozenset[str]
    raw_log_score: float


def compute_length_penalty(step_count: int, alpha: float) -> float:
    """Compute Wu-style length normalization divisor ((5 + L) / 6) ** alpha."""
    effective_len = max(1, int(step_count) + 1)
    safe_alpha = max(0.0, min(2.0, float(alpha)))
    return ((5.0 + effective_len) / 6.0) ** safe_alpha


def length_normalized_score(raw_log_score: float, step_count: int, alpha: float) -> float:
    """Normalize cumulative log-score by path length to prevent short/long chain bias."""
    divisor = compute_length_penalty(step_count, alpha)
    if raw_log_score >= 0.0:
        return raw_log_score / divisor
    return raw_log_score * divisor


def _structural_fallback_edges(
    code: str,
    structure: BearingStructure,
) -> list[tuple[str, float, str, str]]:
    """Generate deterministic ISO structural normalization edges when brand suffix is present."""
    edges: list[tuple[str, float, str, str]] = []
    if not structure.is_structural_bearing or not structure.base_code:
        return edges

    rebuilt_parts = [structure.base_code]
    if structure.seal_code and structure.seal_code != "OPEN":
        rebuilt_parts.append(structure.seal_code)
    if structure.clearance_code and structure.clearance_code != "CN":
        rebuilt_parts.append(structure.clearance_code)
    iso_standard = "-".join(rebuilt_parts)

    if iso_standard != code and not structure.is_legacy_gb:
        edges.append((iso_standard, 0.91, "ISO", "structural_iso_norm"))
    if structure.clearance_code != "CN" and structure.seal_code != "OPEN":
        relaxed = f"{structure.base_code}-{structure.seal_code}"
        if relaxed != code and relaxed != iso_standard:
            edges.append((relaxed, 0.84, "ISO", "clearance_relax"))
    if structure.seal_code != "OPEN" and structure.base_code != code and not structure.is_legacy_gb:
        edges.append((structure.base_code, 0.72, "ISO", "base_series_fallback"))
    return edges


def run_controlled_beam_search(
    token: ParsedToken,
    snapshot: LexiconSnapshot,
    brand_hints: tuple[str, ...],
    beam_width: int = 6,
    max_depth: int = 4,
    length_penalty_alpha: float = 0.72,
    min_step_gain: float = -1.8,
    allow_cross_brand_hop: bool = True,
    max_candidates: int = 8,
) -> ExpansionPlan:
    """Expand a bearing code via cycle-blocked, deduplicated, length-normalized beam search."""
    source_code = token.text.strip().upper()
    canonical_for_source = snapshot.lookup_canonical(source_code)
    matched_lexicon_source = canonical_for_source is not None

    initial_bonus = 0.35 if (matched_lexicon_source and source_code == canonical_for_source) else 0.0
    if token.structure.is_structural_bearing:
        initial_bonus += 0.25 * token.structure.structural_score

    frontier: list[_BeamState] = [
        _BeamState(
            current_code=source_code,
            path=(),
            visited=frozenset({source_code}),
            raw_log_score=initial_bonus,
        )
    ]

    best_by_target: dict[str, RewriteCandidate] = {}
    cycles_blocked = 0
    duplicates_pruned = 0

    def _register_candidate(state: _BeamState) -> None:
        nonlocal duplicates_pruned
        code = state.current_code
        resolved_canonical = snapshot.lookup_canonical(code) or code
        is_canonical_endpoint = resolved_canonical == code and snapshot.lookup_canonical(code) is not None
        endpoint_adjust = 0.55 if is_canonical_endpoint else (-0.25 if token.structure.is_legacy_gb and not state.path else 0.0)
        total_raw = state.raw_log_score + endpoint_adjust
        norm_score = length_normalized_score(total_raw, len(state.path), length_penalty_alpha)
        candidate = RewriteCandidate(
            source_token=source_code,
            rewritten_code=code,
            canonical_code=resolved_canonical,
            path=state.path,
            hop_count=len(state.path),
            raw_log_score=total_raw,
            length_normalized_score=norm_score,
            matched_lexicon=snapshot.lookup_canonical(code) is not None,
            structural_match=token.structure.is_structural_bearing,
        )
        prev = best_by_target.get(code)
        if prev is not None:
            duplicates_pruned += 1
            if (candidate.length_normalized_score, -candidate.hop_count) > (
                prev.length_normalized_score,
                -prev.hop_count,
            ):
                best_by_target[code] = candidate
        else:
            best_by_target[code] = candidate

    _register_candidate(frontier[0])

    for _depth in range(1, max(1, int(max_depth)) + 1):
        next_states: list[_BeamState] = []
        seen_depth_signatures: set[tuple[str, tuple[str, ...]]] = set()

        for state in frontier:
            edges = list(snapshot.neighbors_of(state.current_code))
            if state.current_code == source_code:
                edges.extend(_structural_fallback_edges(source_code, token.structure))

            for dst, weight, brand, rule_type in edges:
                if dst in state.visited:
                    cycles_blocked += 1
                    continue
                if not allow_cross_brand_hop and rule_type.startswith("rev_"):
                    continue

                safe_weight = max(0.05, min(0.9999, float(weight)))
                step_log = math.log(safe_weight)
                if brand in brand_hints:
                    step_log += 0.22
                elif rule_type in {"brand_seal", "legacy_gb", "clearance_map"}:
                    step_log += 0.14
                if step_log < min_step_gain:
                    continue

                step = RewriteStep(
                    source_code=state.current_code,
                    target_code=dst,
                    rule_type=rule_type,
                    brand=brand,
                    step_log_score=step_log,
                )
                new_path = state.path + (step,)
                sig = (dst, tuple(sorted(state.visited | {dst})))
                if sig in seen_depth_signatures:
                    duplicates_pruned += 1
                    continue
                seen_depth_signatures.add(sig)

                next_state = _BeamState(
                    current_code=dst,
                    path=new_path,
                    visited=state.visited | {dst},
                    raw_log_score=state.raw_log_score + step_log,
                )
                _register_candidate(next_state)
                next_states.append(next_state)

        if not next_states:
            break

        # Prune frontier by length-normalized score while keeping deterministic tie-break
        next_states.sort(
            key=lambda st: (
                -length_normalized_score(st.raw_log_score, len(st.path), length_penalty_alpha),
                len(st.path),
                st.current_code,
            )
        )
        frontier = next_states[: max(1, int(beam_width))]

    ranked = sorted(
        best_by_target.values(),
        key=lambda c: (-c.length_normalized_score, not c.matched_lexicon, c.hop_count, c.rewritten_code),
    )[: max(1, int(max_candidates))]

    return ExpansionPlan(
        edition_id=snapshot.edition_id,
        edition_fingerprint=snapshot.edition_fingerprint,
        source_code=source_code,
        candidates=tuple(ranked),
        cycles_blocked=cycles_blocked,
        duplicates_pruned=duplicates_pruned,
        beam_width=int(beam_width),
        max_depth=int(max_depth),
    )
