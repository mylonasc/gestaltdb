import pytest
from gestaltdb.reasoning.equality import DifferentFrom, EqualityScope, FunctionalProperty
from gestaltdb.reasoning.identity import InverseFunctionalProperty, resolve
from gestaltdb.reasoning.model import ReasoningCancelledError, ReasoningError, ReasoningLimitError
from gestaltdb.reasoning.terms import Literal
from gestaltdb.reasoning.typed import TypedFact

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
