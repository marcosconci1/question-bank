"""Adapter from public-sector exam PDFs to generic ingestion candidates."""

from __future__ import annotations

from collections.abc import Iterable
import re
from typing import Any

from question_bank.concurso import (
    ANNULLED,
    classify_question,
    extract_questions_from_pdf,
    match_gabarito_section,
    parse_gabarito_pdf,
    verify_round_trip,
)

from .manifest import BOARD_FORMATS, Source, normalize_board_options


def _slug(value: str) -> str:
    """Create a stable ASCII component for candidate IDs."""
    import unicodedata

    folded = unicodedata.normalize("NFKD", value)
    plain = "".join(char for char in folded if not unicodedata.combining(char)).lower()
    return re.sub(r"[^a-z0-9]+", "-", plain).strip("-") or "geral"


def _parse_number_set(raw: Any, option_name: str, *, allow_ranges: bool = False) -> set[int] | None:
    """Parse an optional list of ints (and optional inclusive [start, end] ranges)."""
    if raw is None:
        return None
    if not isinstance(raw, (list, tuple, set)):
        raise ValueError(f"{option_name} must be a list of integers")
    numbers: set[int] = set()
    for entry in raw:
        if isinstance(entry, int) and not isinstance(entry, bool):
            numbers.add(entry)
        elif (
            allow_ranges
            and isinstance(entry, (list, tuple))
            and len(entry) == 2
            and all(isinstance(bound, int) and not isinstance(bound, bool) for bound in entry)
        ):
            start, end = entry
            if start > end:
                raise ValueError(f"{option_name} range start {start} exceeds end {end}")
            numbers.update(range(start, end + 1))
        else:
            raise ValueError(f"invalid entry in {option_name}: {entry!r}")
    return numbers


