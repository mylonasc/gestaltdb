Counterparty reconciliation
===========================

Two data feeds describe the same issuer under different local IDs. One system
must expose the merge, derive group exposure through a role chain, count
distinct owners modulo that merge, honour a later correction that splits the
entities again, and still explain what the earlier horizon concluded. This page
runs that whole story against one disposable database so the ontology import,
identity, chain and history layers can be seen composing.

What each layer contributes
---------------------------

* ``import_rdf`` returns entailment axioms (the role chain) and **identity
  declarations** (``InverseFunctionalProperty`` and ``HasKey``) as separate
  results. Declarations never become rules, and rules never merge entities.
* ``resolve_history`` reconciles entity identities from claims pinned at one
  temporal horizon and reports the exact claim versions supporting every match.
  It is report-only: it never writes or rewrites claims.
* ``PinnedClaimSource.evaluate`` runs the compiled chain over the same pinned
  horizon. Conclusions are derived logically from claim text; identity
  resolution is a separate read of the same claims.
* ``count_fillers`` reports observed distinct fillers for members of an
  explicitly closed class, modulo the reported aliases. It is an observed
  count under an application-declared bound, not an OWL cardinality
  entailment.

The story
---------

The example asserts feed claims, reconciles identity, evaluates the exposure
chain, counts account owners modulo equality, applies the correction that
splits the issuer, re-reconciles, and replays the earlier horizon. Every read
is pinned; only the fixture writes claims.

