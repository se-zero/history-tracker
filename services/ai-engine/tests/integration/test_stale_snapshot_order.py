"""
옛 스냅샷 가드 통합 검증 — 이슈·문서 이벤트의 도착 순서가 뒤집혀도 최종 상태가 같은지.

이슈·문서 이벤트는 "그 시점의 전체 상태(스냅샷)"다. 재시도로 옛 이벤트가 새 이벤트보다 늦게
도착하면 옛 상태가 새 상태를 덮던 것을, 저장 쿼리가 노드의 occurredAt과 이벤트의 occurredAt을
비교해 막는다. 이 스크립트는 실제 Neo4j(docker, localhost:7687)에 graph.event_handler.handle()을
실행해 다음을 확인한다. OpenAI 불필요 — resolve_actor·embed_text·embed_batch만 가짜로 바꾼다.
  1. 새→옛 / 옛→새 두 순서의 최종 스냅샷이 같다 (속성은 새 값, 담당자는 새 이벤트 기준)
  2. 옛 이벤트라도 누적 쓰기(CHILD_OF·EDITED)는 유지된다
  3. 같은 이벤트를 두 번 처리해도 상태·엣지 수가 그대로다
  4. 속성만 써진 뒤 같은 시각 재시도는 교체형 쓰기(담당자)를 마저 채운다
  5. 처음 보는 노드·occurredAt 없는 부모 pre-node는 가드에 막히지 않는다
  6. 초 단위로 저장된 시각과 밀리초 단위 이벤트 시각의 비교가 정확하다

실행:
  cd services/ai-engine
  PYTHONPATH=. python tests/integration/test_stale_snapshot_order.py

종료 코드: 0 통과 / 1 실패
"""

import asyncio
import sys
import uuid
from contextlib import ExitStack
from unittest.mock import patch

from graph.builder import (
    close_driver,
    delete_project_graph,
    get_driver,
    upsert_document,
    upsert_issue,
)
from graph.event_handler import handle

T_OLD = "2026-07-01T10:00:00Z"
T_NEW = "2026-07-01T10:05:00Z"
ISSUE_SOURCE = "JIRA"
DOC_SOURCE = "NOTION"


class CaseResult:
    def __init__(self, name: str):
        self.name = name
        self.failures: list[str] = []

    def assert_(self, condition: bool, msg: str):
        if not condition:
            self.failures.append(msg)

    def report(self) -> bool:
        if self.failures:
            print(f"  ❌ FAIL — {self.name}")
            for f in self.failures:
                print(f"     • {f}")
            return False
        print(f"  ✅ PASS — {self.name}")
        return True


# ── 가짜 OpenAI·Actor 판정 ────────────────────────────────────────────────

async def _fake_resolve_actor(actor, source, store, event):
    """Actor를 (project_id, actor id)로 단순 MERGE한다 — 동일인 판단·LLM 없음."""
    pid = event["projectId"]
    actor_uuid = f"{pid}:{actor['id']}"
    async with get_driver().session() as session:
        await session.run(
            "MERGE (a:Actor {uuid: $uuid}) "
            "ON CREATE SET a.project_id = $pid, a.name = $name",
            uuid=actor_uuid, pid=pid, name=actor.get("name") or actor["id"],
        )
    return {"uuid": actor_uuid}


async def _fake_embed_text(_text):
    return []


async def _fake_embed_batch(texts):
    return [[] for _ in texts]


def _patched():
    """handle()이 OpenAI 없이 돌도록 세 함수를 바꾼다."""
    stack = ExitStack()
    stack.enter_context(patch("graph.event_handler.resolve_actor", _fake_resolve_actor))
    stack.enter_context(patch("graph.event_handler.embed_text", _fake_embed_text))
    stack.enter_context(patch("graph.event_handler.embed_batch", _fake_embed_batch))
    return stack


async def _make_actor(pid: str, actor_id: str) -> str:
    return (await _fake_resolve_actor(
        {"id": actor_id, "name": actor_id}, ISSUE_SOURCE, None, {"projectId": pid},
    ))["uuid"]


# ── 이벤트 생성 ──────────────────────────────────────────────────────────

