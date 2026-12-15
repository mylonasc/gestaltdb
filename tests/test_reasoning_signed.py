import itertools
import pytest
from gestaltdb.graphdb import GraphDB
from gestaltdb.reasoning.adapters.claims import ClaimSelection, ClaimSourceLimits
from gestaltdb.readview import ProvenanceMismatchError
from gestaltdb.reasoning.adapters import signed
from gestaltdb.reasoning.adapters.signed import evaluate_point
from gestaltdb.reasoning.model import (Variable, ReasoningLimits, ReasoningError,
    ReasoningLimitError, ReasoningCancelledError)
from gestaltdb.reasoning.signed import Denied, SignedProgram, SignedRule, evaluate_signed
from gestaltdb.reasoning.typed import TypedAtom, TypedFact, GenericProgram, GenericRule
from gestaltdb.reasoning.validation import Denial
from gestaltdb.reasoning.terms import Literal

x = Variable('x')
p = TypedAtom('settled', (x, 'instruction'))
flag = TypedAtom('review', (x,))
program = SignedProgram([SignedRule('check', [Denied(p)], flag),
                         SignedRule('seen', [p], TypedAtom('reported', [x]))])
limits = ReasoningLimits()
goal = TypedFact('review', ['trade'])


def test_reference_two_sets_and_collision():
    for mask in itertools.product((False, True), repeat=4):
        pos, neg = ({key for key, bit in zip(('a', 'b'), pair) if bit}
                    for pair in (mask[:2], mask[2:]))
        inputs = [TypedFact('settled', [v, 'instruction']) for v in pos]
        inputs += [Denial('settled', [v, 'instruction']) for v in neg]
        inputs += [TypedFact('-settled', ['c', 'instruction'])]
        result = evaluate_signed(program, inputs, limits=limits)
        expected = {f for f in inputs if isinstance(f, TypedFact)}
        expected.update(TypedFact('review', [v]) for v in neg)
        expected.update(TypedFact('reported', [v]) for v in pos)
        assert set(result.facts) == expected


def test_join_safety_identity_and_budgets():
    y = Variable('y')
    q = TypedAtom('q', [x, x])
    rule = SignedRule('join', [p, Denied(q)], flag)
    signed = SignedProgram([rule])
    assert signed.digest != SignedProgram([SignedRule('join', [p, q], flag)]).digest
    assert signed.digest != GenericProgram([GenericRule('join', [p, q], [], flag)]).digest
    with pytest.raises(ReasoningError, match='unsafe'):
        SignedRule('unsafe', [Denied(q)], TypedAtom('r', [y]))
    with pytest.raises(ReasoningError):
        SignedRule('bad', [Denied(q)], Denied(p))
    values = [TypedFact('settled', ['trade', 'instruction']), Denial('q', ['trade']),
              Denial('q', ['trade', Literal('text', 'trade')])]
    assert goal not in evaluate_signed(signed, values, limits=limits).facts
    values.append(Denial('q', ['trade', 'trade']))
    result = evaluate_signed(signed, values, limits=ReasoningLimits(max_proof_nodes=1))
    assert goal in result.facts and result.explain(goal).truncated
    with pytest.raises(ReasoningLimitError):
        evaluate_signed(signed, values, limits=ReasoningLimits(max_input_facts=2))
    with pytest.raises(ReasoningCancelledError):
        evaluate_signed(signed, values, limits=limits, cancel=lambda: True)


def test_replay(tmp_path):
    pytest.importorskip('lmdb')
    with GraphDB.create(tmp_path / 'db', backend='lmdb', serializer='json') as graph:
        def report(agent, polarity='negative', world='default'):
            return graph.epistemic.assert_claim(subject='trade', predicate='settled', object='instruction',
                agent=agent, source=agent, world=world, valid=(0, 100), polarity=polarity)

        def run(time=None, **kwargs):
            with graph.temporal.open_read_view(graph, manifest=graph.manifest, database_id=graph.database_id,
                                               valid_time=20, system_time=time) as view:
                return evaluate_point(view, program, world='default', selection=ClaimSelection(sources=['a','b']),
                                      limits=limits, **kwargs)

        report('a', world='other')
        report('c')
        positive = report('a', 'positive')
        a = report('a')
        b = report('b')
        assert goal not in run(positive.system_time).result.facts
        with pytest.raises(ReasoningLimitError):
            run(source_limits=ClaimSourceLimits(max_scanned_claims=1))
        old = run()
        trace, refs = old.explain(goal)
        assert not trace.truncated and {n.rule_id for n in trace.nodes} == {'check', None}
        assert refs[0].version_id == min(a.version_id, b.version_id)
        assert isinstance(refs[0].fact, Denial)
        graph.epistemic.retract_claim(a.logical_id, supersedes_version_id=a.version_id, valid=(0,100))
        assert run().explain(goal)[1][0].version_id == b.version_id
        last = graph.epistemic.retract_claim(b.logical_id, supersedes_version_id=b.version_id, valid=(0,100))
        assert goal not in run().result.facts
        assert run(b.system_time).explain(goal) == (trace, refs)
        assert run().evidence.provenance.commit_horizon == last.commit_id


def test_point_rechecks_view_after_evaluation(tmp_path, monkeypatch):
    pytest.importorskip('lmdb')
    with (GraphDB.create(tmp_path / 'db', backend='lmdb', serializer='json') as graph,
          graph.temporal.open_read_view(graph, manifest=graph.manifest,
                                        database_id=graph.database_id, valid_time=20) as view):
        def rebind(*args, **kwargs):
            result = evaluate_signed(*args, **kwargs)
            monkeypatch.setattr(view, 'valid_time', None)
            return result

        monkeypatch.setattr(signed, 'evaluate_signed', rebind)
        with pytest.raises(ProvenanceMismatchError, match='rebound'):
            evaluate_point(view, program, world='default', selection=ClaimSelection(), limits=limits)
