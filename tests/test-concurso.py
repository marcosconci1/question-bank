"""Offline unit tests for concurso PDF parsing, gabarito matching, classification, and validation."""

from __future__ import annotations

from pathlib import Path
import pymupdf
import pytest

from question_bank.concurso import (
    ANNULLED,
    classify_question,
    deduplicate_records,
    extract_questions_from_pdf,
    fold_accents,
    match_gabarito_section,
    normalize_whitespace,
    parse_gabarito_pdf,
    parse_gabarito_text,
    question_fingerprint,
    split_questions_from_pages,
    strip_page_noise,
    verify_round_trip,
)
from question_bank.validate import load_registered_tags, validate_question


def _make_pdf(tmp_path: Path, filename: str, pages: list[str]) -> Path:
    """Create a tiny synthetic PDF using PyMuPDF with one text block per page."""
    pdf_path = tmp_path / filename
    doc = pymupdf.open()
    for page_text in pages:
        page = doc.new_page(width=595, height=842)
        rect = pymupdf.Rect(36, 36, 559, 806)
        page.insert_textbox(rect, page_text, fontsize=9, fontname="helv")
    doc.save(str(pdf_path))
    doc.close()
    return pdf_path


FGV_PAGES = [
    "Informações Gerais\nLeia atentamente as instruções abaixo.\nCaderno de Provas",
    (
        "Tribunal Regional Federal da 1ª Região\n"
        "FGV Conhecimento\n"
        "Tipo 1 – Branca – Página 2\n"
        "1\n"
        "Considere uma tabela hash de tamanho 10 com função h(k) = k mod 10 e tratamento de colisões por encadeamento para as chaves 15, 25, 35, 45 e 55.\n"
        "(A) Todas as chaves colidem no índice 5.\n"
        "(B) Nenhuma colisão ocorre.\n"
        "(C) Ocorre overflow imediato.\n"
        "(D) As chaves são distribuídas uniformemente.\n"
        "(E) Apenas duas chaves colidem.\n"
    ),
]


def test_fold_accents_and_normalize_whitespace() -> None:
    assert fold_accents("Árvore B+ e Dispersão") == "arvore b+ e dispersao"
    assert normalize_whitespace("tabela   de\xad\n  hash  ") == "tabela de hash"


def test_strip_page_noise_per_banca() -> None:
    fgv_page = (
        "Tribunal Regional Federal da 1ª Região\n"
        "FGV Conhecimento\n"
        "Técnico Judiciário - Desenvolvimento de Sistemas de Informação\n"
        "\uf09f\n"
        "Tipo 1 – Branca – Página 9\n"
        "Conhecimentos Específicos\n"
        "44\n"
        "Considere uma tabela hash com encadeamento.\n"
    )
    cleaned_fgv = strip_page_noise(fgv_page, "fgv")
    assert "FGV Conhecimento" not in cleaned_fgv
    assert "Página 9" not in cleaned_fgv
    assert "44" in cleaned_fgv
    assert "Considere uma tabela hash" in cleaned_fgv

    iades_page = (
        "PROVA APLICADA\n"
        "PÁGINA 9/17\n"
        "102 – ANALISTA DE TECNOLOGIA DA INFORMAÇÃO\n"
        "TIPO “A”\n"
        "QUESTÃO 26 _______________________\n"
        "Uma estrutura de dados que utiliza uma tabela de hash.\n"
        "Área livre\n"
    )
    cleaned_iades = strip_page_noise(iades_page, "iades")
    assert "PROVA APLICADA" not in cleaned_iades
    assert "Área livre" not in cleaned_iades
    assert "QUESTÃO 26" in cleaned_iades

    iades_footer_page = "(E) Inserir key na árvore binária.\nCONCURSO PÚBLICO – BRB"
    assert strip_page_noise(iades_footer_page, "iades") == "(E) Inserir key na árvore binária."

    cesgranrio_page = (
        "12\n"
        "BANCO DO BRASIL\n"
        "AGENTE DE TECNOLOGIA\n"
        "GABARITO 1\n"
        "CONHECIMENTOS ESPECÍFICOS\n"
        "41\n"
        "Considere uma árvore B de ordem 4.\n"
        "RASCUNHO\n"
    )
    cleaned_cesg = strip_page_noise(cesgranrio_page, "cesgranrio")
    assert "GABARITO 1" not in cleaned_cesg
    assert "RASCUNHO" not in cleaned_cesg
    assert "41" in cleaned_cesg

    cesgranrio_footer_page = "(E) Quicksort - DESENVOLVIMENTO\nMANHÃ"
    assert strip_page_noise(cesgranrio_footer_page, "cesgranrio") == "(E) Quicksort"

    fcpc_page = (
        "Concurso UFC - Edital 01/2024\n"
        "Analista de Tecnologia da Informação / Área: Ciência de Dados\n"
        "Prova 3 - Conhecimentos Específicos\n"
        "30 questões\n"
        "10. Considere uma tabela de clientes.\n"
        "Pág. 8 de 12\n"
    )
    cleaned_fcpc = strip_page_noise(fcpc_page, "fcpc")
    assert "Pág. 8 de 12" not in cleaned_fcpc
    assert "30 questões" not in cleaned_fcpc
    assert "10. Considere uma tabela de clientes." in cleaned_fcpc