def _issue_event(pid, *, occurred_at, title, status="Open", status_category="open",
                 closed_at=None, assignee=None, external_id="ISSUE-1", parent=None):
    refs = {"assignees": [{"id": assignee, "name": assignee}] if assignee else []}
    if parent:
        refs["parentExternalId"] = parent
        refs["parentIssueKey"] = f"KEY-{parent}"
    return {
        "nodeType": "Issue", "source": ISSUE_SOURCE, "projectId": pid, "occurredAt": occurred_at,
        "actor": {"id": "author", "name": "author"},
        "properties": {
            "external_id": external_id, "issue_key": f"KEY-{external_id}", "title": title,
            "body": f"본문 {title}", "status": status, "status_category": status_category,
            "closed_at": closed_at, "created_at": "2026-06-01T00:00:00Z",
            "issue_type": "Task", "priority": "High",
        },
        "refs": refs,
    }


def _document_event(pid, *, occurred_at, title, body, editor, external_id="page-1"):
    return {
        "nodeType": "Document", "source": DOC_SOURCE, "projectId": pid, "occurredAt": occurred_at,
        "actor": {"id": "author", "name": "author"},
        "properties": {
            "external_id": external_id, "title": title, "body": body,
            "url": f"https://notion.so/{external_id}", "created_at": "2026-06-01T00:00:00Z",
            "parent_type": "page_id", "parent_external_id": None,
        },
        "refs": {"editors": [{"id": editor, "name": editor}]},
    }


# ── 스냅샷 조회 ──────────────────────────────────────────────────────────

async def _rows(query: str, **params) -> list[dict]:
    async with get_driver().session() as session:
        result = await session.run(query, **params)
        return [dict(record) async for record in result]


def _strip(pid: str, uuids) -> list[str]:
    """Actor uuid에서 project id 접두사를 떼어 서로 다른 project의 스냅샷을 비교 가능하게 한다."""
    return sorted(u.removeprefix(f"{pid}:") for u in uuids)


async def _issue_snapshot(pid: str, external_id: str = "ISSUE-1") -> dict:
    rows = await _rows(
        """
        MATCH (i:Issue {project_id: $pid, source: $source, external_id: $eid})
        OPTIONAL MATCH (i)-[:ASSIGNED_TO]->(asg:Actor)
        OPTIONAL MATCH (cr:Actor)-[:CREATED]->(i)
        OPTIONAL MATCH (i)-[:CHILD_OF]->(par:Issue)
        RETURN i.title AS title, i.body AS body, i.status AS status,
               toString(i.occurredAt) AS occurred_at, toString(i.closedAt) AS closed_at,
               i.issue_key AS issue_key,
               [x IN collect(DISTINCT asg.uuid) WHERE x IS NOT NULL] AS assignees,
               count(DISTINCT cr) AS created_edges,
               [x IN collect(DISTINCT par.external_id) WHERE x IS NOT NULL] AS parents
        """,
        pid=pid, source=ISSUE_SOURCE, eid=external_id,
    )
    if not rows:
        return {}
    row = rows[0]
    row["assignees"] = _strip(pid, row["assignees"])
    return row


async def _issue_edge_counts(pid: str, external_id: str = "ISSUE-1") -> dict:
    rows = await _rows(
        """
        MATCH (i:Issue {project_id: $pid, source: $source, external_id: $eid})
        RETURN size([(a)-[:CREATED]->(i) | a]) AS created,
               size([(i)-[:ASSIGNED_TO]->(a) | a]) AS assigned
        """,
        pid=pid, source=ISSUE_SOURCE, eid=external_id,
    )
    return rows[0] if rows else {}


async def _document_snapshot(pid: str, external_id: str = "page-1") -> dict:
    rows = await _rows(
        """
        MATCH (d:Document {project_id: $pid, source: $source, external_id: $eid})
        OPTIONAL MATCH (ed:Actor)-[:EDITED]->(d)
        OPTIONAL MATCH (w:Actor)-[:WROTE]->(d)
        RETURN d.title AS title, d.body AS body, toString(d.occurredAt) AS occurred_at,
               [x IN collect(DISTINCT ed.uuid) WHERE x IS NOT NULL] AS editors,
               count(DISTINCT w) AS wrote_edges
        """,
        pid=pid, source=DOC_SOURCE, eid=external_id,
    )
    if not rows:
        return {}
    row = rows[0]
    row["editors"] = _strip(pid, row["editors"])
    sections = await _rows(
        """
        MATCH (s:DocumentSection {project_id: $pid, source: $source, document_external_id: $eid})
        RETURN s.ordinal AS ordinal, s.text AS text ORDER BY s.ordinal
        """,
        pid=pid, source=DOC_SOURCE, eid=external_id,
    )
    row["sections"] = [s["text"] for s in sections]
    return row


