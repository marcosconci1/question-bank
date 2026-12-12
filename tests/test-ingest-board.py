"""Tests for the public-sector exam PDF adapter."""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

from question_bank.concurso import extract_questions_from_pdf
from question_bank.ingest.board_adapter import BoardPdfAdapter
from question_bank.ingest.manifest import Source, load_manifest
from question_bank.ingest.pipeline import run_ingest
from question_bank.tag_registry import resolve_tags
from question_bank.validate import load_registered_tags, validate_question

# Sibling test files use dashed names, which Python cannot import directly;
# pytest still registers them, so reuse the shared fixture through importlib.
test_concurso = importlib.import_module("test-concurso")
_make_pdf = test_concurso._make_pdf
FGV_PAGES = test_concurso.FGV_PAGES


def test_board_adapter_preserves_existing_extractor_records(tmp_path: Path, monkeypatch):
    pdf = _make_pdf(tmp_path, "board.pdf", FGV_PAGES)
    extracted = extract_questions_from_pdf(pdf, "fgv")
    assert len(extracted) == 1

    # Keep answer-key I/O outside this adapter test; extraction remains the
    # real concurso.py implementation and its candidate fields are compared.
    monkeypatch.setattr(
        "question_bank.ingest.board_adapter.parse_gabarito_pdf",
        lambda _path, _banca: {"fixture": {1: "A"}},
    )
    monkeypatch.setattr(
        "question_bank.ingest.board_adapter.match_gabarito_section",
        lambda *_args: {1: "A"},
    )
    source = Source(
        id="fixture-board",
        kind="pdf-board",
        path=pdf,
        exam="fgv",
        year=2024,
        options={
            "banca": "fgv",
            "organ": "TRF1",
            "role": "Técnico Judiciário TI",
            "caderno": "Tipo 1",
            "gabarito_path": "answers.pdf",
            "prova_url": "https://example.org/prova.pdf",
            "prova_sha256": "a" * 64,
            "gabarito_url": "https://example.org/gabarito.pdf",
            "gabarito_sha256": "b" * 64,
        },
    )

    candidates = list(BoardPdfAdapter().read(source))
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate["number"] == extracted[0].number
    assert candidate["stem"] == extracted[0].stem
    assert candidate["options"] == extracted[0].options
    assert candidate["answer"] == "A"
    assert candidate["exam"] == "fgv"
    assert candidate["provenance"]["round_trip_verified"] is True


