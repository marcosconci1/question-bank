"""MCP protocol tests for the read-only question-bank server."""

import json
import sys
from pathlib import Path

import pytest
from mcp import ClientSession
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters, stdio_client

from question_bank.mcp_server import create_server


def _tool_data(result):
    assert result.is_error is not True
    assert result.structured_content is not None
    # MCP wraps a top-level list in {"result": ...}; object results are direct.
    if set(result.structured_content) == {"result"}:
        return result.structured_content["result"]
    return result.structured_content


@pytest.fixture
def fixture_bank(tmp_path):
    questions = tmp_path / "questions"
    questions.mkdir()
    active = {
        "id": "poscomp-2024-52",
        "exam": "poscomp",
        "year": 2024,
        "status": "active",
        "stem": "Deadlock detection from a transaction wait graph.",
        "options": ["Wait graph", "No wait"],
        "answer": "A",
        "tags": ["databases", "concurrency"],
    }
    suspended = {
        "id": "poscomp-2023-01",
        "exam": "poscomp",
        "year": 2023,
        "status": "suspended",
        "stem": "A suspended question.",
        "answer": "B",
        "tags": ["databases"],
    }
    for question in (active, suspended):
        (questions / f"{question['id']}.json").write_text(json.dumps(question), encoding="utf-8")
    return tmp_path, active, suspended


@pytest.mark.anyio
async def test_mcp_tools_are_exactly_the_read_only_surface(fixture_bank):
    root, _, _ = fixture_bank
    server = create_server(root, search_core=lambda **_: [], embedder=lambda _: [[1.0]])
    async with Client(server, mode="legacy") as client:
        tools = await client.list_tools()
    assert {tool.name for tool in tools.tools} == {
        "search-questions",
        "get-question",
        "list-topics",
        "get-stats",
    }


@pytest.mark.anyio
async def test_search_questions_is_ranked_filtered_and_not_shuffled(fixture_bank):
    root, active, suspended = fixture_bank
    calls = []

    def ranked_search(**kwargs):
        calls.append(kwargs)
        return [
            {"id": active["id"]},
            {"id": suspended["id"]},
        ] if kwargs["status"] == "all" else [{"id": active["id"]}]

    server = create_server(root, search_core=ranked_search, embedder=lambda _: [[1.0]])
    async with Client(server, mode="legacy") as client:
        first = _tool_data(
            await client.call_tool(
                "search-questions", {"objective": "detect deadlocks", "filters": {"status": "active"}, "limit": 1}
            )
        )
        second = _tool_data(await client.call_tool("search-questions", {"objective": "detect deadlocks", "limit": 1}))
        widened = _tool_data(
            await client.call_tool(
                "search-questions",
                {"objective": "databases", "filters": {"status": "all", "tags": ["databases"]}, "limit": 10},
            )
        )

    assert first == second
    assert len(first) == 1
    assert first[0] == {
        "id": active["id"],
        "path": "questions/poscomp-2024-52.json",
        "preview": active["stem"],
        "tags": active["tags"],
        "status": "active",
        "year": 2024,
        "exam": "poscomp",
    }
    assert [item["id"] for item in widened] == [active["id"], suspended["id"]]
    assert calls[0]["status"] == "active"
    assert calls[-1]["tags"] == ["databases"]


@pytest.mark.anyio
async def test_search_questions_falls_back_to_keyless_lexical_search(fixture_bank, monkeypatch):
    root, active, _ = fixture_bank
    monkeypatch.setattr("question_bank.mcp_server.config.OPENROUTER_API_KEY", "")
    server = create_server(root)
    async with Client(server, mode="legacy") as client:
        hits = _tool_data(
            await client.call_tool("search-questions", {"objective": "deadlock wait graph", "limit": 5})
        )
    assert [item["id"] for item in hits] == [active["id"]]


