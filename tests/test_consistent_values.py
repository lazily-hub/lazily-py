"""A computed never keeps a value that its current inputs do not give.

Checked in every context, read on demand and through an effect, for lazy and for
eager computeds.
"""

from __future__ import annotations

import asyncio
import random

import pytest

from lazily import AsyncContext, Cell, Context, ThreadSafeContext, batch
from lazily.batch import batch_context, in_batch
from lazily.effect import Effect
from lazily.signal import computed


class _Sync:
    """The single-threaded graph; ``eager`` picks which computeds are eager."""

    def __init__(self, eager) -> None:
        self.ctx: dict = {}
        self._eager = eager
        self._made = 0

    def source(self, value):
        return Cell(self.ctx, value)

    def set(self, cell, value) -> None:
        cell.set(value)

    def batch(self, run) -> None:
        batch(run)

    def computed(self, deps, combine):
        node = computed(self.ctx, lambda c: combine([c.read(dep) for dep in deps]))
        self._made += 1
        return node.eager() if self._eager(self._made) else node

    def effect(self, node, seen) -> None:
        self._effect = Effect(lambda c: seen.append(c.read(node)))
        self._effect(self.ctx)

    async def read(self, node):
        return node.get()

    async def settle(self) -> None:
        pass


class _ThreadSafe(_Sync):
    def __init__(self, eager) -> None:
        super().__init__(eager)
        self._lock = ThreadSafeContext()

    def set(self, cell, value) -> None:
        self._lock.set(cell, value)

    def batch(self, run) -> None:
        self._lock.batch(run)


class _Async:
    def __init__(self) -> None:
        self._ctx = AsyncContext()
        self._effects: list = []
        self.source = self._ctx.source
        self.set = self._ctx.set
        self.batch = self._ctx.batch

    def computed(self, deps, combine):
        async def compute(c):
            return combine([await self._use(c, dep) for dep in deps])

        return self._ctx.computed(compute)

    @staticmethod
    async def _use(c, dep):
        return await c.get_async(dep) if hasattr(dep, "get_async") else c.get(dep)

    def effect(self, node, seen) -> None:
        async def body(c) -> None:
            seen.append(await c.get_async(node))

        self._effects.append(self._ctx.effect_async(body))

    async def read(self, node):
        return await node.get_async()

    async def settle(self) -> None:
        for effect in self._effects:
            await effect.settle()


_GRAPHS = {
    "lazy": lambda: _Sync(lambda _: False),
    "eager": lambda: _Sync(lambda _: True),
    "mixed": lambda: _Sync(lambda n: n % 2 == 0),
    "thread-safe": lambda: _ThreadSafe(lambda _: False),
    "thread-safe eager": lambda: _ThreadSafe(lambda _: True),
    "async": _Async,
}

_every_graph = pytest.mark.parametrize("graph", _GRAPHS.values(), ids=_GRAPHS)
_every_way = pytest.mark.parametrize("effect", [False, True], ids=["read", "effect"])


@_every_graph
@_every_way
def test_a_dependency_refreshed_by_another_one_still_counts(graph, effect) -> None:
    async def run() -> None:
        g = graph()
        s = g.source(0)
        parity = g.computed([s], lambda v: v[0] % 2)
        total = g.computed([parity, s], lambda v: (v[0] + v[1]) % 2)
        both = g.computed([total, parity], lambda v: f"{v[0]},{v[1]}")
        seen: list = []
        if effect:
            g.effect(both, seen)
        await g.settle()
        assert (seen[-1] if effect else await g.read(both)) == "0,0"
        g.set(s, 3)
        await g.settle()
        assert (seen[-1] if effect else await g.read(both)) == "0,1"

    asyncio.run(run())


