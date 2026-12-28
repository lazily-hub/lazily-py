"""The iterative walks against the recursive ones they replaced.

``test_deep_walk`` shows that the walks survive depth. This compares results,
order and errors with the former definitions on small random input.
"""

from __future__ import annotations

import dataclasses
import json
import random
from collections.abc import Mapping, Sequence, Set
from dataclasses import dataclass
from enum import Enum, IntEnum
from typing import Any

import pytest

from lazily import _nested
from lazily.lossless_tree_crdt import (
    ROOT,
    LeafKind,
    LosslessTreeCrdt,
    SeedElement,
    SeedLeaf,
    TreeError,
    TreeUpdate,
    TreeVersionFrontier,
    key_between,
)
from lazily.msgpack_codec import MsgpackCodecError, msgpack_pack, msgpack_unpack
from lazily.replay import _JOIN_LIMIT, ReplayEncodingError, canonical_bytes
from lazily.semtree import SemTree
from lazily.stable_id import EDIT_SIMILARITY_MIN, align, block_key, similarity
from lazily.statechart import ChartDef, StateChart
from lazily.textcrdt import OpId, TextCrdt
from lazily.view import View


# -- text, keys, trees ------------------------------------------------------- #


def test_text_order() -> None:
    for seed in range(100):
        rng = random.Random(seed)
        crdts = [TextCrdt(peer) for peer in range(1, 4)]
        for step in range(40):
            crdt = rng.choice(crdts)
            if rng.random() < 0.2:
                crdt.merge(rng.choice(crdts))
            elif rng.random() < 0.2:
                crdt.delete(rng.randrange(len(crdt) + 1))
            else:
                crdt.insert(rng.randrange(len(crdt) + 1), chr(97 + step % 26))
            elements = crdt.elements()

            def visit(origin: Any, elements: list = elements) -> list[OpId]:
                below = [e.id for e in elements if e.origin == origin]
                below.sort(reverse=True)
                return [i for child in below for i in (child, *visit(child))]

            assert [e.id for e in crdt._visible_ordered()] == visit(("root", -1))


