from __future__ import annotations

import hashlib
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

import pytest

from hermes_topic_memory.core_dream import CoreDreamConsolidator, CoreDreamReport
from hermes_topic_memory.core_memory import CORE_DISPLAY_NAME, CORE_MAX_BODY_CHARS, CoreMemoryService
from hermes_topic_memory.mcp_protocol import McpProtocol
from hermes_topic_memory.memory_service import MemoryService, MemoryServiceError, tool_definitions
from hermes_topic_memory.panel_app import PanelApplication
from hermes_topic_memory.principal import Principal
from hermes_topic_memory.reader import ReaderRequest, ReaderResponse
from hermes_topic_memory.router import TopicRegistry
from hermes_topic_memory.store import FileTopicStore
from hermes_topic_memory.topic_admin import TopicAdminService
from hermes_topic_memory.wx_sso import WxGatewaySso, WxSsoConfig

_TOKEN = "core-dream-admin-token-DO-NOT-PERSIST"
_SECTIONS = ("称呼与身份", "家庭", "工作与角色", "环境与设备", "协作与沟通偏好", "全局硬规则")
_BODY = (
    "# Core / WhoAmI\n\n"
    "## 称呼与身份\n- 称呼主人为爸爸。\n\n"
    "## 家庭\n- 有两个孩子。\n\n"
    "## 工作与角色\n- 从事软件工程。\n\n"
    "## 环境与设备\n- 使用 Mac mini。\n\n"
    "## 协作与沟通偏好\n- 简体中文，简明沟通。\n\n"
    "## 全局硬规则\n- 不擅自部署。\n"
)
_UPDATED = _BODY.replace("Mac mini", "Mac mini 和 MacBook").replace("不擅自部署。", "不擅自部署；先验证再提交。")


class _Model:
    def __init__(self, proposal: Any = None, callback: Callable[[ReaderRequest], Any] | None = None) -> None:
        self.proposal = proposal if proposal is not None else {"action": "consolidate", "new_body": _BODY, "changes": ["提炼稳定主人背景。"]}
        self.callback = callback
        self.requests: list[ReaderRequest] = []

    def read(self, request: ReaderRequest) -> ReaderResponse:
        self.requests.append(request)
        if self.callback is not None:
            value = self.callback(request)
        elif request.prefix.startswith(("CORE DREAM EXTRACTION:", "CORE DREAM FACT REDUCTION:")):
            value = {"facts": ["称呼主人为爸爸。", "偏好简体中文。"]}
        else:
            value = self.proposal
        if isinstance(value, BaseException):
            raise value
        if isinstance(value, ReaderResponse):
            return value
        return ReaderResponse(answer=value if isinstance(value, str) else json.dumps(value, ensure_ascii=False), model="core-dream-test")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    data_root = tmp_path / "data"
    admin = TopicAdminService(data_root)
    admin.create_topic("alpha", "Alpha", (), "# Alpha\n- OWNER_ALPHA：称呼爸爸，偏好简体中文。\n")
    admin.create_topic("beta", "Beta", (), "# Beta\n- OWNER_BETA：有两个孩子，使用 Mac mini。\n")
    return data_root


def _reports(root: Path) -> list[dict[str, Any]]:
    path = root / "dream-reports/core-dream.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line] if path.exists() else []


def _files(root: Path, *, domain_only: bool = False) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*") if path.is_file()
        and (not domain_only or ("activity-log" not in path.relative_to(root).parts and path.name != "api-keys.json" and not path.name.endswith(".lock")))
    }


def _source(request: ReaderRequest) -> str:
    return request.prefix.split("\nSOURCE:\n", 1)[1].rsplit("\nEND SOURCE\n", 1)[0]


def _principal(role: str = "admin", mode: str = "api_key") -> Principal:
    return Principal(
        mode=mode, actor="sso:爸爸" if mode == "sso" else "token:env-admin" if mode == "env_token" else "key:agent(key_0123456789ab)",
        role=role, key_id="key_0123456789ab" if mode == "api_key" else None,
        allowed_topics=frozenset({"alpha"}) if mode == "api_key" else None,
    )


def _post(app: PanelApplication, path: str, payload: dict[str, Any], headers: dict[str, str] | None = None):
    response = app.dispatch("POST", path, headers=headers or {"Authorization": f"Bearer {_TOKEN}"}, body=json.dumps(payload).encode())
    return response, json.loads(response.body)


@pytest.mark.parametrize("present", [False, True])
def test_dry_run_proposes_without_any_write_or_committed_watermark(root: Path, present: bool) -> None:
    core = CoreMemoryService(root)
    if present:
        core.initialize(_BODY)
    model = _Model({"action": "consolidate", "new_body": _UPDATED, "changes": ["补充设备与规则。"]})
    engine = CoreDreamConsolidator(root, model)
    before = _files(root)
    first = engine.dream_core(dry_run=True)
    second = engine.dream_core(dry_run=True)
    assert first.status == second.status == "dry_run" and first.proposed_body == _UPDATED
    assert first.before_version == first.after_version == (1 if present else None)
    assert first.before_chars == (len(_BODY) if present else 0)
    assert first.after_chars == len(_UPDATED) and first.source_topics_count == 2
    assert "+++ core/after.md" in first.diff and "+- 使用 Mac mini 和 MacBook。" in first.diff
    assert first.changes == ("补充设备与规则。",)
    assert _files(root) == before and not _reports(root) and len(model.requests) == 2
    assert (core.get_optional() is not None) is present
    assert set(first.to_dict()) == {
        "status", "before_version", "after_version", "before_chars", "after_chars", "source_topics_count",
        "changes", "diff", "proposed_body", "dry_run", "corpus_watermark", "created_at", "error",
    }
    assert json.loads(json.dumps(first.to_dict()))["changes"] == ["补充设备与规则。"]


