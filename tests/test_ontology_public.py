"""Public imports, shipped examples and dependency-free standalone execution."""
import importlib
from pathlib import Path
import textwrap

import pytest

from gestaltdb import agent_docs


def test_public_exports_are_explicit_and_resolvable():
    for name in ("gestaltdb.ontology", "gestaltdb.reasoning"):
        module = importlib.import_module(name)
        assert len(module.__all__) == len(set(module.__all__))
        for symbol in module.__all__:
            assert getattr(module, symbol) is not None


def test_shipped_ontology_example_executes_without_a_backend():
    for example in agent_docs.extract_python_examples(agent_docs.read_topic("ontology")):
        exec(compile(example, "packaged-ontology-example", "exec"), {})


# Optional extras required by docs/ontology.rst code blocks, keyed by a marker
# that appears in the block source. CI matrix jobs intentionally run without
# these extras, so matching blocks skip there; the inventory in
# docs/_ext/example_inventory.json records the same extras classification.
_OPTIONAL_BLOCK_MARKERS = (
    ("adapters.rdf", "rdflib"),
    ('backend="lmdb"', "lmdb"),
)


@pytest.mark.parametrize("index", [0, 1, 2, 3])
def test_user_guide_examples_execute(index):
    document = Path(__file__).parents[1] / "docs" / "ontology.rst"
    block = document.read_text().split(".. code-block:: python\n")[index + 1]
    lines = []
    for line in block.splitlines():
        if line and not line.startswith("   "):
            break
        lines.append(line)
    code = textwrap.dedent("\n".join(lines))
    for marker, module in _OPTIONAL_BLOCK_MARKERS:
        if marker in code:
            pytest.importorskip(module)
    exec(compile(code, str(document), "exec"), {})
