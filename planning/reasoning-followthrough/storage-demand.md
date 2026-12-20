# Storage demand milestone — #249

**Current disposition:** [#249](https://github.com/mylonasc/gestaltdb/issues/249)
is closed. Pinned per-predicate reads, alias inversion, and opt-in indexed
frontier evaluation are delivered. See the [frontier guide](../../docs/reasoning-frontier.rst)
and [extraction guide](../../docs/reasoning-extraction.rst) for scope and usage.
Automatic native adoption is separate and remains deferred (#194).

## Milestone history

The first executable milestone is `reasoning.demand.required_predicates`:
a conservative predicate-dependency plan including asserted facts whose
predicates also occur in rule heads. Tests retain recursive intermediate
subjects and compare specialized answers before/after predicate pruning.

The initial planner did not reduce backend reads: passing a predicate set to
an adapter that scans then filters is not pushdown. At that milestone #248 and
#194 were still open. A sound frontier must not restrict all recursive reads to
the initial subject. Measure scanned/decoded rows, not just final answers.

Update (PR #330, merged): multi-predicate plans now run one indexed
per-predicate pass under the same pinned view with exact version-ID dedup and
recorded ``predicates``/``predicates+subject`` pushdown modes. Demand-closure
parity is tested against full extraction, including recursive frontiers and
asserted headed facts, with scanned-row accounting.

Alias inversion: storage requests take stored predicate names, so submitting
logical names directly can miss aliased rows. `ClaimMapping.storage_predicates`
inverts logical names to
the exact storage set (aliased sources plus unmapped passthrough; aliased-away
names excluded), with parity tested through aliased extraction and closure.