def test_split_and_extract_synthetic_pdfs_5_and_4_options(tmp_path: Path) -> None:
    fgv_pdf = _make_pdf(tmp_path, "fgv-sample.pdf", FGV_PAGES)
    fgv_cands = extract_questions_from_pdf(fgv_pdf, "fgv")
    assert len(fgv_cands) == 1
    q1 = fgv_cands[0]
    assert q1.number == 1
    assert len(q1.options) == 5
    assert q1.round_trip_ok is True
    assert q1.quarantine_reason is None
    assert "15, 25, 35, 45 e 55" in q1.stem

    fcpc_pages = [
        "Prezado(a) Candidato(a), leia atentamente as instruções.",
        (
            "Concurso UFC\n"
            "Prova 3 - Conhecimentos Específicos\n"
            "10. Considere uma tabela de clientes com consulta por intervalo idade >= 25 AND idade < 30. Qual estrutura de índice é mais adequada?\n"
            "A) Índice Hash.\n"
            "B) Índice Bitmap.\n"
            "C) Árvore B+.\n"
            "D) Lista Invertida.\n"
            "Pág. 8 de 12\n"
        ),
    ]
    fcpc_pdf = _make_pdf(tmp_path, "fcpc-sample.pdf", fcpc_pages)
    fcpc_cands = extract_questions_from_pdf(fcpc_pdf, "fcpc")
    assert len(fcpc_cands) == 1
    qf = fcpc_cands[0]
    assert qf.number == 10
    assert qf.gabarito_number == 30
    assert len(qf.options) == 4
    assert qf.options[2] == "Árvore B+."
    assert qf.round_trip_ok is True
    assert qf.quarantine_reason is None


def test_quarantine_routing_visual_and_malformed() -> None:
    pages = [
        "Informações Gerais\nCaderno de Provas",
        (
            "1\n"
            "Observe a figura a seguir que representa uma árvore AVL após inserção.\n"
            "(A) Rotação simples à direita.\n"
            "(B) Rotação simples à esquerda.\n"
            "(C) Rotação dupla à direita.\n"
            "(D) Rotação dupla à esquerda.\n"
            "(E) Sem rotação.\n"
            "2\n"
            "Considere uma árvore rubro-negra com apenas três alternativas extraídas.\n"
            "(A) Altura negra constante.\n"
            "(B) Raiz sempre preta.\n"
            "(C) Folhas nulas pretas.\n"
        ),
    ]
    cands = split_questions_from_pages(pages, "fgv")
    assert len(cands) == 2
    assert cands[0].quarantine_reason == "needs_visual_asset"
    assert cands[1].quarantine_reason == "option_count_3_expected_5"
    assert verify_round_trip(cands[0].stem, cands[0].options, "corrupted span") is False


