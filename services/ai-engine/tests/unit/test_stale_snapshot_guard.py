"""옛 스냅샷 가드 단위 테스트 (오프라인).

이슈·문서 이벤트는 "그 시점의 전체 상태(스냅샷)"다. 재시도로 옛 이벤트가 새 이벤트보다 늦게
도착해도 옛 상태가 새 상태를 덮지 않도록, 저장 쿼리가 노드의 occurredAt과 이벤트의 occurredAt을
비교해 이벤트가 더 이르면 속성을 쓰지 않고 그 사실을 돌려준다. 핸들러는 그 결과를 보고 교체형
쓰기(담당자 목록 교체·문서 섹션 교체)만 건너뛰고 누적형 쓰기는 그대로 실행한다.

SnapshotWrite 타입은 import하지 않는다 — 반환값의 속성(applied·stored_occurred_at)만 검사한다.
"""

import asyncio
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from graph.document_chunker import DocumentSection
from graph.event_handler import handle
from graph.writes import upsert_document, upsert_issue

STALE_AT = "2026-07-01T00:05:00Z"
_GUARD_OPENER = "FOREACH (_ IN CASE WHEN applied THEN [1] ELSE [] END |"
_STALE_LOG_PHRASE = "옛 스냅샷 건너뜀"


class _FakeResult:
    def __init__(self, record=None):
        self._record = record

    async def single(self):
        return self._record


class _FakeSession:
    def __init__(self, records=None):
        self.calls = []
        self._records = list(records or [])

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def run(self, query, **params):
        self.calls.append((query, params))
        return _FakeResult(self._records.pop(0) if self._records else None)


class _FakeDriver:
    def __init__(self, session):
        self._session = session

    def session(self):
        return self._session


def _split_guard_block(query: str) -> tuple[str, str]:
    """FOREACH 가드 블록 본문과, 본문을 뺀 나머지 쿼리를 돌려준다.

    FOREACH 의 여는 괄호부터 괄호 짝을 세어 닫는 괄호 위치를 찾는다.
    """
    start = query.index(_GUARD_OPENER)
    open_paren = start + len("FOREACH ")
    assert query[open_paren] == "("
    body_start = start + len(_GUARD_OPENER)
    depth = 0
    for pos in range(open_paren, len(query)):
        if query[pos] == "(":
            depth += 1
        elif query[pos] == ")":
            depth -= 1
            if depth == 0:
                return query[body_start:pos], query[:start] + query[pos + 1:]
    raise AssertionError("FOREACH 블록의 닫는 괄호를 찾지 못했다")


def _issue_kwargs():
    return dict(
        project_id="p1", source="JIRA", external_id="100", issue_key="HT-1", title="제목", body="본문",
        status="Done", status_category="closed", issue_type="Task", priority="High",
        occurred_at="2026-07-01T00:00:00Z", created_at="2026-06-01T00:00:00Z",
        closed_at="2026-07-01T00:00:00Z", actor_uuid="actor-1", embedding=[0.1],
    )


def _document_kwargs():
    return dict(
        project_id="p1", source="NOTION", external_id="page-1", title="제목", body="본문",
        url="https://notion.so/page-1", occurred_at="2026-07-01T00:00:00Z",
        created_at="2026-06-01T00:00:00Z", parent_type="page_id", parent_external_id="parent-1",
        actor_uuid="actor-1",
    )


def _run_upsert(fn, kwargs, records=None):
    session = _FakeSession(records=records)
    with patch("graph.writes.get_driver", return_value=_FakeDriver(session)):
        result = asyncio.run(fn(**kwargs))
    return session, result


