"""Benchmark-only work counts for one database; never retains stored bytes."""

from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import ExitStack, contextmanager
from functools import wraps
from inspect import getattr_static
from unittest.mock import patch


class TemporalDecodeTrace:
    """Attribute each decode once, to the nearest known caller in this thread."""

    def __init__(self):
        self.path: list[str] = []
        self.decodes: dict[str, Counter[tuple[int, int]]] = defaultdict(Counter)
        self.visits: dict[str, Counter[int]] = defaultdict(Counter)
        self.lookup_results: dict[str, Counter[str]] = defaultdict(Counter)
        self.checksum_markers: Counter[str] = Counter()
        self.strict_miss_visits: Counter[str] = Counter()
        self.lookup_envelope_reads: Counter[str] = Counter()
        self.peak_admission_catalog_bytes = 0

    @contextmanager
    def phase(self, label):
        self.path.append(label)
        try:
            yield
        finally:
            self.path.pop()

    def install(self, hooks, owner, method, label):
        descriptor = getattr_static(owner, method)
        is_descriptor = isinstance(descriptor, (staticmethod, classmethod))
        original = descriptor.__func__ if is_descriptor else getattr(owner, method)

        @wraps(original)
        def scoped(*args, **kwargs):
            with self.phase(label):
                return original(*args, **kwargs)

        hooks.enter_context(patch.object(owner, method, type(descriptor)(scoped) if is_descriptor else scoped))

    @property
    def source(self):
        return "/".join(self.path) or "other"

    def report(self):
        all_decodes: Counter[tuple[int, int]] = Counter()
        for counts in self.decodes.values():
            all_decodes.update(counts)

        def metrics(counts):
            total = sum(counts.values())
            return {
                "decoded_envelopes": total,
                "distinct_envelopes": len(counts),
                "distinct_decoded_commits": len({commit for commit, _ in counts}),
                "repeat_decodes": total - len(counts),
            }

        return {
            **metrics(all_decodes),
            "decodes_by_path": {key: metrics(counts) for key, counts in sorted(self.decodes.items())},
            "visits_by_path": {
                key: {"commit_reads": sum(counts.values()), "distinct_commits": len(counts)}
                for key, counts in sorted(self.visits.items())
            },
            "version_lookup_results": dict(sorted(self.lookup_results.items())),
            "checksum_marker_attempts": dict(sorted(self.checksum_markers.items())),
            "strict_miss_visits": dict(sorted(self.strict_miss_visits.items())),
            "lookup_envelope_reads": dict(sorted(self.lookup_envelope_reads.items())),
            "peak_admission_catalog_bytes": self.peak_admission_catalog_bytes,
        }


@contextmanager
def trace_temporal_decodes(*, synirmos=False):
    """Observe call paths, commit visits and decoded locations; save no payloads."""
    from gestaltdb._graph import temporal_indexes, temporal_reads, temporal_writes
    from gestaltdb._graph.temporal_keys import _TEMPORAL_RECORD_PREFIX
    from gestaltdb.kvstores import LMDBTransactionStore

    reader = temporal_reads.TemporalReader
    trace = TemporalDecodeTrace()
    decode = reader.decode_version
    commit = reader.get_commit_cached
    lookup = reader.get_versions_through_batch
    checksum = temporal_indexes.visibility_checksum
    get_metadata = LMDBTransactionStore.get_metadata
    strict_miss = getattr(reader, "_strict_miss_has_member", None)

    @wraps(decode)
    def record_decode(self, envelope):
        result = decode(self, envelope)
        trace.decodes[trace.source][(result.commit_id, result.commit_ordinal)] += 1
        return result

    @wraps(commit)
    def record_visit(self, commit_id, **kwargs):
        trace.visits[trace.source][commit_id] += 1
        return commit(self, commit_id, **kwargs)

    @wraps(lookup)
    def record_result(self, version_ids, through_commit):
        with trace.phase("version_id_batch"):
            result = lookup(self, version_ids, through_commit)
            counts = trace.lookup_results[trace.source]
            counts["batches"] += 1
            counts["missing"] += sum(value is None for value in result.values())
            counts["found"] += sum(value is not None for value in result.values())
            memo = getattr(self, "admission_catalog", None)
            if memo is not None:
                trace.peak_admission_catalog_bytes = max(trace.peak_admission_catalog_bytes, memo.retained_bytes)
            return result

    @wraps(get_metadata)
    def record_metadata(self, key):
        if key.startswith(_TEMPORAL_RECORD_PREFIX) and "version_id_batch" in trace.path:
            trace.lookup_envelope_reads[trace.source] += 1
        return get_metadata(self, key)

    def record_strict_miss(self, commit_id, missing, memo):
        trace.strict_miss_visits[trace.source] += 1
        return strict_miss(self, commit_id, missing, memo)

    @wraps(checksum)
    def record_checksum(store, through_commit, *, pending_marker=None):
        # The checksum attempts one get per sequence slot except a marker
        # supplied by the writer. Missing markers still count as attempts.
        pending = pending_marker is not None and 1 <= pending_marker[0] <= through_commit
        label = "publish" if pending_marker is not None else "read_or_rebuild"
        trace.checksum_markers[f"{trace.source}/{label}"] += through_commit - pending
        return checksum(store, through_commit, pending_marker=pending_marker)

    with ExitStack() as hooks:
        hooks.enter_context(patch.object(reader, "decode_version", record_decode))
        hooks.enter_context(patch.object(reader, "get_commit_cached", record_visit))
        hooks.enter_context(patch.object(reader, "get_versions_through_batch", record_result))
        hooks.enter_context(patch.object(LMDBTransactionStore, "get_metadata", record_metadata))
        if strict_miss is not None:
            hooks.enter_context(patch.object(reader, "_strict_miss_has_member", record_strict_miss))
        hooks.enter_context(patch.object(temporal_indexes, "visibility_checksum", record_checksum))
        trace.install(hooks, reader, "system_horizon", "system_horizon")
        trace.install(hooks, temporal_writes.TemporalCommitter, "commit_direct", "commit_direct")
        trace.install(hooks, temporal_indexes, "rebuild_temporal_indexes", "rebuild_indexes")
        if synirmos:
            from synirmos.storage.backends import gestaltdb_writes as writer

            trace.install(hooks, writer.GestaltGraphWriter, "_fresh", "fresh")
            trace.install(hooks, writer.GestaltGraphWriter, "_endpoints", "endpoints")
            trace.install(hooks, writer.GestaltGraphWriter, "_publish", "publish")
            trace.install(hooks, writer._Admission, "destination", "destination")
            trace.install(hooks, writer._Admission, "audit", "audit")
        yield trace
