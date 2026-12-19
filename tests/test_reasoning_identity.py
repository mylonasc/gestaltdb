import pytest
from gestaltdb.reasoning.equality import DifferentFrom, EqualityScope, FunctionalProperty, SameAs
from gestaltdb.reasoning.identity import InverseFunctionalProperty, resolve
from gestaltdb.reasoning.model import ReasoningCancelledError, ReasoningError, ReasoningLimitError
from gestaltdb.reasoning.terms import Literal
from gestaltdb.reasoning.typed import TypedFact
from gestaltdb.reasoning.identity import HasKey

scope = EqualityScope('snapshot')
lei = InverseFunctionalProperty('lei')


def test_inverse_and_functional_fixed_point():
    rows = [TypedFact('lei', (x, 'ID')) for x in 'ab'] + [TypedFact('parent', (x, x.upper())) for x in 'ab']
    rules = [lei, FunctionalProperty('parent')]
    report = resolve(rows, rules, scope=scope)
    assert report.mapping.representative('b') == 'b'
    assert report.matches[0].premises == tuple(rows[:2])
    options = dict(scope=scope, infer=True, links=[DifferentFrom('A','B')])
    result = resolve(rows, rules, **options)
    assert result == resolve(reversed(rows*2), reversed(rules), **options)
    assert result.mapping.members('A') == ('A','B')
    assert result.mapping.conflicts and result.matches[-1].round == 2
    with pytest.raises(ReasoningLimitError):
        resolve(rows, rules, scope=scope, max_work=3)
    with pytest.raises(ReasoningCancelledError):
        resolve(rows, rules, scope=scope, cancel=lambda: True)
    with pytest.raises(ReasoningError):
        resolve([TypedFact('lei', ('a',Literal('text','ID')))], rules, scope=scope)


def test_keys():
    key = HasKey('Company', ['registry', 'number'])
    rows = [TypedFact('type', [x,'Company']) for x in 'abc']
    rows += [TypedFact('registry', [x,'r']) for x in 'abcd']
    rows += [TypedFact('number', [x,'1']) for x in 'abd']
    rows += [TypedFact('number', ['a','2'])]
    result = resolve(rows, [key], scope=scope, infer=True)
    assert result.mapping.members('a') == ('a','b')
    assert len(result.matches[0].premises) == 6
    assert resolve(reversed(rows), [key], scope=scope, infer=True) == result
    with pytest.raises(ReasoningLimitError):
        resolve(rows, [key], scope=scope, max_work=2*len(rows)+2)
    with pytest.raises(ReasoningError):
        HasKey('Company', [])


def test_work_bound_covers_input_arity_and_expanded_conflict_evidence():
    # Few input rows/links can still produce a large amount of work/evidence.
    with pytest.raises(ReasoningLimitError, match='max_work'):
        resolve([TypedFact('wide', ['x'] * 100)], [], scope=scope, max_work=10)
    links = [SameAs('root', str(i)) for i in range(20)]
    links += [DifferentFrom('0', str(i)) for i in range(1, 20)]
    with pytest.raises(ReasoningLimitError, match='max_work'):
        resolve([], [], links=links, scope=scope, max_work=120)
    assert len(resolve([], [], links=links, scope=scope).mapping.conflicts) == 19


def test_distinct_fillers():
    from gestaltdb.reasoning.identity import count_fillers
    from gestaltdb.reasoning.structural import CardinalityBound
    from gestaltdb.reasoning.equality import SameAs
    facts = [TypedFact('type', [x,'Account']) for x in 'ac'] + [
        TypedFact('owner', ['a','x']), TypedFact('owner', ['b','y'])]
    mapping = resolve(facts, [], links=[SameAs('a','b'), SameAs('x','y')], scope=scope).mapping
    bound = CardinalityBound('Account','owner',1,1)
    def counts(pin):
        return count_fillers(facts, bound, mapping, scope=pin, closed_classes=('Account',))
    a,c = counts(scope)
    assert a.count == 1 and not a.violated and len(a.evidence) == 3
    assert c.count == 0 and c.violated
    facts.append(TypedFact('owner', ['a', Literal('text','x')]))
    assert counts(scope)[0].violated
    with pytest.raises(ReasoningError):
        counts(EqualityScope('other'))