def test_parse_gabarito_and_annulments_across_bancas(tmp_path: Path) -> None:
    # FGV gabarito with '*' annulment
    fgv_gab = [
        (
            "TRIBUNAL REGIONAL FEDERAL\n"
            "GABARITOS DEFINITIVOS\n"
            "Técnico Judiciário - Desenvolvimento de Sistemas de Informação - TIPO 1\n"
            "1\n2\n3\n4\n5\n"
            "A\n*\nC\nD\nE\n"
            "(*) questão anulada\n"
        )
    ]
    fgv_pdf = _make_pdf(tmp_path, "fgv-gab.pdf", fgv_gab)
    fgv_secs = parse_gabarito_pdf(fgv_pdf, "fgv")
    matched_fgv = match_gabarito_section(
        fgv_secs,
        "fgv",
        "Técnico Judiciário - Desenvolvimento de Sistemas de Informação",
        "tipo-1",
    )
    assert matched_fgv is not None
    assert matched_fgv[1] == "A"
    assert matched_fgv[2] == ANNULLED
    assert matched_fgv[4] == "D"

    # IADES gabarito with '#' annulment across Tipo A and Tipo B
    iades_gab = [
        (
            "102 – Analista de Tecnologia da Informação\n"
            "Prova Tipo “A”\n"
            "1\n2\n3\n"
            "C\n#\nA\n"
            "Prova Tipo “B”\n"
            "1\n2\n3\n"
            "E\nB\n#\n"
        )
    ]
    iades_secs = parse_gabarito_text(iades_gab, "iades")
    sec_a = match_gabarito_section(iades_secs, "iades", "Analista de Tecnologia da Informação", "tipo-a")
    sec_b = match_gabarito_section(iades_secs, "iades", "Analista de Tecnologia da Informação", "tipo-b")
    assert sec_a == {1: "C", 2: ANNULLED, 3: "A"}
    assert sec_b == {1: "E", 2: "B", 3: ANNULLED}

    # Cesgranrio gabarito with 'Anulada'
    cesg_gab = [
        (
            "GABARITO 1\n"
            "1 - A\n"
            "2 - Anulada\n"
            "3 - E\n"
        )
    ]
    cesg_secs = parse_gabarito_text(cesg_gab, "cesgranrio")
    sec_c = match_gabarito_section(cesg_secs, "cesgranrio", "Agente de Tecnologia", "gabarito-1")
    assert sec_c == {1: "A", 2: ANNULLED, 3: "E"}

    # FCPC gabarito with 'N' and 'NULA'
    fcpc_gab = [
        (
            "GABARITO OFICIAL\n"
            "Analista de Tecnologia da Informação / Área: Ciência de Dados\n"
            "PROVA 1 - LÍNGUA PORTUGUESA\n"
            "01 02\n"
            "A N\n"
            "PROVA 2 - LEGISLAÇÃO\n"
            "01 02\n"
            "B NULA\n"
            "Fortaleza, 28 de janeiro de 2025.\n"
        )
    ]
    fcpc_secs = parse_gabarito_text(fcpc_gab, "fcpc")
    sec_f = match_gabarito_section(
        fcpc_secs,
        "fcpc",
        "Analista de Tecnologia da Informação / Área: Ciência de Dados",
        "unico",
    )
    assert sec_f == {1: "A", 2: ANNULLED, 3: "B", 4: ANNULLED}


