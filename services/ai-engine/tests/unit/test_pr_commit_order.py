"""PR·커밋 도착 순서 무관 연결 단위 테스트 (오프라인).

PR과 그 PR에 든 커밋은 (PullRequest)-[:CONTAINS]->(ChangeSet)로 이어진다. 커밋이 PR보다 먼저
도착하면 PR 노드가 없어 CONTAINS가 안 생기므로, 커밋 쪽은 PR 번호를 노드에 먼저 남기고
(link_pr_to_changeset), PR 쪽은 도착할 때 번호가 남은 커밋을 찾아 연결한 뒤(link_pr_to_changesets)
참조 전파를 돌린다.
"""

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from graph import schema, writes
from graph.event_handler import handle

_LOG_PHRASE = "먼저 도착한 커밋 연결"


class _FakeResult:
    def __init__(self, record=None):
        self._record = record

    async def single(self):
        return self._record


class _FakeSession:
    def __init__(self, record=None):
        self.calls = []
        self._record = record

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def run(self, query, **params):
        self.calls.append((query, params))
        return _FakeResult(self._record)


class _FakeDriver:
    def __init__(self, session):
        self._session = session

    def session(self):
        return self._session


def _run_write(fn, *args, record=None):
    session = _FakeSession(record=record)
    with patch("graph.writes.get_driver", return_value=_FakeDriver(session)):
        result = asyncio.run(fn(*args))
    return session, result


class LinkPrToChangesetQueryTest(unittest.TestCase):
    def _call(self):
        session, _ = _run_write(writes.link_pr_to_changeset, "p1", 7, "abc123")
        return session.calls[0]

    def test_sets_pr_number_on_changeset_before_matching_pull_request(self):
        query, _params = self._call()
        set_pos = query.find("c.pr_number")
        pr_match_pos = query.find("MATCH (pr:PullRequest")
        self.assertNotEqual(set_pos, -1, "커밋 노드에 pr_number를 남기는 SET이 없다")
        self.assertIn("SET c.pr_number", query)
        self.assertNotEqual(pr_match_pos, -1)
        # PR이 없을 때도 번호가 남으려면 SET이 PR MATCH보다 앞이어야 한다.
        self.assertLess(set_pos, pr_match_pos)

    def test_still_merges_contains_edge(self):
        query, _params = self._call()
        self.assertIn("MERGE (pr)-[:CONTAINS]->(c)", query)

    def test_passes_scope_and_identity_params(self):
        _query, params = self._call()
        self.assertEqual(params["project_id"], "p1")
        self.assertEqual(params["pr_number"], 7)
        self.assertEqual(params["hash"], "abc123")


class LinkPrToChangesetsQueryTest(unittest.TestCase):
    def test_both_nodes_are_scoped_by_project_and_pr_number_and_contains_is_merged(self):
        session, _ = _run_write(writes.link_pr_to_changesets, "p1", 7, record={"linked": 0})
        query, params = session.calls[0]

        self.assertIn("(pr:PullRequest {project_id: $project_id, pr_number: $pr_number})", query)
        self.assertIn("(c:ChangeSet {project_id: $project_id, pr_number: $pr_number})", query)
        self.assertIn("MERGE (pr)-[:CONTAINS]->(c)", query)
        self.assertEqual(params["project_id"], "p1")
        self.assertEqual(params["pr_number"], 7)

    def test_only_changesets_not_yet_linked_are_counted(self):
        session, _ = _run_write(writes.link_pr_to_changesets, "p1", 7, record={"linked": 0})
        query, _params = session.calls[0]
        # 이 조건이 없으면 PR이 중복 배달될 때마다 이미 연결된 커밋까지 세어 "먼저 도착한 커밋" 로그가 잘못 남는다.
        self.assertIn("WHERE NOT EXISTS { (pr)-[:CONTAINS]->(c) }", query)

    def test_returns_linked_count_from_record(self):
        _session, result = _run_write(writes.link_pr_to_changesets, "p1", 7, record={"linked": 3})
        self.assertEqual(result, 3)

    def test_returns_zero_when_no_record(self):
        _session, result = _run_write(writes.link_pr_to_changesets, "p1", 7, record=None)
        self.assertEqual(result, 0)


