"""Host-neutral view compute document.

Install lowers each signal to a :class:`~lazily.cell.Cell`, each text, hidden,
or disabled expression to a guarded :func:`~lazily.signal.computed`, and the
optional chart to one :class:`~lazily.statechart.StateChart`. Dispatch runs
effect trees. The conformance trace records ``set`` and ``send`` only.
"""

from __future__ import annotations

from typing import Any

from .cell import Cell
from .effect import effect
from .signal import computed
from .statechart import ChartDef, StateChart


_ROLES = {"text", "button", "field", "list", "region"}
_FLOWS = {"row", "column", "stack"}
_ALIGNS = {"start", "center", "end", "stretch"}
_EVENTS = {"activate", "change", "submit"}
_EXPR_OPS = {"lit", "ref", "call", "if", "eq", "concat", "trim"}
_EFFECT_OPS = {"set", "batch", "send"}
_CALLS = {"event", "not", "add", "len"}
_NODE_FIELDS = {
    "role",
    "children",
    "layout",
    "text",
    "bind",
    "hidden",
    "disabled",
    "effects",
}


def _allow(obj: dict[str, Any], keys: set[str], what: str) -> None:
    for key in obj:
        if key not in keys:
            raise ValueError(f"{what} has unknown field `{key}`")


def _req(obj: dict[str, Any], key: str, what: str) -> Any:
    if key not in obj:
        raise ValueError(f"{what} missing `{key}`")
    return obj[key]


def _literal(value: Any) -> Any:
    if value is None or isinstance(value, bool | str):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        raise ValueError(f"non-integer number {value}")
    raise ValueError("value must be null, boolean, integer, or string")


def _stringify(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    return value


def _is_expr(value: Any) -> bool:
    return isinstance(value, dict)


def _validate_call(args: list[Any], in_effect: bool) -> None:
    """Validate a call apart from its arguments."""
    if not args or not isinstance(args[0], str):
        raise ValueError("call takes a name")
    name = args[0]
    if name not in _CALLS:
        raise ValueError(f"unknown call `{name}`")
    count = len(args) - 1
    if name == "event":
        if count:
            raise ValueError("event takes no arguments")
        if not in_effect:
            raise ValueError("event is illegal outside an effect")
    elif name == "not":
        if count != 1:
            raise ValueError("not takes one boolean")
    elif name == "add":
        if count < 2:
            raise ValueError("add takes two or more integers")
    elif name == "len" and count != 1:
        raise ValueError("len takes one string")


def _validate_arg(value: Any, signals: set[str], in_effect: bool) -> None:
    """Validate an expression or a literal, in document order.

    An explicit stack, because expressions nest as deep as their document.
    """
    stack = [value]
    while stack:
        expr = stack.pop()
        if not _is_expr(expr):
            _literal(expr)
            continue
        _allow(expr, {"op", "args"}, "expression")
        op = _req(expr, "op", "expression")
        if op not in _EXPR_OPS:
            raise ValueError(f"unknown expression op `{op}`")
        args = _req(expr, "args", "expression")
        if not isinstance(args, list):
            raise ValueError("expression args must be an array")
        if op == "lit":
            if len(args) != 1:
                raise ValueError("lit takes one literal")
            _literal(args[0])
        elif op == "ref":
            if len(args) != 1 or not isinstance(args[0], str):
                raise ValueError("ref takes one signal id")
            if args[0] not in signals:
                raise ValueError(f"unknown signal `{args[0]}`")
        elif op == "call":
            _validate_call(args, in_effect)
            stack.extend(args[:0:-1])
        else:
            if op == "if" and len(args) != 3:
                raise ValueError("if takes three arguments")
            if op == "eq" and len(args) != 2:
                raise ValueError("eq takes two arguments")
            if op == "trim" and len(args) != 1:
                raise ValueError("trim takes one value")
            stack.extend(reversed(args))


def _validate_effect(
    effect_doc: dict[str, Any], signals: set[str], has_chart: bool
) -> None:
    stack: list[Any] = [effect_doc]
    while stack:
        doc = stack.pop()
        if not isinstance(doc, dict):
            raise ValueError("effect must be an object")
        _allow(doc, {"op", "args"}, "effect")
        op = _req(doc, "op", "effect")
        if op not in _EFFECT_OPS:
            raise ValueError(f"unknown effect op `{op}`")
        args = _req(doc, "args", "effect")
        if not isinstance(args, list):
            raise ValueError("effect args must be an array")
        if op == "set":
            if len(args) != 2 or not isinstance(args[0], str):
                raise ValueError("set takes a signal id and a value")
            if args[0] not in signals:
                raise ValueError(f"unknown signal `{args[0]}`")
            _validate_arg(args[1], signals, True)
        elif op == "send":
            if not has_chart:
                raise ValueError("send requires a chart")
            if len(args) not in (1, 2) or not isinstance(args[0], str):
                raise ValueError("send takes an event name and an optional payload")
            if len(args) == 2:
                _validate_arg(args[1], signals, True)
        elif op == "batch":
            if not args:
                raise ValueError("batch takes one or more effects")
            stack.extend(reversed(args))


def _standing_text(value: Any, signals: set[str]) -> dict[str, Any]:
    if isinstance(value, str):
        return {"op": "lit", "args": [value]}
    if isinstance(value, dict):
        _validate_arg(value, signals, False)
        return value
    raise ValueError("text must be a string or an expression")


def _standing_flag(field: str, value: Any, signals: set[str]) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"op": "lit", "args": [value]}
    if isinstance(value, dict):
        _validate_arg(value, signals, False)
        return value
    raise ValueError(f"{field} must be a boolean or an expression")


