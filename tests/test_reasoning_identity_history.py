import pytest

from gestaltdb.graphdb import GraphDB
from gestaltdb.reasoning.adapters.claims import ClaimSelection, ClaimSourceLimits
from gestaltdb.reasoning.adapters.identity_history import resolve_history
from gestaltdb.reasoning.adapters.signed import ClaimSupport
from gestaltdb.reasoning.equality import EqualityScope
from gestaltdb.reasoning.identity import InverseFunctionalProperty
from gestaltdb.reasoning.model import ReasoningCancelledError, ReasoningLimitError, ReasoningLimits
from gestaltdb.reasoning.typed import TypedFact


@pytest.fixture
def graph(tmp_path):
    pytest.importorskip('lmdb')
    with GraphDB.create(tmp_path / 'db', backend='lmdb', serializer='json') as db:
        yield db


def record(graph, subject, predicate, obj, agent, world='default'):
    return graph.epistemic.assert_claim(
        subject=subject, predicate=predicate, object=obj, valid=(0, 100),
        agent=agent, source=agent, world=world, polarity='positive')


def run(graph, declarations, horizon=None, **kwargs):
    kwargs.setdefault('world', 'default')
    kwargs.setdefault('selection', ClaimSelection(sources=['feed-a', 'feed-b']))
    kwargs.setdefault('scope', EqualityScope('snapshot'))
    kwargs.setdefault('limits', ReasoningLimits())
    with graph.temporal.open_read_view(
            graph, manifest=graph.manifest, database_id=graph.database_id,
            valid_time=20, system_time=horizon) as view:
        return resolve_history(view, declarations, **kwargs)


def test_merge_split_and_replay(graph):
    lei = InverseFunctionalProperty('hasLEI')
    record(graph, 'Company_X', 'hasLEI', 'LEI-9', 'other', world='other')
    record(graph, 'Company_X', 'hasLEI', 'LEI-9', 'excluded')
    a = record(graph, 'Company_A', 'hasLEI', 'LEI-1', 'feed-a')
    b = record(graph, 'Company_B', 'hasLEI', 'LEI-1', 'feed-b')
    report = run(graph, [lei]).resolution
    assert report.matches and not report.inferred
    assert report.mapping.members('Company_A') == ('Company_A',)
    first = run(graph, [lei], infer=True)
    assert first.resolution.mapping.members('Company_A') == ('Company_A', 'Company_B')
    assert {s.version_id for s in first.supports} == {a.version_id, b.version_id}
    match, = first.resolution.matches
    assert [s.fact for s in first.versions_for(match.premises)] == list(match.premises)
    assert {s.version_id for s in first.versions_for(match.premises)} == {a.version_id, b.version_id}
    assert first.differences == ()
    last = graph.epistemic.retract_claim(b.logical_id, supersedes_version_id=b.version_id, valid=(0, 100))
    current = run(graph, [lei], infer=True)
    assert current.resolution.mapping.members('Company_A') == ('Company_A',)
    assert current.supports == (ClaimSupport(TypedFact('hasLEI', ('Company_A', 'LEI-1')), a.version_id),)
    assert current.provenance.commit_horizon == last.commit_id
    replayed = run(graph, [lei], horizon=b.system_time, infer=True)
    assert replayed.resolution.mapping.members('Company_A') == ('Company_A', 'Company_B')
    assert replayed.supports == first.supports


def test_difference_conflict_and_read_only(graph, monkeypatch):
    lei = InverseFunctionalProperty('hasLEI')
    record(graph, 'Company_A', 'hasLEI', 'LEI-1', 'feed-a')
    record(graph, 'Company_B', 'hasLEI', 'LEI-1', 'feed-b')
    dispute = record(graph, 'Company_A', 'differentFrom', 'Company_B', 'feed-a')
    with graph.temporal.open_read_view(
            graph, manifest=graph.manifest, database_id=graph.database_id,
            valid_time=20) as view:
        horizon = view.provenance.commit_horizon

    def forbidden(*args, **kwargs):
        raise AssertionError('identity history must not write')

    with monkeypatch.context() as patch:
        for name in ('put', 'delete', 'put_metadata', 'delete_metadata',
                     'put_index_entry', 'delete_index_entry',
                     'put_range_index_entry', 'delete_range_index_entry'):
            patch.setattr(graph.store, name, forbidden)
        result = run(graph, [lei], infer=True)
    with graph.temporal.open_read_view(
            graph, manifest=graph.manifest, database_id=graph.database_id,
            valid_time=20) as view:
        assert view.provenance.commit_horizon == horizon
    assert result.resolution.mapping.conflicts
    assert [d.version_id for d in result.differences] == [dispute.version_id]
    with pytest.raises(ReasoningLimitError):
        run(graph, [lei], source_limits=ClaimSourceLimits(max_scanned_claims=1))
    with pytest.raises(ReasoningLimitError):
        run(graph, [lei], limits=ReasoningLimits(max_input_facts=1))
    with pytest.raises(ReasoningCancelledError):
        run(graph, [lei], cancel=lambda: True)
