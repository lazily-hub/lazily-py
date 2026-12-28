"""A scope that closes disposes every member, also when a cleanup raises.

The caller gets the first error.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from lazily import Cell
from lazily.async_context import AsyncContext
from lazily.teardown import TeardownScope, teardown_scope
from lazily.thread_safe import ThreadSafeContext


class Members:
    """A source, a computed and one effect for each entry of ``errors``.

    The cleanup of an effect raises its entry, unless the entry is ``None``.
    """

    def __init__(
        self, ctx: dict, scope: TeardownScope, errors: list[BaseException | None]
    ) -> None:
        self.src = Cell(ctx, 0)
        self.runs = [0] * len(errors)
        self.cleaned: list[int] = []
        computed = scope.computed(lambda c: c.read(self.src))
        computed(ctx)
        self.nodes: list[Any] = [scope.source(0), computed]
        for i, error in enumerate(errors):
            self.nodes.append(scope.effect(self._body(i, error)))

    def _body(self, i: int, error: BaseException | None) -> Any:
        def cleanup() -> None:
            self.cleaned.append(i)
            if error is not None:
                raise error

        def body(c: Any) -> Any:
            c.read(self.src)
            self.runs[i] += 1
            return cleanup

        return body

    def assert_gone(self) -> None:
        # Every cleanup ran once, the last effect first.
        assert self.cleaned == list(reversed(range(len(self.runs))))
        assert all(node.disposed for node in self.nodes)
        assert self.src.dependent_count() == 0
        self.src.set(1)
        assert self.runs == [1] * len(self.runs)


@pytest.mark.parametrize("error", [ValueError("cleanup"), KeyboardInterrupt()])  # type: ignore[misc]
def test_close_disposes_every_member_when_a_cleanup_raises(
    error: BaseException,
) -> None:
    ctx: dict = {}
    scope = teardown_scope(ctx)
    members = Members(ctx, scope, [None, error, None])
    with pytest.raises(type(error)) as caught:
        scope.close()
    assert caught.value is error
    assert len(scope) == 0
    scope.close()  # a second close does nothing
    members.assert_gone()


def test_the_first_of_several_errors_reaches_the_caller() -> None:
    ctx: dict = {}
    scope = ThreadSafeContext().scope(ctx)
    # The last effect is disposed first.
    first = ValueError("first")
    members = Members(ctx, scope, [ValueError("third"), ValueError("second"), first])
    with pytest.raises(ValueError, match="first") as caught:
        scope.close()
    assert caught.value is first
    members.assert_gone()


def test_with_disposes_every_member_when_a_cleanup_raises() -> None:
    ctx: dict = {}
    with (
        pytest.raises(ValueError, match="cleanup"),
        teardown_scope(ctx) as scope,
    ):
        members = Members(ctx, scope, [None, ValueError("cleanup"), None])
    members.assert_gone()


@pytest.mark.parametrize("teardown", ["scope", "context"])  # type: ignore[misc]
def test_async_teardown_finishes_when_cleanups_raise(teardown: str) -> None:
    """The async plane ignores the error of a cleanup, so none reaches the caller."""

    async def main() -> None:
        ctx = AsyncContext()
        src = ctx.source(0)
        scope = ctx.scope()
        cleaned = 0

        def cleanup() -> None:
            nonlocal cleaned
            cleaned += 1
            raise ValueError("cleanup")

        async def async_cleanup() -> None:
            cleanup()

        def body(result: Any) -> Any:
            async def run(cc: Any) -> Any:
                cc.get(src)
                return result

            return run

        effects = [
            scope.effect_async(body(result))
            for result in (cleanup, async_cleanup, cleanup)
        ]
        for effect in effects:
            await effect.settle()
        await (scope.aclose() if teardown == "scope" else ctx.dispose_async())
        assert cleaned == 3
        assert all(effect.disposed for effect in effects)
        assert ctx.dependent_count(src) == 0

    asyncio.run(main())


def test_async_scope_disposes_the_rest_when_a_member_is_not_a_node() -> None:
    async def main() -> None:
        ctx = AsyncContext()
        scope = ctx.scope()
        src = scope.source(0)
        scope.adopt("not a node")
        with pytest.raises(TypeError, match="not a node"):
            await scope.aclose()
        assert src.disposed

    asyncio.run(main())
