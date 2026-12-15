"""One composed story: RDF schema import, claim-backed identity, chains, counts, replay."""
import pytest

from gestaltdb.graphdb import GraphDB
from gestaltdb.ontology import PropertyChainN, TYPE_PREDICATE
from gestaltdb.ontology.adapters.rdf import RDFDocument, import_rdf
from gestaltdb.reasoning import Fact, ReasoningLimits
from gestaltdb.reasoning.adapters.claims import ClaimMapping, ClaimSelection, PinnedClaimSource
from gestaltdb.reasoning.adapters.identity_history import resolve_history
from gestaltdb.reasoning.adapters.signed import ClaimSupport
from gestaltdb.reasoning.equality import EqualityScope
from gestaltdb.reasoning.identity import HasKey, InverseFunctionalProperty, count_fillers
from gestaltdb.reasoning.model import ReasoningError
from gestaltdb.reasoning.structural import CardinalityBound
from gestaltdb.reasoning.typed import TypedFact

pytest.importorskip("rdflib")
pytest.importorskip("lmdb")

SCHEMA_RDF = '''
@prefix fin: <urn:fin:> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
fin:hasLEI a owl:ObjectProperty, owl:InverseFunctionalProperty .
fin:Issuer a owl:Class .
fin:registry a owl:ObjectProperty .
fin:number a owl:ObjectProperty .
fin:Issuer owl:hasKey ( fin:registry fin:number ) .
fin:exposedToGroup owl:propertyChainAxiom
    ( fin:ownsAccount fin:holdsInstrument fin:issuedBy fin:subsidiaryOf ) .
'''
SOURCES = ('feed-a', 'feed-b')
EXPOSURE = Fact('Fund', 'urn:fin:exposedToGroup', 'Group_G')
ACCOUNT_BOUND = CardinalityBound('urn:fin:Account', 'urn:fin:owner', 0, 1)


@pytest.fixture
def schema():
    return import_rdf(RDFDocument(SCHEMA_RDF), ontology_id='urn:fin:schema')


def record(graph, subject, predicate, obj, agent):
    return graph.epistemic.assert_claim(subject=subject, predicate=predicate, object=obj,
                                        agent=agent, source=agent, world='default',
                                        polarity='positive', valid=(0, 100))


def feed_fixture(graph):
    """Two feeds describe one issuer, plus the exposure chain and ownership claims."""
    lei_a = record(graph, 'Issuer_A', 'urn:fin:hasLEI', 'LEI-1', 'feed-a')
    lei_b = record(graph, 'Issuer_B', 'urn:fin:hasLEI', 'LEI-1', 'feed-b')
    record(graph, 'Issuer_A', TYPE_PREDICATE, 'urn:fin:Issuer', 'feed-a')
    record(graph, 'Issuer_B', TYPE_PREDICATE, 'urn:fin:Issuer', 'feed-b')
    record(graph, 'Issuer_A', 'urn:fin:registry', 'REG-7', 'feed-a')
    record(graph, 'Issuer_A', 'urn:fin:number', 'N-7', 'feed-a')
    reg_b = record(graph, 'Issuer_B', 'urn:fin:registry', 'REG-7', 'feed-b')
    num_b = record(graph, 'Issuer_B', 'urn:fin:number', 'N-7', 'feed-b')
    record(graph, 'Fund', 'urn:fin:ownsAccount', 'Acc', 'feed-a')
    record(graph, 'Acc', 'urn:fin:holdsInstrument', 'Bond', 'feed-a')
    record(graph, 'Bond', 'urn:fin:issuedBy', 'Issuer_A', 'feed-a')
    record(graph, 'Issuer_A', 'urn:fin:subsidiaryOf', 'Group_G', 'feed-a')
    record(graph, 'Acc', TYPE_PREDICATE, 'urn:fin:Account', 'feed-a')
    record(graph, 'Acc', 'urn:fin:owner', 'Issuer_A', 'feed-a')
    owner_b = record(graph, 'Acc', 'urn:fin:owner', 'Issuer_B', 'feed-b')
    return dict(lei_a=lei_a, lei_b=lei_b, key_b=(reg_b, num_b),
                horizon=owner_b.system_time)


def reconcile(graph, schema, plan, horizon=None):
    with graph.temporal.open_read_view(graph, manifest=graph.manifest,
                                       database_id=graph.database_id,
                                       valid_time=20, system_time=horizon) as view:
        history = resolve_history(view, schema.identity_declarations, world='default',
                                  selection=ClaimSelection(sources=SOURCES),
                                  scope=EqualityScope('snapshot'), infer=True,
                                  limits=ReasoningLimits())
        with PinnedClaimSource(view, world='default', ontology_revision=plan.revision_id,
                               selection=ClaimSelection(sources=SOURCES),
                               mapping=ClaimMapping()) as source:
            inferred = source.evaluate(plan, limits=ReasoningLimits())
    counts = count_fillers(tuple(support.fact for support in history.supports), ACCOUNT_BOUND,
                           history.resolution.mapping, scope=EqualityScope('snapshot'),
                            closed_classes=('urn:fin:Account',), membership=TYPE_PREDICATE)
    return history, inferred, counts


