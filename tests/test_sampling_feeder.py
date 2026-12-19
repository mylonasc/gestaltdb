from queue import Empty
from threading import Event

import pytest

from gestaltdb.sampling import AsyncBatchFeeder


@pytest.mark.parametrize('size', [0, 1, 27])
def test_epoch(size):
    with AsyncBatchFeeder(iter(range(size)).__next__, max_prefetch=1) as feeder:
        assert list(feeder) == list(range(size))
        with pytest.raises(StopIteration):
            feeder.get(timeout=1)
    assert not feeder.thread.is_alive()


def test_error_after_buffered_items():
    def draws():
        yield 1
        raise ValueError('bad draw')

    with AsyncBatchFeeder(draws().__next__) as feeder:
        assert feeder.get(timeout=1) == 1
        with pytest.raises(ValueError, match='bad draw'):
            feeder.get(timeout=1)
        with pytest.raises(StopIteration):
            feeder.get(timeout=1)


def test_backpressure_and_consumer_failure():
    ready = Event()
    calls = []

    def draw():
        calls.append(1)
        ready.set()
        return len(calls)

    with pytest.raises(ValueError, match='consumer'):
        with AsyncBatchFeeder(draw, max_prefetch=1) as feeder:
            assert ready.wait(2)
            raise ValueError('consumer')
    assert not feeder.thread.is_alive()
    assert len(calls) == 1
    with feeder:
        assert feeder.get(timeout=1) == 2


def test_stop_wakes_waiting_consumer():
    release = Event()

    def draw():
        assert release.wait(2)
        feeder.stop()
        return 1

    with AsyncBatchFeeder(draw) as feeder:
        with pytest.raises(Empty):
            feeder.get(timeout=0)
        release.set()
        with pytest.raises(RuntimeError, match='stopped'):
            feeder.get(timeout=2)