def _key_between(lo: tuple | None, hi: tuple | None) -> tuple:
    result: list[int] = []
    i = 0
    while i <= len(lo or ()) + len(hi or ()) + 2:
        a = lo[i] if lo is not None and i < len(lo) else 0
        b = 256 if hi is None else (hi[i] if i < len(hi) else 0)
        if a + 1 < b:
            return (*result, (a + b) // 2)
        result.append(a)
        i += 1
        if a < b:
            return (*result, *_key_between(lo[i:] if lo is not None else (), None))
    return (*result, 128)


def test_key_between() -> None:
    rng = random.Random(1)

    def key() -> tuple[int, ...]:
        return tuple(rng.choices([0, 1, 127, 128, 254, 255], k=rng.randrange(6)))

    for _ in range(20_000):
        lo = key() if rng.random() < 0.8 else None
        hi = key() if rng.random() < 0.5 else None
        assert key_between(lo, hi) == _key_between(lo, hi), (lo, hi)


def _render(tree: LosslessTreeCrdt, node: Any) -> str:
    if tree.leaf_kind(node) is not None:
        return tree.leaf_text(node)
    return "".join(_render(tree, child) for child in tree.children(node))


class _Rescanning(LosslessTreeCrdt):
    """The former drain: scan the whole buffer until nothing is ready."""

    __slots__ = ()

    def _drain_buffered(self) -> None:
        progressed = True
        while progressed:
            progressed = False
            pending, self._buffered = self._buffered, []
            for op in pending:
                if self._frontier.contains(op.id):
                    continue
                if self._dependencies_ready(op):
                    self._apply_op(op)
                    self._record(op)
                    progressed = True
                else:
                    self._buffered.append(op)


def _random_tree(rng: random.Random) -> LosslessTreeCrdt:
    replicas = [LosslessTreeCrdt(1), LosslessTreeCrdt(2)]
    nodes = [ROOT]
    for step in range(40):
        tree = rng.choice(replicas)
        node = rng.choice(nodes)
        try:
            match rng.randrange(8):
                case 0:
                    tree.tombstone_node(node)
                case 1:
                    tree.reorder_child(node, rng.choice(nodes))
                case 2:
                    tree.edit_leaf(node, 1, 1, "xy")
                case 3:
                    nodes.append(tree.split_leaf(node, 1))
                case 4:
                    other = replicas[0] if tree is replicas[1] else replicas[1]
                    tree.apply_update(other.diff(tree.frontier()))
                case 5:
                    nodes.append(tree.create_node(node, None, SeedElement("e")))
                case 6 if len(tree.children(node)) > 1:
                    tree.merge_adjacent_leaves(*tree.children(node)[:2])
                case _:
                    seed = SeedLeaf(LeafKind.TOKEN, f"<{step}>")
                    after = rng.choice([None, *tree.children(node)])
                    nodes.append(tree.create_node(node, after, seed))
        except TreeError:
            continue
        assert tree.render() == _render(tree, ROOT)
    replicas[0].apply_update(replicas[1].diff(replicas[0].frontier()))
    return replicas[0]


def test_tree_render_and_delivery_order() -> None:
    for seed in range(150):
        rng = random.Random(seed)
        ops = _random_tree(rng).diff(TreeVersionFrontier()).ops
        rng.shuffle(ops)
        tree, reference = LosslessTreeCrdt(3), _Rescanning(3)
        while ops:
            size = rng.randrange(1, 30)
            # Some ops arrive twice, in one batch or in two.
            batch, ops = ops[:size] + rng.choices(ops, k=3), ops[size:]
            tree.apply_update(TreeUpdate(batch))
            reference.apply_update(TreeUpdate(batch))
            assert tree._log == reference._log
            assert tree._buffered == reference._buffered
            assert tree.render() == reference.render()


# -- semantic trees ---------------------------------------------------------- #


def test_semantic_tree_folds() -> None:
    for seed in range(200):
        rng = random.Random(seed)
        below: dict[int, list[int]] = {0: []}
        values = {i: str(i) for i in range(12)}
        folds: list[str] = []

        def fold(value: str, kids: list[str], folds: list[str] = folds) -> str:
            folds.append(value)
            return f"{value}({' '.join(kids)})"

        for i in range(1, 12):
            below[rng.randrange(i)].append(i)
            below[i] = []

        def spec(i: int, below: dict = below, values: dict = values) -> dict:
            kids = {kid: spec(kid) for kid in below[i]}
            children = {"order": below[i], "values": kids}
            return {"id": i, "value": values[i], "children": children}

        def preorder(i: int, below: dict = below) -> list[int]:
            return [i] + [k for kid in below[i] for k in preorder(kid)]

        tree = SemTree.from_json(spec(0), fold)
        assert list(tree._nodes) == preorder(0)
        cached: set[int] = set()

        def expect(
            i: int, cached: set = cached, below: dict = below, values: dict = values
        ) -> list[str]:
            """The folds that reading ``i`` runs, children first."""
            if i in cached:
                return []
            cached.add(i)
            return [v for kid in below[i] for v in expect(kid)] + [values[i]]

        for _ in range(20):
            node = rng.randrange(12)
            if rng.random() < 0.4:
                values[node] += "'"
                tree.set_node_value(node, values[node])
                while node is not None:
                    cached.discard(node)
                    node = next((p for p in below if node in below[p]), None)
            else:
                folds.clear()
                tree.derived(node)
                assert folds == expect(node)
            for i in range(12):
                assert tree._nodes[i]._dirty == (i not in cached)


def test_a_fold_that_raises_leaves_its_ancestors_dirty() -> None:
    def fold(value: int, kids: list[int]) -> int:
        if value < 0:
            raise ValueError("negative")
        return value + sum(kids)

    tree: SemTree = SemTree(fold)
    tree.add("a", 1)
    tree.insert_child("a", "b", 1)
    tree.insert_child("b", "c", -1)
    with pytest.raises(ValueError, match="negative"):
        tree.derived("a")
    tree.set_node_value("c", 3)
    assert tree.derived("a") == 5


# -- charts ------------------------------------------------------------------ #


def test_chart_depth_entry_and_exit() -> None:
    for seed in range(200):
        rng = random.Random(seed)
        parent = {i: rng.randrange(i) for i in range(1, 14)}
        below = {i: [k for k in parent if parent[k] == i] for i in range(14)}
        parallel = {i for i in range(14) if rng.random() < 0.5}
        states: dict[str, dict] = {}
        for i in rng.sample(range(14), 14):
            state = states[f"s{i}"] = {"entry": [f"+{i}"], "exit": [f"-{i}"]}
            if i:
                state["parent"] = f"s{parent[i]}"
            if below[i] and i in parallel:
                state["parallel"] = True
            elif below[i]:
                state["initial"] = f"s{below[i][-1]}"
            state["on"] = {"go": f"s{rng.randrange(14)}"}
        order = {sid: n for n, sid in enumerate(states)}
        for kids in below.values():
            kids_first = kids[-1:]
            kids.sort(key=lambda k: order[f"s{k}"])
            kids.append(kids_first[0] if kids_first else -1)

        defn = ChartDef.from_chart({"initial": "s0", "states": states})
        entered: list[str] = []

        def enter(i: int, depth: int) -> None:
            entered.append(f"+{i}")  # noqa: B023
            *kids, initial = below[i]  # noqa: B023
            for kid in kids if i in parallel else [initial] * bool(kids):  # noqa: B023
                enter(kid, depth + 1)

        def check_depth(i: int, depth: int) -> None:
            assert defn.depth_of(f"s{i}") == depth  # noqa: B023
            for kid in below[i][:-1]:  # noqa: B023
                check_depth(kid, depth + 1)

        enter(0, 0)
        check_depth(0, 0)
        chart = StateChart({}, defn)
        assert chart.last_actions() == entered

        for _ in range(4):
            config = set(chart.configuration())
            chart.send("go")
            exited = {a[1:] for a in chart.last_actions() if a[0] == "-"}
            regions = {
                anc
                for anc in states
                if {s[1:] for s in config if defn.is_proper_descendant(s, anc)}
                <= exited
            }
            # What was left is a union of whole subtrees of the configuration.
            for sid in exited:
                assert f"s{sid}" in config
            for anc in regions:
                assert all(
                    s[1:] in exited for s in config if defn.is_proper_descendant(s, anc)
                )


# -- views ------------------------------------------------------------------- #


def _stringify(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return "" if value is None else str(value)


def _eval(expr: Any, signals: dict, payload: Any = None) -> Any:
    if not isinstance(expr, dict):
        return expr
    args = expr["args"]

    def at(i: int) -> Any:
        return _eval(args[i], signals, payload)

    match expr["op"], args[0] if args else None:
        case "lit", value:
            return value
        case "ref", sid:
            return signals[sid]
        case "if", _:
            return at(1) if at(0) else at(2)
        case "eq", _:
            return at(0) == at(1)
        case "concat", _:
            return "".join(_stringify(at(i)) for i in range(len(args)))
        case "trim", _:
            return _stringify(at(0)).strip()
        case "call", "event":
            return payload
        case "call", "not":
            return not at(1)
        case "call", "add":
            return sum(at(i) for i in range(1, len(args)))
        case "call", "len":
            return len(at(1))
    raise AssertionError(expr)


def test_view_expressions_and_effects() -> None:
    rng = random.Random(7)
    signals = {"n": 3, "t": " é😀 ", "f": False}

    def op(name: str, *args: Any) -> dict:
        return {"op": name, "args": list(args)}

    def flag(depth: int) -> Any:
        if depth == 0:
            return rng.choice([True, False, op("ref", "f")])
        return rng.choice(
            [
                lambda: op("eq", any_(depth - 1), any_(depth - 1)),
                lambda: op("call", "not", flag(depth - 1)),
                lambda: op("if", flag(depth - 1), flag(0), flag(depth - 1)),
            ]
        )()

    def number(depth: int) -> Any:
        if depth == 0:
            return rng.choice([rng.randrange(-4, 5), op("ref", "n")])
        many = [number(depth - 1) for _ in range(rng.randrange(2, 5))]
        return rng.choice(
            [op("call", "add", *many), op("call", "len", text(depth - 1))]
        )

    def text(depth: int) -> Any:
        if depth == 0:
            return rng.choice(["", " a ", op("ref", "t"), op("lit", "x")])
        many = [any_(depth - 1) for _ in range(rng.randrange(4))]
        return rng.choice([op("concat", *many), op("trim", any_(depth - 1))])

    def any_(depth: int) -> Any:
        make = rng.choice([flag, number, text, lambda _: None])
        return make(rng.randrange(depth + 1))

    for _ in range(1000):
        expr = op("concat", any_(4), any_(4))
        event = op("set", "t", op("call", "event"))
        effect = op("batch", op("set", "n", number(3)), op("batch", event))
        node = {"role": "button", "text": expr, "effects": {"activate": effect}}
        doc = {"id": "v", "root": "r", "nodes": {"r": node}}
        doc["signals"] = {sid: {"initial": v} for sid, v in signals.items()}
        view = View(doc)
        assert view.expressions_json()["r.text"] == _eval(expr, signals)
        trace = view.dispatch("r", "activate", "sent")
        assert [entry["signal"] for entry in trace] == ["n", "t"]
        assert view.expressions_json()["r.text"] == _eval(expr, view.signals_json())


# The first fault in document order is the one reported.
@pytest.mark.parametrize(
    ("args", "message"),
    [
        ([{"op": "concat", "args": [1.5]}, {"op": "no"}], "non-integer number 1.5"),
        ([{"op": "no", "args": []}, 1.5], "unknown expression op `no`"),
        ([{"op": "call", "args": ["not", {"op": "eq", "args": []}]}], "eq takes two"),
        ([{"op": "call", "args": ["not", 3]}], "r.text: not expects a boolean"),
        ([{"op": "call", "args": ["event"]}], "event is illegal outside an effect"),
        ([{"op": "if", "args": [1, 2, 3]}], "r.text: if condition must be a boolean"),
    ],
)
def test_view_expression_errors(args: list, message: str) -> None:
    node = {"role": "text", "text": {"op": "concat", "args": args}}
    with pytest.raises(ValueError, match=message):
        View({"id": "v", "root": "r", "signals": {}, "nodes": {"r": node}})


@pytest.mark.parametrize(
    ("children", "message"),
    [
        ({"r": ["a", "b"], "a": ["b"], "b": []}, "node `b` has more than one parent"),
        ({"r": ["a"], "a": ["b"], "b": ["a"]}, "children cycle at `a`"),
        ({"r": ["a", "x"], "a": ["y"]}, "children name unknown node `y`"),
        ({"r": [], "a": []}, "a node is not reachable from root"),
    ],
)
def test_view_tree_errors(children: dict, message: str) -> None:
    nodes = {nid: {"role": "region", "children": c} for nid, c in children.items()}
    with pytest.raises(ValueError, match=message):
        View({"id": "v", "root": "r", "signals": {}, "nodes": nodes})


# -- frames ------------------------------------------------------------------ #


def _value(rng: random.Random, depth: int) -> Any:
    match rng.randrange(6 if depth else 4):
        case 0:
            return rng.choice([0, 1, -1, 127, 128, 70000, 2**40, -40000])
        case 1:
            return rng.choice([None, True, False])
        case 2 | 3:
            return rng.choice(["", "k", '"[{\\', "é😀\n", "x" * 40])
        case 4:
            return [_value(rng, depth - 1) for _ in range(rng.randrange(4))]
        case _:
            keys = rng.sample(["a", "b", "]", "}{"], rng.randrange(4))
            return {key: _value(rng, depth - 1) for key in keys}


def test_msgpack_values() -> None:
    rng = random.Random(3)
    for _ in range(3000):
        value = _value(rng, 5)
        frame = msgpack_pack(value)
        assert msgpack_unpack(frame) == value
        assert msgpack_unpack(b"\x92" + frame + frame) == [value, value]
        with pytest.raises(MsgpackCodecError, match="truncated"):
            msgpack_unpack(frame[:-1])
        with pytest.raises(MsgpackCodecError, match="trailing"):
            msgpack_unpack(frame + b"\x00")
    with pytest.raises(MsgpackCodecError, match=r"string keys, got \[1\]"):
        msgpack_unpack(b"\x81\x91\x01\x01")


def _outcome(parse: Any, text: str) -> Any:
    try:
        return repr(parse(text))
    except json.JSONDecodeError as error:
        return error.pos


def test_json_values_and_errors() -> None:
    rng = random.Random(5)
    for _ in range(3000):
        value = _value(rng, 5)
        text = json.dumps(
            value, indent=rng.choice([None, 1]), ensure_ascii=rng.random() < 0.5
        )
        assert _nested._parse(text) == value
        if text:
            at = rng.randrange(len(text))
            broken = (
                text[:at] + rng.choice(["", ",", "]", "}", '"', "1"]) + text[at + 1 :]
            )
            assert _outcome(_nested._parse, broken) == _outcome(json.loads, broken)


def test_json_depth_and_clipping() -> None:
    assert _nested._json_depth('{"[[[[": ["\\"[[", {"a": []}], "b": 1}') == 4
    assert _nested._json_depth('"[[[[') == 0
    for depth in (_nested.PLAIN_DEPTH, _nested.PLAIN_DEPTH + 1):
        value = _nested.loads("[" * depth + "]" * depth)
        for _ in range(_nested.PLAIN_DEPTH - 1):
            (value,) = value
        plain = depth == _nested.PLAIN_DEPTH
        assert repr(value) == ("[]" if plain else "[<nested value>]")


# -- block alignment --------------------------------------------------------- #


def _align(old: list[dict], new: list[dict]) -> tuple[list[str], list[int]]:
    keys = [block_key(b) for b in old]
    matched: set[int] = set()
    matches = [""] * len(new)
    for ni, block in enumerate(new):
        if block_key(block) in keys:
            oi = keys.index(block_key(block))
            if oi not in matched:
                matched.add(oi)
                matches[ni] = f"Same:{oi}"
    rest = [oi for oi in range(len(old)) if oi not in matched]
    for ni, block in enumerate(new):
        if matches[ni]:
            continue
        if rest and similarity(block["text"], old[rest[0]]["text"]) >= (
            EDIT_SIMILARITY_MIN
        ):
            matched.add(rest[0])
            matches[ni] = f"Edited:{rest.pop(0)}"
        else:
            matches[ni] = "Inserted"
    return matches, [oi for oi in range(len(old)) if oi not in matched]


def test_block_alignment() -> None:
    rng = random.Random(11)
    for _ in range(2000):
        old, new = (
            [
                {"text": " ".join(rng.choices("abcd", k=rng.randrange(1, 4)))}
                for _ in range(rng.randrange(8))
            ]
            for _ in range(2)
        )
        alignment = align(old, new)
        assert (alignment.matches, alignment.removed) == _align(old, new)


# -- replay encoding --------------------------------------------------------- #


def _replay_frame(tag: bytes, body: bytes) -> bytes:
    return b"%s%d:%s" % (tag, len(body), body)


def _replay_canonical(value: Any, path: str) -> bytes:
    if value is None:
        return b"n0:"
    if value is True:
        return b"b1:1"
    if value is False:
        return b"b1:0"
    if isinstance(value, Enum):
        return _replay_frame(
            b"e",
            _replay_frame(b"s", type(value).__qualname__.encode())
            + _replay_canonical(value.value, f"{path}.value"),
        )
    if isinstance(value, int):
        return _replay_frame(b"i", repr(int(value)).encode())
    if isinstance(value, float):
        return _replay_frame(b"f", float(value).hex().encode())
    if isinstance(value, str):
        return _replay_frame(b"s", value.encode())
    if isinstance(value, bytes | bytearray | memoryview):
        return _replay_frame(b"y", bytes(value))
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        body = _replay_frame(b"s", type(value).__qualname__.encode())
        for f in dataclasses.fields(value):
            body += _replay_frame(b"s", f.name.encode()) + _replay_canonical(
                getattr(value, f.name), f"{path}.{f.name}"
            )
        return _replay_frame(b"d", body)
    if isinstance(value, Mapping):
        entries = [
            _replay_canonical(key, f"{path}[key]")
            + _replay_canonical(item, f"{path}[{key!r}]")
            for key, item in value.items()
        ]
        return _replay_frame(b"m", b"".join(sorted(entries)))
    if isinstance(value, Set):
        return _replay_frame(
            b"t",
            b"".join(sorted(_replay_canonical(item, f"{path}{{}}") for item in value)),
        )
    if isinstance(value, Sequence):
        return _replay_frame(
            b"l",
            b"".join(
                _replay_canonical(item, f"{path}[{index}]")
                for index, item in enumerate(value)
            ),
        )
    msg = (
        f"{path}: {type(value).__module__}.{type(value).__qualname__} has no "
        "canonical encoding; observe a plain value, a dataclass, or a "
        "mapping/sequence/set of them instead"
    )
    raise ReplayEncodingError(msg)


class _Colour(Enum):
    RED = "red"
    PAIR = (1, ("x", None))


class _Size(IntEnum):
    ONE = 1


@dataclass(frozen=True)
class _Pair:
    left: Any
    right: Any = None


@dataclass(eq=False)
class _ByIdentity:
    """Distinct as a set member or a key, yet encoded like its equals."""

    value: Any


def _replay_value(rng: random.Random, depth: int, hashable: bool = False) -> Any:
    def inner(hashable: bool = hashable) -> Any:
        return _replay_value(rng, depth - 1, hashable)

    kinds = ["scalar", "tuple", "frozenset", "pair", "identity"]
    if not hashable:
        kinds += ["list", "dict", "dict", "set", "object"]
    kind = rng.choice(kinds) if depth else "scalar"
    size = rng.randrange(4)
    if kind == "tuple":
        return tuple(inner() for _ in range(size))
    if kind == "frozenset":
        return frozenset(inner(True) for _ in range(size))
    if kind == "pair":
        return _Pair(inner(), inner())
    if kind == "identity":
        return _ByIdentity(inner())
    if kind == "list":
        return [inner() for _ in range(size)]
    if kind == "dict":
        return {inner(True): inner() for _ in range(size)}
    if kind == "set":
        return {inner(True) for _ in range(size)}
    if kind == "object" and rng.random() < 0.4:
        return object()
    long = "ab" * rng.choice([1, 2500])
    plain = [None, True, False, 0, -7, 10**30, 0.0, -0.0, 1.5, float("nan"), "", "é"]
    others = [long, long + "c", long.encode(), _Size.ONE, _Colour.RED, _Colour.PAIR]
    return rng.choice(plain + others)


def _replay_outcome(encode: Any, *args: Any) -> bytes | str:
    try:
        return encode(*args)
    except ReplayEncodingError as error:
        return str(error)


def test_replay_encoding() -> None:
    rng = random.Random(5)
    outcomes = []
    for _ in range(6000):
        value = _replay_value(rng, rng.randrange(6))
        outcomes.append(_replay_outcome(canonical_bytes, value))
        assert outcomes[-1] == _replay_outcome(_replay_canonical, value, "value")
    refused = [outcome for outcome in outcomes if isinstance(outcome, str)]
    large = [outcome for outcome in outcomes if len(outcome) > 2 * _JOIN_LIMIT]
    assert len(refused) > 100
    assert len(large) > 100