def test_imported_schema_is_identity_declarations_plus_one_chain_rule(schema):
    assert schema.complete
    assert set(schema.ontology.axioms) == {
        PropertyChainN(('urn:fin:ownsAccount', 'urn:fin:holdsInstrument',
                        'urn:fin:issuedBy', 'urn:fin:subsidiaryOf'), 'urn:fin:exposedToGroup')}
    assert schema.identity_declarations == (
        HasKey('urn:fin:Issuer', ('urn:fin:number', 'urn:fin:registry'), membership=TYPE_PREDICATE),
        InverseFunctionalProperty('urn:fin:hasLEI'),
    )


def test_merge_exposure_count_then_split_and_replay(tmp_path, schema):
    plan = schema.compile()
    graph = GraphDB.create(tmp_path / 'db', backend='lmdb', serializer='json')
    try:
        feed = feed_fixture(graph)
        first, first_inferred, first_counts = reconcile(graph, schema, plan)
        assert first.resolution.mapping.members('Issuer_A') == ('Issuer_A', 'Issuer_B')
        assert {m.declaration for m in first.resolution.matches} == set(schema.identity_declarations)
        lei_match, = [m for m in first.resolution.matches
                      if isinstance(m.declaration, InverseFunctionalProperty)]
        assert first.versions_for(lei_match.premises) == (
            ClaimSupport(TypedFact('urn:fin:hasLEI', ('Issuer_A', 'LEI-1')), feed['lei_a'].version_id),
            ClaimSupport(TypedFact('urn:fin:hasLEI', ('Issuer_B', 'LEI-1')), feed['lei_b'].version_id),
        )
        assert first_inferred.match(predicate='urn:fin:exposedToGroup') == (EXPOSURE,)
        (account_count,) = first_counts
        assert (account_count.subject, account_count.count, account_count.violated) == ('Acc', 1, False)

        # feed-b corrects its misrouted duplicate: its issuer is a distinct entity.
        for version in (feed['lei_b'], *feed['key_b']):
            graph.epistemic.retract_claim(version.logical_id,
                                          supersedes_version_id=version.version_id,
                                          valid=(0, 100), reason='misrouted duplicate')
        corrected = [record(graph, 'Issuer_B', p, v, 'feed-b')
                     for p, v in (('urn:fin:hasLEI', 'LEI-2'), ('urn:fin:registry', 'REG-8'),
                                  ('urn:fin:number', 'N-8'))]
        assert all(version.version_id != old.version_id
                   for version, old in zip(corrected, (feed['lei_b'], *feed['key_b'])))

        current, current_inferred, current_counts = reconcile(graph, schema, plan)
        assert current.resolution.mapping.members('Issuer_A') == ('Issuer_A',)
        assert current.resolution.mapping.members('Issuer_B') == ('Issuer_B',)
        assert current.resolution.matches == ()
        assert current_inferred.match(predicate='urn:fin:exposedToGroup') == (EXPOSURE,)
        (split_count,) = current_counts
        assert (split_count.subject, split_count.count, split_count.violated) == ('Acc', 2, True)
        assert {f for f in split_count.evidence} >= {
            TypedFact('urn:fin:owner', ('Acc', 'Issuer_A')),
            TypedFact('urn:fin:owner', ('Acc', 'Issuer_B'))}

        replayed, replayed_inferred, replayed_counts = reconcile(graph, schema, plan,
                                                                 horizon=feed['horizon'])
        assert replayed.supports == first.supports
        assert replayed.resolution.mapping.members('Issuer_A') == ('Issuer_A', 'Issuer_B')
        assert replayed_inferred.match(predicate='urn:fin:exposedToGroup') == (EXPOSURE,)
        (replay_count,) = replayed_counts
        assert (replay_count.subject, replay_count.count, replay_count.violated) == ('Acc', 1, False)

        # Identity reconciliation and chain evaluation are read-only over the claim store.
        with graph.temporal.open_read_view(graph, manifest=graph.manifest,
                                           database_id=graph.database_id, valid_time=20) as view:
            assert view.provenance.commit_horizon == current.provenance.commit_horizon
    finally:
        graph.close()


def test_selection_keeps_feed_provenance_observable(tmp_path, schema):
    graph = GraphDB.create(tmp_path / 'db', backend='lmdb', serializer='json')
    try:
        feed_fixture(graph)
        with graph.temporal.open_read_view(graph, manifest=graph.manifest,
                                           database_id=graph.database_id, valid_time=20) as view:
            feed_b_only = resolve_history(view, schema.identity_declarations, world='default',
                                          selection=ClaimSelection(sources=['feed-b']),
                                          scope=EqualityScope('snapshot'), infer=True,
                                          limits=ReasoningLimits())
        assert feed_b_only.resolution.matches == ()
        lei_supports = [s for s in feed_b_only.supports
                        if s.fact.predicate == 'urn:fin:hasLEI']
        assert [s.fact for s in lei_supports] == [TypedFact('urn:fin:hasLEI', ('Issuer_B', 'LEI-1'))]
    finally:
        graph.close()


def test_counts_require_an_explicitly_closed_class(tmp_path, schema):
    plan = schema.compile()
    graph = GraphDB.create(tmp_path / 'db', backend='lmdb', serializer='json')
    try:
        feed_fixture(graph)
        history, _, _ = reconcile(graph, schema, plan)
        with pytest.raises(ReasoningError, match='closed class'):
            count_fillers(tuple(s.fact for s in history.supports), ACCOUNT_BOUND,
                          history.resolution.mapping, scope=EqualityScope('snapshot'),
                          closed_classes=())
    finally:
        graph.close()
