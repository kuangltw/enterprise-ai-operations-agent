import math
import unittest

from src.embedding_provider import FakeEmbeddingProvider, ModelSpec, validate_embeddings


class EmbeddingProviderTests(unittest.TestCase):
    def test_fake_is_deterministic_and_preserves_batch_order(self):
        provider = FakeEmbeddingProvider(ModelSpec("fake", "test", "v1", 4))
        result = provider.embed(["第一段", "第二段"])
        self.assertEqual(result, provider.embed(["第一段", "第二段"]))
        self.assertEqual(result, list(reversed(provider.embed(["第二段", "第一段"]))))
        self.assertNotEqual(result[0], result[1])
        self.assertTrue(all(len(v) == 4 and all(math.isfinite(x) for x in v) for v in result))

    def test_rejects_missing_wrong_dimension_and_nonfinite_vectors(self):
        for vectors in ([], [[1.0]], [[1.0, float("nan")]], [[1.0, float("inf")]], [[1.0, 10**400]]):
            with self.subTest(vectors=vectors), self.assertRaises(ValueError):
                validate_embeddings(vectors, expected_count=1, dimensions=2)

    def test_model_spec_requires_explicit_identity_and_positive_dimensions(self):
        for args in (("fake", "", "v1", 2), ("fake", "model", "v1", 0)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                ModelSpec(*args)

    def test_validation_rejects_invalid_dimensions_and_count(self):
        for dimensions in (0, True, 2.0, 65537):
            with self.subTest(dimensions=dimensions), self.assertRaises(ValueError):
                validate_embeddings([[1.0, 2.0]], expected_count=1, dimensions=dimensions)
        for count in (0, -1, False, True, 1.0, 65537):
            with self.subTest(count=count), self.assertRaises(ValueError):
                validate_embeddings([[1.0, 2.0]], expected_count=count, dimensions=2)

    def test_model_spec_hash_changes_with_its_policy(self):
        original = ModelSpec("fake", "model", "v1", 2)
        self.assertEqual(original.spec_hash, ModelSpec("fake", "model", "v1", 2).spec_hash)
        self.assertNotEqual(original.spec_hash, ModelSpec("fake", "model", "v1", 2, input_policy="other").spec_hash)