def _parse_children(nid: str, value: Any) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"node `{nid}` children must be an array")
    seen: set[str] = set()
    for child in value:
        if not isinstance(child, str) or not child:
            raise ValueError(f"node `{nid}` children must be non-empty strings")
        if child in seen:
            raise ValueError(f"node `{nid}` repeats child `{child}`")
        seen.add(child)
    return list(value)


def _parse_layout(nid: str, value: Any) -> str | None:
    if not isinstance(value, dict):
        raise ValueError(f"node `{nid}` layout must be an object")
    _allow(value, {"flow", "align", "grow"}, f"node `{nid}` layout")
    flow = value.get("flow")
    if flow is not None and flow not in _FLOWS:
        raise ValueError(f"unknown flow `{flow}`")
    align = value.get("align")
    if align is not None and align not in _ALIGNS:
        raise ValueError(f"unknown align `{align}`")
    grow = value.get("grow")
    if grow is not None and (
        isinstance(grow, bool) or not isinstance(grow, int) or grow < 0
    ):
        raise ValueError(f"node `{nid}` layout.grow must be an integer >= 0")
    return flow if isinstance(flow, str) else None


def _check_tree(root: str, nodes: dict[str, dict[str, Any]]) -> None:
    on_path: set[str] = set()
    done: set[str] = set()
    # The nodes from the root to the current one, with their children to come.
    path: list[tuple[str, Any]] = []

    def enter(nid: str) -> None:
        if nid in on_path:
            raise ValueError(f"children cycle at `{nid}`")
        if nid in done:
            raise ValueError(f"node `{nid}` has more than one parent")
        on_path.add(nid)
        path.append((nid, iter(nodes[nid]["children"])))

    enter(root)
    while path:
        nid, children = path[-1]
        for child in children:
            if child not in nodes:
                raise ValueError(f"children name unknown node `{child}`")
            enter(child)
            break
        else:
            path.pop()
            on_path.remove(nid)
            done.add(nid)
    if len(done) != len(nodes):
        raise ValueError("a node is not reachable from root")


class _Pending:
    """An operation that has not seen all its arguments."""

    __slots__ = ("args", "next", "op", "seen")

    def __init__(self, op: str, args: list[Any], first: int) -> None:
        self.op = op
        self.args = args
        self.next = first
        self.seen: list[Any] = []

    def take(self) -> Any:
        """The next argument to evaluate."""
        arg = self.args[self.next]
        self.next += 1
        return arg

    def accept(self, value: Any) -> bool:
        """Take the value of the latest argument; whether it was the last one."""
        op = self.op
        if op == "if" and not isinstance(value, bool):
            raise ValueError("if condition must be a boolean")
        if op == "not" and not isinstance(value, bool):
            raise ValueError("not expects a boolean")
        if op == "add" and (isinstance(value, bool) or not isinstance(value, int)):
            raise ValueError("add expects integers")
        if op == "len" and not isinstance(value, str):
            raise ValueError("len expects a string")
        self.seen.append(value)
        return op == "if" or self.next == len(self.args)

    def result(self) -> Any:
        """The value of the operation, for every one but ``if``."""
        op = self.op
        seen = self.seen
        if op == "eq":
            return seen[0] == seen[1]
        if op == "concat":
            return "".join(map(_stringify, seen))
        if op == "trim":
            return _stringify(seen[0]).strip()
        if op == "not":
            return not seen[0]
        if op == "add":
            return sum(seen)
        return len(seen[0])