# ── 케이스: 이슈 ─────────────────────────────────────────────────────────

def _issue_new(pid):
    return _issue_event(pid, occurred_at=T_NEW, title="제목B", status="In Progress", assignee="Y")


def _issue_old(pid):
    return _issue_event(pid, occurred_at=T_OLD, title="제목A", status="Open", assignee="X")


async def _run_issue_order(order: str) -> tuple[str, dict]:
    """order가 'new_old'면 새→옛, 'old_new'면 옛→새로 처리하고 (pid, 스냅샷)을 돌려준다."""
    pid = f"test-stale-issue-{order}-{uuid.uuid4()}"
    events = [_issue_new(pid), _issue_old(pid)] if order == "new_old" else [_issue_old(pid), _issue_new(pid)]
    with _patched():
        for event in events:
            await handle(event)
    return pid, await _issue_snapshot(pid)


async def case_issue_new_then_old() -> CaseResult:
    r = CaseResult("이슈 새→옛: 속성은 새 값, 담당자는 Y만")
    pid = None
    try:
        pid, snap = await _run_issue_order("new_old")
        r.assert_(snap.get("title") == "제목B", f"title 기대 제목B, 실제 {snap.get('title')}")
        r.assert_(snap.get("status") == "In Progress", f"status 기대 In Progress, 실제 {snap.get('status')}")
        r.assert_((snap.get("occurred_at") or "").startswith("2026-07-01T10:05:00"),
                  f"occurredAt 기대 10:05, 실제 {snap.get('occurred_at')}")
        r.assert_(snap.get("assignees") == ["Y"], f"담당자 기대 [Y], 실제 {snap.get('assignees')}")
    finally:
        if pid:
            await delete_project_graph(pid)
    return r


async def case_issue_old_then_new_matches_reverse() -> CaseResult:
    r = CaseResult("이슈 옛→새: 최종 스냅샷이 새→옛과 같다")
    pids = []
    try:
        pid_a, snap_a = await _run_issue_order("new_old")
        pids.append(pid_a)
        pid_b, snap_b = await _run_issue_order("old_new")
        pids.append(pid_b)
        r.assert_(snap_a == snap_b, f"두 순서의 스냅샷이 달라야 하지 않음: 새→옛={snap_a} / 옛→새={snap_b}")
    finally:
        for pid in pids:
            await delete_project_graph(pid)
    return r


async def case_issue_same_event_twice() -> CaseResult:
    r = CaseResult("이슈 같은 이벤트 두 번: 상태·CREATED·ASSIGNED_TO 엣지 수 그대로")
    pid = f"test-stale-issue-twice-{uuid.uuid4()}"
    try:
        with _patched():
            await handle(_issue_new(pid))
            first, first_edges = await _issue_snapshot(pid), await _issue_edge_counts(pid)
            await handle(_issue_new(pid))
            second, second_edges = await _issue_snapshot(pid), await _issue_edge_counts(pid)
        r.assert_(first == second, f"스냅샷이 달라짐: {first} → {second}")
        r.assert_(first_edges == second_edges, f"엣지 수가 달라짐: {first_edges} → {second_edges}")
        r.assert_(second_edges.get("created") == 1, f"CREATED 1개 기대, 실제 {second_edges}")
        r.assert_(second_edges.get("assigned") == 1, f"ASSIGNED_TO 1개 기대, 실제 {second_edges}")
    finally:
        await delete_project_graph(pid)
    return r