async def _random_graph(g, rng: random.Random, effect: bool) -> None:
    values = [rng.randrange(4) for _ in range(rng.randint(1, 3))]
    sources = [g.source(value) for value in values]
    nodes = list(sources)
    specs = []
    for _ in range(rng.randint(3, 8)):
        deps = [rng.randrange(len(nodes)) for _ in range(rng.randint(1, 3))]

        def combine(inputs, add=rng.randrange(3), modulus=rng.randint(2, 3)):
            return (add + sum(v * i for i, v in enumerate(inputs, 1))) % modulus

        specs.append((deps, combine))
        nodes.append(g.computed([nodes[dep] for dep in deps], combine))
    seen: list = []
    if effect:
        g.effect(nodes[-1], seen)
        await g.settle()

    def write() -> None:
        at = rng.randrange(len(values))
        values[at] = rng.randrange(6)
        g.set(sources[at], values[at])

    for step in range(8):
        if rng.randrange(4) == 0:
            g.batch(lambda: [write(), write()])
        else:
            write()
        want = list(values)
        for deps, combine in specs:
            want.append(combine([want[dep] for dep in deps]))
        if effect:
            await g.settle()
            assert seen[-1] == want[-1], f"step {step}, effect"
        for _ in range(rng.randrange(3)):
            at = rng.randrange(len(values), len(nodes))
            assert await g.read(nodes[at]) == want[at], f"step {step}, node {at}"


@_every_graph
@_every_way
def test_random_graphs_agree_with_a_plain_recomputation(graph, effect) -> None:
    async def run() -> None:
        for seed in range(2000):
            try:
                await _random_graph(graph(), random.Random(seed), effect)
            except AssertionError as error:
                raise AssertionError(f"seed {seed}: {error}") from error

    asyncio.run(run())


@_every_graph
def test_a_first_read_that_is_not_tracked_registers_the_reads_below_it(graph) -> None:
    async def run() -> None:
        g = graph()
        s = g.source(1)
        double = g.computed([s], lambda v: v[0] * 2)
        assert await g.read(double) == 2
        g.set(s, 5)
        assert await g.read(double) == 10

    asyncio.run(run())


def test_untracked_suppresses_only_the_edge_of_the_computed_that_uses_it() -> None:
    ctx: dict = {}
    s = Cell(ctx, 1)
    inner = computed(ctx, lambda c: c.read(s) + 1)
    outer = computed(ctx, lambda c: c.untracked().read(inner))
    assert outer.get() == 2
    s.set(4)
    assert inner.get() == 5
    assert outer.get() == 2
    assert isinstance(computed(ctx, lambda c: c.untracked()).get(), Context)


def test_a_batch_reaches_what_an_eager_computed_feeds() -> None:
    ctx: dict = {}
    s = Cell(ctx, 1)
    double = computed(ctx, lambda c: c.read(s) * 2).eager()
    last = computed(ctx, lambda c: c.read(double) + 1).eager()
    seen: list = []
    Effect(lambda c: seen.append(c.read(last)))(ctx)
    batch(lambda: [s.set(3), s.set(5)])
    assert (double.get(), last.get(), seen) == (10, 11, [3, 11])


@pytest.mark.parametrize("in_batch", [False, True], ids=["set", "batch"])
@pytest.mark.parametrize("nested", [False, True], ids=["", "nested batch"])
def test_what_an_effect_writes_during_a_flush_takes_effect(in_batch, nested) -> None:
    ctx: dict = {}
    s = Cell(ctx, 1)
    copy = Cell(ctx, 0)
    tenfold = computed(ctx, lambda c: c.read(copy) * 10)
    seen: list = []

    def write(c) -> None:
        value = c.read(s)
        if nested:
            batch(lambda: copy.set(value))
        else:
            copy.set(value)

    Effect(write)(ctx)
    Effect(lambda c: seen.append(c.read(tenfold)))(ctx)
    if in_batch:
        batch(lambda: s.set(5))
    else:
        s.set(5)
    assert (copy.get(), tenfold.get(), seen) == (5, 50, [10, 50])


@pytest.mark.parametrize("as_context", [False, True])
def test_an_effect_that_raises_does_not_leave_the_batch_open(as_context) -> None:
    ctx: dict = {}
    s = Cell(ctx, 1)
    other = Cell(ctx, 1)
    double = computed(ctx, lambda c: c.read(other) * 2)

    def check(c) -> None:
        if c.read(s) < 0:
            raise ValueError("negative")

    Effect(check)(ctx)
    assert double.get() == 2
    with pytest.raises(ValueError, match="negative"):
        if as_context:
            with batch_context():
                s.set(-1)
        else:
            batch(lambda: s.set(-1))
    assert not in_batch()
    other.set(4)
    assert double.get() == 8
