"""Replay ``collections/registers_convergence.json``: LWW, MV, PnCounter, CellCrdt."""

from __future__ import annotations

import copy
import json
from typing import Any

from conformance_assert import (
    assert_key,
    assert_key_with,
    corpus_fixture,
    excuse_key,
    instrument,
    require_flag,
    scenarios,
    sub_entries,
)

from lazily import CellCrdt, LwwRegister, MvRegister, PnCounter
from lazily.effect import Effect
from lazily.ipc import WireStamp


_FIXTURE = "collections/registers_convergence.json"


def _stamp(op: Any) -> WireStamp:
    return WireStamp(op["wall"], op["logical"], op["peer"])


class _Lww:
    """An LWW register behind ``CellCrdt``, which counts what its cell publishes."""

    def __init__(self, register: LwwRegister[str]) -> None:
        self.register = register
        ctx: dict = {}
        self.cell = CellCrdt[str](ctx, register)
        self.seen: list[str] = []

        def record(c: Any) -> None:
            self.seen.append(c.read(self.cell.cell))

        Effect(record)(ctx)

    @classmethod
    def seed(cls, seed: Any) -> _Lww:
        return cls(LwwRegister(seed["value"], _stamp(seed)))

    def fork(self) -> _Lww:
        return _Lww(copy.deepcopy(self.register))

    def apply(self, op: Any) -> None:
        assert op["op"] == "set", f"unknown lww op {op['op']!r}"
        self.cell.assign(op["value"], _stamp(op))

    def merge(self, other: _Lww) -> bool:
        published = len(self.seen)
        changed = self.cell.merge(other.register)
        assert len(self.seen) - published == int(changed)
        return changed

    def value(self) -> str:
        assert self.cell.value == self.register.value == self.seen[-1]
        return self.seen[-1]


class _Mv:
    def __init__(self, register: MvRegister[str]) -> None:
        self.register = register

    @classmethod
    def seed(cls, _seed: Any) -> _Mv:
        return cls(MvRegister())

    def fork(self) -> _Mv:
        return _Mv(copy.deepcopy(self.register))

    def apply(self, op: Any) -> None:
        assert op["op"] == "set", f"unknown mv op {op['op']!r}"
        # The fixture gives no stamp: a write only has to follow what it observed.
        seen = [s.wall_time for _, s in self.register.entries]
        stamp = WireStamp(max(seen, default=0) + 1, 0, op["peer"])
        self.register.write(op["value"], stamp)

    def merge(self, other: _Mv) -> bool:
        return self.register.merge(other.register)

    def values(self) -> list[str]:
        return sorted(self.register.values())


class _Pn:
    def __init__(self, counter: PnCounter) -> None:
        self.counter = counter

    @classmethod
    def seed(cls, _seed: Any) -> _Pn:
        return cls(PnCounter())

    def fork(self) -> _Pn:
        return _Pn(copy.deepcopy(self.counter))

    def apply(self, op: Any) -> None:
        ops = {"incr": self.counter.increment, "decr": self.counter.decrement}
        ops[op["op"]](op["peer"], op["amount"])

    def merge(self, other: _Pn) -> bool:
        return self.counter.merge(other.counter)

    def value(self) -> int:
        return self.counter.value()


_KINDS: dict[str, Any] = {"lww": _Lww, "mv": _Mv, "pncounter": _Pn}


def test_registers_convergence_conformance() -> None:
    fixture = instrument(
        json.loads(corpus_fixture(_FIXTURE).read_text()), name=_FIXTURE
    )
    assert fixture["model"] == "Registers"
    replayed = 0
    for scenario in scenarios(fixture):
        name = scenario["id"]
        world = {"a": _KINDS[scenario["register"]].seed(scenario["seed"])}
        changed: bool | None = None
        for step in scenario["steps"]:
            if "fork" in step:
                world[step["fork"]] = world["a"].fork()
            elif "merge" in step:
                merge = step["merge"]
                changed = world[merge["into"]].merge(world[merge["from"]])
            else:
                world[step["on"]].apply(step)

        expect = scenario["expect"]
        excuse_key(expect, "note", "prose restating the scenario")
        if "value_on" in expect:
            for who, want in sub_entries(expect, "value_on", where=name):
                assert world[who].value() == want, f"{name}: value on {who}"
        if "values_on" in expect:
            # A set: the corpus does not pin an order for concurrent values.
            for who, want in sub_entries(expect, "values_on", where=name):
                assert world[who].values() == sorted(want), f"{name}: values on {who}"
        if "stamp_on" in expect:
            stamps = expect.sub("stamp_on")
            for who in sorted(stamps):
                stamp = world[who].register.stamp
                actual = {
                    "wall": stamp.wall_time,
                    "logical": stamp.logical,
                    "peer": stamp.peer,
                }
                assert_key(stamps, who, actual, where=f"{name}: stamp_on[{who}]")
        if "changed" in expect:
            assert_key_with(
                expect,
                "changed",
                lambda want, got=changed, name=name: (
                    require_flag(want, where=f"{name}: changed") is got
                ),
                where=f"{name}: changed by the last merge",
            )
        replayed += 1
    assert replayed == len(fixture["scenarios"]) > 0


def test_an_mv_register_does_not_bring_back_a_value_superseded_long_ago() -> None:
    old = MvRegister[str]()
    old.write("first", WireStamp(1, 0, 1))
    new = copy.deepcopy(old)
    new.write("second", WireStamp(2, 0, 1))
    new.write("third", WireStamp(3, 0, 1))
    for left, right in ((old, new), (new, old)):
        merged = copy.deepcopy(left)
        merged.merge(right)
        assert merged.values() == ["third"]


def test_an_mv_register_remembers_what_a_merge_superseded() -> None:
    a = MvRegister[str]()
    a.write("x", WireStamp(1, 0, 1))
    stale = copy.deepcopy(a)
    b = copy.deepcopy(a)
    b.write("y", WireStamp(2, 0, 2))
    a.merge(b)
    a.write("z", WireStamp(3, 0, 1))
    assert not a.merge(stale)
    assert a.values() == ["z"]


def test_a_cell_reports_only_a_change_of_its_value() -> None:
    replica = _Lww(LwwRegister("same", WireStamp(1, 0, 1)))
    newer = _Lww(LwwRegister("same", WireStamp(2, 0, 2)))
    assert not replica.merge(newer)
    # The newer stamp still counts: an older write loses against it.
    assert replica.register.stamp == WireStamp(2, 0, 2)