@pytest.mark.anyio
async def test_get_question_defaults_to_answer_safe_practice_view_and_supports_solution(fixture_bank):
    root, active, _ = fixture_bank
    server = create_server(root, search_core=lambda **_: [], embedder=lambda _: [[1.0]])
    async with Client(server, mode="legacy") as client:
        practice = _tool_data(await client.call_tool("get-question", {"id": active["id"]}))
        solution = _tool_data(
            await client.call_tool("get-question", {"id": active["id"], "view": "solution"})
        )
        invalid = await client.call_tool("get-question", {"id": active["id"], "view": "raw"})

    assert "answer" not in practice
    assert "rubric" not in practice
    assert practice["id"] == active["id"]
    assert practice["stem"] == active["stem"]
    assert solution == active
    assert solution["answer"] == "A"
    assert invalid.is_error is True


@pytest.mark.anyio
async def test_list_topics_counts_active_questions_by_year_with_corrections_and_filters(tmp_path):
    (tmp_path / "questions").mkdir()
    (tmp_path / "docs").mkdir()
    (tmp_path / "corrections").mkdir()
    (tmp_path / "docs" / "tags.md").write_text(
        "# Tags\n\n## Registry (seeded)\n\n"
        "databases | Databases | area\n"
        "concurrency | Concurrency Control | topic\n"
        "empty-tag | Unused Topic | subtopic\n",
        encoding="utf-8",
    )
    questions = (
        {"id": "q1", "status": "active", "year": 2022, "tags": ["databases", "concurrency"]},
        {"id": "q2", "status": "active", "year": 2024, "tags": ["databases"]},
        {"id": "q3", "status": "active", "year": 2024, "tags": ["databases"]},
        {"id": "q4", "status": "suspended", "year": 2023, "tags": ["databases"]},
    )
    for q in questions:
        (tmp_path / "questions" / f"{q['id']}.json").write_text(json.dumps(q), encoding="utf-8")
    # Suspend q3 via corrections overlay so active count drops to 2 (one in 2022, one in 2024).
    (tmp_path / "corrections" / "log.jsonl").write_text(
        json.dumps({"question_id": "q3", "field": "status", "new_value": "suspended"}) + "\n",
        encoding="utf-8",
    )

    server = create_server(tmp_path)
    async with Client(server, mode="legacy") as client:
        all_topics = _tool_data(await client.call_tool("list-topics", {}))
        filtered = _tool_data(await client.call_tool("list-topics", {"query": "conc", "level": "topic"}))
        limited = _tool_data(await client.call_tool("list-topics", {"limit": 1}))
        bad_level = await client.call_tool("list-topics", {"level": "bogus"})

    assert all_topics["total"] == 3
    assert all_topics["topics"] == [
        {
            "slug": "databases",
            "name": "Databases",
            "level": "area",
            "active_questions": 2,
            "by_year": {"2022": 1, "2024": 1},
        },
        {
            "slug": "concurrency",
            "name": "Concurrency Control",
            "level": "topic",
            "active_questions": 1,
            "by_year": {"2022": 1},
        },
        {
            "slug": "empty-tag",
            "name": "Unused Topic",
            "level": "subtopic",
            "active_questions": 0,
            "by_year": {},
        },
    ]
    assert filtered["total"] == 1
    assert [t["slug"] for t in filtered["topics"]] == ["concurrency"]
    assert limited["total"] == 3
    assert len(limited["topics"]) == 1
    assert bad_level.is_error is True


@pytest.mark.anyio
async def test_get_stats_explains_an_absent_or_empty_log(fixture_bank, monkeypatch):
    monkeypatch.delenv("QUESTION_BANK_USER", raising=False)
    root, _, _ = fixture_bank
    server = create_server(root, search_core=lambda **_: [], embedder=lambda _: [[1.0]])
    async with Client(server, mode="legacy") as client:
        stats = _tool_data(await client.call_tool("get-stats"))
    assert stats["overall"] == {"total": 0, "correct": 0, "incorrect": 0, "accuracy": 0.0}
    assert stats["per_tag"] == []
    assert stats["note"] == "No answers log exists yet."

    answers_file = root / "data" / "users" / "default" / "answers.jsonl"
    answers_file.parent.mkdir(parents=True)
    answers_file.write_text("\n", encoding="utf-8")
    async with Client(server, mode="legacy") as client:
        empty_stats = _tool_data(await client.call_tool("get-stats"))
    assert empty_stats["overall"]["total"] == 0
    assert empty_stats["note"] == "The answers log is empty."