.. code-block:: python

    from pathlib import Path
    from tempfile import TemporaryDirectory

    from gestaltdb.graphdb import GraphDB
    from gestaltdb.ontology import TYPE_PREDICATE
    from gestaltdb.ontology.adapters.rdf import RDFDocument, import_rdf
    from gestaltdb.reasoning import Fact, ReasoningLimits
    from gestaltdb.reasoning.adapters.claims import ClaimMapping, ClaimSelection, PinnedClaimSource
    from gestaltdb.reasoning.adapters.identity_history import resolve_history
    from gestaltdb.reasoning.equality import EqualityScope
    from gestaltdb.reasoning.identity import count_fillers
    from gestaltdb.reasoning.structural import CardinalityBound

    schema = import_rdf(RDFDocument('''
        @prefix fin: <urn:fin:> .
        @prefix owl: <http://www.w3.org/2002/07/owl#> .
        fin:hasLEI a owl:ObjectProperty, owl:InverseFunctionalProperty .
        fin:Issuer a owl:Class .
        fin:registry a owl:ObjectProperty .
        fin:number a owl:ObjectProperty .
        fin:Issuer owl:hasKey ( fin:registry fin:number ) .
        fin:exposedToGroup owl:propertyChainAxiom
            ( fin:ownsAccount fin:holdsInstrument fin:issuedBy fin:subsidiaryOf ) .
    '''), ontology_id='urn:fin:schema')
    plan = schema.compile()
    selection = ClaimSelection(sources=['feed-a', 'feed-b'])


    def record(graph, subject, predicate, obj, agent):
        return graph.epistemic.assert_claim(subject=subject, predicate=predicate, object=obj,
                                            agent=agent, source=agent, world='default',
                                            polarity='positive', valid=(0, 100))


    def reconcile(graph, horizon=None):
        with graph.temporal.open_read_view(graph, manifest=graph.manifest,
                                           database_id=graph.database_id,
                                           valid_time=20, system_time=horizon) as view:
            history = resolve_history(view, schema.identity_declarations, world='default',
                                      selection=selection, scope=EqualityScope('snapshot'),
                                      infer=True, limits=ReasoningLimits())
            with PinnedClaimSource(view, world='default', ontology_revision=plan.revision_id,
                                   selection=selection, mapping=ClaimMapping()) as source:
                exposure = source.evaluate(plan, limits=ReasoningLimits())
        counts = count_fillers(tuple(s.fact for s in history.supports),
                               CardinalityBound('urn:fin:Account', 'urn:fin:owner', 0, 1),
                               history.resolution.mapping, scope=EqualityScope('snapshot'),
                               closed_classes=('urn:fin:Account',), membership=TYPE_PREDICATE)
        return history, exposure, counts


    with TemporaryDirectory() as directory:
        with GraphDB.create(Path(directory) / 'db', backend='lmdb', serializer='json') as graph:
            lei_b = record(graph, 'Issuer_B', 'urn:fin:hasLEI', 'LEI-1', 'feed-b')
            record(graph, 'Issuer_A', 'urn:fin:hasLEI', 'LEI-1', 'feed-a')
            record(graph, 'Issuer_A', TYPE_PREDICATE, 'urn:fin:Issuer', 'feed-a')
            record(graph, 'Issuer_B', TYPE_PREDICATE, 'urn:fin:Issuer', 'feed-b')
            reg_b = record(graph, 'Issuer_B', 'urn:fin:registry', 'REG-7', 'feed-b')
            record(graph, 'Issuer_A', 'urn:fin:registry', 'REG-7', 'feed-a')
            num_b = record(graph, 'Issuer_B', 'urn:fin:number', 'N-7', 'feed-b')
            record(graph, 'Issuer_A', 'urn:fin:number', 'N-7', 'feed-a')
            record(graph, 'Fund', 'urn:fin:ownsAccount', 'Acc', 'feed-a')
            record(graph, 'Acc', 'urn:fin:holdsInstrument', 'Bond', 'feed-a')
            record(graph, 'Bond', 'urn:fin:issuedBy', 'Issuer_A', 'feed-a')
            record(graph, 'Issuer_A', 'urn:fin:subsidiaryOf', 'Group_G', 'feed-a')
            record(graph, 'Acc', TYPE_PREDICATE, 'urn:fin:Account', 'feed-a')
            record(graph, 'Acc', 'urn:fin:owner', 'Issuer_A', 'feed-a')
            last_before = record(graph, 'Acc', 'urn:fin:owner', 'Issuer_B', 'feed-b').system_time

            first, first_exposure, first_counts = reconcile(graph)
            assert first.resolution.mapping.members('Issuer_A') == ('Issuer_A', 'Issuer_B')
            assert first_exposure.match(predicate='urn:fin:exposedToGroup') == (
                Fact('Fund', 'urn:fin:exposedToGroup', 'Group_G'),)
            assert [(c.subject, c.count, c.violated) for c in first_counts] == [('Acc', 1, False)]

            # feed-b reports its record was a misrouted duplicate of feed-a's issuer.
            for version in (lei_b, reg_b, num_b):
                graph.epistemic.retract_claim(version.logical_id,
                                              supersedes_version_id=version.version_id,
                                              valid=(0, 100), reason='misrouted duplicate')
            record(graph, 'Issuer_B', 'urn:fin:hasLEI', 'LEI-2', 'feed-b')
            record(graph, 'Issuer_B', 'urn:fin:registry', 'REG-8', 'feed-b')
            record(graph, 'Issuer_B', 'urn:fin:number', 'N-8', 'feed-b')

            current, current_exposure, current_counts = reconcile(graph)
            assert current.resolution.mapping.members('Issuer_A') == ('Issuer_A',)
            assert current.resolution.matches == ()
            assert current_exposure.match(predicate='urn:fin:exposedToGroup') == (
                Fact('Fund', 'urn:fin:exposedToGroup', 'Group_G'),)
            assert [(c.subject, c.count, c.violated) for c in current_counts] == [('Acc', 2, True)]

            replayed, replayed_exposure, replayed_counts = reconcile(graph, horizon=last_before)
            assert replayed.supports == first.supports
            assert replayed.resolution.mapping.members('Issuer_A') == ('Issuer_A', 'Issuer_B')
            assert replayed_exposure.match(predicate='urn:fin:exposedToGroup') == (
                Fact('Fund', 'urn:fin:exposedToGroup', 'Group_G'),)
            assert [(c.subject, c.count, c.violated) for c in replayed_counts] == [('Acc', 1, False)]

Reading the horizons
--------------------

At the first horizon both merge reasons hold: ``Issuer_A`` and ``Issuer_B``
share an LEI and both key components, so ``matches`` carries one
``InverseFunctionalProperty`` and one ``HasKey`` justification and the
account-owner count is modulo that equality. The derived exposure comes only
from claim text along ``ownsAccount``/``holdsInstrument``/``issuedBy``/
``subsidiaryOf``; it stays identical at every horizon because the correction
never touched those claims. After the correction the entities split and the
same claims now violate the max-one-owner bound, with both owner claims in the
``FillerCount`` evidence. Replaying the earlier commit horizon returns the
original supporting versions byte-for-byte, so the earlier decision remains
explainable after the split.

Keep the boundaries straight: the ``violated`` flag is an observed count over
an application-declared closed class, not a stored denial or an OWL
cardinality entailment; identity results are reports that never merge or
rewrite claims; and chain conclusions follow the written claim text, so a
merge never re-anchors a chain onto the alias. Selecting one feed's claims
produces a strictly smaller, provenance-scoped resolution. See
:doc:`ontology` for the import profile, :doc:`reasoning-equality` and
:doc:`reasoning-validation` for the equality and closed-world contracts, and
:doc:`temporal-reads` for horizon selection.