async def case_issue_same_time_retry_fills_assignees() -> CaseResult:
    r = CaseResult("속성만 써진 뒤 같은 시각 재시도: 담당자가 붙는다")
    pid = f"test-stale-issue-retry-{uuid.uuid4()}"
    try:
        author_uuid = await _make_actor(pid, "author")
        # 앞선 시도가 upsert_issue까지만 하고 죽은 상태 — 담당자는 아직 없다.
        await upsert_issue(
            project_id=pid, source=ISSUE_SOURCE, external_id="ISSUE-1", issue_key="KEY-ISSUE-1",
            title="제목B", body="본문 제목B", status="In Progress", status_category="open",
            issue_type="Task", priority="High", occurred_at=T_NEW,
            created_at="2026-06-01T00:00:00Z", actor_uuid=author_uuid, embedding=[],
        )
        before = await _issue_snapshot(pid)
        r.assert_(before.get("assignees") == [], f"사전 상태에 담당자가 없어야 함: {before.get('assignees')}")
        with _patched():
            await handle(_issue_new(pid))
        after = await _issue_snapshot(pid)
        r.assert_(after.get("assignees") == ["Y"], f"같은 시각 재시도 후 담당자 기대 [Y], 실제 {after.get('assignees')}")
    finally:
        await delete_project_graph(pid)
    return r


async def case_issue_first_seen() -> CaseResult:
    r = CaseResult("이슈 처음 보는 노드: 저장된다")
    pid = f"test-stale-issue-first-{uuid.uuid4()}"
    try:
        with _patched():
            await handle(_issue_old(pid))
        snap = await _issue_snapshot(pid)
        r.assert_(snap.get("title") == "제목A", f"title 기대 제목A, 실제 {snap.get('title')}")
        r.assert_(snap.get("assignees") == ["X"], f"담당자 기대 [X], 실제 {snap.get('assignees')}")
        r.assert_(snap.get("created_edges") == 1, f"CREATED 1개 기대, 실제 {snap.get('created_edges')}")
    finally:
        await delete_project_graph(pid)
    return r


async def case_issue_empty_parent_prenode_filled() -> CaseResult:
    r = CaseResult("빈 부모 pre-node가 먼저 있어도 부모 이벤트가 속성을 채운다")
    pid = f"test-stale-issue-parent-{uuid.uuid4()}"
    try:
        with _patched():
            # 자식 이벤트 처리 → 부모 pre-node(issue_key만 있고 occurredAt 없음) 생성
            await handle(_issue_event(pid, occurred_at=T_OLD, title="자식", external_id="CHILD", parent="PARENT"))
            pre = await _issue_snapshot(pid, "PARENT")
            r.assert_(bool(pre) and pre.get("title") is None and pre.get("occurred_at") is None,
                      f"부모 pre-node가 속성 없이 있어야 함: {pre}")
            await handle(_issue_event(pid, occurred_at=T_NEW, title="부모", external_id="PARENT"))
        parent = await _issue_snapshot(pid, "PARENT")
        r.assert_(parent.get("title") == "부모", f"부모 title 기대 부모, 실제 {parent.get('title')}")
        r.assert_((parent.get("occurred_at") or "").startswith("2026-07-01T10:05:00"),
                  f"부모 occurredAt 기대 10:05, 실제 {parent.get('occurred_at')}")
    finally:
        await delete_project_graph(pid)
    return r


async def case_issue_closed_at_survives_stale_open() -> CaseResult:
    r = CaseResult("종료된 새 이슈 뒤 열린 옛 이벤트: closedAt 그대로")
    pid = f"test-stale-issue-closed-{uuid.uuid4()}"
    try:
        with _patched():
            await handle(_issue_event(
                pid, occurred_at=T_NEW, title="종료", status="Done", status_category="closed",
                closed_at=T_NEW,
            ))
            await handle(_issue_event(pid, occurred_at=T_OLD, title="열림", status="Open", status_category="open"))
        snap = await _issue_snapshot(pid)
        r.assert_((snap.get("closed_at") or "").startswith("2026-07-01T10:05:00"),
                  f"closedAt 기대 10:05 유지, 실제 {snap.get('closed_at')}")
        r.assert_(snap.get("title") == "종료", f"title 기대 종료, 실제 {snap.get('title')}")
    finally:
        await delete_project_graph(pid)
    return r