class UpsertIssueGuardQueryTest(unittest.TestCase):
    def _query(self):
        session, _ = _run_upsert(upsert_issue, _issue_kwargs())
        return session.calls[0][0]

    def test_query_declares_stored_time_applied_flag_and_return(self):
        query = self._query()
        self.assertIn("i.occurredAt AS stored_at", query)
        self.assertIn("coalesce(i.occurredAt <= datetime($occurred_at), true) AS applied", query)
        self.assertIn(_GUARD_OPENER, query)
        self.assertIn("RETURN applied, toString(stored_at) AS stored_occurred_at", query)

    def test_all_property_sets_are_inside_guard_block(self):
        body, rest = _split_guard_block(self._query())
        self.assertIn("SET i.issue_key", body)
        self.assertIn("i.occurredAt = datetime($occurred_at)", body)
        self.assertIn("i.embedding", body)
        self.assertIn("i.closedAt", body)
        self.assertNotIn("SET ", rest)

    def test_author_merge_is_outside_and_after_guard_block(self):
        query = self._query()
        body, rest = _split_guard_block(query)
        self.assertNotIn("MERGE (a)-[:CREATED]->(i)", body)
        self.assertIn("MERGE (a)-[:CREATED]->(i)", rest)
        self.assertGreater(query.index("MERGE (a)-[:CREATED]->(i)"), query.index(_GUARD_OPENER))


class UpsertIssueReturnTest(unittest.TestCase):
    def test_stale_record_returns_not_applied_with_stored_time(self):
        _, result = _run_upsert(
            upsert_issue, _issue_kwargs(),
            records=[{"applied": False, "stored_occurred_at": STALE_AT}],
        )
        self.assertFalse(result.applied)
        self.assertEqual(result.stored_occurred_at, STALE_AT)

    def test_applied_record_returns_applied(self):
        _, result = _run_upsert(
            upsert_issue, _issue_kwargs(),
            records=[{"applied": True, "stored_occurred_at": STALE_AT}],
        )
        self.assertTrue(result.applied)

    def test_missing_record_is_treated_as_applied(self):
        _, result = _run_upsert(upsert_issue, _issue_kwargs(), records=[None])
        self.assertTrue(result.applied)


class UpsertDocumentGuardQueryTest(unittest.TestCase):
    def _query(self):
        session, _ = _run_upsert(upsert_document, _document_kwargs())
        return session.calls[0][0]

    def test_query_declares_stored_time_applied_flag_and_return(self):
        query = self._query()
        self.assertIn("d.occurredAt AS stored_at", query)
        self.assertIn("coalesce(d.occurredAt <= datetime($occurred_at), true) AS applied", query)
        self.assertIn(_GUARD_OPENER, query)
        self.assertIn("RETURN applied, toString(stored_at) AS stored_occurred_at", query)

    def test_all_property_sets_are_inside_guard_block(self):
        body, rest = _split_guard_block(self._query())
        self.assertIn("SET d.title", body)
        self.assertIn("d.body", body)
        self.assertIn("d.occurredAt = datetime($occurred_at)", body)
        self.assertNotIn("SET ", rest)

    def test_author_merge_is_outside_and_after_guard_block(self):
        query = self._query()
        body, rest = _split_guard_block(query)
        self.assertNotIn("MERGE (a)-[:WROTE]->(d)", body)
        self.assertIn("MERGE (a)-[:WROTE]->(d)", rest)
        self.assertGreater(query.index("MERGE (a)-[:WROTE]->(d)"), query.index(_GUARD_OPENER))


class UpsertDocumentReturnTest(unittest.TestCase):
    def test_stale_record_returns_not_applied_with_stored_time(self):
        _, result = _run_upsert(
            upsert_document, _document_kwargs(),
            records=[{"applied": False, "stored_occurred_at": STALE_AT}],
        )
        self.assertFalse(result.applied)
        self.assertEqual(result.stored_occurred_at, STALE_AT)

    def test_applied_record_returns_applied(self):
        _, result = _run_upsert(
            upsert_document, _document_kwargs(),
            records=[{"applied": True, "stored_occurred_at": STALE_AT}],
        )
        self.assertTrue(result.applied)

    def test_missing_record_is_treated_as_applied(self):
        _, result = _run_upsert(upsert_document, _document_kwargs(), records=[None])
        self.assertTrue(result.applied)


def _stale():
    return types.SimpleNamespace(applied=False, stored_occurred_at=STALE_AT)


def _fresh():
    return types.SimpleNamespace(applied=True, stored_occurred_at=None)