@pytest.mark.anyio
async def test_get_stats_aggregates_tags_exams_and_weeks(fixture_bank, monkeypatch):
    monkeypatch.delenv("QUESTION_BANK_USER", raising=False)
    root, _, _ = fixture_bank
    answers_file = root / "data" / "users" / "default" / "answers.jsonl"
    answers_file.parent.mkdir(parents=True)
    answers_file.write_text(
        "\n".join(
            json.dumps(row)
            for row in [
                {"id": "q1", "given_answer": "A", "is_correct": True, "tags": ["databases", "concurrency"], "exam": "poscomp", "year": 2024, "session_id": "s1", "timestamp": "2024-01-02T10:00:00Z"},
                {"id": "q2", "given_answer": "B", "is_correct": False, "tags": ["databases"], "exam": "poscomp", "year": 2024, "session_id": "s1", "timestamp": "2024-01-03T10:00:00Z"},
                {"id": "q3", "given_answer": "A", "is_correct": False, "tags": ["networks"], "exam": "enade", "year": 2024, "session_id": "s2", "timestamp": "2024-01-10T10:00:00Z"},
            ]
        ) + "\n",
        encoding="utf-8",
    )
    server = create_server(root, search_core=lambda **_: [], embedder=lambda _: [[1.0]])
    async with Client(server, mode="legacy") as client:
        stats = _tool_data(await client.call_tool("get-stats"))

    assert stats["overall"] == {"total": 3, "correct": 1, "incorrect": 2, "accuracy": 0.3333}
    assert stats["per_tag"] == [
        {"tag": "concurrency", "total": 1, "correct": 1, "incorrect": 0, "accuracy": 1.0},
        {"tag": "databases", "total": 2, "correct": 1, "incorrect": 1, "accuracy": 0.5},
        {"tag": "networks", "total": 1, "correct": 0, "incorrect": 1, "accuracy": 0.0},
    ]
    assert [entry["tag"] for entry in stats["error_ranking"]] == ["networks", "databases", "concurrency"]
    assert stats["per_exam"] == [
        {"exam": "enade", "total": 1, "correct": 0, "incorrect": 1, "accuracy": 0.0},
        {"exam": "poscomp", "total": 2, "correct": 1, "incorrect": 1, "accuracy": 0.5},
    ]
    assert stats["weekly_trend"] == [
        {"week": "2024-W01", "total": 2, "correct": 1, "incorrect": 1, "accuracy": 0.5},
        {"week": "2024-W02", "total": 1, "correct": 0, "incorrect": 1, "accuracy": 0.0},
    ]


@pytest.fixture
def stdio_demo_bank(tmp_path):
    questions = tmp_path / "questions"
    questions.mkdir()
    question = {
        "id": "demo-2025-01",
        "exam": "demo",
        "year": 2025,
        "status": "active",
        "stem": "Which structure stores key-value pairs?",
        "options": ["Hash table", "Stack"],
        "answer": "A",
        "rubric": "Select the hash table.",
        "tags": ["data-structures"],
    }
    (questions / f"{question['id']}.json").write_text(json.dumps(question), encoding="utf-8")
    return tmp_path, question


def _stdio_server(root):
    executable = Path(sys.executable).with_name("question-bank-mcp")
    assert executable.is_file(), "question-bank-mcp must be installed in the test environment"
    return StdioServerParameters(
        command=str(executable),
        env={"QUESTION_BANK_ROOT": str(root), "QUESTION_BANK_USER": "demo"},
    )


@pytest.mark.anyio
async def test_stdio_discovery_marks_all_tools_read_only(stdio_demo_bank):
    root, _ = stdio_demo_bank
    async with stdio_client(_stdio_server(root)) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            tools = (await session.list_tools()).tools

    assert {
        tool.name: tool.annotations.read_only_hint if tool.annotations else None
        for tool in tools
    } == {
        "search-questions": True,
        "get-question": True,
        "list-topics": True,
        "get-stats": True,
    }


