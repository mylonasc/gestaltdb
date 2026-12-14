import pytest
from gestaltdb.graphdb import GraphDB
from gestaltdb.readview import ProvenanceMismatchError
from gestaltdb.reasoning.adapters.claims import ClaimSelection
from gestaltdb.reasoning.adapters.conflicts import validate_point, AxiomRef
from gestaltdb.reasoning.model import ReasoningLimits
from gestaltdb.reasoning.validation import Denial, ValidationSuite


@pytest.fixture
def graph(tmp_path):
    pytest.importorskip('lmdb')
    with GraphDB.create(tmp_path / 'db', backend='lmdb', serializer='json') as db:
        yield db


def record(graph, predicate, agent, sign='positive', world='default'):
    return graph.epistemic.assert_claim(subject='trade', predicate=predicate, object='instruction',
        valid=(0, 100), agent=agent, source=agent, world=world, polarity=sign)


def run(graph, suite, time=None, expected=None, **kwargs):
    with graph.temporal.open_read_view(graph, manifest=graph.manifest, database_id=graph.database_id,
                                       valid_time=20, system_time=time) as view:
        return validate_point(view, suite, world='default', selection=ClaimSelection(sources=['a','b']),
            limits=ReasoningLimits(), expected_provenance=expected or view.provenance, **kwargs)


def test_witness_cap_and_replay(graph):
    suite = ValidationSuite('type')
    a = record(graph, 'settled', 'a')
    b = record(graph, 'settled', 'b')
    record(graph, 'settled', 'excluded', 'negative')
    record(graph, 'settled', 'a', 'negative', 'other')
    d = record(graph, 'settled', 'b', 'negative')
    report = run(graph, suite, max_supports_per_fact=1)
    conflict, = report.conflicts
    assert conflict.truncated and not report.truncated and conflict.axiom is None
    assert [s.version_id for s in conflict.supports] == [min(a.version_id,b.version_id), d.version_id]
    assert isinstance(conflict.supports[-1].fact, Denial)
    last = graph.epistemic.retract_claim(d.logical_id, supersedes_version_id=d.version_id, valid=(0,100))
    current = run(graph, suite)
    assert current.conflicts == () and current.provenance.commit_horizon == last.commit_id
    with pytest.raises(ProvenanceMismatchError):
        run(graph, suite, expected=report.provenance)
    assert run(graph, suite, d.system_time, max_supports_per_fact=1).conflicts == report.conflicts


def test_supplied_axiom_revision(graph):
    graph.epistemic.assert_claim(subject='a', predicate='related', object='a', source='a',
        agent='a', polarity='positive', valid=(0,100))
    suite = ValidationSuite('type', irreflexive=['related'])
    ref = AxiomRef('reflexive-loop', ('related',), 'axiom', 'revision')
    assert run(graph, suite, axioms=(ref,), ontology_revision='revision').conflicts[0].axiom == ref
    with pytest.raises(ProvenanceMismatchError):
        run(graph, suite, axioms=(ref,), ontology_revision='other')


def test_disjoint_properties(graph):
    left = record(graph, 'settledUnder', 'a')
    record(graph, 'cancelledUnder', 'b', world='alternate')
    pair = ('cancelledUnder', 'settledUnder')
    suite = ValidationSuite('type', disjoint_properties=[pair, pair[::-1]])
    assert not run(graph, suite).conflicts
    right = record(graph, 'cancelledUnder', 'b')
    ref = AxiomRef('disjoint-properties', pair, 'constraint', 'revision')
    result = run(graph, suite, axioms=(ref,), ontology_revision='revision')
    conflict, = result.conflicts
    assert conflict.axiom == ref
    assert {s.version_id for s in conflict.supports} == {left.version_id, right.version_id}
    assert result.provenance.commit_horizon == right.commit_id


def test_ordered_pairs_only():
    from gestaltdb.reasoning.model import ReasoningError, ReasoningCancelledError
    from gestaltdb.reasoning.typed import TypedFact
    from gestaltdb.reasoning.terms import Literal
    from gestaltdb.reasoning.validation import validate
    suite = ValidationSuite('type', disjoint_properties=[('q','p'), ('p','q')])
    assert suite.digest == ValidationSuite('type', disjoint_properties=[('p','q')]).digest
    facts = [TypedFact('p', ['a','b']), TypedFact('q', ['b','a']), TypedFact('q', ['a','c'])]
    assert validate(facts, suite).clean
    facts.append(TypedFact('q', ['a','b']))
    report = validate(facts, suite)
    assert report == validate(reversed(facts * 2), suite)
    assert report.violations[0].facts == (facts[0], facts[-1])
    assert validate(facts, suite, max_violations=1).truncated
    with pytest.raises(ReasoningCancelledError):
        validate(facts, suite, cancel=lambda: True)
    for args in (['a'], ['a', Literal('integer', 1)]):
        with pytest.raises(ReasoningError):
            validate([TypedFact('p', args)], suite)
    for pair in (('p', 'p'), ('q',), ('', 'q')):
        with pytest.raises(ReasoningError):
            ValidationSuite('type', disjoint_properties=[pair])