def test_initialize_is_versioned_and_immediate_unchanged_snapshot_skips_model(root: Path) -> None:
    model = _Model()
    engine = CoreDreamConsolidator(root, model)
    report = engine.dream_core()
    assert isinstance(report, CoreDreamReport) and report.status == "initialized"
    assert report.before_version is None and report.after_version == 1
    assert report.before_chars == 0 and report.after_chars == len(_BODY)
    assert report.proposed_body is None and report.error is None
    assert re.fullmatch(r"[a-f0-9]{64}", report.corpus_watermark)
    core = CoreMemoryService(root)
    assert core.get().body == _BODY and core.list_versions() == (1,)
    assert {topic.topic_id for topic in TopicRegistry.from_file(root / "topic-registry.json").topics} == {"alpha", "beta"}
    assert _reports(root) == [report.to_dict()]
    snapshot = _files(root)
    skipped = CoreDreamConsolidator(root, model).dream_core()
    assert skipped.status == "skipped_no_changes" and skipped.corpus_watermark == report.corpus_watermark
    assert skipped.before_version == skipped.after_version == 1
    assert not skipped.diff and not skipped.changes and skipped.proposed_body is None
    assert len(model.requests) == 1 and _files(root) == snapshot
    skipped_preview = engine.dream_core(dry_run=True)
    assert skipped_preview.status == "skipped_no_changes" and skipped_preview.proposed_body == _BODY
    assert len(model.requests) == 1 and _files(root) == snapshot


def test_replace_archives_previous_core_and_is_rollbackable(root: Path) -> None:
    core = CoreMemoryService(root)
    original = core.initialize(_BODY)
    report = CoreDreamConsolidator(root, _Model({"action": "consolidate", "new_body": _UPDATED, "changes": ["补充设备与规则。"]})).dream_core()
    assert report.status == "consolidated" and (report.before_version, report.after_version) == (1, 2)
    assert report.before_chars == len(_BODY) and report.after_chars == len(_UPDATED)
    assert core.read_version(original.metadata.version) == _BODY
    current = core.get()
    assert current.body == _UPDATED and core.list_versions() == (1, 2)
    restored = core.rollback(1, expected_version=current.metadata.version, expected_fingerprint=current.metadata.content_fingerprint, confirmation=CORE_DISPLAY_NAME)
    assert restored.body == _BODY and restored.metadata.version == 3 and core.read_version(2) == _UPDATED


@pytest.mark.parametrize("action", ["no_change", "consolidate"])
def test_no_change_commits_only_watermark_and_force_bypasses_skip(root: Path, action: str) -> None:
    core = CoreMemoryService(root)
    core.initialize(_BODY)
    model = _Model({"action": action, "new_body": _BODY if action == "consolidate" else "", "changes": ["unused change"]})
    engine = CoreDreamConsolidator(root, model)
    canonical = (root / "core-memory/memory.md").read_bytes()
    audit = (root / "operation-audit/core-memory.jsonl").read_bytes()
    first = engine.dream_core()
    assert first.status == "no_change" and first.before_version == first.after_version == 1
    assert first.changes == () and first.diff == "" and first.proposed_body is None
    assert engine.dream_core().status == "skipped_no_changes" and len(model.requests) == 1
    assert engine.dream_core(force=True).status == "no_change" and len(model.requests) == 2
    assert [item["status"] for item in _reports(root)] == ["no_change", "no_change"]
    assert core.list_versions() == (1,) and (root / "core-memory/memory.md").read_bytes() == canonical
    assert (root / "operation-audit/core-memory.jsonl").read_bytes() == audit


def test_manual_core_can_remain_unchanged_without_reformatting(root: Path) -> None:
    core = CoreMemoryService(root)
    core.initialize("# 人工背景\n爸爸偏好中文。\n")
    report = CoreDreamConsolidator(root, _Model({"action": "no_change"})).dream_core()
    assert report.status == "no_change" and core.get().metadata.version == 1
    assert core.get().body == "# 人工背景\n爸爸偏好中文。\n"


