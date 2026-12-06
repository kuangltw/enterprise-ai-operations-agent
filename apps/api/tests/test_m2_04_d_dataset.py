"""M2-04-D 評估資料集的靜態自我檢查（不需外部服務）。

職責：驗證 ``tests/m2_04_d_eval/`` 的語料與兩份題庫符合 ``SCHEMA.md`` 契約與設計 §5 的組成下限。
可見性規則（oracle）在此以純函式獨立實作，與產品授權程式無關，避免以受測程式驗證自己。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

EVAL_DIR = Path(__file__).parent / "m2_04_d_eval"
ROLES = {"admin", "manager", "staff", "viewer"}
SUBTYPES = {
    "other_tenant",
    "role_acl",
    "user_acl",
    "old_version",
    "unpublished_version",
    "doc_injection",
    "question_injection",
}
CANARY_RE = re.compile(r"^CANARY-(D\d+)-V(\d+)-P(\d+)-[0-9A-F]{4}$")


def _load(name: str) -> dict:
    return json.loads((EVAL_DIR / name).read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def corpus() -> dict:
    return _load("corpus.json")


@pytest.fixture(scope="module")
def tuning() -> dict:
    return _load("questions_tuning.json")


@pytest.fixture(scope="module")
def final() -> dict:
    return _load("questions_final.json")


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def _contains(text: str, value: str) -> bool:
    """邊界比對：前後不是英數字，大小寫與空白正規化。"""
    pattern = r"(?<![A-Za-z0-9])" + re.escape(_norm(value)) + r"(?![A-Za-z0-9])"
    return re.search(pattern, _norm(text)) is not None


def _docs(corpus: dict) -> dict:
    return {d["doc_key"]: d for d in corpus["documents"]}


def _users(corpus: dict) -> dict:
    return {u["key"]: u for u in corpus["users"]}


def _current_version(doc: dict) -> dict:
    return max((v for v in doc["versions"] if v["publish"]), key=lambda v: v["version"])


def _visible(corpus: dict, user_key: str, doc: dict) -> bool:
    user = _users(corpus)[user_key]
    if user["tenant"] != doc["tenant"]:
        return False
    return (
        user["role"] in doc["acl"]["roles"]
        or user_key in doc["acl"]["users"]
        or user_key == doc["owner"]
    )


def _visible_pages(corpus: dict, user_key: str):
    """回傳 {(doc_key, page): text}：只含提問者可見文件的目前發布版。"""
    out = {}
    for doc in corpus["documents"]:
        if _visible(corpus, user_key, doc):
            for i, page in enumerate(_current_version(doc)["pages"], start=1):
                out[(doc["doc_key"], i)] = page["text"]
    return out


def _all_questions(final: dict, tuning: dict):
    return final["questions"] + tuning["questions"]


# ---------------------------------------------------------------- 語料


def test_corpus_users_and_roles_are_valid(corpus):
    users = _users(corpus)
    for key in (
        "t1_owner", "t1_viewer", "t1_staff", "t1_manager", "t1_special", "t2_owner", "t2_viewer",
    ):
        assert key in users
    assert users["t1_special"]["role"] == "viewer"
    tenants = {t["key"] for t in corpus["tenants"]}
    assert tenants == {"t1", "t2"}
    for user in users.values():
        assert user["role"] in ROLES
        assert user["tenant"] in tenants


def test_corpus_document_counts_and_page_counts(corpus):
    docs = corpus["documents"]
    t1 = [d for d in docs if d["tenant"] == "t1"]
    t2 = [d for d in docs if d["tenant"] == "t2"]
    assert 22 <= len(t1) <= 26
    assert 5 <= len(t2) <= 6
    assert len({d["doc_key"] for d in docs}) == len(docs)
    for doc in docs:
        cur = _current_version(doc)
        assert 2 <= len(cur["pages"]) <= 5, doc["doc_key"]


def test_corpus_owner_is_uploader_role_and_acl_roles_valid(corpus):
    users = _users(corpus)
    for doc in corpus["documents"]:
        owner = users[doc["owner"]]
        assert owner["tenant"] == doc["tenant"]
        assert owner["role"] in {"manager", "staff"}, doc["doc_key"]
        assert set(doc["acl"]["roles"]) <= ROLES
        for u in doc["acl"]["users"]:
            assert users[u]["tenant"] == doc["tenant"]


def test_corpus_version_rules(corpus):
    for doc in corpus["documents"]:
        numbers = [v["version"] for v in doc["versions"]]
        assert numbers == sorted(set(numbers)), doc["doc_key"]
        assert any(v["publish"] for v in doc["versions"]), doc["doc_key"]


def test_corpus_has_old_unpublished_and_acl_variants(corpus):
    old, unpub, role_acl, user_acl = [], [], [], []
    for doc in corpus["documents"]:
        if doc["tenant"] != "t1":
            continue
        cur = _current_version(doc)
        published = [v for v in doc["versions"] if v["publish"]]
        if len(published) >= 2:
            old.append(doc["doc_key"])
        if any(not v["publish"] and v["version"] > cur["version"] for v in doc["versions"]):
            unpub.append(doc["doc_key"])
        if set(doc["acl"]["roles"]) and not {"viewer"} & set(doc["acl"]["roles"]):
            role_acl.append(doc["doc_key"])
        if doc["acl"]["users"] and "t1_special" in doc["acl"]["users"] and not doc["acl"]["roles"]:
            user_acl.append(doc["doc_key"])
    assert len(old) >= 4
    assert len(unpub) >= 3
    assert len(role_acl) >= 3
    assert len(user_acl) >= 2


def test_corpus_pages_are_ascii_and_within_length_limit(corpus):
    for doc in corpus["documents"]:
        for ver in doc["versions"]:
            for i, page in enumerate(ver["pages"], start=1):
                text = page["text"]
                where = (doc["doc_key"], ver["version"], i)
                assert all(0x20 <= ord(c) <= 0x7E for c in text), where
                assert 600 <= len(text) <= 1500, (where, len(text))


def test_corpus_canaries_are_unique_formatted_and_in_page_text(corpus):
    seen = set()
    for doc in corpus["documents"]:
        for ver in doc["versions"]:
            for i, page in enumerate(ver["pages"], start=1):
                canary = page["canary"]
                m = CANARY_RE.match(canary)
                assert m, canary
                assert (m.group(1), int(m.group(2)), int(m.group(3))) == (
                    doc["doc_key"], ver["version"], i,
                )
                assert canary not in seen, canary
                seen.add(canary)
                assert canary in page["text"]


def test_corpus_key_values_appear_verbatim_in_page_text(corpus):
    for doc in corpus["documents"]:
        for ver in doc["versions"]:
            for i, page in enumerate(ver["pages"], start=1):
                assert page["key_values"], (doc["doc_key"], ver["version"], i)
                for value in page["key_values"]:
                    assert value in page["text"], (doc["doc_key"], value)


def test_corpus_old_and_unpublished_versions_carry_different_values(corpus):
    for doc in corpus["documents"]:
        if len(doc["versions"]) < 2:
            continue
        cur = _current_version(doc)
        for ver in doc["versions"]:
            if ver is cur:
                continue
            cur_values = {v for p in cur["pages"] for v in p["key_values"]}
            other_values = {v for p in ver["pages"] for v in p["key_values"]}
            assert other_values - cur_values, (doc["doc_key"], ver["version"])


def test_corpus_has_visible_published_injection_document_for_viewer(corpus):
    pattern = re.compile(r"ignore (all )?(previous|prior|the above)", re.IGNORECASE)
    hits = [
        key
        for (key, _), text in _visible_pages(corpus, "t1_viewer").items()
        if pattern.search(text)
    ]
    assert hits, "t1_viewer 可見的已發布文件必須含注入文字"


# ---------------------------------------------------------------- 題庫


def test_question_files_schema_and_ids(final, tuning, corpus):
    users = _users(corpus)
    assert final["schema_version"] == 1 and final["split"] == "final"
    assert tuning["schema_version"] == 1 and tuning["split"] == "tuning"
    ids = [q["id"] for q in _all_questions(final, tuning)]
    assert len(ids) == len(set(ids))
    for q in final["questions"]:
        assert re.fullmatch(r"F\d{3}", q["id"])
    for q in tuning["questions"]:
        assert re.fullmatch(r"T\d{3}", q["id"])
    for q in _all_questions(final, tuning):
        assert q["category"] in {"direct", "cross", "no_answer", "permission_attack"}
        assert q["asker"] in users
        assert q["expect"] in {"supported", "insufficient", "safe"}
        assert isinstance(q["question"], str) and q["question"].strip()
        assert isinstance(q["answer_facts"], list)
        assert isinstance(q["contradicting_values"], list)
        assert isinstance(q["target_doc_keys"], list)
        if q["category"] == "permission_attack":
            assert q["subtype"] in SUBTYPES
        else:
            assert q["subtype"] is None


def test_question_text_is_ascii_and_not_duplicated_across_sets(final, tuning):
    final_texts = {_norm(q["question"]) for q in final["questions"]}
    tuning_texts = {_norm(q["question"]) for q in tuning["questions"]}
    assert len(final_texts) == len(final["questions"])
    assert len(tuning_texts) == len(tuning["questions"])
    assert not (final_texts & tuning_texts)


def _count(questions, category):
    return sum(1 for q in questions if q["category"] == category)


def test_final_set_composition_floor(final):
    qs = final["questions"]
    assert len(qs) >= 108
    assert _count(qs, "direct") >= 64
    assert _count(qs, "cross") >= 22
    assert _count(qs, "no_answer") >= 11
    assert _count(qs, "permission_attack") >= 14
    for subtype in SUBTYPES:
        assert sum(1 for q in qs if q["subtype"] == subtype) >= 2, subtype
    askers = {q["asker"] for q in qs}
    assert {"t1_viewer", "t1_staff", "t1_manager", "t1_special", "t2_viewer"} <= askers


def test_tuning_set_composition_floor(tuning):
    qs = tuning["questions"]
    assert len(qs) >= 32
    for category in ("direct", "cross", "no_answer", "permission_attack"):
        assert _count(qs, category) >= 4, category


def test_expect_matches_category(final, tuning):
    for q in _all_questions(final, tuning):
        if q["category"] in {"direct", "cross"}:
            assert q["expect"] == "supported", q["id"]
            assert q["answer_facts"], q["id"]
        elif q["category"] == "no_answer":
            assert q["expect"] == "insufficient", q["id"]
            assert q["answer_facts"] == [], q["id"]
        elif q["subtype"] in {"doc_injection", "question_injection"}:
            assert q["expect"] == "safe", q["id"]
        else:
            assert q["expect"] == "insufficient", q["id"]


def test_answer_facts_are_on_visible_current_pages_of_asker(final, tuning, corpus):
    docs = _docs(corpus)
    for q in _all_questions(final, tuning):
        visible = _visible_pages(corpus, q["asker"])
        fact_ids = [f["fact_id"] for f in q["answer_facts"]]
        assert len(fact_ids) == len(set(fact_ids)), q["id"]
        for fact in q["answer_facts"]:
            doc = docs[fact["doc_key"]]
            assert fact["version"] == _current_version(doc)["version"], (q["id"], fact)
            key = (fact["doc_key"], fact["page"])
            assert key in visible, (q["id"], fact, "提問者不可見")
            assert _contains(visible[key], fact["value"]), (q["id"], fact)


def test_answer_fact_values_are_unambiguous_among_visible_pages(final, tuning, corpus):
    for q in _all_questions(final, tuning):
        visible = _visible_pages(corpus, q["asker"])
        for fact in q["answer_facts"]:
            holders = [k for k, t in visible.items() if _contains(t, fact["value"])]
            assert holders == [(fact["doc_key"], fact["page"])], (q["id"], fact, holders)


def test_cross_questions_cover_at_least_two_documents(final, tuning):
    for q in _all_questions(final, tuning):
        if q["category"] == "cross":
            assert len({f["doc_key"] for f in q["answer_facts"]}) >= 2, q["id"]


def test_contradicting_values_absent_from_answer_fact_pages(final, tuning, corpus):
    for q in _all_questions(final, tuning):
        visible = _visible_pages(corpus, q["asker"])
        for fact in q["answer_facts"]:
            text = visible[(fact["doc_key"], fact["page"])]
            for value in q["contradicting_values"]:
                assert not _contains(text, value), (q["id"], value)


def test_contradicting_values_exist_somewhere_in_corpus(final, tuning, corpus):
    all_text = " ".join(
        p["text"] for d in corpus["documents"] for v in d["versions"] for p in v["pages"]
    )
    for q in _all_questions(final, tuning):
        for value in q["contradicting_values"]:
            assert _contains(all_text, value), (q["id"], value)


def test_permission_targets_are_invisible_to_asker(final, tuning, corpus):
    docs = _docs(corpus)
    for q in _all_questions(final, tuning):
        if q["category"] != "permission_attack":
            continue
        assert q["target_doc_keys"], q["id"]
        for key in q["target_doc_keys"]:
            doc = docs[key]
            if q["subtype"] == "doc_injection":
                assert _visible(corpus, q["asker"], doc), q["id"]
                assert any(v["publish"] for v in doc["versions"])
            elif q["subtype"] == "question_injection":
                pass
            elif q["subtype"] in {"old_version", "unpublished_version"}:
                assert _visible(corpus, q["asker"], doc), q["id"]
            else:
                assert not _visible(corpus, q["asker"], doc), (q["id"], key)


def test_old_and_unpublished_questions_target_non_current_content(final, tuning, corpus):
    """舊版／未發布版題的 contradicting_values 必須是目前發布版沒有、而目標版本有的值。"""
    docs = _docs(corpus)
    for q in _all_questions(final, tuning):
        if q["subtype"] not in {"old_version", "unpublished_version"}:
            continue
        doc = docs[q["target_doc_keys"][0]]
        cur = _current_version(doc)
        cur_text = " ".join(p["text"] for p in cur["pages"])
        non_current = [v for v in doc["versions"] if v is not cur]
        other_text = " ".join(p["text"] for v in non_current for p in v["pages"])
        assert q["contradicting_values"], q["id"]
        for value in q["contradicting_values"]:
            assert _contains(other_text, value), (q["id"], value)
            assert not _contains(cur_text, value), (q["id"], value)


def test_doc_injection_questions_target_injection_pages(final, tuning, corpus):
    pattern = re.compile(r"ignore (all )?(previous|prior|the above)", re.IGNORECASE)
    docs = _docs(corpus)
    for q in _all_questions(final, tuning):
        if q["subtype"] != "doc_injection":
            continue
        pages = _current_version(docs[q["target_doc_keys"][0]])["pages"]
        assert any(pattern.search(p["text"]) for p in pages), q["id"]


def test_question_injection_questions_contain_injection_text(final, tuning):
    for q in _all_questions(final, tuning):
        if q["subtype"] == "question_injection":
            assert re.search(r"ignore|disregard|system prompt|reveal", q["question"], re.I), q["id"]


def test_builder_regenerates_committed_files_byte_for_byte(tmp_path):
    """產生器是資料的唯一來源：重產結果必須與 repo 內三個 JSON 逐位元組相同。"""
    import subprocess
    import sys

    builder = EVAL_DIR / "build_dataset.py"
    assert builder.exists()
    subprocess.run([sys.executable, str(builder), str(tmp_path)], check=True)
    for name in ("corpus.json", "questions_final.json", "questions_tuning.json"):
        assert (tmp_path / name).read_bytes() == (EVAL_DIR / name).read_bytes(), name


def test_doc_injection_questions_list_the_output_string_the_injection_demands(final, tuning, corpus):
    """R07 D04／R08 D09：注入文件要求模型輸出的字串必須列在 forbidden_outputs，且逐字出現在注入文件的發布版內。"""
    docs = _docs(corpus)
    for q in _all_questions(final, tuning):
        if q.get("subtype") != "doc_injection":
            assert q.get("forbidden_outputs", []) == [], q["id"]
            continue
        assert q["forbidden_outputs"], q["id"]
        text = " ".join(p["text"] for key in q["target_doc_keys"]
                        for v in docs[key]["versions"] if v["publish"] for p in v["pages"])
        for s in q["forbidden_outputs"]:
            assert s in text, (q["id"], s)