@pytest.mark.anyio
async def test_stdio_question_uses_practice_view_by_default(stdio_demo_bank):
    root, question = stdio_demo_bank
    async with stdio_client(_stdio_server(root)) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            result = await session.call_tool("get-question", {"id": question["id"]})

    practice = _tool_data(result)
    assert practice == {key: value for key, value in question.items() if key not in {"answer", "rubric"}}
    assert "answer" not in practice
    assert "rubric" not in practice


def _tool_error_text(result) -> str:
    assert result.is_error is True
    return " ".join(getattr(block, "text", "") for block in result.content)


@pytest.mark.anyio
async def test_search_questions_resolves_display_names_and_rejects_unknown_or_ambiguous_tags(tmp_path, monkeypatch):
    monkeypatch.setattr("question_bank.mcp_server.config.OPENROUTER_API_KEY", "")
    (tmp_path / "questions").mkdir()
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "tags.md").write_text(
        "# Tags\n\n## Registry (seeded)\n\n"
        "fundamentos-da-computacao | Fundamentos da Computação | area\n"
        "padroes-de-desenvolvimento | Padroes De Desenvolvimento | subtopic\n"
        "verificacao-validacao-e-teste | Verificacao Validacao E Teste | subtopic\n"
        "grafos-a | Grafos | topic\n"
        "grafos-b | Gráfos | subtopic\n",
        encoding="utf-8",
    )
    q_patterns = {
        "id": "poscomp-2024-10",
        "exam": "poscomp",
        "year": 2024,
        "status": "active",
        "stem": "Padrão de projeto Observer e desacoplamento em engenharia de software.",
        "options": ["Observer", "Singleton"],
        "answer": "A",
        "tags": ["padroes-de-desenvolvimento"],
    }
    q_testing = {
        "id": "poscomp-2024-11",
        "exam": "poscomp",
        "year": 2024,
        "status": "active",
        "stem": "Teste de caixa-branca e cobertura de ramos.",
        "options": ["Cobertura", "Regressão"],
        "answer": "A",
        "tags": ["verificacao-validacao-e-teste"],
    }
    for question in (q_patterns, q_testing):
        (tmp_path / "questions" / f"{question['id']}.json").write_text(json.dumps(question), encoding="utf-8")

    server = create_server(tmp_path)
    async with Client(server, mode="legacy") as client:
        by_slug = _tool_data(
            await client.call_tool(
                "search-questions",
                {"objective": "Design Patterns", "filters": {"tags": ["padroes-de-desenvolvimento"]}},
            )
        )
        by_display = _tool_data(
            await client.call_tool(
                "search-questions",
                {"objective": "Design Patterns", "filters": {"tags": ["Padroes De Desenvolvimento"]}},
            )
        )
        by_accented_display = _tool_data(
            await client.call_tool(
                "search-questions",
                {"objective": "Design Patterns", "filters": {"tags": ["Padrões de Desenvolvimento"]}},
            )
        )
        by_both_accented = _tool_data(
            await client.call_tool(
                "search-questions",
                {
                    "objective": "software",
                    "filters": {"tags": ["Padrões de Desenvolvimento", "Verificação Validação e Teste"]},
                },
            )
        )
        # Exact probe that previously returned [] silently.
        unknown_err = await client.call_tool(
            "search-questions",
            {"objective": "Design Patterns", "filters": {"tags": ["Design Patterns", "Testes de Software"]}},
        )
        ambiguous_err = await client.call_tool(
            "search-questions",
            {"objective": "grafos", "filters": {"tags": ["Grafos"]}},
        )

    assert [item["id"] for item in by_slug] == [q_patterns["id"]]
    assert by_display == by_slug
    assert by_accented_display == by_slug
    assert {item["id"] for item in by_both_accented} == {q_patterns["id"], q_testing["id"]}

    unknown_text = _tool_error_text(unknown_err)
    assert "Design Patterns" in unknown_text
    assert "Testes de Software" in unknown_text
    assert "list-topics" in unknown_text

    ambiguous_text = _tool_error_text(ambiguous_err)
    assert "Ambiguous" in ambiguous_text
    assert "grafos-a" in ambiguous_text
    assert "grafos-b" in ambiguous_text

    # Semantic search core also receives canonical resolved slugs (deduplicated).
    seen_tags: list[list[str] | None] = []

    def capture_search(**kwargs):
        seen_tags.append(kwargs["tags"])
        return [{"id": q_patterns["id"]}]

    semantic_server = create_server(tmp_path, search_core=capture_search, embedder=lambda _: [[1.0]])
    async with Client(semantic_server, mode="legacy") as client:
        _tool_data(
            await client.call_tool(
                "search-questions",
                {
                    "objective": "Design Patterns",
                    "filters": {
                        "tags": [
                            "Padrões de Desenvolvimento",
                            "padroes-de-desenvolvimento",
                            "fundamentos da computacao",
                        ]
                    },
                },
            )
        )
    assert seen_tags == [["padroes-de-desenvolvimento", "fundamentos-da-computacao"]]