@pytest.mark.parametrize("mutation", ["topic_body", "topic_version", "topic_fingerprint", "core_body", "core_fingerprint", "membership", "archive"])
def test_changed_source_or_core_invalidates_committed_watermark(root: Path, mutation: str) -> None:
    model = _Model()
    engine = CoreDreamConsolidator(root, model)
    committed = engine.dream_core()
    assert engine.dream_core().status == "skipped_no_changes"
    store = FileTopicStore(root)
    core = CoreMemoryService(root)
    if mutation == "topic_body":
        memory = store.get_topic("alpha")
        store.update_topic("alpha", memory.body + "- 更喜欢明确证据。\n")
    elif mutation == "topic_version":
        memory = store.get_topic("alpha")
        store.update_topic("alpha", memory.body + "- 临时版本变更。\n")
        store.update_topic("alpha", memory.body)
    elif mutation in {"topic_fingerprint", "core_fingerprint"}:
        directory = root / ("topics/alpha" if mutation == "topic_fingerprint" else "core-memory")
        body = (directory / "memory.md").read_text(encoding="utf-8") + "\n- 偏好先确认风险。\n"
        metadata = json.loads((directory / "metadata.json").read_text())
        metadata["content_fingerprint"] = hashlib.sha256(body.encode()).hexdigest()
        (directory / "memory.md").write_text(body, encoding="utf-8")
        (directory / "metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
    elif mutation == "core_body":
        current = core.get()
        core.replace(_UPDATED, expected_version=current.metadata.version, expected_fingerprint=current.metadata.content_fingerprint)
    elif mutation == "membership":
        TopicAdminService(root).create_topic("gamma", "Gamma", (), "- 主人使用 Linux 服务器。\n")
    else:
        TopicAdminService(root).archive("beta", expected_version=1)
    model.proposal = {"action": "no_change"}
    result = engine.dream_core()
    assert result.status == "no_change" and result.corpus_watermark != committed.corpus_watermark and len(model.requests) == 2
    assert engine.dream_core().status == "skipped_no_changes" and len(model.requests) == 2


def test_watermark_is_sorted_and_ignores_registry_presentation_changes(root: Path) -> None:
    model = _Model()
    engine = CoreDreamConsolidator(root, model)
    committed = engine.dream_core()
    registry_path = root / "topic-registry.json"
    registry = json.loads(registry_path.read_text())
    registry["topics"].reverse()
    registry["topics"][0]["summary"] = "Changed display-only summary"
    registry_path.write_text(json.dumps(registry), encoding="utf-8")
    result = engine.dream_core()
    assert result.status == "skipped_no_changes" and result.corpus_watermark == committed.corpus_watermark and len(model.requests) == 1


def test_dry_run_error_and_partial_reports_never_advance_committed_watermark(root: Path) -> None:
    model = _Model()
    engine = CoreDreamConsolidator(root, model)
    engine.dream_core()
    FileTopicStore(root).update_topic("alpha", "- 爸爸新增了工程偏好。\n")
    preview = engine.dream_core(dry_run=True)
    assert preview.status == "dry_run"
    with engine.report_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(preview.to_dict()) + "\n")
        handle.write(json.dumps({**preview.to_dict(), "status": "error", "dry_run": False}) + "\n")
        handle.write(json.dumps({**preview.to_dict(), "status": "skipped_no_changes", "dry_run": False}) + "\n")
        handle.write("not-json\n[]\n{\"status\":\"initialized\"}\n")
    model.proposal = {"action": "no_change"}
    assert engine.dream_core().status == "no_change" and len(model.requests) == 3
    assert engine.dream_core().status == "skipped_no_changes"


@pytest.mark.parametrize("state", ["archived", "trashed"])
def test_inactive_topics_are_excluded_by_both_registry_and_canonical_state(root: Path, state: str) -> None:
    admin = TopicAdminService(root)
    admin.create_topic("registry-inactive", "Registry inactive", (), "REGISTRY_INACTIVE_PRIVATE")
    admin.create_topic("canonical-inactive", "Canonical inactive", (), "CANONICAL_INACTIVE_PRIVATE")
    registry_path = root / "topic-registry.json"
    registry = json.loads(registry_path.read_text())
    for topic in registry["topics"]:
        if topic["topic_id"] == "registry-inactive":
            topic["state"] = state
    registry_path.write_text(json.dumps(registry))
    metadata_path = root / "topics/canonical-inactive/metadata.json"
    metadata = json.loads(metadata_path.read_text())
    metadata["state"] = state
    metadata_path.write_text(json.dumps(metadata))
    model = _Model()
    report = CoreDreamConsolidator(root, model).dream_core(dry_run=True)
    assert report.status == "dry_run" and report.source_topics_count == 2
    assert "OWNER_ALPHA" in model.requests[0].prefix and "OWNER_BETA" in model.requests[0].prefix
    assert "REGISTRY_INACTIVE_PRIVATE" not in model.requests[0].prefix and "CANONICAL_INACTIVE_PRIVATE" not in model.requests[0].prefix


def test_missing_registry_and_no_change_cannot_initialize_ungrounded_core(tmp_path: Path) -> None:
    engine = CoreDreamConsolidator(tmp_path / "missing", _Model({"action": "no_change"}))
    report = engine.dream_core(dry_run=True)
    assert report.status == "error" and report.source_topics_count == 0
    assert report.before_version is None and report.after_version is None and not engine.data_root.exists()


def test_large_multitopic_corpus_extracts_every_topic_with_bounded_calls(root: Path) -> None:
    store = FileTopicStore(root)
    bodies = {
        "alpha": "# 日志\n" + "临时构建成功。\n" * 2_500 + "\nOWNER_FACT_A：主人偏好中文。\n",
        "beta": "# 状态\n" + "临时测试成功。\n" * 2_500 + "\nOWNER_FACT_B：主人有两个孩子。\n",
    }
    for topic, body in bodies.items():
        store.update_topic(topic, body)
    assert sum(map(len, bodies.values())) > 24_000

    def respond(request: ReaderRequest) -> dict[str, Any]:
        if request.prefix.startswith("CORE DREAM EXTRACTION:"):
            return {"facts": re.findall(r"OWNER_FACT_[AB]：[^\n]+", _source(request))}
        assert "OWNER_FACT_A" in request.prefix and "OWNER_FACT_B" in request.prefix
        return {"action": "consolidate", "new_body": _BODY, "changes": ["提炼跨 Topic 背景。"]}

    model = _Model(callback=respond)
    report = CoreDreamConsolidator(root, model).dream_core(dry_run=True)
    assert report.status == "dry_run"
    extraction = [request for request in model.requests if request.prefix.startswith("CORE DREAM EXTRACTION:")]
    assert len(extraction) >= 2 and len(model.requests) == len(extraction) + 1
    assert all(len(request.prompt) <= 20_000 for request in extraction)
    assert all(len(request.prompt) <= 24_000 for request in model.requests)
    for topic, body in bodies.items():
        assert "".join(_source(request) for request in extraction if f"TOPIC PROVENANCE: {topic}\n" in request.prefix) == body
    assert all(section in model.requests[-1].prefix for section in _SECTIONS)


