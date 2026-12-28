"""Walks whose depth follows the data are limited by memory, not by the stack.

Text, trees, charts, views and frames come from a peer or a document, so their
depth does too. Every case here raised ``RecursionError``, hung, or took minutes
while these walks recursed once per level or rescanned their input.
"""

from __future__ import annotations

import json
import sys
import tracemalloc
from collections import UserString
from dataclasses import dataclass
from enum import Enum
from typing import Any

import pytest

from lazily.ipc import CausalReceipts, IpcMessage
from lazily.lossless_tree_crdt import (
    ROOT,
    LosslessTreeCrdt,
    TreeVersionFrontier,
    key_between,
    tree_update_from_wire,
)
from lazily.msgpack_codec import MsgpackCodecError, msgpack_unpack
from lazily.replay import (
    ReplayEncodingError,
    ReplayHarness,
    ReplayLog,
    canonical_bytes,
)
from lazily.semtree import SemTree
from lazily.seqcrdt import Position, SeqCrdt
from lazily.stable_id import align
from lazily.statechart import ChartDef, StateChart
from lazily.textcrdt import ROOT as TEXT_ROOT
from lazily.textcrdt import OpId, TextCrdt, TextOp
from lazily.view import View


_DEEP = 20_000


# -- text -------------------------------------------------------------------- #


def _letters(n: int) -> str:
    return "".join(chr(97 + i % 26) for i in range(n))


def _exercise(crdt: TextCrdt, text: str) -> None:
    """Read, export, apply, edit, merge and collect a replica of ``text``."""
    assert crdt.text() == text
    assert len(crdt) == len(text)
    ops = crdt.delta_since({})
    applied = TextCrdt(90)
    applied.apply_delta(ops[::-1])
    assert applied.text() == text
    fork = crdt.fork(91)
    middle = len(text) // 2
    fork.insert(middle, "|")
    fork.delete(0)
    crdt.merge(fork)
    edited = f"{text[1:middle]}|{text[middle:]}"
    assert crdt.text() == edited
    crdt.gc(True)
    assert crdt.text() == edited


def test_text_typed_by_one_author() -> None:
    text = _letters(_DEEP)
    _exercise(TextCrdt.seed(1, text), text)


@pytest.mark.parametrize("chained", [True, False], ids=["forward", "in reverse"])
def test_text_from_two_peers(chained: bool) -> None:
    text = _letters(_DEEP)

    def op_id(i: int) -> OpId:
        return OpId(i, 1 + i % 2)

    if chained:
        ops = [
            TextOp(op_id(i), ch, op_id(i - 1) if i > 1 else TEXT_ROOT, False)
            for i, ch in enumerate(text, 1)
        ]
    else:
        ops = [
            TextOp(op_id(i), ch, TEXT_ROOT, False)
            for i, ch in enumerate(reversed(text), 1)
        ]
    crdt = TextCrdt(3)
    crdt.apply_delta(ops)
    _exercise(crdt, text)


# -- keys and trees ---------------------------------------------------------- #


def test_a_key_as_long_as_its_neighbour() -> None:
    long = (255,) * 200_000
    assert key_between(long, None) == (*long, 128)
    assert key_between((0, *long), (1,)) == (0, *long, 128)

    seq: SeqCrdt[int] = SeqCrdt(1)
    seq.insert_back("a", 0, 1)
    seq._elements["a"].position = Position(long, 2)
    seq.insert_back("b", 1, 2)
    seq.insert_back("c", 2, 3)
    seq.move_after("c", "a", 4)
    assert seq.order() == ["a", "c", "b"]


