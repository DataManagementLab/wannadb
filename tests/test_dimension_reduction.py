"""Regression checks for PCA coordinates assigned to custom nuggets."""

import unittest
from typing import Sequence

import numpy as np
from sklearn.decomposition import PCA

from wannadb.configuration import Pipeline
from wannadb.data.data import Attribute, Document, DocumentBase, InformationNugget
from wannadb.data.signals import (
    CurrentMatchIndexSignal,
    LabelEmbeddingSignal,
    PCADimensionReducedLabelEmbeddingSignal,
    PCADimensionReducedTextEmbeddingSignal,
    TextEmbeddingSignal,
)
from wannadb.interaction import EmptyInteractionCallback
from wannadb.preprocessing.dimension_reduction import PCAReducer
from wannadb.statistics import Statistics
from wannadb.status import EmptyStatusCallback


def make_base(embeddings: Sequence, labels: Sequence = ()) -> DocumentBase:
    """Build a small document base with precomputed embeddings."""
    document = Document("test", "x" * len(embeddings))
    for index, embedding in enumerate(embeddings):
        nugget = InformationNugget(document, index, index + 1)
        nugget[TextEmbeddingSignal] = np.asarray(embedding, dtype=float)
        document.nuggets.append(nugget)
    attributes = [Attribute(f"attribute-{index}") for index in range(len(labels))]
    for attribute, embedding in zip(attributes, labels):
        attribute[LabelEmbeddingSignal] = np.asarray(embedding, dtype=float)
    return DocumentBase([document], attributes)


def apply_pipeline(pipeline: Pipeline, base: DocumentBase) -> None:
    """Run the real pipeline without UI callbacks or statistics collection."""
    pipeline(base, EmptyInteractionCallback(), EmptyStatusCallback(), Statistics(False))


class TestPCAReducer(unittest.TestCase):
    def test_custom_batches_keep_the_original_coordinate_system(self) -> None:
        rng = np.random.default_rng(42)
        existing = rng.normal(size=(6, 5))
        base = make_base(existing[2:], existing[:2])
        reducer = PCAReducer(fit_once=True)
        apply_pipeline(Pipeline([reducer]), base)
        components, mean = reducer.pca.components_.copy(), reducer.pca.mean_.copy()
        original_positions = [n[PCADimensionReducedTextEmbeddingSignal].copy() for n in base.nuggets]
        label_positions = [a[PCADimensionReducedLabelEmbeddingSignal].copy() for a in base.attributes]

        for count in (1, 2, 4):
            with self.subTest(custom_nuggets=count):
                embeddings = rng.normal(size=(count, 5)) + 20
                custom_base = make_base(embeddings)
                expected = reducer.pca.transform(embeddings)
                apply_pipeline(Pipeline([reducer]), custom_base)
                positions = np.array([n[PCADimensionReducedTextEmbeddingSignal] for n in custom_base.nuggets])
                np.testing.assert_allclose(positions, expected)
                np.testing.assert_array_equal(reducer.pca.components_, components)
                np.testing.assert_array_equal(reducer.pca.mean_, mean)
                # The desktop must be able to plot the newly selected custom nugget.
                document = custom_base.documents[0]
                document[CurrentMatchIndexSignal] = count - 1
                selected = document.nuggets[document[CurrentMatchIndexSignal]]
                self.assertEqual(selected[PCADimensionReducedTextEmbeddingSignal].shape, (3,))

        for nugget, expected in zip(base.nuggets, original_positions):
            np.testing.assert_array_equal(nugget[PCADimensionReducedTextEmbeddingSignal], expected)
        for attribute, expected in zip(base.attributes, label_positions):
            np.testing.assert_array_equal(attribute[PCADimensionReducedLabelEmbeddingSignal], expected)

    def test_small_initial_bases_still_have_three_display_coordinates(self) -> None:
        for count in (1, 2):
            for features in (1, 2, 5):
                with self.subTest(samples=count, features=features):
                    values = np.arange(count * features, dtype=float).reshape(count, features)
                    base = make_base(values[1:], values[:1])
                    reducer = PCAReducer(fit_once=True)
                    with np.errstate(divide="ignore", invalid="ignore"):
                        apply_pipeline(Pipeline([reducer]), base)
                    positions = [a[PCADimensionReducedLabelEmbeddingSignal] for a in base.attributes]
                    positions += [n[PCADimensionReducedTextEmbeddingSignal] for n in base.nuggets]
                    for position in positions:
                        self.assertEqual(position.shape, (3,))
                        self.assertTrue(np.isfinite(position).all())
                        np.testing.assert_array_equal(position[min(count, features):], 0)

                    custom_base = make_base([np.ones(features)])
                    expected = reducer.pca.transform([np.ones(features)])[0]
                    apply_pipeline(Pipeline([reducer]), custom_base)
                    actual = custom_base.nuggets[0][PCADimensionReducedTextEmbeddingSignal]
                    np.testing.assert_allclose(actual[:len(expected)], expected)
                    np.testing.assert_array_equal(actual[len(expected):], 0)

    def test_empty_batches_do_not_fit_or_reset_the_projection(self) -> None:
        reducer = PCAReducer(fit_once=True)
        pipeline = Pipeline([reducer])
        apply_pipeline(pipeline, make_base([]))
        self.assertFalse(hasattr(reducer.pca, "components_"))
        apply_pipeline(pipeline, make_base(np.eye(3)))
        mean = reducer.pca.mean_.copy()
        apply_pipeline(pipeline, make_base([]))
        np.testing.assert_array_equal(reducer.pca.mean_, mean)

    def test_default_reducer_keeps_refitting(self) -> None:
        first = np.random.default_rng(1).normal(size=(5, 4))
        second = first + 10
        reducer = PCAReducer()
        reducer.reduce_dimensions(first)
        result = reducer.reduce_dimensions(second)
        np.testing.assert_allclose(result, PCA(n_components=3).fit_transform(second), atol=1e-12)
        np.testing.assert_allclose(reducer.pca.mean_, second.mean(axis=0))

    def test_old_and_new_configuration_formats(self) -> None:
        legacy = PCAReducer.from_config({"identifier": "PCAReducer"})
        self.assertFalse(legacy.to_config()["fit_once"])
        config = PCAReducer(fit_once=True).to_config()
        self.assertEqual(PCAReducer.from_config(config).to_config(), config)


if __name__ == "__main__":
    unittest.main()