async def case_issue_stale_keeps_child_of() -> CaseResult:
    r = CaseResult("옛 이슈 이벤트의 parentExternalId: CHILD_OF는 생기고 속성은 새 값 그대로")
    pid = f"test-stale-issue-childof-{uuid.uuid4()}"
    try:
        with _patched():
            await handle(_issue_event(pid, occurred_at=T_NEW, title="제목B", assignee="Y"))
            await handle(_issue_event(pid, occurred_at=T_OLD, title="제목A", assignee="X", parent="PARENT"))
        snap = await _issue_snapshot(pid)
        r.assert_(snap.get("parents") == ["PARENT"], f"CHILD_OF 부모 기대 [PARENT], 실제 {snap.get('parents')}")
        r.assert_(snap.get("title") == "제목B", f"title 기대 제목B, 실제 {snap.get('title')}")
        r.assert_(snap.get("assignees") == ["Y"], f"담당자 기대 [Y], 실제 {snap.get('assignees')}")
    finally:
        await delete_project_graph(pid)
    return r


# ── 케이스: 문서 ─────────────────────────────────────────────────────────

def _doc_new(pid):
    return _document_event(pid, occurred_at=T_NEW, title="설계", body="# 새\n새 본문", editor="new-editor")


def _doc_old(pid):
    return _document_event(pid, occurred_at=T_OLD, title="설계", body="# 옛\n옛 본문", editor="old-editor")


async def _run_document_order(order: str) -> tuple[str, dict]:
    pid = f"test-stale-doc-{order}-{uuid.uuid4()}"
    events = [_doc_new(pid), _doc_old(pid)] if order == "new_old" else [_doc_old(pid), _doc_new(pid)]
    with _patched():
        for event in events:
            await handle(event)
    return pid, await _document_snapshot(pid)


async def case_document_orders() -> CaseResult:
    r = CaseResult("문서 새→옛 / 옛→새: 본문·섹션은 새 값, EDITED는 둘 다, 두 스냅샷이 같다")
    pids = []
    try:
        pid_a, snap_a = await _run_document_order("new_old")
        pids.append(pid_a)
        pid_b, snap_b = await _run_document_order("old_new")
        pids.append(pid_b)
        for label, snap in (("새→옛", snap_a), ("옛→새", snap_b)):
            r.assert_(snap.get("body") == "# 새\n새 본문", f"{label}: body 기대 새 값, 실제 {snap.get('body')!r}")
            r.assert_(any("새 본문" in t for t in snap.get("sections", [])) and
                      not any("옛 본문" in t for t in snap.get("sections", [])),
                      f"{label}: 섹션은 새 본문만이어야 함, 실제 {snap.get('sections')}")
            r.assert_(snap.get("editors") == ["new-editor", "old-editor"],
                      f"{label}: EDITED 기대 [new-editor, old-editor], 실제 {snap.get('editors')}")
        r.assert_(snap_a == snap_b, f"두 순서의 스냅샷이 다름: 새→옛={snap_a} / 옛→새={snap_b}")
    finally:
        for pid in pids:
            await delete_project_graph(pid)
    return r


async def case_document_same_event_twice() -> CaseResult:
    r = CaseResult("문서 같은 이벤트 두 번: 섹션 수 그대로")
    pid = f"test-stale-doc-twice-{uuid.uuid4()}"
    try:
        with _patched():
            await handle(_doc_new(pid))
            first = await _document_snapshot(pid)
            await handle(_doc_new(pid))
            second = await _document_snapshot(pid)
        r.assert_(len(first.get("sections", [])) >= 1, f"섹션이 1개 이상 있어야 함: {first.get('sections')}")
        r.assert_(len(first.get("sections", [])) == len(second.get("sections", [])),
                  f"섹션 수가 달라짐: {first.get('sections')} → {second.get('sections')}")
        r.assert_(first == second, f"스냅샷이 달라짐: {first} → {second}")
    finally:
        await delete_project_graph(pid)
    return r


# ── 케이스: 시각 정밀도·반환값 ───────────────────────────────────────────

def _direct_issue_kwargs(pid, actor_uuid, occurred_at, title):
    return dict(
        project_id=pid, source=ISSUE_SOURCE, external_id="ISSUE-1", issue_key="KEY-ISSUE-1",
        title=title, body=title, status="Open", status_category="open", issue_type="Task",
        priority="High", occurred_at=occurred_at, created_at="2026-06-01T00:00:00Z",
        actor_uuid=actor_uuid, embedding=[],
    )


