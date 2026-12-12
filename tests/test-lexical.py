"""Keyless keyword search: ranking, filters, corrections, and CLI fallback."""
import json

import pytest

from question_search import cli, config, errors, lexical


def _bank(tmp_path):
    questions = tmp_path / "questions"
    questions.mkdir()
    rows = [
        ("q1", "poscomp", 2012, "Uma árvore AVL mantém o balanceamento após rotações.", ["trees"], "active"),
        ("q2", "poscomp", 2013, "O protocolo TCP controla congestionamento de redes.", ["networks"], "active"),
        ("q3", "enade", 2014, "Árvores binárias de busca e percurso em pós-ordem.", ["trees"], "active"),
        ("q4", "poscomp", 2015, "Árvore AVL suspensa por defeito.", ["trees"], "suspended"),
    ]
    for qid, exam, year, text, tags, status in rows:
        (questions / f"{qid}.json").write_text(
            json.dumps({"id": qid, "exam": exam, "year": year, "number": 1, "type": "discursive",
                        "stem": text, "tags": tags, "status": status}),
            encoding="utf-8",
        )
    return tmp_path


def test_accents_plurals_and_stems_match(tmp_path):
    root = _bank(tmp_path)
    ids = [r["id"] for r in lexical.search("arvores avl rotacao", root=root)]
    assert ids[0] == "q1" and "q2" not in ids
    assert all(r["engine"] == "lexical" for r in lexical.search("arvore", root=root))


def test_filters_status_exam_years_tags(tmp_path):
    root = _bank(tmp_path)
    assert "q4" not in [r["id"] for r in lexical.search("avl", root=root)]
    assert {r["id"] for r in lexical.search("avl", status="all", root=root)} == {"q1", "q4"}
    assert [r["id"] for r in lexical.search("arvore", exam="enade", root=root)] == ["q3"]
    assert [r["id"] for r in lexical.search("arvore", year_range=(2013, 2014), root=root)] == ["q3"]
    assert {r["id"] for r in lexical.search("arvore", tags=["trees"], root=root)} == {"q1", "q3"}


def test_tag_filter_lists_candidates_even_without_a_text_match(tmp_path):
    root = _bank(tmp_path)
    assert [r["id"] for r in lexical.search("zzz", tags=["networks"], root=root)] == ["q2"]
    assert lexical.search("zzz", root=root) == []


def test_corrections_overlay_changes_results(tmp_path):
    root = _bank(tmp_path)
    (root / "corrections").mkdir()
    (root / "corrections" / "log.jsonl").write_text(
        json.dumps({"question_id": "q2", "field": "stem", "new_value": "Agora fala de árvore AVL."}) + "\n",
        encoding="utf-8",
    )
    assert "q2" in [r["id"] for r in lexical.search("avl", root=root)]


@pytest.fixture
def keyless_cli(tmp_path, monkeypatch):
    root = _bank(tmp_path)
    monkeypatch.setattr(config, "BANK_ROOT", root)
    monkeypatch.setattr(config, "QUESTIONS_DIR", root / "questions")
    monkeypatch.setattr(config, "OPENROUTER_API_KEY", "")
    return root


def test_cli_query_falls_back_without_a_key(keyless_cli, capsys):
    assert cli.main(["query", "arvore avl", "--json"]) == errors.EXIT_OK
    results = json.loads(capsys.readouterr().out)
    assert results[0]["id"] == "q1" and results[0]["engine"] == "lexical"


def test_cli_semantic_mode_still_requires_a_key(keyless_cli):
    assert cli.main(["query", "avl", "--mode", "semantic"]) == errors.EXIT_CONFIG_ERROR


def test_cli_auto_falls_back_when_the_vector_store_is_down(keyless_cli, monkeypatch, capsys):
    monkeypatch.setattr(config, "OPENROUTER_API_KEY", "k")
    monkeypatch.setattr(cli.embed, "embed", lambda texts: [[0.0]])

    def down(**kwargs):
        raise errors.QdrantUnreachableError("down")

    monkeypatch.setattr(cli.store, "search_questions", down)
    assert cli.main(["query", "avl", "--json"]) == errors.EXIT_OK
    assert json.loads(capsys.readouterr().out)[0]["engine"] == "lexical"


def test_cli_index_without_a_key_is_a_clean_noop(keyless_cli, capsys):
    assert cli.main(["index", "--json"]) == errors.EXIT_OK
    assert json.loads(capsys.readouterr().out)["mode"] == "lexical"


def test_lexical_search_finds_ce_pf_questions(tmp_path):
    questions = tmp_path / "questions"
    questions.mkdir()
    records = [
        {
            "id": "pf-2018-perito-area3-051",
            "exam": "pf",
            "year": 2018,
            "number": 51,
            "type": "ce",
            "status": "active",
            "stem": [
                {"type": "text", "content": "No que se refere à computação forense, julgue o item seguinte."},
                {"type": "text", "content": "A cadeia de custódia garante a integridade da evidência digital por meio de hash criptográfico."},
            ],
            "answer": "C",
            "tags": ["seguranca-da-informacao"],
        },
        {
            "id": "pf-2018-perito-area3-052",
            "exam": "pf",
            "year": 2018,
            "number": 52,
            "type": "ce",
            "status": "active",
            "stem": [
                {"type": "text", "content": "A respeito de redes TCP/IP, julgue o próximo item."},
                {"type": "text", "content": "O protocolo UDP realiza controle de congestionamento orientado a conexão."},
            ],
            "answer": "E",
            "tags": ["redes-de-computadores"],
        },
        {
            "id": "poscomp-2018-10",
            "exam": "poscomp",
            "year": 2018,
            "number": 10,
            "type": "mc",
            "status": "active",
            "stem": "Sobre computação forense e hash criptográfico, assinale a alternativa correta.",
            "options": ["SHA-256", "MD4"],
            "answer": "A",
            "tags": ["seguranca-da-informacao"],
        },
    ]
    for record in records:
        (questions / f"{record['id']}.json").write_text(json.dumps(record), encoding="utf-8")

    # Match item text with exam="pf" filter
    item_hits = lexical.search("cadeia de custodia hash criptografico", exam="pf", root=tmp_path)
    assert [hit["id"] for hit in item_hits] == ["pf-2018-perito-area3-051"]
    hit = item_hits[0]
    assert hit["type"] == "ce"
    assert hit["exam"] == "pf"
    assert hit["engine"] == "lexical"
    assert "computação forense" in hit["preview"]
    assert "cadeia de custódia" in hit["preview"]
    assert "\n" not in hit["preview"]

    # Match command text across PF CE items
    cmd_hits = lexical.search("redes tcp ip", exam="pf", root=tmp_path)
    assert [row["id"] for row in cmd_hits] == ["pf-2018-perito-area3-052"]
    assert cmd_hits[0]["type"] == "ce"
    assert cmd_hits[0]["exam"] == "pf"