def test_classifier_positives_and_negatives() -> None:
    tags_path = Path(__file__).resolve().parents[1] / "docs" / "tags.md"
    registered_tags = load_registered_tags(tags_path)

    # Probe A: Hash table with chaining
    tags_a, rules_a = classify_question(
        "Em uma tabela hash com encadeamento externo, inserem-se as chaves 15, 25, 35, 45 e 55.",
        ["(A) lista encadeada", "(B) colisão", "(C) bucket", "(D) hash", "(E) vetor"],
    )
    assert "tabelas-hash" in tags_a
    assert "hash-encadeamento" in tags_a
    assert "hash_chaining" in rules_a
    assert set(tags_a).issubset(registered_tags)

    # Probe B: IADES hash table
    tags_b, _ = classify_question(
        "Uma estrutura de dados que utiliza uma tabela de hash para armazenamento de informação.",
        ["Acesso O(1)", "Árvore", "Pilha", "Fila", "Grafo"],
    )
    assert "tabelas-hash" in tags_b
    assert set(tags_b).issubset(registered_tags)

    # Probe C: B-tree balance
    tags_c, _ = classify_question(
        "Uma árvore B se mantém balanceada com o decorrer do tempo através de divisões de nós.",
        ["Ordem da árvore B", "Folhas no mesmo nível", "Raiz", "Chaves", "Ponteiros"],
    )
    assert "arvore-b" in tags_c
    assert set(tags_c).issubset(registered_tags)

    # Probe D: Database range query index with B+ tree
    tags_d, _ = classify_question(
        "Considere uma tabela de clientes com cláusula WHERE idade >= 25 AND idade < 30. Qual estrutura de índice é mais eficiente para consultas por intervalo?",
        ["Índice Hash", "Índice Bitmap", "Árvore B+", "Lista Invertida"],
    )
    assert "indices-banco-de-dados" in tags_d
    assert "arvore-b-mais" in tags_d
    assert set(tags_d).issubset(registered_tags)

    # Negative 1: Portuguese / General administration text mentioning "índice" or "ordem"
    tags_neg1, rules_neg1 = classify_question(
        "O índice de inflação oficial subiu na última semana conforme a ordem econômica vigente no país.",
        ["Aumento de preços", "Redução da taxa", "Estabilidade", "Deflação", "Câmbio"],
    )
    assert tags_neg1 == []
    assert rules_neg1 == []

    # Negative 2: Cryptography SHA-256 / assinatura digital without data-structure hash table context
    tags_neg2, rules_neg2 = classify_question(
        "No contexto de assinatura digital e ICP-Brasil, a função de hash criptográfico SHA-256 garante integridade.",
        ["Chave privada", "Certificado digital", "MD5", "Criptografia assimétrica", "Carimbo do tempo"],
    )
    assert tags_neg2 == []
    assert rules_neg2 == []


def test_deduplicate_across_cadernos_and_roles() -> None:
    rec1 = {
        "id": "iades-2024-brb-analista-ti-tipo-a-026",
        "type": "mc",
        "exam": "iades",
        "year": 2024,
        "number": 26,
        "stem": "Uma estrutura de dados que utiliza uma tabela de hash para armazenamento de informação.",
        "options": ["Opção 1", "Opção 2", "Opção 3", "Opção 4", "Opção 5"],
        "answer": "C",
        "source": "IADES — BRB 2024",
        "tags": ["fundamentos-da-computacao", "algoritmos-e-estrutura-de-dados", "tabelas-hash"],
        "status": "active",
        "provenance": {
            "banca": "iades",
            "organ": "brb",
            "role": "Analista de Tecnologia da Informação",
            "year": 2024,
            "caderno": "tipo-a",
            "gabarito_kind": "definitivo",
            "round_trip_verified": True,
            "sources": [{"kind": "prova", "url": "https://www.iades.com.br/a.pdf", "sha256": "a" * 64}],
        },
    }
    rec2 = {
        **rec1,
        "id": "iades-2024-brb-analista-ti-tipo-b-053",
        "number": 53,
        "options": ["Opção 2", "Opção 1", "Opção 3", "Opção 5", "Opção 4"],
        "answer": "D",
        "provenance": {
            **rec1["provenance"],
            "caderno": "tipo-b",
            "sources": [{"kind": "prova", "url": "https://www.iades.com.br/b.pdf", "sha256": "b" * 64}],
        },
    }
    assert question_fingerprint(rec1["stem"], rec1["options"]) == question_fingerprint(rec2["stem"], rec2["options"])
    deduped = deduplicate_records([rec2, rec1])
    assert len(deduped) == 1
    canon = deduped[0]
    assert canon["id"] == "iades-2024-brb-analista-ti-tipo-a-026"
    assert canon["provenance"]["cadernos"] == ["tipo-a", "tipo-b"]
    assert len(canon["provenance"]["occurrences"]) == 2
    assert len(canon["provenance"]["sources"]) == 2