def test_manifest_rejects_pdf_board_without_board_metadata(tmp_path: Path):
    manifest = tmp_path / "sources.json"
    manifest.write_text(
        json.dumps(
            [
                {
                    "id": "incomplete-board",
                    "kind": "pdf-board",
                    "path": "board.pdf",
                    "exam": "fgv",
                    "year": 2024,
                    "options": {"banca": "fgv", "organ": "TRF1"},
                }
            ]
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="requires board metadata.*role.*booklet"):
        load_manifest(manifest)


def test_english_and_legacy_board_manifests_write_equivalent_records(tmp_path: Path):
    booklet = _make_pdf(tmp_path, "booklet.pdf", FGV_PAGES)
    answer_key = _make_pdf(
        tmp_path, "answer-key.pdf", ["GABARITO\nTécnico Judiciário TI - TIPO 1\n1\nA\n"]
    )
    booklet_url = "https://example.org/booklet.pdf"
    answer_key_url = "https://example.org/answer-key.pdf"
    booklet_sha256 = hashlib.sha256(booklet.read_bytes()).hexdigest()
    answer_key_sha256 = hashlib.sha256(answer_key.read_bytes()).hexdigest()
    legacy = {
        "banca": "fgv",
        "organ": "TRF1",
        "role": "Técnico Judiciário TI",
        "caderno": "Tipo 1",
        "prova_url": booklet_url,
        "prova_sha256": booklet_sha256,
        "gabarito_path": answer_key.name,
        "gabarito_url": answer_key_url,
        "gabarito_sha256": answer_key_sha256,
        "gabarito_kind": "preliminar",
    }
    english = {
        "board": "fgv",
        "agency": "TRF1",
        "role": "Técnico Judiciário TI",
        "booklet": "Tipo 1",
        "booklet_url": booklet_url,
        "booklet_sha256": booklet_sha256,
        "answer_key_path": answer_key.name,
        "answer_key_url": answer_key_url,
        "answer_key_sha256": answer_key_sha256,
        "answer_key_kind": "preliminary",
    }
    entry = {"id": "fixture", "kind": "pdf-board", "path": booklet.name, "exam": "fgv", "year": 2024}
    manifest = tmp_path / "sources.json"
    question_id = "fgv-2024-trf1-tecnico-judiciario-ti-tipo-1-001"
    records = []
    for name, options in (
        ("legacy", legacy),
        ("english", english),
        ("mixed", {**legacy, **english, "banca": "unsupported", "gabarito_kind": "definitivo"}),
    ):
        manifest.write_text(json.dumps([{**entry, "options": options}]), encoding="utf-8")
        bank = tmp_path / name
        assert run_ingest(manifest, bank_root=bank).as_dict() == {
            "ingested": 1, "skipped": 0, "quarantined": 0,
        }
        records.append((bank / "questions" / f"{question_id}.json").read_bytes())
    assert records[0] == records[1] == records[2]


def test_cebraspe_board_adapter_emits_ce_records_and_quarantines_annulled(tmp_path: Path):
    booklet_pages = [
        (
            "CEBRASPE – DGP/PF – Aplicação: 2025\n"
            "Julgue os itens a seguir, relativos a estruturas de dados e algoritmos em grafos.\n"
            "51 Em uma tabela hash com tratamento de colisões por encadeamento, chaves distintas podem ocupar a mesma lista ligada.\n"
            "52 Uma árvore B+ armazena os registros de dados exclusivamente nos nós internos, sem encadeamento entre folhas.\n"
            "53 Em um grafo ponderado com arestas de peso negativo, o algoritmo de Dijkstra garante sempre o caminho mínimo.\n"
        )
    ]
    gabarito_pages = [
        (
            "POLÍCIA FEDERAL\n"
            "GABARITOS OFICIAIS DEFINITIVOS\n"
            "Cargo 4: PERITO CRIMINAL FEDERAL – ÁREA 3: INFORMÁTICA FORENSE\n"
            "Item 51 52 53 0\n"
            "Gabarito C E X 0\n"
            "Obs.: ( X ) item anulado.\n"
        )
    ]
    booklet = _make_pdf(tmp_path, "pf-2025-area3-prova.pdf", booklet_pages)
    answer_key = _make_pdf(tmp_path, "pf-2025-area3-gabarito.pdf", gabarito_pages)
    booklet_url = "https://cdn.cebraspe.org.br/concursos/PF_25/arquivos/408_DGP_PF_004_01.PDF"
    answer_key_url = "https://cdn.cebraspe.org.br/concursos/PF_25/arquivos/GAB_DEFINITIVO_CARGO4.PDF"
    booklet_sha256 = hashlib.sha256(booklet.read_bytes()).hexdigest()
    answer_key_sha256 = hashlib.sha256(answer_key.read_bytes()).hexdigest()

    manifest = tmp_path / "sources.json"
    manifest.write_text(
        json.dumps(
            [
                {
                    "id": "pf-2025-perito-area3",
                    "kind": "pdf-board",
                    "path": booklet.name,
                    "exam": "pf",
                    "year": 2025,
                    "options": {
                        "board": "cebraspe",
                        "agency": "PF",
                        "role": "Perito Criminal Federal - Área 3",
                        "booklet": "Cargo 4",
                        "id_prefix": "pf-2025-perito-area3",
                        "booklet_url": booklet_url,
                        "booklet_sha256": booklet_sha256,
                        "answer_key_path": answer_key.name,
                        "answer_key_url": answer_key_url,
                        "answer_key_sha256": answer_key_sha256,
                        "answer_key_kind": "final",
                    },
                }
            ]
        ),
        encoding="utf-8",
    )

    bank = tmp_path / "bank"
    summary = run_ingest(manifest, bank_root=bank)
    assert summary.as_dict() == {"ingested": 2, "skipped": 0, "quarantined": 1}

    registered_tags = load_registered_tags(resolve_tags(bank))
    expected_answers = {51: "C", 52: "E"}
    for num, expected_answer in expected_answers.items():
        qid = f"pf-2025-perito-area3-{num:03d}"
        qpath = bank / "questions" / f"{qid}.json"
        assert qpath.is_file()
        record = json.loads(qpath.read_text(encoding="utf-8"))
        assert record["id"] == qid
        assert record["type"] == "ce"
        assert "options" not in record
        assert record["exam"] == "pf"
        assert record["year"] == 2025
        assert record["number"] == num
        assert record["answer"] == expected_answer
        assert record["status"] == "active"
        assert record["source"] == (
            f"CESPE/CEBRASPE - PF 2025 (Perito Criminal Federal - Área 3, item {num})"
        )
        assert isinstance(record["stem"], list)
        assert len(record["stem"]) == 2
        assert record["stem"][0]["type"] == "text"
        assert "Julgue os itens a seguir" in record["stem"][0]["content"]
        assert record["stem"][1]["type"] == "text"
        assert record["tags"] and all(tag in registered_tags for tag in record["tags"])
        assert record["provenance"]["banca"] == "cebraspe"
        assert record["provenance"]["round_trip_verified"] is True

        validation = validate_question(record, qpath, registered_tags)
        assert validation.errors == []
        assert validation.warnings == []

    # Annulled item 53 must NOT be written to questions/ and MUST be quarantined
    annulled_path = bank / "questions" / "pf-2025-perito-area3-053.json"
    assert not annulled_path.exists()

    quarantine_path = bank / "reports" / "ingest-quarantine.jsonl"
    assert quarantine_path.is_file()
    quarantine_entries = [
        json.loads(line)
        for line in quarantine_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(quarantine_entries) == 1
    assert quarantine_entries[0]["reason"] == "annulled_in_official_key"
    assert quarantine_entries[0]["candidate"]["id"] == "pf-2025-perito-area3-053"


def test_cebraspe_board_adapter_optional_controls(tmp_path: Path, monkeypatch):
    booklet_pages = [
        (
            "CEBRASPE – DGP/PF – Aplicação: 2025\n"
            "Julgue os itens a seguir, acerca da figura precedente de arquitetura de redes.\n"
            "50 Item fora do intervalo selecionado que deve ser ignorado silenciosamente.\n"
            "51 O protocolo TCP garante entrega confiável e ordenada de pacotes na camada de transporte.\n"
            "52 O roteamento estático dispensa tabelas de encaminhamento em switches camada dois.\n"
            "53 Considere um enunciado genérico sem palavras-chave técnicas específicas para testar fallback.\n"
            "54 Outro item válido com resposta fora do intervalo C/E no gabarito.\n"
        )
    ]
    booklet = _make_pdf(tmp_path, "pf-controls-prova.pdf", booklet_pages)
    booklet_url = "https://cdn.cebraspe.org.br/concursos/PF_25/arquivos/PROVA.PDF"
    answer_key_url = "https://cdn.cebraspe.org.br/concursos/PF_25/arquivos/GAB.PDF"
    booklet_sha256 = hashlib.sha256(booklet.read_bytes()).hexdigest()
    answer_key_sha256 = "b" * 64

    monkeypatch.setattr(
        "question_bank.ingest.board_adapter.parse_gabarito_pdf",
        lambda _path, _banca: {"cargo 4": {50: "C", 51: "C", 52: "E", 53: "E", 54: "A"}},
    )
    monkeypatch.setattr(
        "question_bank.ingest.board_adapter.match_gabarito_section",
        lambda *_args: {50: "C", 51: "C", 52: "E", 53: "E", 54: "A"},
    )

    source = Source(
        id="pf-controls",
        kind="pdf-board",
        path=booklet,
        exam="pf",
        year=2025,
        options={
            "board": "cebraspe",
            "agency": "PF",
            "role": "Perito Criminal Federal - Área 3",
            "booklet": "Cargo 4",
            "include_numbers": [[51, 54]],
            "skip_numbers": [52],
            "skip_reasons": {"52": "needs_visual_asset"},
            "skip_visual_check_numbers": [51, 53, 54],
            "id_prefix": "pf-2025-area3",
            "source_template": "{board} | {agency} {year} - {role} ({booklet}, #{number})",
            "tag_overrides": {"51": ["redes-de-computadores", "redes-de-computadores", "arquitetura-de-computadores"]},
            "default_tags": ["engenharia-de-software"],
            "image_blocks": {
                "51": [{"type": "image", "src": "assets/pf-2025-051.png", "alt": "Diagrama de rede"}]
            },
            "booklet_url": booklet_url,
            "booklet_sha256": booklet_sha256,
            "answer_key_path": "pf-controls-gab.pdf",
            "answer_key_url": answer_key_url,
            "answer_key_sha256": answer_key_sha256,
        },
    )

    candidates = list(BoardPdfAdapter().read(source))
    # Item 50 silently skipped; 51 active, 52 skipped_by_config/custom reason, 53 active (default_tags), 54 answer_out_of_range_A
    assert [c["id"] for c in candidates] == [
        "pf-2025-area3-051",
        "pf-2025-area3-052",
        "pf-2025-area3-053",
        "pf-2025-area3-054",
    ]

    c51, c52, c53, c54 = candidates
    assert c51["type"] == "ce"
    assert c51["tags"] == ["arquitetura-de-computadores", "redes-de-computadores"]
    assert c51["source"] == "CEBRASPE | PF 2025 - Perito Criminal Federal - Área 3 (Cargo 4, #51)"
    assert c51["stem"][-1] == {"type": "image", "src": "assets/pf-2025-051.png", "alt": "Diagrama de rede"}

    assert c52 == {"_ingest_error": "needs_visual_asset", "id": "pf-2025-area3-052"}

    assert c53["type"] == "ce"
    assert c53["tags"] == ["engenharia-de-software"]

    assert c54 == {"_ingest_error": "answer_out_of_range_A", "id": "pf-2025-area3-054"}
