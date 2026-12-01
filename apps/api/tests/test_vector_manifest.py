import math
import struct
import uuid
from dataclasses import replace

import pytest

from src.embedding_provider import ModelSpec
from src.vector_manifest import Chunk, build_manifest, encode_vector

BUILD = uuid.UUID('00000000-0000-0000-0000-000000000001')
SPEC = ModelSpec('fake', 'model', 'rev1', 2)
KW = dict(tenant_id='tenant', document_id='document', version_id='version', storage_generation='generation',
          model_spec=SPEC, source_completion_hash='ab' * 32, parser_version='parser1', chunker_version='chunker1',
          expected_indices=(1, 2))


def chunk(index, vector=(1.0, -0.0)):
    return Chunk(index=index, page_start=2, page_end=3, content_hash='cd' * 32, vector=vector)


def test_manifest_is_order_independent_and_preserves_data():
    first = build_manifest(BUILD, chunks=[chunk(2), chunk(1)], **KW)
    second = build_manifest(BUILD, chunks=[chunk(1), chunk(2)], **KW)
    assert first == second
    assert [c.index for c in first.chunks] == [1, 2]
    assert (first.chunks[0].page_start, first.chunks[0].page_end) == (2, 3)
    assert first.chunks[0].content_hash == 'cd' * 32
    assert first.chunks[0].vector_bytes == struct.pack('<ff', 1.0, 0.0)
    assert len(first.manifest_hash) == 64


def test_identity_changes_with_build_and_every_scope_field():
    scope = dict(KW, expected_indices=(1,))
    base = build_manifest(BUILD, chunks=[chunk(1)], **scope)
    other = build_manifest(uuid.uuid4(), chunks=[chunk(1)], **scope)
    assert base.chunks[0].point_id != other.chunks[0].point_id
    assert base.manifest_hash != other.manifest_hash
    for key in ('tenant_id', 'version_id', 'storage_generation'):
        changed = dict(scope, **{key: 'other'})
        assert base.chunks[0].point_id != build_manifest(BUILD, chunks=[chunk(1)], **changed).chunks[0].point_id
    changed = dict(scope, model_spec=replace(SPEC, revision='rev2'))
    assert base.chunks[0].point_id != build_manifest(BUILD, chunks=[chunk(1)], **changed).chunks[0].point_id
    assert base.chunks[0].point_id != build_manifest(BUILD, chunks=[chunk(2)], **dict(scope, expected_indices=(2,))).chunks[0].point_id


@pytest.mark.parametrize('vector', [[], [False, 1], [math.nan], [math.inf], [-math.inf], [0.0, -0.0], [1e100]])
def test_invalid_vectors_are_rejected(vector):
    with pytest.raises(ValueError):
        encode_vector(vector)


def test_vector_is_l2_normalized():
    assert encode_vector([3.0, 4.0]) == struct.pack('<ff', 0.6, 0.8)


def test_subnormal_values_are_stably_normalized():
    x, y = struct.unpack('<ff', encode_vector([5e-324, 5e-324]))
    assert math.isclose(math.hypot(x, y), 1.0, rel_tol=1e-6)


def test_duplicate_indices_rejected():
    with pytest.raises(ValueError):
        build_manifest(BUILD, chunks=[chunk(1), chunk(1)], **KW)


def test_rejects_missing_chunks_and_wrong_vector_dimensions():
    for chunks in ([], [chunk(1)], [chunk(1), chunk(2, (1.0,))]):
        with pytest.raises(ValueError):
            build_manifest(BUILD, chunks=chunks, **KW)


def test_rejects_unsupported_normalization():
    with pytest.raises(ValueError):
        build_manifest(BUILD, chunks=[chunk(1), chunk(2)], **dict(KW, model_spec=ModelSpec('fake', 'test', 'v1', 2, normalization='none')))


def test_rejects_invalid_expected_indices_and_extra_chunks():
    for indices in ((), (1, 1), (1, True), (-1,), (1, 3)):
        with pytest.raises(ValueError):
            build_manifest(BUILD, chunks=[chunk(1), chunk(2)], **dict(KW, expected_indices=indices))


