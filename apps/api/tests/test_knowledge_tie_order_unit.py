"""檢索同分時的先後只由內容決定：同一批文件重新匯入（識別碼全部更換）後，取得的來源與順序必須相同。"""

from hashlib import sha256
from itertools import permutations
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from src.knowledge_auth import AuthorizedChunk, AuthorizedPublication
from src.knowledge_search import retrieve_authorized_candidates

TENANT = uuid4()


def retrieve(rows, top_k, order, hidden=()):
    """`rows` 為（內容、分數）；`order` 決定版本 UUID 的大小與向量庫回傳的先後，模擬不同次匯入。"""
    ids = {content: UUID(int=1000 + rank) for rank, content in enumerate(order)}
    pubs = [AuthorizedPublication(ids[c], ids[c], 1, ids[c], 1, "m") for c in order]
    scores = dict(rows)
    hits = [{"id": str(ids[c]), "score": scores[c], "payload": {
        "tenant_id": str(TENANT), "document_id": str(ids[c]), "version_id": str(ids[c]), "build_id": str(ids[c]),
        "chunk_index": 0}} for c in order]
    content_of = {value: key for key, value in ids.items()}

    def verify(_db, refs, *, strict_all):
        assert strict_all is False
        # 受控函式依送入順序回傳，並略過已無權限的內容。
        return [AuthorizedChunk(r.version_id, r.version_id, 1, r.build_id, 1, 0, 1, 1, content_of[r.version_id],
                                sha256(content_of[r.version_id].encode()).hexdigest(), r.point_id)
                for r in refs if content_of[r.version_id] not in hidden]
    authority = SimpleNamespace(list_publications=lambda _db: pubs, verify_chunks=verify)
    embedder = SimpleNamespace(embed_query=lambda *_, **__: SimpleNamespace(
        dense=[0.0], sparse=SimpleNamespace(indices=[1], values=[1.0])))
    store = SimpleNamespace(query_hybrid=lambda **_: hits)
    found = retrieve_authorized_candidates(None, SimpleNamespace(tenant_id=TENANT), None, "q", top_k, embedder,
                                           lambda *_: store, authority)
    return [(item.chunk.content, item.score) for item in found]


ROWS = [("甲", 0.5), ("乙", 0.5), ("丙", 0.5), ("丁", 0.9), ("戊", 0.1)]


@pytest.mark.parametrize("top_k", [2, 3, 5])
def test_tied_sources_do_not_depend_on_generated_ids(top_k):
    results = {tuple(retrieve(ROWS, top_k, order)) for order in permutations([content for content, _ in ROWS])}
    assert len(results) == 1


def test_score_still_decides_first_and_ties_follow_content_hash():
    found = retrieve(ROWS, 5, [content for content, _ in ROWS])
    tied = sorted("甲乙丙", key=lambda content: sha256(content.encode()).hexdigest())
    assert found == [("丁", 0.9), *((content, 0.5) for content in tied), ("戊", 0.1)]


def test_revoked_source_is_replaced_by_the_next_one():
    order = [content for content, _ in ROWS]
    assert [content for content, _ in retrieve(ROWS, 2, order, hidden={"丁"})] == [
        content for content, _ in retrieve(ROWS, 3, order)][1:]