async def case_subsecond_precision() -> CaseResult:
    r = CaseResult("초 단위 저장 뒤 밀리초 이벤트: 10:04:59.500은 옛것, 10:05:00.500은 새것")
    pid = f"test-stale-precision-{uuid.uuid4()}"
    try:
        actor_uuid = await _make_actor(pid, "author")
        await upsert_issue(**_direct_issue_kwargs(pid, actor_uuid, "2026-07-01T10:05:00Z", "저장됨"))

        older = await upsert_issue(**_direct_issue_kwargs(pid, actor_uuid, "2026-07-01T10:04:59.500Z", "옛것"))
        r.assert_(older is not None and older.applied is False, f"10:04:59.500은 applied=False 기대, 실제 {older}")
        r.assert_((await _issue_snapshot(pid)).get("title") == "저장됨", "옛것이 속성을 덮었다")

        newer = await upsert_issue(**_direct_issue_kwargs(pid, actor_uuid, "2026-07-01T10:05:00.500Z", "새것"))
        r.assert_(newer is not None and newer.applied is True, f"10:05:00.500은 applied=True 기대, 실제 {newer}")
        r.assert_((await _issue_snapshot(pid)).get("title") == "새것", "새것이 속성을 쓰지 못했다")
    finally:
        await delete_project_graph(pid)
    return r


async def case_stale_return_value() -> CaseResult:
    r = CaseResult("옛 시각 직접 호출: applied=False, stored_occurred_at이 저장 시각으로 시작")
    pid = f"test-stale-return-{uuid.uuid4()}"
    try:
        actor_uuid = await _make_actor(pid, "author")
        await upsert_issue(**_direct_issue_kwargs(pid, actor_uuid, T_NEW, "저장됨"))
        issue_result = await upsert_issue(**_direct_issue_kwargs(pid, actor_uuid, T_OLD, "옛것"))
        r.assert_(issue_result is not None and issue_result.applied is False,
                  f"이슈 applied=False 기대, 실제 {issue_result}")
        r.assert_(issue_result is not None and (issue_result.stored_occurred_at or "").startswith("2026-07-01T10:05:00"),
                  f"이슈 stored_occurred_at 기대 10:05로 시작, 실제 {getattr(issue_result, 'stored_occurred_at', None)}")

        doc_kwargs = dict(
            project_id=pid, source=DOC_SOURCE, external_id="page-1", title="저장됨", body="본문",
            url="https://notion.so/page-1", created_at=None, parent_type="", parent_external_id=None,
            actor_uuid=actor_uuid,
        )
        await upsert_document(occurred_at=T_NEW, **doc_kwargs)
        doc_result = await upsert_document(occurred_at=T_OLD, **doc_kwargs)
        r.assert_(doc_result is not None and doc_result.applied is False,
                  f"문서 applied=False 기대, 실제 {doc_result}")
        r.assert_(doc_result is not None and (doc_result.stored_occurred_at or "").startswith("2026-07-01T10:05:00"),
                  f"문서 stored_occurred_at 기대 10:05로 시작, 실제 {getattr(doc_result, 'stored_occurred_at', None)}")
    finally:
        await delete_project_graph(pid)
    return r


CASES = [
    case_issue_new_then_old,
    case_issue_old_then_new_matches_reverse,
    case_issue_same_event_twice,
    case_issue_same_time_retry_fills_assignees,
    case_issue_first_seen,
    case_issue_empty_parent_prenode_filled,
    case_issue_closed_at_survives_stale_open,
    case_issue_stale_keeps_child_of,
    case_document_orders,
    case_document_same_event_twice,
    case_subsecond_precision,
    case_stale_return_value,
]


async def main() -> None:
    print("=" * 70)
    print("옛 스냅샷 가드 통합 검증 — 이슈·문서 도착 순서")
    print("=" * 70)

    results: list[CaseResult] = []
    for case in CASES:
        print(f"\n▶ {case.__name__}")
        try:
            results.append(await case())
        except Exception as e:
            res = CaseResult(case.__name__)
            res.assert_(False, f"예외 발생: {type(e).__name__}: {e}")
            results.append(res)

    print("\n" + "=" * 70)
    for res in results:
        res.report()
    passed = sum(1 for res in results if not res.failures)
    failed = len(results) - passed
    print("=" * 70)
    print(f"결과: {passed} PASS / {failed} FAIL / {len(results)} 총")

    await close_driver()
    sys.exit(0 if failed == 0 else 1)


if __name__ == "__main__":
    asyncio.run(main())