def _parse_int_keyed_mapping(raw: Any, option_name: str) -> dict[str, Any]:
    """Normalize an optional dict keyed by item number (str or int) to str keys."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{option_name} must be a mapping")
    return {str(key): value for key, value in raw.items()}


def _clean_tags(raw: Any) -> list[str]:
    """Return sorted, deduplicated non-empty tag slugs."""
    if not raw:
        return []
    return sorted({str(tag).strip() for tag in raw if str(tag).strip()})


class BoardPdfAdapter:
    """Wrap the board PDF parser and classifier for generic ingestion.

    Board-specific metadata lives in the source's ``options`` object. If an
    answer-key PDF is configured, it is parsed and matched to this booklet
    by the board parser. Candidates still pass through the generic pipeline's
    normal validator and persistence path.
    """

    def read(self, source: Source) -> Iterable[dict[str, Any]]:
        options = normalize_board_options(source.options)
        board = str(options.get("board", source.exam)).strip().lower()
        exam_slug = source.exam.strip().lower() if source.exam and source.exam.strip() else board
        agency = str(options.get("agency", "")).strip()
        role = str(options.get("role", "")).strip()
        booklet = str(options.get("booklet", "")).strip()
        if board not in BOARD_FORMATS:
            raise ValueError(f"unsupported board: {board!r}")
        if not all((agency, role, booklet)):
            raise ValueError("pdf-board source requires board, agency, role, and booklet metadata")

        include_numbers = _parse_number_set(
            options.get("include_numbers"), "include_numbers", allow_ranges=True
        )
        skip_numbers = _parse_number_set(options.get("skip_numbers"), "skip_numbers") or set()
        skip_reasons = _parse_int_keyed_mapping(options.get("skip_reasons"), "skip_reasons")
        skip_visual_check_numbers = (
            _parse_number_set(
                options.get("skip_visual_check_numbers"), "skip_visual_check_numbers"
            )
            or set()
        )
        id_prefix_raw = options.get("id_prefix")
        id_prefix = str(id_prefix_raw).strip() if id_prefix_raw is not None else ""
        source_template_raw = options.get("source_template")
        source_template = (
            str(source_template_raw) if source_template_raw is not None and str(source_template_raw).strip() else ""
        )
        tag_overrides = _parse_int_keyed_mapping(options.get("tag_overrides"), "tag_overrides")
        default_tags = _clean_tags(options.get("default_tags"))
        image_blocks_map = _parse_int_keyed_mapping(options.get("image_blocks"), "image_blocks")

        answer_path_value = options.get("answer_key_path")
        answer_map: dict[int, str] | None = None
        if answer_path_value:
            answer_path = (source.path.parent / str(answer_path_value)).resolve()
            sections = parse_gabarito_pdf(answer_path, board)
            answer_map = match_gabarito_section(sections, board, role, booklet, agency)

        answer_key_kind = options.get("answer_key_kind", "final")
        if answer_key_kind not in ("final", "preliminary"):
            raise ValueError("answer_key_kind must be 'final' or 'preliminary'")
        is_preliminary = answer_key_kind == "preliminary"
        # The question bank's persisted provenance uses the legacy names and values.
        stored_key_kind = "preliminar" if is_preliminary else "definitivo"
        booklet_url = str(options.get("booklet_url", ""))
        booklet_sha256 = str(options.get("booklet_sha256", ""))
        answer_key_url = str(options.get("answer_key_url", ""))
        answer_key_sha256 = str(options.get("answer_key_sha256", ""))
        answer_key_source_kind = str(options.get("answer_key_source_kind", stored_key_kind))

        for extracted in extract_questions_from_pdf(source.path, board):
            if include_numbers is not None and extracted.number not in include_numbers:
                continue

            if id_prefix:
                qid = f"{id_prefix}-{extracted.number:03d}"
            else:
                qid = (
                    f"{exam_slug}-{source.year}-{_slug(agency)}-{_slug(role)}-"
                    f"{_slug(booklet)}-{extracted.number:03d}"
                )

            item_key = str(extracted.number)
            if extracted.number in skip_numbers:
                reason = str(skip_reasons.get(item_key, "skipped_by_config"))
                yield {"_ingest_error": reason, "id": qid}
                continue

            is_ce = board == "cebraspe" or extracted.question_type == "ce"

            if item_key in tag_overrides:
                tags = _clean_tags(tag_overrides[item_key])
                matched_rules: list[str] = []
            else:
                if is_ce:
                    classify_text = (
                        f"{extracted.command}\n{extracted.stem}"
                        if extracted.command
                        else extracted.stem
                    )
                    tags, matched_rules = classify_question(classify_text, [])
                else:
                    tags, matched_rules = classify_question(extracted.stem, extracted.options)
                if not tags and default_tags:
                    tags = list(default_tags)

            lookup_number = (
                extracted.gabarito_number
                if extracted.gabarito_number is not None
                else extracted.number
            )
            quarantine_reason = extracted.quarantine_reason
            round_trip_ok = extracted.round_trip_ok
            if (
                quarantine_reason == "needs_visual_asset"
                and extracted.number in skip_visual_check_numbers
            ):
                quarantine_reason = None
                round_trip_ok = verify_round_trip(
                    extracted.stem,
                    extracted.options,
                    extracted.raw_span,
                    question_type=extracted.question_type,
                )

            error: str | None = None
            if quarantine_reason:
                error = quarantine_reason
            elif not round_trip_ok:
                error = "round_trip_mismatch"
            elif not tags:
                error = "out_of_scope_topic"
            elif answer_map is None or lookup_number not in answer_map:
                error = "missing_answer_key"
            else:
                answer = answer_map[lookup_number]
                if answer == ANNULLED:
                    error = "annulled_in_official_key"
                elif is_ce:
                    if answer not in {"C", "E"}:
                        error = f"answer_out_of_range_{answer}"
                elif answer not in ("ABCD" if len(extracted.options) == 4 else "ABCDE"):
                    error = f"answer_out_of_range_{answer}"
            if error:
                yield {"_ingest_error": error, "id": qid}
                continue

            answer = answer_map[lookup_number]  # type: ignore[index]
            status = "suspended" if is_preliminary else "active"
            provenance: dict[str, Any] = {
                "banca": board,
                "organ": agency,
                "role": role,
                "roles": [role],
                "year": source.year,
                "caderno": booklet,
                "cadernos": [booklet],
                "gabarito_kind": stored_key_kind,
                "round_trip_verified": True,
                "matched_rules": matched_rules,
                "prova_url": booklet_url,
                "prova_sha256": booklet_sha256,
                "gabarito_url": answer_key_url,
                "gabarito_sha256": answer_key_sha256,
                "sources": [
                    {"kind": "prova", "url": booklet_url, "sha256": booklet_sha256},
                    {
                        "kind": answer_key_source_kind,
                        "url": answer_key_url,
                        "sha256": answer_key_sha256,
                    },
                ],
            }

            if source_template:
                source_text = source_template.format(
                    board=board.upper(),
                    agency=agency.upper(),
                    year=source.year,
                    role=role,
                    booklet=booklet,
                    number=extracted.number,
                )
            elif board == "cebraspe":
                source_text = (
                    f"CESPE/CEBRASPE - {agency.upper()} {source.year} "
                    f"({role}, item {extracted.number})"
                )
            else:
                source_text = (
                    f"{board.upper()} — {agency.upper()} {source.year} "
                    f"({role}, {booklet}, Q{extracted.number})"
                )

            extra_images = [dict(block) for block in image_blocks_map.get(item_key, [])]

            if is_ce:
                stem_blocks: list[dict[str, Any]] = []
                if extracted.command:
                    stem_blocks.append({"type": "text", "content": extracted.command})
                stem_blocks.append({"type": "text", "content": extracted.stem})
                stem_blocks.extend(extra_images)
                candidate: dict[str, Any] = {
                    "id": qid,
                    "type": "ce",
                    "exam": exam_slug,
                    "year": source.year,
                    "number": extracted.number,
                    "stem": stem_blocks,
                    "answer": answer,
                    "source": source_text,
                    "tags": tags,
                    "status": status,
                    "provenance": provenance,
                }
            else:
                stem_value: Any = (
                    [{"type": "text", "content": extracted.stem}, *extra_images]
                    if extra_images
                    else extracted.stem
                )
                candidate = {
                    "id": qid,
                    "type": "mc",
                    "exam": exam_slug,
                    "year": source.year,
                    "number": extracted.number,
                    "stem": stem_value,
                    "options": extracted.options,
                    "answer": answer,
                    "source": source_text,
                    "tags": tags,
                    "status": status,
                    "provenance": provenance,
                }
            if status == "suspended":
                candidate["status_reason"] = "preliminary_answer_key"
            yield candidate