def _eval_arg(value: Any, read: Any, payload: Any) -> Any:
    """Evaluate an expression or a literal.

    Expressions nest as deep as their document, so the operations that wait for
    an argument are on a stack.
    """
    waiting: list[_Pending] = []
    while True:
        result: Any
        if _is_expr(value):
            op = value["op"]
            args = value["args"]
            first = 0
            if op == "call":
                op = args[0]
                first = 1
            if first == 0 and op == "lit":
                result = _literal(args[0])
            elif first == 0 and op == "ref":
                result = read(args[0])
            elif first == 1 and op == "event":
                if payload is _NO_EVENT:
                    raise ValueError("event is illegal outside an effect")
                result = payload
            elif op == "concat" and not args:
                result = ""
            else:
                waiting.append(_Pending(op, args, first))
                value = waiting[-1].take()
                continue
        else:
            result = _literal(value)
        while waiting:
            top = waiting[-1]
            if not top.accept(result):
                value = top.take()
                break
            waiting.pop()
            if top.op == "if":
                # The branch takes the place of the ``if``.
                value = top.args[1 if result else 2]
                break
            result = top.result()
        else:
            return result


class _NoEvent:
    pass


_NO_EVENT = _NoEvent()


class View:
    """A view document installed on one reactive context."""

    def __init__(self, doc: dict[str, Any]) -> None:
        if not isinstance(doc, dict):
            raise ValueError("view must be a JSON object")
        _allow(doc, {"id", "root", "signals", "nodes", "chart"}, "view")
        view_id = _req(doc, "id", "view")
        if not isinstance(view_id, str) or not view_id:
            raise ValueError("view id must be a non-empty string")
        root = _req(doc, "root", "view")
        if not isinstance(root, str) or not root:
            raise ValueError("view root must be a non-empty string")
        signals_doc = _req(doc, "signals", "view")
        if not isinstance(signals_doc, dict):
            raise ValueError("view `signals` must be an object")
        signal_ids: set[str] = set()
        initials: dict[str, Any] = {}
        for sid, raw in signals_doc.items():
            if not sid:
                raise ValueError("signal id must be a non-empty string")
            if not isinstance(raw, dict):
                raise ValueError(f"signal `{sid}` must be an object")
            _allow(raw, {"initial"}, f"signal `{sid}`")
            signal_ids.add(sid)
            initials[sid] = _literal(_req(raw, "initial", f"signal `{sid}`"))

        has_chart = "chart" in doc
        chart_doc = doc.get("chart")
        if has_chart and not isinstance(chart_doc, dict):
            raise ValueError("chart must be a statechart document")

        nodes_doc = _req(doc, "nodes", "view")
        if not isinstance(nodes_doc, dict) or not nodes_doc:
            raise ValueError("view nodes must contain at least one node")
        nodes: dict[str, dict[str, Any]] = {}
        effects: dict[str, dict[str, Any]] = {}
        expr_docs: list[tuple[str, dict[str, Any]]] = []
        for nid, raw in nodes_doc.items():
            if not nid:
                raise ValueError("node id must be a non-empty string")
            if not isinstance(raw, dict):
                raise ValueError(f"node `{nid}` must be an object")
            _allow(raw, _NODE_FIELDS, f"node `{nid}`")
            role = _req(raw, "role", f"node `{nid}`")
            if role not in _ROLES:
                raise ValueError(f"unknown role `{role}`")
            children = (
                _parse_children(nid, raw["children"]) if "children" in raw else []
            )
            flow = _parse_layout(nid, raw["layout"]) if "layout" in raw else None
            if "bind" in raw:
                bind = raw["bind"]
                if not isinstance(bind, str) or not bind:
                    raise ValueError(f"node `{nid}` bind must be a non-empty string")
                if bind not in signal_ids:
                    raise ValueError(f"bind names unknown signal `{bind}`")
            if "text" in raw:
                expr_docs.append(
                    (f"{nid}.text", _standing_text(raw["text"], signal_ids))
                )
            if "hidden" in raw:
                expr_docs.append(
                    (
                        f"{nid}.hidden",
                        _standing_flag("hidden", raw["hidden"], signal_ids),
                    )
                )
            if "disabled" in raw:
                expr_docs.append(
                    (
                        f"{nid}.disabled",
                        _standing_flag("disabled", raw["disabled"], signal_ids),
                    )
                )
            if "effects" in raw:
                raw_effects = raw["effects"]
                if not isinstance(raw_effects, dict):
                    raise ValueError(f"node `{nid}` effects must be an object")
                _allow(raw_effects, _EVENTS, f"node `{nid}` effects")
                stored: dict[str, Any] = {}
                for event, effect_doc in raw_effects.items():
                    if not isinstance(effect_doc, dict):
                        raise ValueError("effect must be an object")
                    _validate_effect(effect_doc, signal_ids, has_chart)
                    stored[event] = effect_doc
                if stored:
                    effects[nid] = stored
            nodes[nid] = {"role": role, "children": children, "flow": flow}
        if root not in nodes:
            raise ValueError(f"root `{root}` is not a node")
        _check_tree(root, nodes)

        ctx: dict[str, Any] = {}
        signals = {sid: Cell(ctx, initial) for sid, initial in initials.items()}

        def read_bare(sid: str) -> Any:
            cell = signals.get(sid)
            if cell is None:
                raise ValueError(f"unknown signal `{sid}`")
            return cell.value

        for key, expr in expr_docs:
            try:
                _eval_arg(expr, read_bare, _NO_EVENT)
            except ValueError as exc:
                raise ValueError(f"{key}: {exc}") from exc

        exprs: dict[str, Any] = {}
        for key, expr in expr_docs:

            def compute(c: Any, expr: dict[str, Any] = expr) -> Any:
                def read(sid: str) -> Any:
                    cell = signals.get(sid)
                    if cell is None:
                        raise ValueError(f"unknown signal `{sid}`")
                    return c.read(cell)

                return _eval_arg(expr, read, _NO_EVENT)

            exprs[key] = computed(ctx, compute)

        chart = (
            StateChart(ctx, ChartDef.from_chart(chart_doc))
            if chart_doc is not None
            else None
        )
        watched = list(exprs.values()) or list(signals.values())

        def subscribe(c: Any) -> None:
            for node in watched:
                c.read(node)

        effect(subscribe)(ctx)

        self._root = root
        self._nodes = nodes
        self._signals = signals
        self._exprs = exprs
        self._effects = effects
        self._chart = chart
        self._payload: Any = _NO_EVENT

    def signals_json(self) -> dict[str, Any]:
        return {sid: cell.value for sid, cell in self._signals.items()}

    def expressions_json(self) -> dict[str, Any]:
        return {key: node.value for key, node in self._exprs.items()}

    def layout_json(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []

        stack = [self._root]
        while stack:
            nid = stack.pop()
            node = self._nodes[nid]
            out.append(
                {
                    "id": nid,
                    "role": node["role"],
                    "children": node["children"],
                    "flow": node["flow"],
                }
            )
            stack.extend(reversed(node["children"]))
        return out

    def chart_json(self) -> list[str] | None:
        if self._chart is None:
            return None
        return self._chart.active_leaves()

    def dispatch(self, node: str, event: str, value: Any) -> list[dict[str, Any]]:
        if event not in _EVENTS:
            raise ValueError(f"unknown event `{event}`")
        if node not in self._nodes:
            raise ValueError(f"unknown node `{node}`")
        effect_doc = self._effects.get(node, {}).get(event)
        if effect_doc is None:
            return []
        self._payload = _literal(value)
        trace: list[dict[str, Any]] = []
        try:
            self._exec(effect_doc, trace)
        finally:
            self._payload = _NO_EVENT
        return trace

    def _read(self, sid: str) -> Any:
        cell = self._signals.get(sid)
        if cell is None:
            raise ValueError(f"unknown signal `{sid}`")
        return cell.value

    def _eval(self, value: Any) -> Any:
        return _eval_arg(value, self._read, self._payload)

    def _exec(self, effect_doc: dict[str, Any], trace: list[dict[str, Any]]) -> None:
        stack = [effect_doc]
        while stack:
            doc = stack.pop()
            op = doc["op"]
            args = doc["args"]
            if op == "set":
                sid = args[0]
                cell = self._signals.get(sid)
                if cell is None:
                    raise ValueError(f"unknown signal `{sid}`")
                value = self._eval(args[1])
                cell.set(value)
                trace.append({"op": "set", "signal": sid, "value": value})
            elif op == "send":
                if self._chart is None:
                    raise ValueError("send requires a chart")
                record: dict[str, Any] = {"op": "send", "event": args[0]}
                if len(args) == 2:
                    record["payload"] = self._eval(args[1])
                self._chart.send(args[0], {})
                trace.append(record)
            elif op == "batch":
                stack.extend(reversed(args))
            else:
                raise ValueError(f"unknown effect op `{op}`")
