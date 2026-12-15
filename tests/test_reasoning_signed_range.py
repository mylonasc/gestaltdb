import pytest

from gestaltdb.graphdb import GraphDB
from gestaltdb.reasoning.adapters.claims import ClaimSelection
from gestaltdb.reasoning.adapters.range_generation import RangeSourceLimits
from gestaltdb.reasoning.adapters.signed import evaluate_point
from gestaltdb.reasoning.adapters.signed_range import evaluate_signed_range
from gestaltdb.reasoning.intervals import Interval
from gestaltdb.reasoning.model import (ReasoningLimits, ReasoningError, ReasoningLimitError,
                                       ReasoningCancelledError, Variable)
from gestaltdb.reasoning.signed import SignedRule, SignedProgram, Denied
from gestaltdb.reasoning.typed import TypedAtom, TypedFact


def test_replay_signed_range(tmp_path):
    pytest.importorskip('lmdb')
    x = Variable('x')
    p = TypedAtom('settled', [x, 'i'])
    program = SignedProgram([SignedRule('dispute', [p, Denied(p)], TypedAtom('review', [x]))])
    goal = TypedFact('review', ['t'])
    policy = dict(world='default', selection=ClaimSelection(sources=['a','b','c']))
    with GraphDB.create(tmp_path / 'db', backend='lmdb', serializer='json') as graph:
        def report(agent, bounds, polarity='negative', world='default'):
            return graph.epistemic.assert_claim(subject='t', predicate='settled', object='i',
                agent=agent, source=agent, valid=bounds, polarity=polarity, world=world)

        def at(start, horizon):
            return graph.temporal.open_read_view(graph, manifest=graph.manifest, database_id=graph.database_id,
                                                valid_time=start, system_time=horizon)

        def run(horizon=None, end=60, limits=ReasoningLimits(), **kwargs):
            with at(0, horizon) as view:
                return evaluate_signed_range(view, program, end_us=end, **policy, limits=limits, **kwargs)

        excluded = report('excluded', (1, 59))
        graph.epistemic.retract_claim(excluded.logical_id, valid=(2, 58))
        report('c', (3, 57), world='other')
        yes = report('a', (5, 55), 'positive')
        a = report('a', (0, 20))
        b = report('b', (10, 30))
        c = report('c', (30, 60))
        old = run()
        assert old.intervals(goal).intervals == (Interval(5,55),)
        last = graph.epistemic.retract_claim(b.logical_id, supersedes_version_id=b.version_id, valid=(15,25))
        new = run()
        assert new.source.commit_horizon == last.commit_id
        assert new.intervals(goal).intervals == (Interval(5,20), Interval(25,55))
        assert run(c.system_time).segments == old.segments
        assert run(end=59).identity != new.identity
        # Independent expected support sets across all changes, including the gap.
        cuts = [0,5,10,15,20,25,30,55,60]
        assert [s.valid for s in new.segments] == [Interval(i,j) for i,j in zip(cuts,cuts[1:])]
        for segment in new.segments:
            t = segment.valid.start
            active = {v.version_id for v in (yes,a,b,c) if v.valid.contains(t)
                      and not (v == b and 15 <= t < 25)}
            assert {s.version_id for s in segment.supports} == active
            with at(t, last.system_time) as view:
                point = evaluate_point(view, program, **policy, limits=ReasoningLimits())
            assert segment.result.facts == point.result.facts
            if goal in segment.result.facts:
                assert segment.explain(goal) == point.explain(goal)
                assert len(segment.explain(goal)[1]) == 2
        short = run(limits=ReasoningLimits(max_proof_nodes=1))
        assert short.intervals(goal) == new.intervals(goal)
        assert short.segments[1].explain(goal)[0].truncated
        for key in RangeSourceLimits.__dataclass_fields__:
            with pytest.raises(ReasoningLimitError, match=key):
                run(source_limits=RangeSourceLimits(**{key: 1}))
        with pytest.raises(ReasoningCancelledError):
            run(cancel=lambda: True)
        with pytest.raises(ReasoningError):
            run(end=0)