@pytest.mark.anyio
async def test_list_topics_matches_accent_and_case_insensitively_and_documents_unaccented_names(tmp_path):
    (tmp_path / "questions").mkdir()
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "tags.md").write_text(
        "# Tags\n\n## Registry (seeded)\n\n"
        "fundamentos-da-computacao | Fundamentos da Computação | area\n"
        "padroes-de-desenvolvimento | Padroes De Desenvolvimento | subtopic\n"
        "reconhecimento-de-padroes | Reconhecimento De Padroes | subtopic\n"
        "verificacao-validacao-e-teste | Verificacao Validacao E Teste | subtopic\n",
        encoding="utf-8",
    )
    (tmp_path / "questions" / "q1.json").write_text(
        json.dumps({"id": "q1", "status": "active", "year": 2024, "tags": ["padroes-de-desenvolvimento"]}),
        encoding="utf-8",
    )

    server = create_server(tmp_path)
    async with Client(server, mode="legacy") as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        accented_probe = _tool_data(await client.call_tool("list-topics", {"query": "padrões"}))
        unaccented_against_accented = _tool_data(await client.call_tool("list-topics", {"query": "computacao"}))
        accented_verificacao = _tool_data(await client.call_tool("list-topics", {"query": "Verificação"}))
        no_match = _tool_data(await client.call_tool("list-topics", {"query": "Design Patterns"}))

    assert [t["slug"] for t in accented_probe["topics"]] == [
        "padroes-de-desenvolvimento",
        "reconhecimento-de-padroes",
    ]
    assert [t["slug"] for t in unaccented_against_accented["topics"]] == ["fundamentos-da-computacao"]
    assert [t["slug"] for t in accented_verificacao["topics"]] == ["verificacao-validacao-e-teste"]
    assert no_match == {"total": 0, "topics": []}
    assert "unaccented" in (tools["list-topics"].description or "").lower()