def test_validator_accepts_active_and_suspended_concurso_records(tmp_path: Path) -> None:
    tags_path = Path(__file__).resolve().parents[1] / "docs" / "tags.md"
    registered_tags = load_registered_tags(tags_path)

    active_q = {
        "id": "fgv-2024-trf1-tecnico-dsi-tipo-1-044",
        "type": "mc",
        "exam": "fgv",
        "year": 2024,
        "number": 44,
        "stem": "Considere uma tabela hash com encadeamento externo para as chaves 15, 25, 35, 45 e 55:",
        "options": [
            "Ocorre overflow imediato na primeira inserção.",
            "As chaves são distribuídas uniformemente em cinco buckets.",
            "A busca passa a ter complexidade logarítmica garantida.",
            "Todas as chaves colidem no mesmo índice formando uma lista encadeada.",
            "Nenhuma colisão ocorre durante o processo.",
        ],
        "answer": "D",
        "source": "FGV — TRF1 2024 (Técnico Judiciário - Desenvolvimento de Sistemas de Informação, tipo-1, Q44)",
        "tags": [
            "fundamentos-da-computacao",
            "algoritmos-e-estrutura-de-dados",
            "tabelas-hash",
            "hash-encadeamento",
        ],
        "status": "active",
        "provenance": {
            "banca": "fgv",
            "organ": "trf1",
            "role": "Técnico Judiciário - Desenvolvimento de Sistemas de Informação",
            "roles": ["Técnico Judiciário - Desenvolvimento de Sistemas de Informação"],
            "year": 2024,
            "caderno": "tipo-1",
            "cadernos": ["tipo-1"],
            "gabarito_kind": "definitivo",
            "round_trip_verified": True,
            "prova_url": "https://conhecimento.fgv.br/sites/default/files/concursos/50.pdf",
            "prova_sha256": "a" * 64,
            "gabarito_url": "https://conhecimento.fgv.br/sites/default/files/concursos/trf1_gab_def.pdf",
            "gabarito_sha256": "b" * 64,
            "sources": [
                {
                    "kind": "prova",
                    "url": "https://conhecimento.fgv.br/sites/default/files/concursos/50.pdf",
                    "sha256": "a" * 64,
                },
                {
                    "kind": "definitivo",
                    "url": "https://conhecimento.fgv.br/sites/default/files/concursos/trf1_gab_def.pdf",
                    "sha256": "b" * 64,
                },
            ],
        },
    }
    res_active = validate_question(active_q, tmp_path / f"{active_q['id']}.json", registered_tags)
    assert res_active.errors == []
    assert res_active.warnings == []

    suspended_q = {
        **active_q,
        "id": "fgv-2026-dataprev-ati-desenvolvimento-tipo-1-041",
        "year": 2026,
        "number": 41,
        "status": "suspended",
        "status_reason": "preliminary_answer_key",
        "provenance": {
            **active_q["provenance"],
            "organ": "dataprev",
            "year": 2026,
            "gabarito_kind": "preliminar",
        },
    }
    res_susp = validate_question(suspended_q, tmp_path / f"{suspended_q['id']}.json", registered_tags)
    assert res_susp.errors == []
    assert res_susp.warnings == []