def _issue_event():
    return {
        "nodeType": "Issue",
        "source": "JIRA",
        "projectId": "project-1",
        "occurredAt": "2026-07-01T00:00:00Z",
        "actor": {"id": "creator", "name": "Creator", "email": "creator@example.com"},
        "properties": {
            "external_id": "JIRA-100", "issue_key": "HT-1", "title": "제목", "body": "본문",
            "status": "Open", "status_category": "open",
        },
        "refs": {
            "assignees": [{"id": "assignee", "name": "Assignee", "email": "assignee@example.com"}],
            "parentExternalId": "JIRA-1",
            "parentIssueKey": "HT-0",
        },
    }


def _document_event():
    return {
        "nodeType": "Document",
        "source": "NOTION",
        "projectId": "project-1",
        "occurredAt": "2026-07-01T00:00:00Z",
        "actor": {"id": "creator", "name": "Creator", "email": "creator@example.com"},
        "properties": {
            "external_id": "page-1", "title": "인증 설계", "body": "# 토큰\n갱신 정책",
            "url": "https://www.notion.so/page-1", "created_at": "2026-06-01T00:00:00Z",
            "parent_type": "page_id", "parent_external_id": "parent-1",
        },
        "refs": {
            "editors": [{"id": "editor", "name": "Editor", "email": "editor@example.com"}],
            "issueKeys": ["HT-1"],
            "issueExternalRefs": [{"source": "ASANA", "externalId": "task-1"}],
        },
    }


class _IssueHarness:
    """이슈 이벤트를 mock 위에서 실행하고 mock들을 모아 둔다."""

    def __init__(self, upsert_result):
        self.upsert = AsyncMock(return_value=upsert_result)
        self.absorb = AsyncMock()
        self.parent = AsyncMock()
        self.assignees = AsyncMock()
        self.resolve = AsyncMock(side_effect=[{"uuid": "creator-uuid"}, {"uuid": "assignee-uuid"}])

    def run(self, event):
        with patch("graph.event_handler.builder.upsert_issue", self.upsert), \
             patch("graph.event_handler.builder.absorb_issue_stub", self.absorb), \
             patch("graph.event_handler.builder.link_issue_to_parent", self.parent), \
             patch("graph.event_handler.builder.set_issue_assignees", self.assignees), \
             patch("graph.event_handler.resolve_actor", self.resolve), \
             patch("graph.event_handler.make_neo4j_actor_store", return_value="STORE"), \
             patch("graph.event_handler.embed_text", AsyncMock(return_value=[])):
            asyncio.run(handle(event))


class _DocumentHarness:
    """문서 이벤트를 mock 위에서 실행하고 mock들을 모아 둔다."""

    def __init__(self, upsert_result):
        self.upsert = AsyncMock(return_value=upsert_result)
        self.replace = AsyncMock()
        self.editors = AsyncMock()
        self.parent = AsyncMock()
        self.issue_link = AsyncMock()
        self.external_issue_link = AsyncMock()
        self.embed = AsyncMock(return_value=[[0.1]])
        self.chunk = MagicMock(return_value=[DocumentSection("토큰", "갱신 정책")])
        self.resolve = AsyncMock(side_effect=[{"uuid": "creator-uuid"}, {"uuid": "editor-uuid"}])

    def run(self, event):
        with patch("graph.event_handler.builder.upsert_document", self.upsert), \
             patch("graph.event_handler.builder.replace_document_sections", self.replace), \
             patch("graph.event_handler.builder.set_document_editors", self.editors), \
             patch("graph.event_handler.builder.link_document_to_parent", self.parent), \
             patch("graph.event_handler.builder.link_issue_to_document", self.issue_link), \
             patch("graph.event_handler.builder.link_issue_external_to_document", self.external_issue_link), \
             patch("graph.event_handler.resolve_actor", self.resolve), \
             patch("graph.event_handler.make_neo4j_actor_store", return_value="STORE"), \
             patch("graph.event_handler.chunk_document", self.chunk), \
             patch("graph.event_handler.embed_batch", self.embed):
            asyncio.run(handle(event))


def _stale_log_records(captured):
    return [r for r in captured.records if _STALE_LOG_PHRASE in r.getMessage()]


