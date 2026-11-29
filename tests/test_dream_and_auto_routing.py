from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.request import Request

import pytest

from hermes_topic_memory import cli
from hermes_topic_memory.cache import QuestionCache
from hermes_topic_memory.dream import (
    DreamConsolidator,
    _dream_timeout_seconds,
    _split_markdown_chunks,
)
from hermes_topic_memory.evidence import EvidenceLedger
from hermes_topic_memory.engine import RecallEngine
from hermes_topic_memory.panel_app import PanelApplication
from hermes_topic_memory.panel_server import TopicMemoryPanelServer
from hermes_topic_memory.reader import OpenAICompatibleReader, ReaderRequest, ReaderResponse
from hermes_topic_memory.remember import RememberService
from hermes_topic_memory.router import TopicRegistry
from hermes_topic_memory.store import FileTopicStore
from hermes_topic_memory.topic_admin import TopicAdminService


class _SmartStubModel:
    """Deterministic test model supporting Dream JSON, TopicPlanner JSON, and Reader capsules."""

    def __init__(self, *, on_dream_hook=None) -> None:
        self.calls: list[ReaderRequest] = []
        self._on_dream_hook = on_dream_hook

    def read(self, request: ReaderRequest) -> ReaderResponse:
        self.calls.append(request)
        if "DREAM MEMORY CONSOLIDATION RULES:" in request.prefix:
            if self._on_dream_hook is not None:
                self._on_dream_hook()
            payload = {
                "action": "consolidate",
                "summary": "Azure 代理与内网服务部署规范",
                "new_body": (
                    "# Azure Infra\n"
                    "- [2026-11-25] 生产代理已切换至 Hysteria2（旧配置已废弃）。\n"
                    "- 仅保留经过验证的长期运维决策。\n"
                ),
                "changes": [
                    "合并重复代理条目",
                    "删除过时旧协议记录",
                    "剔除一次性构建播报",
                ],
                "pruned_count": 1,
                "merged_count": 1,
                "conflicts_resolved": 1,
            }
            return ReaderResponse(
                answer=json.dumps(payload, ensure_ascii=False),
                model="stub-dream",
            )
        if "TOPIC PLANNING RULES:" in request.prefix:
            if "和" in request.question:
                return ReaderResponse(
                    answer=json.dumps(
                        {
                            "topics": [
                                {"topic": "infra", "reason": "代理与部署"},
                                {"topic": "veloiq", "reason": "业务系统"},
                            ]
                        },
                        ensure_ascii=False,
                    ),
                    model="stub-planner",
                )
            if "代理" in request.question:
                # Verify catalog summary was surfaced to the planner!
                assert "Azure 代理" in request.prefix or "infra" in request.prefix
                return ReaderResponse(
                    answer=json.dumps(
                        {"topics": [{"topic": "infra", "reason": "匹配代理摘要"}]},
                        ensure_ascii=False,
                    ),
                    model="stub-planner",
                )
            return ReaderResponse(answer="not-json", model="stub-planner")
        if "LABELED TOPIC CAPSULES:" in request.prefix:
            return ReaderResponse(
                answer="[Azure Infra/infra] 使用 Hysteria2；[VeloIQ/veloiq] 跑在 SQL Server。",
                model="stub-synth",
            )
        if "Hysteria2" in request.prefix:
            return ReaderResponse(
                answer="生产代理已切换至 Hysteria2。",
                model="stub-reader",
            )
        if "SQL Server" in request.prefix:
            return ReaderResponse(
                answer="VeloIQ 本地开发固定使用 SQL Server。",
                model="stub-reader",
            )
        return ReaderResponse(
            answer="no stored fact answers the question",
            model="stub-reader",
        )


def _seed_workspace(root: Path) -> None:
    admin = TopicAdminService(root)
    admin.create_topic(
        "infra",
        "Azure Infra",
        ("infra",),
        (
            "# Azure Infra\n"
            "- 旧代理使用 Shadowsocks。\n"
            "- 昨天构建成功了。\n"
        ),
    )
    admin.create_topic(
        "veloiq",
        "VeloIQ",
        ("veloiq",),
        "# VeloIQ\n- 本地开发固定使用 SQL Server。\n",
    )
    RememberService(root).remember(
        "infra",
        "生产代理已切换至 Hysteria2。",
        source_agent="omp",
        idempotency_key="ev-1",
    )