def test_cebraspe_two_column_split_commands_and_noise_stripping(tmp_path: Path) -> None:
    pdf_path = tmp_path / "cebraspe-two-col.pdf"
    doc = pymupdf.open()

    # Page 1: full-width header + page-1 instruction bullets + two columns
    p1 = doc.new_page(width=595, height=842)
    p1.insert_textbox(
        pymupdf.Rect(28, 20, 567, 42),
        "CEBRASPE – PF – Edital: 2025",
        fontsize=9,
        fontname="helv",
    )
    p1.insert_textbox(
        pymupdf.Rect(28, 48, 567, 110),
        (
            "•\n"
            "Cada um dos itens das provas objetivas está vinculado ao comando que imediatamente o antecede.\n"
            "•\n"
            "Eventuais espaços livres — identificados ou não pela expressão “Espaço livre” — poderão ser utilizados para rascunho."
        ),
        fontsize=8,
        fontname="helv",
    )
    p1.insert_textbox(
        pymupdf.Rect(180, 125, 420, 145),
        "-- CONHECIMENTOS ESPECÍFICOS –",
        fontsize=9,
        fontname="helv",
    )
    # Left column: command 1 + items 51 and 52 + Espaço livre + aggregator watermark
    p1.insert_textbox(
        pymupdf.Rect(28, 160, 290, 210),
        "Julgue os itens a seguir, a respeito de organização de computadores e sistemas operacionais.",
        fontsize=9,
        fontname="helv",
    )
    p1.insert_textbox(
        pymupdf.Rect(28, 220, 290, 290),
        "51 Na paravirtualização, o sistema operacional convidado é modificado para chamar diretamente o hipervisor.",
        fontsize=9,
        fontname="helv",
    )
    p1.insert_textbox(
        pymupdf.Rect(28, 300, 290, 360),
        "52 A memória flash é volátil e perde todo o conteúdo armazenado quando a alimentação elétrica é interrompida.",
        fontsize=9,
        fontname="helv",
    )
    p1.insert_textbox(
        pymupdf.Rect(28, 400, 290, 425),
        "Espaço livre",
        fontsize=9,
        fontname="helv",
    )
    p1.insert_textbox(
        pymupdf.Rect(180, 810, 400, 832),
        "www.pciconcursos.com.br",
        fontsize=8,
        fontname="helv",
    )
    # Right column: embedded pseudocode with line numbers 1..5 + command 2 + items 53 and 54
    p1.insert_textbox(
        pymupdf.Rect(305, 160, 567, 250),
        (
            "1 inteiro soma(inteiro n)\n"
            "2 inteiro total <- 0;\n"
            "3 para i de 1 até n faça\n"
            "4 total <- total + i;\n"
            "5 retorne total;"
        ),
        fontsize=9,
        fontname="helv",
    )
    p1.insert_textbox(
        pymupdf.Rect(305, 260, 567, 305),
        "Tendo como referência o algoritmo precedente, julgue os próximos itens.",
        fontsize=9,
        fontname="helv",
    )
    p1.insert_textbox(
        pymupdf.Rect(305, 315, 567, 380),
        "53 O algoritmo apresentado tem complexidade assintótica linear O(n) no tamanho da entrada.",
        fontsize=9,
        fontname="helv",
    )
    p1.insert_textbox(
        pymupdf.Rect(305, 390, 567, 460),
        "54 Conforme a figura a seguir, o fluxo de execução do laço executa exatamente n iterações válidas.",
        fontsize=9,
        fontname="helv",
    )

    # Page 2: PROVA DISCURSIVA (must be skipped)
    p2 = doc.new_page(width=595, height=842)
    p2.insert_textbox(
        pymupdf.Rect(28, 20, 567, 42),
        "||408_DGP_PF_DISC004_01||\nCESPE | CEBRASPE – DGP/PF – Aplicação: 2025",
        fontsize=9,
        fontname="helv",
    )
    p2.insert_textbox(
        pymupdf.Rect(200, 60, 400, 85),
        "PROVA DISCURSIVA",
        fontsize=10,
        fontname="helv",
    )
    p2.insert_textbox(
        pymupdf.Rect(28, 100, 567, 220),
        "Redija um texto dissertativo acerca de computação forense.",
        fontsize=9,
        fontname="helv",
    )

    # Page 3: standalone RASCUNHO (must be skipped)
    p3 = doc.new_page(width=595, height=842)
    p3.insert_textbox(
        pymupdf.Rect(480, 45, 567, 70),
        "RASCUNHO",
        fontsize=10,
        fontname="helv",
    )
    p3.insert_textbox(
        pymupdf.Rect(28, 80, 80, 200),
        "1\n2\n3\n4\n5",
        fontsize=9,
        fontname="helv",
    )

    doc.save(str(pdf_path))
    doc.close()

    cands = extract_questions_from_pdf(pdf_path, "cebraspe")
    assert [c.number for c in cands] == [51, 52, 53, 54]

    for c in cands:
        assert c.banca == "cebraspe"
        assert c.question_type == "ce"
        assert c.options == []
        assert c.gabarito_number == c.number
        assert "CEBRASPE" not in c.stem
        assert "pciconcursos" not in c.stem
        assert "Espaço livre" not in c.stem
        assert "PROVA DISCURSIVA" not in c.stem
        assert "RASCUNHO" not in c.stem
        assert "Cada um dos itens" not in c.command

    # Command pairing: 51-52 share command 1; 53-54 share pseudocode + command 2
    assert "organização de computadores" in cands[0].command
    assert cands[0].command == cands[1].command
    assert "1 inteiro soma(inteiro n)" in cands[2].command
    assert "algoritmo precedente" in cands[2].command
    assert cands[2].command == cands[3].command

    # Round-trip & quarantine gates
    for c in cands[:3]:
        assert c.round_trip_ok is True
        assert c.quarantine_reason is None
        assert verify_round_trip(c.stem, [], c.raw_span, question_type="ce") is True

    assert cands[3].quarantine_reason == "needs_visual_asset"
    assert verify_round_trip(cands[0].stem, [], "corrupted span", question_type="ce") is False

    # Plain single-newline synthetic page without blank lines
    plain_pages = [
        (
            "CEBRASPE – PF – Edital: 2025\n"
            "Julgue os itens a seguir, a respeito de redes de computadores.\n"
            "1 O protocolo TCP provê entrega confiável e orientada a conexão.\n"
            "Julgue os próximos itens, acerca de banco de dados relacionais.\n"
            "2 Uma chave primária não admite valores nulos em uma relação.\n"
        )
    ]
    plain_cands = split_questions_from_pages(plain_pages, "cebraspe")
    assert [c.number for c in plain_cands] == [1, 2]
    assert "redes de computadores" in plain_cands[0].command
    assert "banco de dados relacionais" in plain_cands[1].command