@pytest.mark.parametrize("shape", ["nested", "nested, in reverse", "wide"])
def test_a_large_tree_from_a_peer(shape: str) -> None:
    def op(i: int, parent: int, frac: list[int], seed: dict) -> dict:
        node = {"counter": i, "peer": 1}
        up = {"counter": parent, "peer": 1 if parent else 0}
        sort = {"frac": frac, "peer": 1}
        create = {"id": node, "parent": up, "sort": sort, "seed": seed}
        return {"id": node, "kind": {"CreateNode": create}}

    element = {"Element": {"kind": "e"}}
    wide = shape == "wide"
    ops = [
        op(i, 0 if wide else i - 1, [i // 200, i % 200, 1], element)
        for i in range(1, _DEEP + 1)
    ]
    ops.append(op(_DEEP + 1, _DEEP, [128], {"Leaf": {"kind": "Raw", "text": "leaf"}}))
    if shape == "nested, in reverse":
        ops.reverse()

    tree = LosslessTreeCrdt(2)
    tree.apply_update(tree_update_from_wire({"ops": ops}))
    assert tree.render() == "leaf"
    assert len(tree.diff(TreeVersionFrontier()).ops) == _DEEP + 1
    assert len(tree.children(ROOT)) == (_DEEP if wide else 1)
    assert tree.fork(3).render() == "leaf"


# -- semantic trees ---------------------------------------------------------- #


def test_a_deep_semantic_tree() -> None:
    spec: dict = {"id": 0, "value": 1}
    for i in range(1, _DEEP):
        children = {"order": [i - 1], "values": {i - 1: spec}}
        spec = {"id": i, "value": 1, "children": children}
    root = _DEEP - 1
    tree = SemTree.from_json(spec)
    assert tree.derived(root) == _DEEP
    tree.set_node_value(0, 5)
    assert tree.derived(root) == _DEEP + 4


@pytest.mark.parametrize("deep", [True, False], ids=["downwards", "sideways"])
def test_a_semantic_tree_built_node_by_node(deep: bool) -> None:
    tree: SemTree = SemTree()
    tree.add(0, 1)
    for i in range(1, _DEEP):
        tree.insert_child(i - 1 if deep else 0, i, 1)
    assert tree.derived(0) == _DEEP
    tree.set_node_value(_DEEP - 1, 5)
    assert tree.derived(0) == _DEEP + 4


def test_a_semantic_tree_that_contains_itself_is_refused() -> None:
    tree: SemTree = SemTree()
    tree.add("a", 1)
    tree.insert_child("a", "b", 1)
    tree.insert_child("b", "a", 1)
    with pytest.raises(RecursionError, match="cycle at 'a'"):
        tree.derived("a")


# -- charts ------------------------------------------------------------------ #


def test_a_deeply_nested_chart() -> None:
    states: dict = {}
    for i in range(_DEEP):
        states[f"s{i}"] = state = {}
        if i:
            state["parent"] = f"s{i - 1}"
        if i < _DEEP - 1:
            state["initial"] = f"s{i + 1}"
    leaf = f"s{_DEEP - 1}"
    states[leaf]["on"] = {"restart": "s0"}
    states["s0"]["exit"] = ["bye"]
    defn = ChartDef.from_chart({"initial": "s0", "states": states})
    assert defn.depth_of(leaf) == _DEEP - 1
    chart = StateChart({}, defn)
    assert chart.active_leaves() == [leaf]
    assert chart.send("restart")
    assert chart.active_leaves() == [leaf]


@pytest.mark.parametrize(
    ("states", "message"),
    [
        (
            {
                "r": {"on": {"go": "a"}},
                "a": {"parent": "b"},
                "b": {"parent": "a"},
            },
            "state a: parent states form a cycle",
        ),
        (
            {"r": {"initial": "a"}, "a": {"parent": "r", "initial": "r"}},
            "state r: initial states form a cycle",
        ),
        (
            {"r": {"on": {"go": "a"}}, "a": {"parent": "r", "initial": "a"}},
            "state a: initial states form a cycle",
        ),
        (
            {
                "r": {"parallel": True},
                "a": {"parent": "r"},
                "b": {"parent": "r", "initial": "r"},
            },
            "state r: initial states form a cycle",
        ),
    ],
)
def test_a_chart_with_a_cycle_is_refused(states: dict, message: str) -> None:
    with pytest.raises(TypeError, match=message):
        ChartDef.from_chart({"initial": "r", "states": states})


def test_a_deeply_nested_state_kind_is_refused() -> None:
    with pytest.raises(TypeError, match="unknown state kind"):
        ChartDef.from_chart({"initial": "r", "states": {"r": {"kind": _nested(_DEEP)}}})


# -- views ------------------------------------------------------------------- #


def _view(nodes: dict) -> View:
    signals = {"s": {"initial": 1}}
    return View({"id": "v", "root": "n0", "signals": signals, "nodes": nodes})


def test_deeply_nested_view_nodes() -> None:
    nodes: dict = {
        f"n{i}": {"role": "region", "children": [f"n{i + 1}"]} for i in range(_DEEP - 1)
    }
    nodes[f"n{_DEEP - 1}"] = {"role": "region"}
    layout = _view(nodes).layout_json()
    assert [entry["id"] for entry in layout] == list(nodes)


def test_deeply_nested_view_expressions_and_effects() -> None:
    expr: dict = {"op": "ref", "args": ["s"]}
    effect: dict = {"op": "set", "args": ["s", 7]}
    for _ in range(_DEEP):
        expr = {"op": "concat", "args": [expr]}
        effect = {"op": "batch", "args": [effect]}
    node = {"role": "button", "text": expr, "effects": {"activate": effect}}
    view = _view({"n0": node})
    assert view.expressions_json() == {"n0.text": "1"}
    trace = view.dispatch("n0", "activate", None)
    assert trace == [{"op": "set", "signal": "s", "value": 7}]
    assert view.expressions_json() == {"n0.text": "7"}


# -- frames ------------------------------------------------------------------ #


def _nested(depth: int) -> list:
    value: list = []
    for _ in range(depth - 1):
        value = [value]
    return value


def _text(value: str) -> bytes:
    return bytes([0xA0 + len(value)]) + value.encode()


_FRAMES = {
    "msgpack": (
        IpcMessage.decode_msgpack,
        [b"\x91" * _DEEP + b"\x05", b"\x81\xa1a" * _DEEP + b"\x05"],
        b"\x81" + _text("Snapshot") + b"\x82" + _text("epoch") + b"\x07" + _text("new"),
        b"",
        b"\x81"
        + _text("Delta")
        + b"\x83"
        + _text("ops")
        + b"\x90"
        + _text("epoch")
        + b"\x02"
        + _text("base_epoch"),
    ),
    "json": (
        IpcMessage.decode_json,
        [b"[" * _DEEP + b"]" * _DEEP, b'{"a":' * _DEEP + b"1" + b"}" * _DEEP],
        b'{"Snapshot":{"epoch":7,"new":',
        b"}}",
        b'{"Delta":{"ops":[],"epoch":2,"base_epoch":',
    ),
}


@pytest.mark.parametrize("codec", list(_FRAMES))
def test_deeply_nested_frames(codec: str) -> None:
    decode, nested, before, after, wrong_field = _FRAMES[codec]
    for value in nested:
        with pytest.raises(ValueError, match="IpcMessage"):
            decode(value)
        with pytest.raises(ValueError, match=r"truncated|Expecting"):
            decode(value[: _DEEP - 1])
        # A field from a newer peer is ignored, whatever it holds.
        snapshot = decode(before + value + after).snapshot
        assert snapshot is not None
        assert snapshot.epoch == 7
        with pytest.raises(ValueError, match=r"Delta\.base_epoch"):
            decode(wrong_field + value + after)


def test_the_schemaless_msgpack_view_of_a_deep_value_is_complete() -> None:
    value = msgpack_unpack(b"\x91" * _DEEP + b"\x05")
    for _ in range(_DEEP):
        (value,) = value
    assert value == 5
    with pytest.raises(MsgpackCodecError, match="string keys, got <list nested"):
        msgpack_unpack(b"\x81" + b"\x91" * _DEEP + b"\x05\x01")


def test_a_length_prefix_that_its_frame_cannot_hold_is_refused_at_once() -> None:
    huge = [bytes.fromhex(f"{tag}ffffffff") for tag in ("df", "dd", "db", "c6")]
    huge.append(b"\xdc\xff\xff" * _DEEP)
    snapshot = b"\x81" + _text("Snapshot") + b"\x82" + _text("epoch") + b"\x07"
    frames = [
        before + value
        for before in (b"", snapshot + _text("new"), snapshot + _text("nodes"))
        for value in huge
    ]
    tracemalloc.start()
    try:
        for frame in frames:
            for decode in (msgpack_unpack, IpcMessage.decode_msgpack):
                with pytest.raises(MsgpackCodecError, match=r"truncated|not msgpack"):
                    decode(frame)
        assert tracemalloc.get_traced_memory()[1] < 32 * 2**20
    finally:
        tracemalloc.stop()


def test_a_deep_receipt_frame() -> None:
    with pytest.raises(ValueError):
        CausalReceipts.decode_json("[" * _DEEP + "]" * _DEEP)


def test_wide_numbers_share_one_frame() -> None:
    nodes = [200, 201, 40000, 40001, 70000, 70001, 1099511627776, 202]
    ops = [{"Invalidate": {"node": node}} for node in nodes]
    wire = {"Delta": {"base_epoch": 300, "epoch": 301, "ops": ops}}
    message = IpcMessage.from_wire(wire)
    assert IpcMessage.decode_msgpack(message.encode_msgpack()) == message
    assert msgpack_unpack(message.encode_msgpack()) == wire
    assert json.loads(message.encode_json()) == wire


# -- replay encoding --------------------------------------------------------- #


@dataclass(frozen=True, eq=False)
class _Box:
    value: Any


class _Tag(Enum):
    A = "a"


def _encoded_nest(depth: int, tag: str, before: str = "", after: str = "") -> bytes:
    """``depth`` frames around ``n0:``, built from the inside out."""
    pieces = ["n0:"]
    size = 3
    for _ in range(depth):
        body = len(before) + size + len(after)
        header = f"{tag}{body}:"
        pieces.append(header + before)
        size = len(header) + body
    return ("".join(reversed(pieces)) + after * depth).encode()


@pytest.mark.parametrize("depth", [_DEEP, 10 * _DEEP])
@pytest.mark.parametrize(
    ("wrap", "frame"),
    [
        (lambda v: [v], ("l",)),
        (lambda v: (v, 1), ("l", "", "i1:1")),
        (lambda v: {"b": 1, "a": v}, ("m", "s1:a", "s1:bi1:1")),
        (lambda v: {_Tag.A: v}, ("m", "e11:s4:_Tags1:a")),
        (lambda v: frozenset([v]), ("t",)),
        (_Box, ("d", "s4:_Boxs5:value")),
    ],
    ids=["list", "tuple", "dict", "enum key", "set", "dataclass"],
)
def test_a_deep_replay_value(wrap, frame, depth) -> None:
    value: Any = None
    for _ in range(depth):
        value = wrap(value)
    assert canonical_bytes(value) == _encoded_nest(depth, *frame)


def test_deep_members_are_ordered_by_their_bytes() -> None:
    # Both members of a pair agree on all but their last bytes, and neither is
    # joined before they are compared.
    def nest(leaf: str) -> Any:
        value: Any = leaf
        for _ in range(_DEEP):
            value = (value,)
        return value

    small, large = _Box(nest("a")), _Box(nest("b"))
    first, second = canonical_bytes(small), canonical_bytes(large)
    assert first < second
    for pair in ([small, large], [large, small]):
        members = first + second
        assert canonical_bytes(dict.fromkeys(pair).keys()) == (
            b"t%d:%s" % (len(members), members)
        )
        entries = first + b"n0:" + second + b"n0:"
        assert canonical_bytes(dict.fromkeys(pair)) == (
            b"m%d:%s" % (len(entries), entries)
        )


def test_entries_whose_keys_encode_alike_are_ordered_by_value() -> None:
    entries = {
        b"d19:s4:_Boxs5:valuei1:1" + canonical_bytes(v) for v in ("a", "b" * 9999)
    }
    body = b"".join(sorted(entries))
    for values in (("a", "b" * 9999), ("b" * 9999, "a")):
        value = {_Box(1): v for v in values}
        assert canonical_bytes(value) == b"m%d:%s" % (len(body), body)


def test_a_deep_event_payload_replays() -> None:
    payload: Any = 0
    for _ in range(10 * _DEEP):
        payload = {"next": payload}
    log = ReplayLog.from_records([("add", payload)])

    class Last:
        value: Any = None

        def apply(self, event: Any) -> None:
            self.value = event.payload

        def observe(self) -> dict[str, Any]:
            return {"value": self.value}

    ReplayHarness(Last).prove(log)


def test_a_deep_value_without_an_encoding_is_refused() -> None:
    value: Any = object()
    for _ in range(10 * _DEEP):
        value = [value]
    with pytest.raises(ReplayEncodingError, match="no canonical encoding"):
        canonical_bytes(value)
    key: Any = 1
    for _ in range(10 * _DEEP):
        key = frozenset([key])
    with pytest.raises(ReplayEncodingError, match=r"^value\[<frozenset>\]: "):
        canonical_bytes({key: object()})


def test_an_endless_replay_value_is_refused(monkeypatch) -> None:
    loop: list = [1]
    loop.append({"back": loop})
    with pytest.raises(
        ReplayEncodingError, match=r"^value\[1\]\['back'\]: list contains itself$"
    ):
        canonical_bytes(loop)
    shared = [1]
    assert canonical_bytes([shared, shared]) == b"l14:l4:i1:1l4:i1:1"
    # Each member of a UserString is a new UserString.
    monkeypatch.setattr(sys.modules["lazily.replay"], "_MAX_DEPTH", _DEEP)
    with pytest.raises(ReplayEncodingError, match=f"nests more than {_DEEP} deep"):
        canonical_bytes(UserString("ab"))


# -- block alignment --------------------------------------------------------- #


def test_aligning_many_blocks() -> None:
    old = [{"text": f"old{i}"} for i in range(_DEEP)]
    new = [{"text": f"new{i}"} for i in range(_DEEP)]
    assert align(old, old[::-1]).matches[0] == f"Same:{_DEEP - 1}"
    alignment = align(old, new)
    assert set(alignment.matches) == {"Inserted"}
    assert len(alignment.removed) == _DEEP