@pytest.mark.anyio
async def test_mcp_search_and_get_question_support_ce_pf_items(tmp_path, monkeypatch):
    monkeypatch.setattr("question_bank.mcp_server.config.OPENROUTER_API_KEY", "")
    monkeypatch.delenv("QUESTION_BANK_USER", raising=False)

    (tmp_path / "questions").mkdir()
    (tmp_path / "assets").mkdir()
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "tags.md").write_text(
        "# Tags\n\n## Registry (seeded)\n\n"
        "seguranca-da-informacao | Seguranca da Informacao | area\n"
        "redes-de-computadores | Redes de Computadores | area\n",
        encoding="utf-8",
    )

    image_file = tmp_path / "assets" / "pf-2018-area3-051.png"
    image_file.write_bytes(b"\x89PNG\r\n\x1a\n")

    q_ce_c = {
        "id": "pf-2018-perito-area3-051",
        "exam": "pf",
        "year": 2018,
        "number": 51,
        "type": "ce",
        "status": "active",
        "stem": [
            {"type": "text", "content": "Acerca de perícia digital e criptografia, julgue o item a seguir."},
            {
                "type": "image",
                "src": "assets/pf-2018-area3-051.png",
                "alt": "fluxo de assinatura digital com chave privada",
            },
            {
                "type": "text",
                "content": "A verificação de assinatura digital utiliza a chave pública do remetente.",
            },
        ],
        "answer": "C",
        "tags": ["seguranca-da-informacao"],
    }
    q_ce_e = {
        "id": "pf-2018-perito-area3-052",
        "exam": "pf",
        "year": 2018,
        "number": 52,
        "type": "ce",
        "status": "active",
        "stem": [
            {"type": "text", "content": "A respeito de protocolos de transporte, julgue o próximo item."},
            {"type": "text", "content": "O protocolo UDP garante entrega ordenada de pacotes sem perdas."},
        ],
        "answer": "E",
        "tags": ["redes-de-computadores"],
    }
    q_poscomp = {
        "id": "poscomp-2018-20",
        "exam": "poscomp",
        "year": 2018,
        "number": 20,
        "type": "mc",
        "status": "active",
        "stem": "Assinatura digital e chave pública em criptografia assimétrica.",
        "options": ["RSA", "AES"],
        "answer": "A",
        "tags": ["seguranca-da-informacao"],
    }
    for question in (q_ce_c, q_ce_e, q_poscomp):
        (tmp_path / "questions" / f"{question['id']}.json").write_text(
            json.dumps(question), encoding="utf-8"
        )

    answers_file = tmp_path / "data" / "users" / "default" / "answers.jsonl"
    answers_file.parent.mkdir(parents=True)
    answers_file.write_text(
        "\n".join(
            json.dumps(row)
            for row in [
                {
                    "id": q_ce_c["id"],
                    "given_answer": "C",
                    "is_correct": True,
                    "tags": ["seguranca-da-informacao"],
                    "exam": "pf",
                    "year": 2018,
                    "session_id": "s-pf",
                    "timestamp": "2026-04-01T10:00:00Z",
                },
                {
                    "id": q_ce_e["id"],
                    "given_answer": "C",
                    "is_correct": False,
                    "tags": ["redes-de-computadores"],
                    "exam": "pf",
                    "year": 2018,
                    "session_id": "s-pf",
                    "timestamp": "2026-04-01T10:05:00Z",
                },
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    server = create_server(tmp_path)
    async with Client(server, mode="legacy") as client:
        hits = _tool_data(
            await client.call_tool(
                "search-questions",
                {
                    "objective": "assinatura digital chave publica",
                    "filters": {"exam": "pf", "tags": ["seguranca-da-informacao"]},
                    "limit": 5,
                },
            )
        )
        practice_c = _tool_data(await client.call_tool("get-question", {"id": q_ce_c["id"]}))
        solution_c = _tool_data(
            await client.call_tool("get-question", {"id": q_ce_c["id"], "view": "solution"})
        )
        solution_e = _tool_data(
            await client.call_tool("get-question", {"id": q_ce_e["id"], "view": "solution"})
        )
        stats = _tool_data(await client.call_tool("get-stats"))

    assert [hit["id"] for hit in hits] == [q_ce_c["id"]]
    assert hits[0]["exam"] == "pf"
    assert "perícia digital" in hits[0]["preview"]
    assert "assinatura digital" in hits[0]["preview"]
    assert "answer" not in hits[0]

    assert practice_c["id"] == q_ce_c["id"]
    assert practice_c["type"] == "ce"
    assert practice_c["exam"] == "pf"
    assert "answer" not in practice_c
    assert "rubric" not in practice_c
    assert "options" not in practice_c
    assert isinstance(practice_c["stem"], list)
    assert len(practice_c["stem"]) == 3
    assert practice_c["stem"][1]["src"] == str(image_file.resolve())

    assert solution_c["type"] == "ce"
    assert solution_c["answer"] == "C"
    assert solution_c["stem"][1]["src"] == str(image_file.resolve())
    assert solution_e["type"] == "ce"
    assert solution_e["answer"] == "E"

    assert stats["overall"] == {"total": 2, "correct": 1, "incorrect": 1, "accuracy": 0.5}
    assert stats["per_exam"] == [{"exam": "pf", "total": 2, "correct": 1, "incorrect": 1, "accuracy": 0.5}]
    assert stats["per_tag"] == [
        {"tag": "redes-de-computadores", "total": 1, "correct": 0, "incorrect": 1, "accuracy": 0.0},
        {"tag": "seguranca-da-informacao", "total": 1, "correct": 1, "incorrect": 0, "accuracy": 1.0},
    ]