def test_dream_dry_run_then_commit_updates_body_cache_and_summary(tmp_path: Path) -> None:
    _seed_workspace(tmp_path)
    model = _SmartStubModel()
    store = FileTopicStore(tmp_path)

    # Warm QA cache on version 2 before dreaming.
    cache = QuestionCache(tmp_path)
    before_recall = RecallEngine(store=store, cache=cache, reader=model).recall(
        "infra", "代理用什么协议？"
    )
    assert before_recall.topic_version == 2
    assert before_recall.source == "reader"

    consolidator = DreamConsolidator(tmp_path, model)

    # 1. Dry-run previews diff without modifying canonical memory or registry.
    preview = consolidator.dream_topic("infra", dry_run=True)
    assert preview.status == "dry_run"
    assert preview.before_version == 2
    assert preview.after_version == 2
    assert preview.pruned_count == 1
    assert preview.conflicts_resolved == 1
    assert "Hysteria2" in preview.diff
    assert store.get_topic("infra").metadata.version == 2

    # 2. Real commit atomically bumps version, archives v2, and refreshes catalog summary.
    committed = consolidator.dream_topic("infra", dry_run=False)
    assert committed.status == "consolidated"
    assert committed.before_version == 2
    assert committed.after_version == 3
    assert committed.summary == "Azure 代理与内网服务部署规范"
    assert store.get_topic("infra").metadata.version == 3
    assert "Shadowsocks" not in store.get_topic("infra").body

    reg = TopicRegistry.from_file(tmp_path / "topic-registry.json")
    infra_cfg = next(t for t in reg.topics if t.topic_id == "infra")
    assert infra_cfg.summary == "Azure 代理与内网服务部署规范"

    # Old v2 QA cache must not be served for v3.
    after_recall = RecallEngine(store=store, cache=cache, reader=model).recall(
        "infra", "代理用什么协议？"
    )
    assert after_recall.topic_version == 3
    assert after_recall.source == "reader"

    # 3. Second dream without new evidence is skipped with 0 LLM calls.
    calls_before = len(model.calls)
    skipped = consolidator.dream_topic("infra")
    assert skipped.status == "skipped_no_new_evidence"
    assert len(model.calls) == calls_before

    # 4. Forced dream runs even without new evidence (no_change if body identical).
    forced = consolidator.dream_topic("infra", force=True)
    assert forced.status == "no_change"
    assert len(model.calls) == calls_before + 1
    dream_calls = [call for call in model.calls if "DREAM MEMORY CONSOLIDATION RULES:" in call.prefix]
    assert all(call.timeout_override == _dream_timeout_seconds() for call in dream_calls)
    assert all(call.timeout_override is None for call in model.calls if call not in dream_calls)


def test_dream_aborts_safely_on_concurrent_remember(tmp_path: Path) -> None:
    _seed_workspace(tmp_path)

    def _inject_concurrent_write() -> None:
        RememberService(tmp_path).remember(
            "infra",
            "紧急新事实：端口改为 8443。",
            source_agent="hermes",
            idempotency_key="concurrent-1",
        )

    model = _SmartStubModel(on_dream_hook=_inject_concurrent_write)
    report = DreamConsolidator(tmp_path, model).dream_topic("infra")
    assert report.status == "aborted_concurrent_write"
    assert report.before_version == 2
    assert report.after_version == 3
    # Newly remembered fact must remain intact!
    assert "端口改为 8443" in FileTopicStore(tmp_path).get_topic("infra").body


