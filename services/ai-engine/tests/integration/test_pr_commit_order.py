"""
PR·커밋 도착 순서 통합 검증 — PR이 자기 커밋보다 늦게 도착해도 최종 상태가 같은지.

PR과 그 PR에 든 커밋은 (PullRequest)-[:CONTAINS]->(ChangeSet)로 이어진다. 커밋은 PR 번호를 노드에
먼저 남기고(link_pr_to_changeset), PR은 도착할 때 번호가 남은 커밋을 찾아 연결한 뒤
(link_pr_to_changesets) 이슈 키·URL 이슈·문서 URL 참조를 커밋에 전파한다. 이 스크립트는 실제
Neo4j(docker, localhost:7687)에 graph.event_handler.handle()을 실행해 다음을 확인한다.
OpenAI 불필요 — resolve_actor·embed_text_batched만 가짜로 바꾼다(커밋의 files는 빈 배열이라 요약 LLM 없음).
  1. 커밋 → PR: CONTAINS와 전파 3종(이슈 키·URL 이슈 TRIGGERED_BY, 문서 REFERENCE)이 걸린다
  2. PR → 커밋: 위와 최종 상태가 같다
  3. 커밋 3개 → PR, 커밋 → PR → 커밋 순서도 모두 연결된다
  4. PR 없이 커밋만: 커밋에 pr_number가 남고 PullRequest 노드는 생기지 않는다
  5. prNumber 없는 커밋·다른 프로젝트의 같은 번호 PR은 연결되지 않는다
  6. PR 이벤트를 두 번 처리해도 CONTAINS가 중복되지 않고, 다시 연결할 커밋은 0개다
  7. prNumber를 실었던 커밋이 prNumber 없이 다시 와도 pr_number가 유지된다
  8. ensure_constraints()가 changeset_project_pr_number 인덱스를 만든다

실행:
  cd services/ai-engine && PYTHONPATH=. PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe tests/integration/test_pr_commit_order.py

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
)
from graph.event_handler import handle
from graph.schema import ensure_constraints

SOURCE = "GITHUB"
PR_NUMBER = 142
T_COMMIT = "2026-07-01T10:00:00Z"
T_PR = "2026-07-01T10:05:00Z"
NOTION_ID = "12345678-1234-1234-1234-123456789abc"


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


async def _fake_embed_text_batched(_text):
    return []


def _patched():
    """handle()이 OpenAI 없이 돌도록 두 함수를 바꾼다."""
    stack = ExitStack()
    stack.enter_context(patch("graph.event_handler.resolve_actor", _fake_resolve_actor))
    stack.enter_context(patch("graph.event_handler.embed_text_batched", _fake_embed_text_batched))
    return stack


# ── 이벤트 생성 ──────────────────────────────────────────────────────────

def _commit_event(pid, hash_, *, pr_number=str(PR_NUMBER)):
    """수집기는 prNumber를 문자열로 보낸다. pr_number=None이면 refs에 싣지 않는다."""
    refs = {"prNumber": pr_number} if pr_number is not None else {}
    return {
        "nodeType": "ChangeSet", "source": SOURCE, "projectId": pid, "occurredAt": T_COMMIT,
        "actor": {"id": "dev1", "name": "dev1"},
        "properties": {"hash": hash_, "message": f"커밋 {hash_}", "files": []},
        "refs": refs,
    }


def _pr_event(pid, *, number=PR_NUMBER):
    return {
        "nodeType": "PullRequest", "source": SOURCE, "projectId": pid, "occurredAt": T_PR,
        "actor": {"id": "dev1", "name": "dev1"},
        "properties": {
            "pr_number": number, "title": "PR 제목", "body": "PR 본문", "state": "merged",
            "base_branch": "main", "url": f"https://github.com/x/y/pull/{number}",
            "created_at": "2026-07-01T09:00:00Z",
        },
        "refs": {
            "issueKeys": ["HT-7"],
            "issueExternalRefs": [{"source": "ASANA", "externalId": "123"}],
            "documentExternalRefs": [{"source": "NOTION", "externalId": NOTION_ID}],
        },
    }


async def _run(events) -> None:
    with _patched():
        for event in events:
            await handle(event)


# ── 스냅샷 조회 ──────────────────────────────────────────────────────────

async def _rows(query: str, **params) -> list[dict]:
    async with get_driver().session() as session:
        result = await session.run(query, **params)
        return [dict(record) async for record in result]


async def _snapshot(pid: str) -> dict:
    """project id를 뺀 정렬 목록으로 순서가 다른 프로젝트끼리 비교할 수 있게 한다."""
    contains = await _rows(
        """
        MATCH (pr:PullRequest {project_id: $pid})-[:CONTAINS]->(c:ChangeSet)
        RETURN pr.pr_number AS pr_number, c.hash AS hash ORDER BY hash
        """,
        pid=pid,
    )
    triggered = await _rows(
        """
        MATCH (c:ChangeSet {project_id: $pid})-[r:TRIGGERED_BY]->(t)
        RETURN c.hash AS hash, t.issue_key AS issue_key, t.external_id AS external_id,
               r.source AS rel_source
        ORDER BY hash, issue_key, external_id
        """,
        pid=pid,
    )
    references = await _rows(
        """
        MATCH (c:ChangeSet {project_id: $pid})-[r:REFERENCE]->(t)
        RETURN c.hash AS hash, t.source AS target_source, t.external_id AS external_id,
               r.source AS rel_source
        ORDER BY hash, target_source, external_id
        """,
        pid=pid,
    )
    pr_numbers = await _rows(
        """
        MATCH (c:ChangeSet {project_id: $pid})
        RETURN c.hash AS hash, c.pr_number AS pr_number ORDER BY hash
        """,
        pid=pid,
    )
    return {
        "contains": [(r["pr_number"], r["hash"]) for r in contains],
        "triggered_by": [(r["hash"], r["issue_key"], r["external_id"], r["rel_source"]) for r in triggered],
        "reference": [(r["hash"], r["target_source"], r["external_id"], r["rel_source"]) for r in references],
        "commit_pr_numbers": [(r["hash"], r["pr_number"]) for r in pr_numbers],
    }


async def _count_contains(pid: str) -> int:
    rows = await _rows(
        "MATCH (:PullRequest {project_id: $pid})-[r:CONTAINS]->(:ChangeSet {project_id: $pid}) "
        "RETURN count(r) AS n",
        pid=pid,
    )
    return rows[0]["n"]


def _check_fully_linked(r: CaseResult, snap: dict, hashes: list[str], label: str) -> None:
    """각 커밋에 CONTAINS와 전파 3종이 모두 있는지 확인한다."""
    r.assert_(snap["contains"] == [(PR_NUMBER, h) for h in sorted(hashes)],
              f"{label}: CONTAINS 기대 {sorted(hashes)}, 실제 {snap['contains']}")
    for h in hashes:
        issue_key = [t for t in snap["triggered_by"] if t[0] == h and t[1] == "HT-7" and t[3] == "text"]
        external = [t for t in snap["triggered_by"] if t[0] == h and t[2] == "123" and t[3] == "text"]
        document = [t for t in snap["reference"] if t[0] == h and t[2] == NOTION_ID and t[3] == "text"]
        r.assert_(len(issue_key) == 1, f"{label}: {h} 이슈 키 TRIGGERED_BY 기대 1개, 실제 {snap['triggered_by']}")
        r.assert_(len(external) == 1, f"{label}: {h} URL 이슈 TRIGGERED_BY 기대 1개, 실제 {snap['triggered_by']}")
        r.assert_(len(document) == 1, f"{label}: {h} 문서 REFERENCE 기대 1개, 실제 {snap['reference']}")
    r.assert_(all(n == PR_NUMBER for _h, n in snap["commit_pr_numbers"]),
              f"{label}: 커밋 pr_number 기대 {PR_NUMBER}, 실제 {snap['commit_pr_numbers']}")


def _new_pid(tag: str) -> str:
    return f"test-pr-order-{tag}-{uuid.uuid4()}"


# ── 케이스 ───────────────────────────────────────────────────────────────

async def case_commit_then_pr() -> CaseResult:
    r = CaseResult("커밋 → PR: CONTAINS와 전파 3종이 걸린다")
    pid = _new_pid("c-p")
    try:
        await _run([_commit_event(pid, "aaa111"), _pr_event(pid)])
        _check_fully_linked(r, await _snapshot(pid), ["aaa111"], "커밋→PR")
    finally:
        await delete_project_graph(pid)
    return r


async def case_pr_then_commit_matches_reverse() -> CaseResult:
    r = CaseResult("PR → 커밋: 최종 상태가 커밋 → PR과 같다")
    pids = []
    try:
        pid_a, pid_b = _new_pid("a"), _new_pid("b")
        pids += [pid_a, pid_b]
        await _run([_commit_event(pid_a, "aaa111"), _pr_event(pid_a)])
        await _run([_pr_event(pid_b), _commit_event(pid_b, "aaa111")])
        snap_a, snap_b = await _snapshot(pid_a), await _snapshot(pid_b)
        _check_fully_linked(r, snap_b, ["aaa111"], "PR→커밋")
        r.assert_(snap_a == snap_b, f"두 순서의 스냅샷이 다름: 커밋→PR={snap_a} / PR→커밋={snap_b}")
    finally:
        for pid in pids:
            await delete_project_graph(pid)
    return r


async def case_three_commits_then_pr() -> CaseResult:
    r = CaseResult("커밋 3개 → PR: 3개 모두 CONTAINS + 전파")
    pid = _new_pid("three")
    hashes = ["aaa111", "bbb222", "ccc333"]
    try:
        await _run([_commit_event(pid, h) for h in hashes] + [_pr_event(pid)])
        _check_fully_linked(r, await _snapshot(pid), hashes, "커밋3→PR")
    finally:
        await delete_project_graph(pid)
    return r


async def case_commit_pr_commit() -> CaseResult:
    r = CaseResult("커밋 1개 → PR → 커밋 1개: 둘 다 연결")
    pid = _new_pid("c-p-c")
    hashes = ["aaa111", "bbb222"]
    try:
        await _run([_commit_event(pid, "aaa111"), _pr_event(pid), _commit_event(pid, "bbb222")])
        _check_fully_linked(r, await _snapshot(pid), hashes, "커밋→PR→커밋")
    finally:
        await delete_project_graph(pid)
    return r


async def case_commit_only_keeps_pr_number() -> CaseResult:
    r = CaseResult("PR 없이 커밋만: 커밋에 pr_number(정수)가 남고 PullRequest 노드는 없다")
    pid = _new_pid("only")
    try:
        await _run([_commit_event(pid, "aaa111")])
        rows = await _rows(
            "MATCH (c:ChangeSet {project_id: $pid, hash: 'aaa111'}) RETURN c.pr_number AS n", pid=pid,
        )
        r.assert_(len(rows) == 1 and rows[0]["n"] == PR_NUMBER and isinstance(rows[0]["n"], int),
                  f"pr_number 기대 정수 {PR_NUMBER}, 실제 {rows}")
        prs = await _rows("MATCH (pr:PullRequest {project_id: $pid}) RETURN count(pr) AS n", pid=pid)
        r.assert_(prs[0]["n"] == 0, f"PullRequest 노드가 없어야 함, 실제 {prs[0]['n']}개")
    finally:
        await delete_project_graph(pid)
    return r


async def case_commit_without_pr_number_not_linked() -> CaseResult:
    r = CaseResult("prNumber 없는 커밋 → PR: 연결되지 않고 pr_number 속성도 없다")
    pid = _new_pid("nopr")
    try:
        await _run([_commit_event(pid, "aaa111", pr_number=None), _pr_event(pid)])
        snap = await _snapshot(pid)
        r.assert_(snap["contains"] == [], f"CONTAINS가 없어야 함, 실제 {snap['contains']}")
        r.assert_(snap["commit_pr_numbers"] == [("aaa111", None)],
                  f"pr_number 속성이 없어야 함, 실제 {snap['commit_pr_numbers']}")
        r.assert_(snap["triggered_by"] == [] and snap["reference"] == [],
                  f"전파가 없어야 함: {snap['triggered_by']} / {snap['reference']}")
    finally:
        await delete_project_graph(pid)
    return r


async def case_other_project_same_number() -> CaseResult:
    r = CaseResult("같은 PR 번호의 다른 프로젝트: 연결되지 않는다")
    pid_a, pid_b = _new_pid("proj-a"), _new_pid("proj-b")
    try:
        await _run([_commit_event(pid_a, "aaa111"), _pr_event(pid_b)])
        for pid in (pid_a, pid_b):
            snap = await _snapshot(pid)
            r.assert_(snap["contains"] == [], f"{pid}: CONTAINS가 없어야 함, 실제 {snap['contains']}")
            r.assert_(snap["triggered_by"] == [] and snap["reference"] == [],
                      f"{pid}: 전파가 없어야 함: {snap['triggered_by']} / {snap['reference']}")
    finally:
        await delete_project_graph(pid_a)
        await delete_project_graph(pid_b)
    return r


async def case_pr_twice_no_duplicates() -> CaseResult:
    # 이 함수가 없는 변경 전 코드로 돌려도 다른 케이스는 실행되도록 여기서 import한다.
    from graph.builder import link_pr_to_changesets

    r = CaseResult("커밋 → PR → PR: CONTAINS 중복 없음, 다시 연결할 커밋은 0개")
    pid = _new_pid("twice")
    try:
        await _run([_commit_event(pid, "aaa111"), _pr_event(pid), _pr_event(pid)])
        r.assert_(await _count_contains(pid) == 1, f"CONTAINS 기대 1개, 실제 {await _count_contains(pid)}")
        linked = await link_pr_to_changesets(pid, PR_NUMBER)
        r.assert_(linked == 0, f"link_pr_to_changesets 기대 0, 실제 {linked}")
        r.assert_(await _count_contains(pid) == 1, "직접 호출 뒤 CONTAINS가 중복됐다")
    finally:
        await delete_project_graph(pid)
    return r


async def case_pr_number_survives_resend_without_it() -> CaseResult:
    r = CaseResult("prNumber 실은 커밋이 prNumber 없이 다시 와도 pr_number 유지, PR 도착 뒤 연결")
    pid = _new_pid("resend")
    try:
        await _run([
            _commit_event(pid, "aaa111"),
            _commit_event(pid, "aaa111", pr_number=None),
            _pr_event(pid),
        ])
        _check_fully_linked(r, await _snapshot(pid), ["aaa111"], "재전송")
    finally:
        await delete_project_graph(pid)
    return r


async def case_index_created() -> CaseResult:
    r = CaseResult("ensure_constraints() 후 changeset_project_pr_number 인덱스가 있다")
    await ensure_constraints()
    rows = await _rows("SHOW INDEXES YIELD name RETURN name")
    names = {row["name"] for row in rows}
    r.assert_("changeset_project_pr_number" in names,
              "changeset_project_pr_number 인덱스가 없다")
    return r


CASES = [
    case_commit_then_pr,
    case_pr_then_commit_matches_reverse,
    case_three_commits_then_pr,
    case_commit_pr_commit,
    case_commit_only_keeps_pr_number,
    case_commit_without_pr_number_not_linked,
    case_other_project_same_number,
    case_pr_twice_no_duplicates,
    case_pr_number_survives_resend_without_it,
    case_index_created,
]


async def main() -> None:
    print("=" * 70)
    print("PR·커밋 도착 순서 통합 검증")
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