def test_cebraspe_gabarito_parsing_with_annulments_and_zero_padding(tmp_path: Path) -> None:
    # Vertical PyMuPDF-style layout with 0 padding and X annulment
    vertical_pages = [
        (
            "POLÍCIA FEDERAL\n"
            "EDITAL Nº 1 – PF – POLICIAL, DE 20 DE MAIO DE 2025\n"
            "Aplicação: 27/07/2025\n"
            "51\n52\n53\n54\n55\n56\n57\n58\n59\n60\n"
            "0\n0\n0\n0\n"
            "C\nE\nC\nX\nE\nC\nE\nX\nC\nE\n"
            "0\n0\n0\n0\n"
            "Item\nGabarito\n"
            "GABARITOS OFICIAIS DEFINITIVOS\n"
            "Obs.: ( X ) item anulado.\n"
            "Cargo 4: PERITO CRIMINAL FEDERAL – ÁREA 3: INFORMÁTICA FORENSE\n"
        )
    ]
    vert_secs = parse_gabarito_text(vertical_pages, "cebraspe")
    assert len(vert_secs) == 1
    matched_vert = match_gabarito_section(
        vert_secs,
        "cebraspe",
        "Perito Criminal Federal - Área 3",
        "cargo-4",
    )
    assert matched_vert is not None
    assert len(matched_vert) == 10
    assert 0 not in matched_vert
    assert matched_vert[51] == "C"
    assert matched_vert[52] == "E"
    assert matched_vert[54] == ANNULLED
    assert matched_vert[58] == ANNULLED
    assert matched_vert[60] == "E"

    # Also verify via parse_gabarito_pdf on a synthetic PDF
    gab_pdf = _make_pdf(tmp_path, "cebraspe-gab-vertical.pdf", vertical_pages)
    pdf_secs = parse_gabarito_pdf(gab_pdf, "cebraspe")
    matched_pdf = match_gabarito_section(
        pdf_secs,
        "cebraspe",
        "Perito Criminal Federal - Área 3",
        "cargo-4",
    )
    assert matched_pdf == matched_vert

    # Horizontal Item / Gabarito layout with two sections and 0 padding
    horizontal_pages = [
        (
            "GABARITOS OFICIAIS DEFINITIVOS\n"
            "Cargo 1: DELEGADO DE POLÍCIA FEDERAL\n"
            "Item 1 2 3 0 0\n"
            "Gabarito E C X 0 0\n"
            "Cargo 4: PERITO CRIMINAL FEDERAL – ÁREA 3\n"
            "Item 51 52 53 54 0\n"
            "Gabarito C X E * 0\n"
            "Obs.: ( X ) item anulado.\n"
        )
    ]
    horiz_secs = parse_gabarito_text(horizontal_pages, "cebraspe")
    assert len(horiz_secs) == 2
    matched_c4 = match_gabarito_section(
        horiz_secs,
        "cebraspe",
        "Perito Criminal Federal - Área 3",
        "cargo-4",
    )
    assert matched_c4 == {51: "C", 52: ANNULLED, 53: "E", 54: ANNULLED}
    matched_c1 = match_gabarito_section(
        horiz_secs,
        "cebraspe",
        "Delegado de Polícia Federal",
        "cargo-1",
    )
    assert matched_c1 == {1: "E", 2: "C", 3: ANNULLED}