def test_source_metadata_and_chunk_metadata_are_bound_to_manifest():
    base = build_manifest(BUILD, chunks=[chunk(1), chunk(2)], **KW)
    for key, value in [('document_id', 'another'), ('source_completion_hash', 'ef' * 32),
                       ('parser_version', 'parser2'), ('chunker_version', 'chunker2')]:
        assert base.manifest_hash != build_manifest(BUILD, chunks=[chunk(1), chunk(2)], **dict(KW, **{key: value})).manifest_hash
    for changed in (replace(chunk(1), page_start=1), replace(chunk(1), page_end=4),
                    replace(chunk(1), content_hash='ef' * 32)):
        assert base.manifest_hash != build_manifest(BUILD, chunks=[changed, chunk(2)], **KW).manifest_hash


def test_rejects_invalid_hashes_and_page_ranges():
    for bad in ('', 'a' * 63, 'g' * 64, 'A' * 64):
        with pytest.raises(ValueError):
            build_manifest(BUILD, chunks=[chunk(1), chunk(2)], **dict(KW, source_completion_hash=bad))
        with pytest.raises(ValueError):
            build_manifest(BUILD, chunks=[replace(chunk(1), content_hash=bad), chunk(2)], **KW)
    for start, end in ((0, 1), (2, 1), (True, 2), (1, False)):
        with pytest.raises(ValueError):
            build_manifest(BUILD, chunks=[replace(chunk(1), page_start=start, page_end=end), chunk(2)], **KW)


def test_rebuild_manifest_from_persisted_preserves_exact_bytes_and_rejects_tampering():
    from src.vector_manifest import PersistedChunk, rebuild_manifest_from_persisted

    base = build_manifest(BUILD, chunks=[chunk(0), chunk(1)], **dict(KW, expected_indices=[0, 1]))
    persisted = [
        PersistedChunk(c.index, c.page_start, c.page_end, c.content_hash, c.point_id, c.vector_bytes)
        for c in base.chunks
    ]
    rebuilt = rebuild_manifest_from_persisted(
        BUILD,
        tenant_id=KW["tenant_id"],
        document_id=KW["document_id"],
        version_id=KW["version_id"],
        storage_generation=KW["storage_generation"],
        model_spec=SPEC,
        source_completion_hash=KW["source_completion_hash"],
        parser_version=KW["parser_version"],
        chunker_version=KW["chunker_version"],
        expected_point_count=2,
        expected_manifest_hash=base.manifest_hash,
        chunks=persisted,
    )
    assert rebuilt.manifest_hash == base.manifest_hash
    assert [c.vector_bytes for c in rebuilt.chunks] == [c.vector_bytes for c in base.chunks]

    with pytest.raises(ValueError, match="manifest_hash mismatch"):
        rebuild_manifest_from_persisted(
            BUILD,
            tenant_id=KW["tenant_id"],
            document_id=KW["document_id"],
            version_id=KW["version_id"],
            storage_generation=KW["storage_generation"],
            model_spec=SPEC,
            source_completion_hash=KW["source_completion_hash"],
            parser_version=KW["parser_version"],
            chunker_version=KW["chunker_version"],
            expected_point_count=2,
            expected_manifest_hash="0" * 64,
            chunks=persisted,
        )

    tampered_pid = [replace(persisted[0], point_id=BUILD), persisted[1]]
    with pytest.raises(ValueError, match="point_id mismatch"):
        rebuild_manifest_from_persisted(
            BUILD,
            tenant_id=KW["tenant_id"],
            document_id=KW["document_id"],
            version_id=KW["version_id"],
            storage_generation=KW["storage_generation"],
            model_spec=SPEC,
            source_completion_hash=KW["source_completion_hash"],
            parser_version=KW["parser_version"],
            chunker_version=KW["chunker_version"],
            expected_point_count=2,
            expected_manifest_hash=base.manifest_hash,
            chunks=tampered_pid,
        )