def test_oversized_individual_topic_and_long_line_are_lossless_and_keep_tail_fact(root: Path) -> None:
    body = "中" * 75_000 + "\nOWNER_TAIL：主人禁止擅自部署。\n"
    FileTopicStore(root).update_topic("alpha", body)

    def respond(request: ReaderRequest) -> dict[str, Any]:
        if request.prefix.startswith("CORE DREAM EXTRACTION:"):
            return {"facts": ["OWNER_TAIL：主人禁止擅自部署。"] if "OWNER_TAIL" in _source(request) else []}
        assert "OWNER_TAIL" in request.prefix
        return {"action": "consolidate", "new_body": _BODY, "changes": []}

    model = _Model(callback=respond)
    result = CoreDreamConsolidator(root, model).dream_core(dry_run=True)
    assert result.status == "dry_run" and result.changes
    calls = [request for request in model.requests if "TOPIC PROVENANCE: alpha\n" in request.prefix]
    assert len(calls) >= 5 and all(len(request.prompt) <= 20_000 for request in calls)
    assert "".join(_source(request) for request in calls) == body and "OWNER_TAIL" in _source(calls[-1])


def test_huge_extracted_facts_are_reduced_in_bounded_batches_without_tail_loss(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERMES_TOPIC_MEMORY_DREAM_TIMEOUT_SECONDS", "425.5")
    FileTopicStore(root).update_topic("alpha", "# Long topic\n" + "日志。\n" * 20_000)
    emitted: list[str] = []

    def respond(request: ReaderRequest) -> dict[str, Any]:
        if request.prefix.startswith("CORE DREAM EXTRACTION:"):
            marker = f"OWNER_FACT_{len(emitted) + 1:03d}"
            emitted.append(marker)
            return {"facts": [f"{marker}：" + "相关持久事实的重复描述" * 800]}
        if request.prefix.startswith("CORE DREAM FACT REDUCTION:"):
            return {"facts": [f"{marker}：主人稳定偏好。" for marker in dict.fromkeys(re.findall(r"OWNER_FACT_\d{3}", _source(request)))] or ["上一个事实的重复限定描述。"]}
        assert all(marker in request.prefix for marker in emitted)
        return {"action": "consolidate", "new_body": _BODY, "changes": ["保留所有不同主人偏好。"]}

    model = _Model(callback=respond)
    result = CoreDreamConsolidator(root, model).dream_core(dry_run=True)
    assert result.status == "dry_run" and len(emitted) >= 4
    reduction = [request for request in model.requests if request.prefix.startswith("CORE DREAM FACT REDUCTION:")]
    assert len(reduction) >= 2 and all(len(request.prompt) <= 20_000 for request in reduction)
    assert all(len(request.prompt) <= 24_000 for request in model.requests)
    assert all(any(marker in request.prefix for request in reduction) for marker in emitted)
    assert all(request.timeout_override == 425.5 for request in model.requests)


@pytest.mark.parametrize("discard", [False, True])
def test_noncontracting_or_empty_fact_reduction_fails_instead_of_truncating(root: Path, discard: bool) -> None:
    FileTopicStore(root).update_topic("alpha", "A" * 50_000)

    def respond(request: ReaderRequest) -> dict[str, Any]:
        if request.prefix.startswith("CORE DREAM FACT REDUCTION:") and discard:
            return {"facts": []}
        return {"facts": [_source(request)]}

    model = _Model(callback=respond)
    result = CoreDreamConsolidator(root, model).dream_core()
    assert result.status == "error" and CoreMemoryService(root).get_optional() is None
    assert not any(request.prefix.startswith("CORE DREAM SYNTHESIS:") for request in model.requests)
    assert all(len(request.prompt) <= 20_000 for request in model.requests)
    assert all(item["status"] == "error" for item in _reports(root))


@pytest.mark.parametrize("body", ["", " \n", "字" * (CORE_MAX_BODY_CHARS + 1), "# 缺少要求的节\n主人偏好中文。"])
def test_empty_oversized_or_wrong_section_output_cannot_become_core(root: Path, body: str) -> None:
    core = CoreMemoryService(root)
    core.initialize(_BODY)
    result = CoreDreamConsolidator(root, _Model({"action": "consolidate", "new_body": body, "changes": []})).dream_core()
    assert result.status == "error" and result.proposed_body is None and not result.diff and not result.changes
    assert core.get().body == _BODY and core.get().metadata.version == 1
    assert core.list_versions() == (1,) and _reports(root)[-1]["status"] == "error"


def test_exact_4000_character_core_is_accepted(root: Path) -> None:
    body = _BODY + "补" * (CORE_MAX_BODY_CHARS - len(_BODY))
    result = CoreDreamConsolidator(root, _Model({"action": "consolidate", "new_body": body, "changes": []})).dream_core()
    assert result.status == "initialized" and result.after_chars == 4_000
    assert CoreMemoryService(root).get().body == body


@pytest.mark.parametrize("credential", [
    "api_key=PRIVATE_API_CREDENTIAL", "password: PRIVATE_PASSWORD", "token=PRIVATE_TOKEN",
    "cookie: session=PRIVATE_COOKIE", '"OpenID": "o_PRIVATE_ID"', "密码：PRIVATE_PASSWORD_CN",
    "Bearer PRIVATE_BEARER", "sk-PRIVATE_READER_CREDENTIAL", "htm_" + "aB_09" * 8,
    "AKIAABCDEFGHIJKLMNOP", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signature",
    "-----BEGIN PRIVATE KEY-----\nPRIVATE_KEY_BYTES\n-----END PRIVATE KEY-----",
])
def test_secret_bearing_proposal_is_rejected_without_raw_error_or_report(root: Path, credential: str) -> None:
    core = CoreMemoryService(root)
    core.initialize(_BODY)
    result = CoreDreamConsolidator(root, _Model({"action": "consolidate", "new_body": _UPDATED + credential, "changes": []})).dream_core()
    assert result.status == "error" and result.proposed_body is None and result.diff == ""
    assert credential not in json.dumps(result.to_dict(), ensure_ascii=False)
    assert credential not in (root / "dream-reports/core-dream.jsonl").read_text()
    assert core.get().body == _BODY and core.list_versions() == (1,)


@pytest.mark.parametrize("stage", ["changes", "extraction", "unused_no_change"])
def test_secrets_in_changes_extracted_facts_or_unused_proposal_are_rejected(root: Path, stage: str) -> None:
    core = CoreMemoryService(root)
    core.initialize(_BODY)
    if stage == "extraction":
        FileTopicStore(root).update_topic("alpha", "日志。\n" * 10_000)

    def respond(request: ReaderRequest) -> dict[str, Any]:
        if request.prefix.startswith("CORE DREAM EXTRACTION:"):
            return {"facts": ["password=PRIVATE_EXTRACTED_SECRET"]}
        return {
            "action": "no_change" if stage == "unused_no_change" else "consolidate",
            "new_body": "password=PRIVATE_UNUSED_SECRET" if stage == "unused_no_change" else _UPDATED,
            "changes": ["token=PRIVATE_CHANGE_SECRET"] if stage == "changes" else [],
        }

    result = CoreDreamConsolidator(root, _Model(callback=respond)).dream_core()
    assert result.status == "error" and core.get().body == _BODY
    assert "PRIVATE_" not in json.dumps(result.to_dict())
    assert "PRIVATE_" not in (root / "dream-reports/core-dream.jsonl").read_text()


def test_credentials_in_sources_and_prior_manual_core_never_enter_preview_diff(root: Path) -> None:
    core = CoreMemoryService(root)
    core.initialize(_BODY + "\npassword=PRIOR_CORE_SECRET\n")
    FileTopicStore(root).update_topic("alpha", "- 称呼爸爸。\napi_key=TOPIC_SOURCE_SECRET\n")
    model = _Model({"action": "consolidate", "new_body": _UPDATED, "changes": []})
    preview = CoreDreamConsolidator(root, model).dream_core(dry_run=True)
    assert preview.status == "dry_run" and preview.proposed_body == _UPDATED
    assert "PRIOR_CORE_SECRET" not in preview.diff and "TOPIC_SOURCE_SECRET" not in model.requests[0].prompt
    assert "PRIOR_CORE_SECRET" not in model.requests[0].prompt and "[已移除敏感凭据]" in preview.diff
    committed = CoreDreamConsolidator(root, model).dream_core()
    assert committed.status == "consolidated"
    assert "PRIOR_CORE_SECRET" not in (root / "dream-reports/core-dream.jsonl").read_text()
    # Prior manual versions remain faithfully rollbackable, rather than rewritten.
    assert "PRIOR_CORE_SECRET" in core.read_version(1)


@pytest.mark.parametrize("proposal", ["not-json PRIVATE_SECRET", "[]", {"action": "invalid"}, {"action": "consolidate", "new_body": 2}, {"action": "consolidate", "new_body": _BODY, "changes": [2]}])
def test_malformed_model_output_returns_safe_error_without_core_mutation(root: Path, proposal: Any) -> None:
    result = CoreDreamConsolidator(root, _Model(proposal)).dream_core()
    assert result.status == "error" and CoreMemoryService(root).get_optional() is None
    assert result.before_version is None and result.after_version is None and result.proposed_body is None
    assert "PRIVATE_SECRET" not in json.dumps(result.to_dict())
    assert [item["status"] for item in _reports(root)] == ["error"]


@pytest.mark.parametrize("dry_run", [False, True])
def test_backend_exception_is_sanitized_and_dry_run_error_does_not_write(root: Path, dry_run: bool) -> None:
    core = CoreMemoryService(root)
    core.initialize(_BODY)
    model = _Model(callback=lambda request: RuntimeError("api_key=PRIVATE_BACKEND_SECRET"))
    before = _files(root)
    result = CoreDreamConsolidator(root, model).dream_core(dry_run=dry_run)
    assert result.status == "error" and result.error and "PRIVATE_BACKEND_SECRET" not in result.error
    assert core.get().body == _BODY and core.get().metadata.version == 1
    if dry_run:
        assert _files(root) == before
    else:
        assert "PRIVATE_BACKEND_SECRET" not in (root / "dream-reports/core-dream.jsonl").read_text()


@pytest.mark.parametrize("action", ["consolidate", "no_change", "initialize"])
def test_concurrent_manual_core_mutation_is_never_clobbered_or_marked_committed(root: Path, action: str) -> None:
    core = CoreMemoryService(root)
    if action != "initialize":
        core.initialize(_BODY)

    def respond(request: ReaderRequest) -> dict[str, Any]:
        if action == "initialize":
            core.initialize(_UPDATED)
        else:
            current = core.get()
            core.replace(_UPDATED, expected_version=current.metadata.version, expected_fingerprint=current.metadata.content_fingerprint)
        return {"action": "no_change" if action == "no_change" else "consolidate", "new_body": _BODY, "changes": []}

    result = CoreDreamConsolidator(root, _Model(callback=respond)).dream_core()
    assert result.status == "error" and "concurrently" in (result.error or "")
    assert core.get().body == _UPDATED and core.get().metadata.version == (1 if action == "initialize" else 2)
    assert all(item["status"] == "error" for item in _reports(root))
    assert CoreDreamConsolidator(root, _Model({"action": "no_change"})).dream_core().status == "no_change"


def test_same_version_concurrent_fingerprint_change_is_detected(root: Path) -> None:
    core = CoreMemoryService(root)
    core.initialize(_BODY)

    def respond(request: ReaderRequest) -> dict[str, Any]:
        directory = root / "core-memory"
        metadata = json.loads((directory / "metadata.json").read_text())
        metadata["content_fingerprint"] = hashlib.sha256(_UPDATED.encode()).hexdigest()
        (directory / "memory.md").write_text(_UPDATED, encoding="utf-8")
        (directory / "metadata.json").write_text(json.dumps(metadata))
        return {"action": "consolidate", "new_body": _BODY, "changes": []}

    result = CoreDreamConsolidator(root, _Model(callback=respond)).dream_core()
    assert result.status == "error" and core.get().body == _UPDATED
    assert core.get().metadata.version == 1 and core.list_versions() == (1,)


def test_concurrent_topic_write_remains_detectable_after_core_commit(root: Path) -> None:
    store = FileTopicStore(root)

    def respond(request: ReaderRequest) -> dict[str, Any]:
        store.update_topic("alpha", "- OWNER_NEW：主人新增设备。\n")
        return {"action": "consolidate", "new_body": _BODY, "changes": []}

    committed = CoreDreamConsolidator(root, _Model(callback=respond)).dream_core()
    assert committed.status == "initialized"
    followup_model = _Model({"action": "no_change"})
    followup = CoreDreamConsolidator(root, followup_model).dream_core()
    assert followup.status == "no_change" and followup.corpus_watermark != committed.corpus_watermark
    assert len(followup_model.requests) == 1 and "OWNER_NEW" in followup_model.requests[0].prefix
    assert CoreDreamConsolidator(root, followup_model).dream_core().status == "skipped_no_changes"


@pytest.mark.parametrize("present", [False, True])
def test_partial_report_append_failure_rolls_back_core_history_audit_and_watermark(root: Path, monkeypatch: pytest.MonkeyPatch, present: bool) -> None:
    core = CoreMemoryService(root)
    if present:
        CoreDreamConsolidator(root, _Model()).dream_core()
    canonical = {name: value for name, value in _files(root).items() if name.startswith(("core-memory/", "operation-audit/core-memory"))}
    engine = CoreDreamConsolidator(root, _Model({"action": "consolidate", "new_body": _UPDATED, "changes": []}))
    original = engine._append_report
    prior = _reports(root)

    def fail_after_write(report: CoreDreamReport) -> None:
        original(report)
        if report.status != "error":
            raise OSError("token=PRIVATE_REPORT_STORAGE_SECRET")

    monkeypatch.setattr(engine, "_append_report", fail_after_write)
    failed = engine.dream_core(force=True)
    assert failed.status == "error" and "PRIVATE_REPORT_STORAGE_SECRET" not in json.dumps(failed.to_dict())
    after = {name: value for name, value in _files(root).items() if name.startswith(("core-memory/", "operation-audit/core-memory"))}
    assert after == canonical and _reports(root) == [*prior, failed.to_dict()]
    assert (core.get_optional() is not None) is present
    retry = CoreDreamConsolidator(root, _Model({"action": "consolidate", "new_body": _UPDATED, "changes": []})).dream_core(force=True)
    assert retry.status == ("consolidated" if present else "initialized")


def test_concurrent_dreams_serialize_core_commits_and_keep_report_lines_intact(root: Path) -> None:
    barrier = threading.Barrier(2)

    def respond(request: ReaderRequest) -> dict[str, Any]:
        barrier.wait(timeout=5)
        return {"action": "consolidate", "new_body": _BODY, "changes": []}

    engines = [CoreDreamConsolidator(root, _Model(callback=respond)) for _ in range(2)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(engine.dream_core) for engine in engines]
        results = [future.result(timeout=10) for future in futures]
    assert sorted(report.status for report in results) == ["error", "initialized"]
    assert CoreMemoryService(root).get().metadata.version == 1
    assert sorted(item["status"] for item in _reports(root)) == ["error", "initialized"]
    assert CoreDreamConsolidator(root, _Model()).dream_core().status == "skipped_no_changes"


@pytest.mark.parametrize("override,expected", [(None, 240.0), ("375.5", 375.5), ("0", 240.0), ("-2", 240.0), ("nan", 240.0), ("inf", 240.0), ("not-a-number", 240.0)])
def test_dream_timeout_is_propagated_on_every_extraction_and_synthesis_call(root: Path, monkeypatch: pytest.MonkeyPatch, override: str | None, expected: float) -> None:
    if override is None:
        monkeypatch.delenv("HERMES_TOPIC_MEMORY_DREAM_TIMEOUT_SECONDS", raising=False)
    else:
        monkeypatch.setenv("HERMES_TOPIC_MEMORY_DREAM_TIMEOUT_SECONDS", override)
    FileTopicStore(root).update_topic("alpha", "长日志。\n" * 10_000)
    model = _Model()
    report = CoreDreamConsolidator(root, model).dream_core(dry_run=True)
    assert report.status == "dry_run" and len(model.requests) > 2
    assert all(request.timeout_override == expected for request in model.requests)
    assert ReaderRequest(prefix="", question="interactive").timeout_override is None


@pytest.mark.parametrize("role", ["read", "write"])
def test_memory_service_denies_nonadmin_before_corpus_or_model_access(root: Path, role: str) -> None:
    model = _Model()
    service = MemoryService(root, model)
    (root / "topic-registry.json").write_text("private corrupt registry")
    before = _files(root, domain_only=True)
    with pytest.raises(MemoryServiceError) as caught:
        service.call("core_dream", {"dry_run": True}, principal=_principal(role))
    assert caught.value.status == 403 and caught.value.code == "forbidden"
    assert not model.requests and _files(root, domain_only=True) == before
    events = service.activities.list()["items"]
    assert len(events) == 1 and events[0]["action"] == "core_dream" and events[0]["status"] == "denied"
    assert events[0]["actor"] == _principal(role).actor and events[0]["meta"]["key_id"] == _principal(role).key_id


@pytest.mark.parametrize("mode", ["api_key", "env_token", "sso"])
def test_service_admin_modes_consolidate_all_topics_and_log_once(root: Path, mode: str) -> None:
    model = _Model()
    service = MemoryService(root, model)
    principal = _principal(mode=mode)
    result = service.call("core_dream", {"dry_run": True}, principal=principal, source="mcp")
    assert result["status"] == "dry_run" and result["source_topics_count"] == 2
    assert "OWNER_ALPHA" in model.requests[0].prefix and "OWNER_BETA" in model.requests[0].prefix
    events = service.activities.list()["items"]
    assert len(events) == 1 and events[0]["action"] == "core_dream" and events[0]["source"] == "mcp"
    assert events[0]["actor"] == principal.actor and events[0]["meta"]["source_topics_count"] == 2
    assert service.activities.list(allowed_topics=frozenset({"alpha"}))["total"] == 0
    persisted = "".join(path.read_text() for path in (root / "activity-log").glob("*.jsonl"))
    assert _BODY not in persisted and "OWNER_BETA" not in persisted and "proposed_body" not in events[0]["meta"]


@pytest.mark.parametrize("role", ["read", "write", "admin"])
def test_mcp_generic_tool_dispatch_preserves_rbac_envelope_and_flat_report(root: Path, role: str) -> None:
    model = _Model()
    service = MemoryService(root, model)
    status, response = McpProtocol(service).dispatch(json.dumps({
        "jsonrpc": "2.0", "id": 7, "method": "tools/call",
        "params": {"name": "core_dream", "arguments": {"dry_run": True}},
    }).encode(), principal=_principal(role))
    assert status == 200 and response["id"] == 7 and "error" not in response
    result = response["result"]
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
    if role == "admin":
        assert result["isError"] is False and result["structuredContent"]["status"] == "dry_run"
        assert result["structuredContent"]["source_topics_count"] == 2
        assert "report" not in result["structuredContent"] and len(model.requests) == 1
    else:
        assert result["isError"] is True and result["structuredContent"]["error"]["code"] == "forbidden"
        assert not model.requests
    events = service.activities.list()["items"]
    assert len(events) == 1 and events[0]["action"] == "core_dream"
    definition = next(tool for tool in tool_definitions() if tool["name"] == "core_dream")
    assert definition["inputSchema"]["properties"] == {"dry_run": {"type": "boolean"}, "force": {"type": "boolean"}}


@pytest.mark.parametrize("role", ["read", "write", "admin", "env_token"])
def test_rest_core_dream_managed_roles_and_env_token_log_exactly_one_event(root: Path, role: str) -> None:
    model = _Model()
    app = PanelApplication(root, model, _TOKEN)
    if role == "env_token":
        secret = _TOKEN
        actor = "token:env-admin"
    else:
        record, secret = app.api_keys.create_key(name="core-agent", role=role, created_by="token:env-admin", allowed_topics=("alpha",))
        actor = f"key:{record.name}({record.key_id})"
    before = _files(root, domain_only=True)
    response, result = _post(app, "/api/v1/core/dream", {"dry_run": True}, {"Authorization": f"Bearer {secret}"})
    if role in {"read", "write"}:
        assert response.status == 403 and result["error"]["code"] == "forbidden" and not model.requests
    else:
        assert response.status == 200 and result["status"] == "dry_run" and result["source_topics_count"] == 2
        assert result["proposed_body"] == _BODY and "report" not in result
        assert "OWNER_ALPHA" in model.requests[0].prefix and "OWNER_BETA" in model.requests[0].prefix
    assert _files(root, domain_only=True) == before
    events = app.activities.list()["items"]
    assert len(events) == 1 and events[0]["action"] == "core_dream" and events[0]["source"] == "rest"
    assert events[0]["actor"] == actor
    assert events[0]["status"] == ("denied" if role in {"read", "write"} else "ok")
    assert secret not in json.dumps(events)


def test_rest_preview_then_confirmed_apply_refreshes_core_history_and_activity(root: Path) -> None:
    model = _Model()
    app = PanelApplication(root, model, _TOKEN)
    headers = {"Authorization": f"Bearer {_TOKEN}"}
    response, preview = _post(app, "/api/v1/core/dream", {"dry_run": True})
    assert response.status == 200 and preview["status"] == "dry_run"
    assert app.core_memory.get_optional() is None and not _reports(root)
    response, applied = _post(app, "/api/v1/core/dream", {"dry_run": False, "force": True})
    assert response.status == 200 and applied["status"] == "initialized" and applied["after_version"] == 1
    assert applied["proposed_body"] is None
    body = json.loads(app.dispatch("GET", "/api/core-memory/body", headers=headers).body)
    assert body["body"] == _BODY
    versions = json.loads(app.dispatch("GET", "/api/core-memory/versions", headers=headers).body)
    assert versions["items"][0]["version"] == 1
    response, skipped = _post(app, "/api/v1/core/dream", {})
    assert response.status == 200 and skipped["status"] == "skipped_no_changes" and len(model.requests) == 2
    events = app.activities.list(action="core_dream")["items"]
    assert len(events) == 3 and sum(event["status"] == "skipped" for event in events) == 1


def test_real_sso_session_can_preview_and_apply_core_dream_without_identity_leak(root: Path) -> None:
    secret = "private-wx-app-secret"

    def exchange(url: str, payload: dict[str, Any], headers: dict[str, str]):
        return 200, {
            "ok": True, "issuer": "https://gateway.example", "app": "topic-memory",
            "user": {"openid": "o_PRIVATE_OWNER", "unionid": "u_PRIVATE_OWNER", "nickname": "爸爸"},
            "sessionExpiresAt": 2_000_000_000,
        }

    sso = WxGatewaySso(WxSsoConfig(
        gateway_base="https://gateway.example", app_name="topic-memory", app_secret=secret,
        public_base_url="https://memory.example", allowed_openids=("o_PRIVATE_OWNER",),
    ), session_secret=_TOKEN, token_exchanger=exchange)
    model = _Model()
    app = PanelApplication(root, model, _TOKEN, wx_sso=sso, ui_mode="studio")
    login = app.dispatch("GET", "/api/sso/start")
    assert login.status == 302
    state = parse_qs(urlsplit(dict(login.headers)["Location"]).query)["state"][0]
    tx = next(value for key, value in login.headers if key == "Set-Cookie").split(";", 1)[0]
    callback = app.dispatch("GET", f"/api/sso/callback?code=one-time-code&state={state}&iss=https://gateway.example", headers={"Cookie": tx})
    assert callback.status == 303
    cookie = next(value for key, value in callback.headers if key == "Set-Cookie" and value.startswith("htm_session=")).split(";", 1)[0]
    before = {event["event_id"] for event in app.activities.list()["items"]}
    preview_response, preview = _post(app, "/api/v1/core/dream", {"dry_run": True}, {"Cookie": cookie})
    apply_response, applied = _post(app, "/api/v1/core/dream", {"dry_run": False, "force": True}, {"Cookie": cookie})
    assert preview_response.status == apply_response.status == 200
    assert preview["status"] == "dry_run" and applied["status"] == "initialized"
    events = [event for event in app.activities.list()["items"] if event["event_id"] not in before]
    assert len(events) == 2 and all(event["action"] == "core_dream" and event["actor"] == "sso:爸爸" for event in events)
    persisted = "".join(path.read_text() for path in (root / "activity-log").glob("*.jsonl"))
    for private in (secret, cookie.split("=", 1)[1], "o_PRIVATE_OWNER", "u_PRIVATE_OWNER", _TOKEN):
        assert private not in persisted
    assert all("o_PRIVATE_OWNER" not in request.prompt for request in model.requests)


@pytest.mark.parametrize("role", ["read", "write", "admin"])
def test_legacy_dream_listing_never_discloses_core_reports_and_scoped_activity_hides_global_event(root: Path, role: str) -> None:
    app = PanelApplication(root, _Model(), _TOKEN)
    _post(app, "/api/v1/core/dream", {"dry_run": False, "force": True})
    assert _reports(root)[0]["diff"]
    # Even a malformed Core report with a topic_id must not reach topic history.
    with (root / "dream-reports/core-dream.jsonl").open("a") as handle:
        handle.write(json.dumps({"topic_id": "alpha", "diff": "PRIVATE_CORE_REPORT", "created_at": "2099-01-01"}) + "\n")
    _, secret = app.api_keys.create_key(name="scoped-agent", role=role, created_by="token:env-admin", allowed_topics=("alpha",))
    headers = {"Authorization": f"Bearer {secret}"}
    response = app.dispatch("GET", "/api/dreams", headers=headers)
    assert response.status == 200 and json.loads(response.body) == {"items": []}
    assert "PRIVATE_CORE_REPORT" not in response.body.decode() and "称呼与身份" not in response.body.decode()
    response = app.dispatch("GET", "/api/activities?action=core_dream", headers=headers)
    assert response.status == 200 and json.loads(response.body)["total"] == 0
    response = app.dispatch("GET", "/api/dreams", headers={"Authorization": f"Bearer {_TOKEN}"})
    assert response.status == 200 and json.loads(response.body) == {"items": []}


@pytest.mark.parametrize("arguments", [{"dry_run": "true"}, {"force": 1}, {"topic": "alpha"}])
def test_core_dream_rejects_invalid_arguments_before_models_and_records_safe_error(root: Path, arguments: dict[str, Any]) -> None:
    model = _Model()
    service = MemoryService(root, model)
    with pytest.raises(MemoryServiceError) as caught:
        service.call("core_dream", arguments, principal=_principal())
    assert caught.value.code == "invalid_request" and not model.requests
    events = service.activities.list()["items"]
    assert len(events) == 1 and events[0]["action"] == "core_dream"