def test_context_free_recall_auto_routes_via_catalog_and_dream_http_cli(
    tmp_path: Path, capsys: Any
) -> None:
    _seed_workspace(tmp_path)
    model = _SmartStubModel()

    # Run dream via CLI first so catalog summary is populated.
    rc = cli.main(
        ["--data-root", str(tmp_path), "dream", "--topic", "infra"],
        reader=model,
    )
    assert rc == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["status"] == "consolidated"

    app = PanelApplication(tmp_path, model, auth_token="tok-dream")
    srv = TopicMemoryPanelServer(("127.0.0.1", 0), app)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{port}"

        def req(method: str, path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            r = urllib.request.Request(
                base + path,
                data=json.dumps(body).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer tok-dream",
                },
                method=method,
            )
            try:
                with urllib.request.urlopen(r, timeout=5) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as err:
                return err.code, json.loads(err.read().decode("utf-8"))

        # 1. Context-free single-topic recall (no topic / chat_id / repo / workspace_path!)
        st, r1 = req("POST", "/api/v1/recall", {"query": "上次配的代理是什么协议？"})
        assert st == 200, r1
        assert r1["topic_id"] == "infra"
        assert r1["route_source"] == "catalog_planner"
        assert "Hysteria2" in r1["capsule"]

        # 2. Context-free multi-topic recall via MCP tools/call
        st, mcp_r = req(
            "POST",
            "/mcp",
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {
                    "name": "recall",
                    "arguments": {"query": "代理和数据库分别用什么？"},
                },
            },
        )
        assert st == 200
        payload = mcp_r["result"]["structuredContent"]
        assert payload["route_source"] == "catalog_planner"
        assert payload["status"] == "answered"
        assert len(payload["selected_topics"]) == 2
        assert "Hysteria2" in payload["capsule"]

        # 3. Trigger dream via REST /api/v1/dream
        st, d_res = req("POST", "/api/v1/dream", {"dry_run": True})
        assert st == 200, d_res
        assert d_res["total_topics"] == 2
        assert d_res["skipped"] == 1  # infra already dreamed cleanly!
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=5)


def _dream_response(
    body: str = "",
    *,
    action: str = "consolidate",
    changes: tuple[str, ...] = ("Condensed ephemeral notes",),
    pruned_count: int = 1,
    merged_count: int = 0,
) -> ReaderResponse:
    return ReaderResponse(
        answer=json.dumps(
            {
                "action": action,
                "summary": "Durable deployment and operating constraints",
                "new_body": body,
                "changes": list(changes),
                "pruned_count": pruned_count,
                "merged_count": merged_count,
                "conflicts_resolved": 0,
            },
            ensure_ascii=False,
        ),
        model="deterministic-dream-model",
    )


def _request_body(request: ReaderRequest) -> str:
    return request.prefix.split("CURRENT MEMORY:\n", 1)[1].split("\nEND CURRENT MEMORY", 1)[0]


class _ChunkDreamModel:
    def __init__(self, *, handler=None) -> None:
        self.calls: list[ReaderRequest] = []
        self.handler = handler

    def read(self, request: ReaderRequest) -> ReaderResponse:
        self.calls.append(request)
        if self.handler is not None:
            response = self.handler(request)
            if response is not None:
                return response
        # Realistic compact Markdown output retains every labeled durable fact.
        facts = list(dict.fromkeys(
            "- KEY-" + line.split("KEY-", 1)[1]
            for line in request.prefix.splitlines()
            if "KEY-" in line
        ))
        assert facts, "fixture expected a durable fact in this pass"
        final = "FINAL MERGE PASS:" in request.prefix
        return _dream_response(
            "\n".join(facts) + "\n",
            changes=("Merged chunk facts",) if final else ("Condensed ephemeral notes",),
            pruned_count=0 if final else 1,
            merged_count=1 if final else 0,
        )