class HandleStaleIssueTest(unittest.TestCase):
    def test_stale_event_skips_replacement_but_keeps_accumulating_writes(self):
        h = _IssueHarness(_stale())
        h.run(_issue_event())

        h.assignees.assert_not_awaited()
        # 작성자 resolve 1회만 — 담당자에 대한 resolve_actor는 부르지 않는다.
        self.assertEqual(h.resolve.await_count, 1)
        h.absorb.assert_awaited_once_with("project-1", "JIRA", "JIRA-100", "HT-1")
        h.parent.assert_awaited_once_with("project-1", "JIRA", "JIRA-100", "JIRA-1", "HT-0")

    def test_stale_event_logs_one_info_line_with_ids_and_both_times(self):
        h = _IssueHarness(_stale())
        with self.assertLogs("graph.event_handler", level="INFO") as captured:
            h.run(_issue_event())

        records = _stale_log_records(captured)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].levelname, "INFO")
        message = records[0].getMessage()
        self.assertIn("JIRA-100", message)
        self.assertIn("eventOccurredAt=2026-07-01T00:00:00Z", message)
        self.assertIn(f"storedOccurredAt={STALE_AT}", message)

    def test_applied_event_still_replaces_assignees(self):
        h = _IssueHarness(_fresh())
        h.run(_issue_event())

        h.assignees.assert_awaited_once_with("project-1", "JIRA", "JIRA-100", ["assignee-uuid"])
        self.assertEqual(h.resolve.await_count, 2)

    def test_applied_event_logs_no_stale_skip_line(self):
        # 건너뜀 로그 건수가 "몇 건 건너뛰었나"의 유일한 근거라, 정상 경로에서는 찍히면 안 된다.
        h = _IssueHarness(_fresh())
        with self.assertLogs("graph.event_handler", level="INFO") as captured:
            h.run(_issue_event())

        # 로그 캡처가 정상 경로의 로그("수신")를 실제로 모으고 있다 — 0건이 "못 잡아서"가 아니다.
        self.assertTrue(any("수신" in r.getMessage() for r in captured.records))
        self.assertEqual(_stale_log_records(captured), [])


class HandleStaleDocumentTest(unittest.TestCase):
    def test_stale_event_skips_section_replacement_but_keeps_accumulating_writes(self):
        h = _DocumentHarness(_stale())
        h.run(_document_event())

        h.replace.assert_not_awaited()
        h.embed.assert_not_awaited()
        h.chunk.assert_not_called()
        h.editors.assert_awaited_once_with("project-1", "NOTION", "page-1", ["editor-uuid"])
        h.parent.assert_awaited_once_with("project-1", "NOTION", "page-1", "parent-1")
        h.issue_link.assert_awaited_once_with("project-1", "HT-1", "NOTION", "page-1")
        h.external_issue_link.assert_awaited_once_with("project-1", "ASANA", "task-1", "NOTION", "page-1")

    def test_stale_event_logs_one_info_line_with_ids_and_both_times(self):
        h = _DocumentHarness(_stale())
        with self.assertLogs("graph.event_handler", level="INFO") as captured:
            h.run(_document_event())

        records = _stale_log_records(captured)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].levelname, "INFO")
        message = records[0].getMessage()
        self.assertIn("page-1", message)
        self.assertIn("eventOccurredAt=2026-07-01T00:00:00Z", message)
        self.assertIn(f"storedOccurredAt={STALE_AT}", message)

    def test_applied_event_still_replaces_sections(self):
        h = _DocumentHarness(_fresh())
        h.run(_document_event())

        h.replace.assert_awaited_once()
        self.assertEqual(
            h.replace.await_args.kwargs["sections"],
            [{"ordinal": 0, "heading_path": "토큰", "text": "갱신 정책", "embedding": [0.1]}],
        )

    def test_applied_event_logs_no_stale_skip_line(self):
        h = _DocumentHarness(_fresh())
        with self.assertLogs("graph.event_handler", level="INFO") as captured:
            h.run(_document_event())

        # 로그 캡처가 정상 경로의 로그("수신")를 실제로 모으고 있다 — 0건이 "못 잡아서"가 아니다.
        self.assertTrue(any("수신" in r.getMessage() for r in captured.records))
        self.assertEqual(_stale_log_records(captured), [])


if __name__ == "__main__":
    unittest.main()
