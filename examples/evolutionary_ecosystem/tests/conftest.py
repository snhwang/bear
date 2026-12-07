"""Shared test setup for the evolutionary ecosystem."""

from __future__ import annotations

import sys

import pytest

from bear.retriever import Embedder

_HASH = Embedder(model_name="hash")


@pytest.fixture(autouse=True)
def _hash_marker_placement():
    """Conserve mode places markers with an embedder. Tests use the hash embedder,
    so no model loads. gene_engine is imported under two names in these tests
    (as a package module and, by test_marker_conservation, from the server
    directory), so every copy is configured."""
    copies = [m for name, m in list(sys.modules.items())
              if name.split(".")[-1] == "gene_engine" and hasattr(m, "configure_marker_placement")]
    previous = [(m, m._PLACEMENT_EMBEDDER) for m in copies]
    for module in copies:
        module.configure_marker_placement(_HASH)
    yield
    for module, embedder in previous:
        module.configure_marker_placement(embedder)