def _seed_long_topic(root: Path) -> str:
    sections: list[str] = []
    for index in range(1, 4):
        section = (
            f"# Operating area {index}\n"
            f"- KEY-{index}: durable constraint {index}; preserve identifier DEPLOY-{index}.\n"
        )
        chatter = "- Build log: temporary progress and repeated diagnostic chatter.\n"
        section += chatter * ((17_100 - len(section)) // len(chatter) + 1)
        sections.append(section)
    body = "".join(sections)
    assert len(body) > 51_000
    TopicAdminService(root).create_topic("long", "Long operating topic", (), body)
    return body


@pytest.mark.parametrize("configured", [None, 37.5])
def test_reader_timeout_override_and_interactive_fallback(configured: float | None) -> None:
    captured: list[float] = []

    def transport(_request: Request, timeout: float) -> bytes:
        captured.append(timeout)
        return b'{"model":"timeout-fixture","choices":[{"message":{"content":"grounded"}}]}'

    kwargs = {} if configured is None else {"timeout": configured}
    reader = OpenAICompatibleReader(
        endpoint="http://reader.invalid/v1", model="timeout-fixture", transport=transport, **kwargs
    )
    assert reader.read(ReaderRequest("memory\n", "recall?")).answer == "grounded"
    reader.read(ReaderRequest("memory\n", "dream?", timeout_override=240.0))
    reader.read(ReaderRequest("memory\n", "recall again?"))
    assert captured == [60.0 if configured is None else configured, 240.0,
                        60.0 if configured is None else configured]


@pytest.mark.parametrize("value", [None, "", "garbage", "0", "-5", "nan", "inf", "-inf"])
def test_dream_timeout_rejects_nonpositive_or_nonfinite_env(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value is None:
        monkeypatch.delenv("HERMES_TOPIC_MEMORY_DREAM_TIMEOUT_SECONDS", raising=False)
    else:
        monkeypatch.setenv("HERMES_TOPIC_MEMORY_DREAM_TIMEOUT_SECONDS", value)
    assert _dream_timeout_seconds() == 240.0


@pytest.mark.parametrize("value,expected", [("315.5", 315.5), (" 480 ", 480.0)])
def test_dream_timeout_uses_positive_finite_env(
    monkeypatch: pytest.MonkeyPatch, value: str, expected: float
) -> None:
    monkeypatch.setenv("HERMES_TOPIC_MEMORY_DREAM_TIMEOUT_SECONDS", value)
    assert _dream_timeout_seconds() == expected


@pytest.mark.parametrize("body,limit", [
    ("", 18_000),
    ("# A\nfirst\n# B\nsecond\n", 14),
    ("short\nnext\nlast", 7),
    ("无换行" * 20_000, 18_000),
    (" \r\n" + "x" * 18_050 + "\r\n尾\n", 18_000),
    ("# A\n" + "x" * 36_050 + "\n# B\nlast\n", 18_000),
    ("a\nb\n", 1),
])
def test_markdown_chunks_are_bounded_nonempty_and_lossless(body: str, limit: int) -> None:
    chunks = _split_markdown_chunks(body, limit)
    assert "".join(chunks) == body
    assert all(0 < len(chunk) <= limit for chunk in chunks)
    if not body:
        assert chunks == ()


def test_markdown_chunks_prefer_heading_then_line_boundaries() -> None:
    assert _split_markdown_chunks("# A\nfirst\n# B\nsecond\n", 14)[0] == "# A\nfirst\n"
    assert _split_markdown_chunks("first\nsecond\nthird", 11)[0] == "first\n"


@pytest.mark.parametrize("limit", [0, -1, True, 1.5])
def test_markdown_chunks_reject_invalid_limits(limit: Any) -> None:
    with pytest.raises(ValueError, match="positive integer"):
        _split_markdown_chunks("body", limit)


def test_large_dream_preserves_key_facts_with_one_commit_and_timeout_on_all_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HERMES_TOPIC_MEMORY_DREAM_TIMEOUT_SECONDS", "345.5")
    original = _seed_long_topic(tmp_path)
    model = _ChunkDreamModel()
    report = DreamConsolidator(tmp_path, model).dream_topic("long")
    memory = FileTopicStore(tmp_path).get_topic("long")
    assert report.status == "consolidated"
    assert (report.before_version, report.after_version) == (1, 2)
    assert report.before_chars == len(original)
    assert report.after_chars < 1_000
    for index in range(1, 4):
        assert f"KEY-{index}:" in memory.body
        assert f"DEPLOY-{index}" in memory.body
    chunk_calls = [call for call in model.calls if "CHUNK PASS " in call.prefix]
    assert len(chunk_calls) == 3
    assert all(len(_request_body(call)) <= 18_000 for call in chunk_calls)
    assert "".join(_request_body(call) for call in chunk_calls) == original
    assert len(model.calls) == 4
    assert "FINAL MERGE PASS:" in model.calls[-1].prefix
    assert all(call.timeout_override == 345.5 for call in model.calls)
    assert all(original not in call.prefix for call in model.calls)
    assert (report.pruned_count, report.merged_count) == (3, 1)
    assert report.changes == ("Condensed ephemeral notes", "Merged chunk facts")
    assert (tmp_path / "topics/long/versions/1-memory.md").read_text() == original
    assert len(list((tmp_path / "topics/long/versions").glob("*-memory.md"))) == 1
    assert DreamConsolidator(tmp_path, model).dream_topic("long").status == "skipped_no_new_evidence"
    assert len(model.calls) == 4


def test_large_dream_final_no_change_keeps_compacted_intermediate(tmp_path: Path) -> None:
    original = _seed_long_topic(tmp_path)

    def handler(request: ReaderRequest) -> ReaderResponse | None:
        if "FINAL MERGE PASS:" in request.prefix:
            return _dream_response("ignored no_change body", action="no_change", pruned_count=99)
        return None

    model = _ChunkDreamModel(handler=handler)
    report = DreamConsolidator(tmp_path, model).dream_topic("long")
    memory = FileTopicStore(tmp_path).get_topic("long")
    assert report.status == "consolidated"
    assert memory.body == _request_body(model.calls[-1])
    assert memory.body != original
    assert "ignored no_change body" not in memory.body
    assert report.pruned_count == 3
    assert all(f"KEY-{index}:" in memory.body for index in range(1, 4))


def test_large_dream_no_change_chunks_leave_original_and_version_exactly(tmp_path: Path) -> None:
    original = _seed_long_topic(tmp_path)
    model = _ChunkDreamModel(handler=lambda request: _dream_response(
        "ignored", action="no_change", pruned_count=99
    ))
    report = DreamConsolidator(tmp_path, model).dream_topic("long")
    memory = FileTopicStore(tmp_path).get_topic("long")
    assert report.status == "no_change"
    assert memory.body == original
    assert memory.metadata.version == 1
    assert report.after_chars == len(original)
    assert (report.pruned_count, report.merged_count, report.conflicts_resolved) == (0, 0, 0)
    assert report.changes == ()
    assert len(model.calls) == 3
    assert not list((tmp_path / "topics/long/versions").glob("*-memory.md"))


def test_large_dream_mixed_no_change_retains_large_fragment_without_unbounded_final(
    tmp_path: Path,
) -> None:
    original = _seed_long_topic(tmp_path)
    chunks = _split_markdown_chunks(original, 18_000)

    def handler(request: ReaderRequest) -> ReaderResponse | None:
        if "CHUNK PASS 1/" in request.prefix or "CHUNK PASS 2/" in request.prefix:
            return _dream_response("", action="no_change", pruned_count=99)
        return None

    model = _ChunkDreamModel(handler=handler)
    report = DreamConsolidator(tmp_path, model).dream_topic("long")
    memory = FileTopicStore(tmp_path).get_topic("long")
    assert report.status == "consolidated"
    assert memory.body.startswith(chunks[0] + chunks[1])
    assert len(memory.body) > 25_000
    assert all(f"KEY-{index}:" in memory.body for index in range(1, 4))
    assert report.pruned_count == 1
    assert len(model.calls) == 3
    assert all(len(_request_body(call)) <= 18_000 for call in model.calls)


@pytest.mark.parametrize("failing_pass", ["CHUNK PASS 1/", "CHUNK PASS 2/", "FINAL MERGE PASS:"])
def test_large_dream_partial_failure_preserves_original_and_retry_watermark(
    tmp_path: Path, failing_pass: str
) -> None:
    original = _seed_long_topic(tmp_path)

    def handler(request: ReaderRequest) -> ReaderResponse | None:
        if failing_pass in request.prefix:
            raise RuntimeError("deterministic model failure")
        return None

    failing_model = _ChunkDreamModel(handler=handler)
    report = DreamConsolidator(tmp_path, failing_model).dream_topic("long")
    memory = FileTopicStore(tmp_path).get_topic("long")
    assert report.status == "error"
    assert report.error == "deterministic model failure"
    assert memory.body == original
    assert memory.metadata.version == 1
    assert not list((tmp_path / "topics/long/versions").glob("*-memory.md"))
    good_model = _ChunkDreamModel()
    assert DreamConsolidator(tmp_path, good_model).dream_topic("long").status == "consolidated"
    assert good_model.calls


def test_large_dream_aborts_on_concurrent_update_after_all_chunk_reads(tmp_path: Path) -> None:
    original = _seed_long_topic(tmp_path)

    def handler(request: ReaderRequest) -> ReaderResponse | None:
        if "FINAL MERGE PASS:" in request.prefix:
            RememberService(tmp_path).remember(
                "long", "KEY-CONCURRENT: production port is 8443.",
                source_agent="test", idempotency_key="concurrent-long",
            )
        return None

    model = _ChunkDreamModel(handler=handler)
    report = DreamConsolidator(tmp_path, model).dream_topic("long")
    memory = FileTopicStore(tmp_path).get_topic("long")
    assert report.status == "aborted_concurrent_write"
    assert (report.before_version, report.after_version) == (1, 2)
    assert memory.body.startswith(original)
    assert "KEY-CONCURRENT: production port is 8443." in memory.body


def _append_test_evidence(root: Path, fact: str, index: int) -> None:
    memory = FileTopicStore(root).get_topic("long")
    EvidenceLedger(root).append_remember(
        "long", fact, source_agent="test", source_session=None,
        idempotency_key=f"evidence-{index}", reason=None,
        topic_version=memory.metadata.version,
        topic_fingerprint=memory.metadata.content_fingerprint,
        created_at=f"2026-11-29T00:{index // 60:02d}:{index % 60:02d}Z",
    )


def test_large_dream_processes_all_evidence_not_only_last_200_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HERMES_TOPIC_MEMORY_DREAM_TIMEOUT_SECONDS", "420")
    _seed_long_topic(tmp_path)
    for index in range(205):
        _append_test_evidence(tmp_path, f"KEY-EVIDENCE-{index}: retain durable decision {index}.", index)
    model = _ChunkDreamModel()
    report = DreamConsolidator(tmp_path, model).dream_topic("long")
    memory = FileTopicStore(tmp_path).get_topic("long")
    assert report.status == "consolidated"
    assert report.evidence_count == 205
    assert memory.metadata.version == 2
    evidence_calls = [call for call in model.calls if "EVIDENCE PASS " in call.prefix]
    assert len(evidence_calls) >= 2
    for index in range(205):
        marker = f"KEY-EVIDENCE-{index}:"
        assert marker in memory.body
        assert sum(marker in call.prefix for call in evidence_calls) == 1
    assert all(call.timeout_override == 420.0 for call in model.calls)
    assert all(len(_request_body(call)) <= 25_000 for call in model.calls)
    ledger = EvidenceLedger(tmp_path)
    assert report.last_evidence_id == ledger.records("long")[-1].evidence_id
    assert DreamConsolidator(tmp_path, model).dream_topic("long").status == "skipped_no_new_evidence"


def test_evidence_no_change_keeps_new_fact_and_failure_does_not_acknowledge_it(tmp_path: Path) -> None:
    original = _seed_long_topic(tmp_path)
    fact = "KEY-EVIDENCE: rotation policy requires approval."
    _append_test_evidence(tmp_path, fact, 0)

    def failing_handler(request: ReaderRequest) -> ReaderResponse | None:
        if "EVIDENCE PASS " in request.prefix:
            return ReaderResponse(answer="not valid JSON", model="broken-model")
        return None

    failed = DreamConsolidator(tmp_path, _ChunkDreamModel(handler=failing_handler)).dream_topic("long")
    assert failed.status == "error"
    assert FileTopicStore(tmp_path).get_topic("long").body == original

    def no_change_handler(request: ReaderRequest) -> ReaderResponse | None:
        if "EVIDENCE PASS " in request.prefix or "FINAL MERGE PASS:" in request.prefix:
            return _dream_response("ignored", action="no_change", pruned_count=99)
        return None

    model = _ChunkDreamModel(handler=no_change_handler)
    report = DreamConsolidator(tmp_path, model).dream_topic("long")
    memory = FileTopicStore(tmp_path).get_topic("long")
    assert report.status == "consolidated"
    assert report.evidence_count == 1
    assert fact in memory.body
    assert all(f"KEY-{index}:" in memory.body for index in range(1, 4))
    assert report.pruned_count == 3
    assert report.after_version == 2


def test_single_oversized_evidence_fact_is_split_without_loss(tmp_path: Path) -> None:
    TopicAdminService(tmp_path).create_topic("long", "Long", (), "- KEY-BASE: stored fact.\n")
    fact = "KEY-LARGE: " + "unique durable text " * 2_000
    _append_test_evidence(tmp_path, fact, 0)

    def handler(request: ReaderRequest) -> ReaderResponse:
        return _dream_response("", action="no_change", pruned_count=0)

    model = _ChunkDreamModel(handler=handler)
    report = DreamConsolidator(tmp_path, model).dream_topic("long")
    evidence_calls = [call for call in model.calls if "EVIDENCE PASS " in call.prefix]
    assert len(evidence_calls) >= 3
    fragments = []
    for call in evidence_calls:
        block = call.prefix.split("NEW EVIDENCE:\n", 1)[1].split("\nEND NEW EVIDENCE", 1)[0]
        assert len(block) <= 18_000
        fragments.append(block.split("] ", 1)[1])
    assert "".join(fragments) == fact
    assert report.status == "consolidated"
    assert report.evidence_count == 1
    assert FileTopicStore(tmp_path).get_topic("long").metadata.version == 2


def test_reader_uses_explicit_zero_override_instead_of_truthiness_fallback() -> None:
    captured: list[float] = []

    def transport(_request: Request, timeout: float) -> bytes:
        captured.append(timeout)
        return b'{"choices":[{"message":{"content":"answer"}}]}'

    reader = OpenAICompatibleReader(
        endpoint="http://reader.invalid/v1", model="fixture", timeout=19.0, transport=transport,
    )
    reader.read(ReaderRequest("prefix", "question", timeout_override=0.0))
    assert captured == [0.0]


def test_normal_dream_uses_configured_timeout_without_chunking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HERMES_TOPIC_MEMORY_DREAM_TIMEOUT_SECONDS", "290.25")
    _seed_workspace(tmp_path)
    model = _SmartStubModel()
    report = DreamConsolidator(tmp_path, model).dream_topic("infra")
    assert report.status == "consolidated"
    assert len(model.calls) == 1
    assert model.calls[0].timeout_override == 290.25
    assert "CHUNK PASS " not in model.calls[0].prefix
    assert "FINAL MERGE PASS:" not in model.calls[0].prefix


def test_large_dream_preview_has_no_commit_or_committed_watermark(tmp_path: Path) -> None:
    original = _seed_long_topic(tmp_path)
    model = _ChunkDreamModel()
    consolidator = DreamConsolidator(tmp_path, model)
    preview = consolidator.dream_topic("long", dry_run=True)
    memory = FileTopicStore(tmp_path).get_topic("long")
    assert preview.status == "dry_run"
    assert preview.dry_run is True
    assert (preview.before_version, preview.after_version) == (1, 1)
    assert memory.body == original
    assert memory.metadata.version == 1
    assert not list((tmp_path / "topics/long/versions").glob("*-memory.md"))
    committed = consolidator.dream_topic("long")
    assert committed.status == "consolidated"
    assert len(model.calls) == 8
    assert FileTopicStore(tmp_path).get_topic("long").metadata.version == 2


def test_unchanged_body_above_output_limit_can_be_acknowledged_losslessly(tmp_path: Path) -> None:
    original = "KEY-LARGE: " + "x" * 210_000
    TopicAdminService(tmp_path).create_topic("long", "Long", (), original)
    model = _ChunkDreamModel(handler=lambda request: _dream_response(
        "", action="no_change", pruned_count=0,
    ))
    report = DreamConsolidator(tmp_path, model).dream_topic("long")
    memory = FileTopicStore(tmp_path).get_topic("long")
    assert report.status == "no_change"
    assert memory.body == original
    assert memory.metadata.version == 1
    assert "".join(_request_body(call) for call in model.calls) == original
    assert all(len(_request_body(call)) <= 18_000 for call in model.calls)