def _pr_event(refs=None, with_pr_number=True):
    props = {
        "title": "t", "body": "b", "state": "merged", "base_branch": "main",
        "url": "https://github.com/x/y/pull/7", "created_at": "2026-06-30T00:00:00Z",
    }
    if with_pr_number:
        props["pr_number"] = 7
    return {
        "nodeType": "PullRequest", "source": "GITHUB", "projectId": "p1",
        "occurredAt": "2026-07-01T00:00:00Z",
        "actor": {"id": "author1", "name": "Author One", "email": "author1@example.com"},
        "properties": props,
        "refs": {} if refs is None else refs,
    }


_FULL_REFS = {
    "issueKeys": ["HT-7"],
    "issueExternalRefs": [{"source": "ASANA", "externalId": "123"}],
    "documentExternalRefs": [{"source": "NOTION", "externalId": "page-1"}],
}


class _Harness:
    """PR 핸들러를 mock으로 돌리고 builder 호출 순서를 기록한다."""

    def __init__(self, linked=0):
        self.order = []
        self.upsert = self._mock("upsert_pull_request", None)
        self.link = self._mock("link_pr_to_changesets", linked)
        self.issues = self._mock("link_pr_changesets_to_issues", 0)
        self.externals = self._mock("link_pr_changesets_to_issue_externals", 0)
        self.documents = self._mock("link_pr_changesets_to_documents", 0)

    def _mock(self, name, return_value):
        async def side_effect(*_args, **_kwargs):
            self.order.append(name)
            return return_value
        return AsyncMock(side_effect=side_effect)

    def run(self, event):
        with patch("graph.event_handler.builder.upsert_pull_request", self.upsert), \
             patch("graph.event_handler.builder.link_pr_to_changesets", self.link), \
             patch("graph.event_handler.builder.link_pr_changesets_to_issues", self.issues), \
             patch("graph.event_handler.builder.link_pr_changesets_to_issue_externals", self.externals), \
             patch("graph.event_handler.builder.link_pr_changesets_to_documents", self.documents), \
             patch("graph.event_handler.resolve_actor", AsyncMock(return_value={"uuid": "author-uuid"})), \
             patch("graph.event_handler.make_neo4j_actor_store", return_value="STORE"):
            asyncio.run(handle(event))


class HandlePullRequestLinkOrderTest(unittest.TestCase):
    def test_links_earlier_changesets_with_int_pr_number(self):
        h = _Harness()
        h.run(_pr_event(refs=_FULL_REFS))
        h.link.assert_awaited_once_with("p1", 7)

    def test_called_between_upsert_and_propagation(self):
        h = _Harness()
        h.run(_pr_event(refs=_FULL_REFS))
        self.assertEqual(h.order, [
            "upsert_pull_request",
            "link_pr_to_changesets",
            "link_pr_changesets_to_issues",
            "link_pr_changesets_to_issue_externals",
            "link_pr_changesets_to_documents",
        ])

    def test_called_even_when_refs_are_empty(self):
        h = _Harness()
        h.run(_pr_event(refs={}))
        h.link.assert_awaited_once_with("p1", 7)
        h.issues.assert_not_awaited()

    def test_not_called_without_pr_number(self):
        h = _Harness()
        h.run(_pr_event(refs=_FULL_REFS, with_pr_number=False))
        h.upsert.assert_awaited_once()  # 핸들러가 실제로 돌았다
        h.link.assert_not_awaited()


class HandlePullRequestLinkLogTest(unittest.TestCase):
    def _records(self, linked):
        h = _Harness(linked=linked)
        with self.assertLogs("graph.event_handler", level="DEBUG") as captured:
            h.run(_pr_event(refs=_FULL_REFS))
        # 핸들러가 실제로 돌았고 로그 캡처가 동작한다 — 0건이 "못 잡아서"가 아니다.
        self.assertTrue(any("PullRequest 수신" in r.getMessage() for r in captured.records))
        return [r for r in captured.records if _LOG_PHRASE in r.getMessage()]

    def test_logs_info_line_with_pr_number_and_count_when_linked(self):
        records = self._records(linked=2)

        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record.levelname, "INFO")
        message = record.getMessage()
        self.assertIn("#7", message)
        self.assertIn("2개", message)
        self.assertIn("project=p1", message)

    def test_no_log_line_when_nothing_linked(self):
        self.assertEqual(self._records(linked=0), [])


class RangeIndexTest(unittest.TestCase):
    def test_changeset_project_pr_number_index_declared(self):
        entries = [
            (label, props) for _name, label, props in schema._RANGE_INDEXES
            if label == "ChangeSet" and props == ["project_id", "pr_number"]
        ]
        self.assertEqual(len(entries), 1)


if __name__ == "__main__":
    unittest.main()