def test_cebraspe_code_output_item_before_backref_command_and_wrapped_cmd() -> None:
    pages = [
        (
            "Com relação à programação Python e R, julgue os itens que\n"
            "\n"
            "se seguem.\n"
            "\n"
            "44 Considere os seguintes comandos na programação em Python.\n"
            "\n"
            'a = " Hello, World! "\n'
            "print(a.strip())\n"
            "\n"
            "Esses comandos, quando executados, apresentarão o resultado\n"
            "\n"
            "a seguir.\n"
            "\n"
            "a[0]=Hello,\n"
            "a[1]=World!\n"
            "\n"
            "Os indivíduos S1, S2, S3 e S4, suspeitos da prática de um ilícito penal, foram interrogados isoladamente.\n"
            "\n"
            "A partir dessa situação, julgue os itens a seguir.\n"
            "\n"
            "45 Se S4 disser que S1, S2 e S3 mentiram, então apenas ele e S2 mentiram.\n"
            "\n"
            "Acerca de segurança da informação, bancos de dados e\n"
            "\n"
            "aprendizado de máquina, julgue os próximos itens.\n"
            "\n"
            "46 O controle de acesso baseado em papéis atribui permissões a perfis funcionais.\n"
        )
    ]

    cands = split_questions_from_pages(pages, "cebraspe")
    assert [c.number for c in cands] == [44, 45, 46]

    c44, c45, c46 = cands
    assert c44.command == "Com relação à programação Python e R, julgue os itens que se seguem."
    assert 'a = " Hello, World! " print(a.strip())' in c44.stem
    assert "apresentarão o resultado a seguir. a[0]=Hello, a[1]=World!" in c44.stem
    assert c44.round_trip_ok is True
    assert c44.quarantine_reason is None

    assert c45.command == (
        "Os indivíduos S1, S2, S3 e S4, suspeitos da prática de um ilícito penal, foram interrogados isoladamente.\n\n"
        "A partir dessa situação, julgue os itens a seguir."
    )
    assert "Hello, World" not in c45.command
    assert "a[0]=Hello" not in c45.command
    assert c45.round_trip_ok is True

    assert c46.command == (
        "Acerca de segurança da informação, bancos de dados e aprendizado de máquina, julgue os próximos itens."
    )
    assert "\n\n" not in c46.command
    assert c46.round_trip_ok is True




