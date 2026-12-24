"""Translates Verilog into Python functions, and runs them by events.

Every process of the design (``initial``, ``always``, a continuous assignment)
becomes one Python function, which is compiled before the simulation starts.
Processes that wait are generators. As in Verilator, signals have two states:
there is no ``x``, and ``z`` counts as 0.

Supported: modules with parameters and instances of each other, ``wire``,
``reg``, ``logic``, ``integer``, ``genvar`` loops, memories, signed numbers,
functions and tasks, all operators, blocking and nonblocking assignments,
delays, events, ``if``, ``case``, ``casez``, loops, ``$display``, ``$time``,
``$random``, ``$finish`` and the like, ``\\`define`` and ``\\`timescale``.
"""

from __future__ import annotations

import heapq
import itertools
import math
import random
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any


class VerilogError(ValueError):
    """A mistake in the source, with the line where it was found."""

    def __init__(self, message: str, line: int = 0) -> None:
        super().__init__(message)
        self.line = line


# --------------------------------------------------------------------------- #
# Words
# --------------------------------------------------------------------------- #

_TOKEN = re.compile(
    r"(?P<space>[ \t\r\f]+|//[^\n]*|/\*.*?\*/|\(\*(?!\s*\)).*?\*\))"
    r"|(?P<newline>\n)"
    r"|(?P<string>\"(?:\\.|[^\"\\\n])*\")"
    r"|(?P<based>(?:\d[\d_]*)?\s*'[sS]?[bodhBODH]\s*[0-9a-fA-FxXzZ?_]+)"
    r"|(?P<real>\d[\d_]*(?:\.\d[\d_]*(?:[eE][-+]?\d+)?|[eE][-+]?\d+))"
    r"|(?P<number>\d[\d_]*)"
    r"|(?P<name>[A-Za-z_][\w$]*|\\\S+|\$\w+)"
    r"|(?P<operator><<<|>>>|===|!==|\+:|-:|\+\+|--|<<=|>>=|\+=|-=|\*=|/=|%=|&=|\|=|\^=|<<|>>|<=|>=|==|!=|&&|\|\||\*\*|~&|~\||~\^|\^~|->|[-+*/%&|^~!<>=?:;,.()\[\]{}#@])",
    re.DOTALL,
)
_KEYWORDS = frozenset(
    "module endmodule input output inout wire reg logic integer real parameter localparam assign always initial begin end if else"
    " case casez casex endcase default for while repeat forever posedge negedge or signed function endfunction task endtask genvar"
    " generate endgenerate wait disable always_ff always_comb always_latch int bit".split()
)
_DIRECTIVE = re.compile(r"`(\w+)([^\n]*)")


@dataclass(frozen=True)
class _Token:
    kind: str
    text: str
    line: int


def _strip_comments(text: str) -> str:
    def blank(match: re.Match[str]) -> str:
        return match.group() if match.group().startswith('"') else re.sub(r"[^\n]", " ", match.group())

    return re.sub(r"\"(?:\\.|[^\"\\\n])*\"|//[^\n]*|/\*.*?\*/", blank, text, flags=re.DOTALL)


def _preprocess(text: str) -> tuple[str, float]:
    """Carry out the directives; returns the text and the unit of time in seconds."""
    macros: dict[str, str] = {}
    unit = 1e-9
    active = [True]
    lines = []
    for number, line in enumerate(_strip_comments(text).split("\n"), start=1):
        match = _DIRECTIVE.match(line.strip())
        word = match.group(1) if match else ""
        rest = match.group(2).strip() if match else ""
        if word in ("ifdef", "ifndef"):
            active.append(active[-1] and (rest in macros) == (word == "ifdef"))
        elif word == "else" and len(active) > 1:
            active[-1] = active[-2] and not active[-1]
        elif word == "endif" and len(active) > 1:
            active.pop()
        elif not active[-1]:
            pass
        elif word == "define":
            name, _, value = rest.partition(" ")
            if "(" in name:
                raise VerilogError("macros with arguments are not supported", number)
            macros[name] = value.strip()
        elif word == "undef":
            macros.pop(rest, None)
        elif word == "timescale":
            found = re.match(r"(1|10|100)\s*([munpf]?)s\b", rest)
            if found is None:
                raise VerilogError("the time scale is not understood", number)
            unit = int(found[1]) * {"": 1.0, "m": 1e-3, "u": 1e-6, "n": 1e-9, "p": 1e-12, "f": 1e-15}[found[2]]
        elif word in ("default_nettype", "resetall", "celldefine", "endcelldefine"):
            pass
        elif word == "include":
            raise VerilogError("`include is not supported; put all modules in this text", number)
        else:
            for _ in range(20):
                if "`" not in line:
                    break

                def expand(found: re.Match[str]) -> str:
                    if found[1] not in macros:
                        raise VerilogError(f"`{found[1]} is not defined", number)
                    return macros[found[1]]

                line = re.sub(r"`(\w+)", expand, line)
            lines.append(line)
            continue
        lines.append("")
    if len(active) > 1:
        raise VerilogError("`endif is missing", len(lines))
    return "\n".join(lines), unit


def _tokens(text: str) -> list[_Token]:
    found, position, line = [], 0, 1
    while position < len(text):
        match = _TOKEN.match(text, position)
        if match is None:
            raise VerilogError(f"unexpected {text[position]!r}", line)
        kind = match.lastgroup or ""
        if kind not in ("space", "newline"):
            word = match.group()
            if kind == "name" and word in _KEYWORDS:
                kind = "keyword"
            found.append(_Token(kind, word.lstrip("\\"), line))
        line += match.group().count("\n")
        position = match.end()
    return found


# --------------------------------------------------------------------------- #
# Syntax tree. Expressions are tuples: (kind, line, ...)
# --------------------------------------------------------------------------- #

Expr = tuple[Any, ...]
Stmt = tuple[Any, ...]


@dataclass
class _Declaration:
    name: str
    kind: str  # wire, reg, integer, real, parameter, genvar
    line: int
    range: tuple[Expr, Expr] | None = None
    array: tuple[Expr, Expr] | None = None
    is_signed: bool = False
    direction: str = ""
    value: Expr | None = None
    is_local: bool = False


@dataclass
class _Routine:
    name: str
    line: int
    is_task: bool
    result: _Declaration
    declarations: list[_Declaration]
    body: Stmt


@dataclass
class _Instance:
    module: str
    name: str
    line: int
    parameters: list[tuple[str, Expr]]
    ports: list[tuple[str, Expr | None]]


@dataclass
class _Module:
    name: str
    line: int
    ports: list[str] = field(default_factory=list)
    declarations: dict[str, _Declaration] = field(default_factory=dict)
    items: list[tuple[Any, ...]] = field(default_factory=list)
    routines: dict[str, _Routine] = field(default_factory=dict)


_BINARY = (
    ("||",), ("&&",), ("|",), ("^", "~^", "^~"), ("&",), ("==", "!=", "===", "!=="), ("<", "<=", ">", ">="), ("<<", ">>", "<<<", ">>>"),
    ("+", "-"), ("*", "/", "%"), ("**",),
)  # fmt: skip
_LEVEL = {operator: level for level, operators in enumerate(_BINARY, start=1) for operator in operators}
_UNARY = ("+", "-", "!", "~", "&", "|", "^", "~&", "~|", "~^", "^~")


class _Parser:
    def __init__(self, text: str) -> None:
        self._tokens = _tokens(text)
        self._at = 0
        self._last_line = text.count("\n") + 1
        self.modules: dict[str, _Module] = {}

    # -- tokens -------------------------------------------------------------- #

    @property
    def _token(self) -> _Token:
        return self._tokens[self._at] if self._at < len(self._tokens) else _Token("end", "", self._last_line)

    @property
    def _line(self) -> int:
        return self._token.line

    def _is(self, *texts: str) -> bool:
        return self._token.text in texts and self._token.kind in ("operator", "keyword")

    def _take(self, *texts: str) -> bool:
        if self._is(*texts):
            self._at += 1
            return True
        return False

    def _need(self, text: str) -> None:
        if not self._take(text):
            # A missing sign at the end of a line belongs to that line.
            line = self._tokens[self._at - 1].line if self._at else self._line
            raise VerilogError(f"expected {text!r} before {self._token.text or 'the end of the text'!r}", line)

    def _name(self) -> str:
        token = self._token
        if token.kind != "name" or token.text.startswith("$"):
            raise VerilogError(f"expected a name instead of {token.text or 'the end of the text'!r}", token.line)
        self._at += 1
        return token.text

    # -- modules ------------------------------------------------------------- #

    def parse(self) -> dict[str, _Module]:
        while self._token.kind != "end":
            self._need("module")
            module = _Module(self._name(), self._line)
            if module.name in self.modules:
                raise VerilogError(f"there are two modules called {module.name}", module.line)
            self._header(module)
            while not self._take("endmodule"):
                self._item(module, module.items)
            self.modules[module.name] = module
            while self._take(";"):
                pass
        if not self.modules:
            raise VerilogError("there is no module", 1)
        return self.modules

    def _header(self, module: _Module) -> None:
        if self._take("#"):
            self._need("(")
            while not self._take(")"):
                self._take("parameter")
                self._parameters(module, is_local=False, is_header=True)
                self._take(",")
        if self._take("(") and not self._take(")"):
            pattern: _Declaration | None = None
            while True:
                if self._is("input", "output", "inout"):
                    pattern = self._type(self._direction())
                    self._declare(module, pattern, self._name(), is_port=True)
                elif pattern is not None:
                    self._declare(module, pattern, self._name(), is_port=True)
                else:
                    module.ports.append(self._name())
                if self._take(")"):
                    break
                self._need(",")
        self._need(";")

    def _direction(self) -> str:
        self._at += 1
        return self._tokens[self._at - 1].text

    def _type(self, direction: str = "") -> _Declaration:
        line = self._line
        kind = "wire"
        if self._is("wire", "reg", "logic", "integer", "real", "int", "bit"):
            kind = {"logic": "reg", "bit": "reg", "int": "integer"}.get(self._token.text, self._token.text)
            self._at += 1
        is_signed = self._take("signed") or kind == "integer"
        return _Declaration("", kind, line, self._range(), None, is_signed, direction)

    def _range(self) -> tuple[Expr, Expr] | None:
        if not self._take("["):
            return None
        high = self._expression()
        self._need(":")
        low = self._expression()
        self._need("]")
        return high, low

    def _declare(self, module: _Module, pattern: _Declaration, name: str, is_port: bool = False) -> _Declaration:
        known = module.declarations.get(name)
        found = _Declaration(name, pattern.kind, self._line, pattern.range, None, pattern.is_signed, pattern.direction)
        if known is not None:
            # "output q; reg q;" describes one signal in two parts.
            if bool(known.direction) == bool(pattern.direction):
                raise VerilogError(f"{name} is declared twice", self._line)
            found.direction = known.direction or found.direction
            found.kind = "reg" if "reg" in (known.kind, found.kind) else found.kind
            found.range, found.is_signed = found.range or known.range, found.is_signed or known.is_signed
        if is_port:
            module.ports.append(name)
        module.declarations[name] = found
        return found

    def _parameters(self, module: _Module, is_local: bool, is_header: bool = False) -> None:
        self._take("integer", "real", "int")
        self._take("signed")
        self._range()
        while True:
            line, name = self._line, self._name()
            if name in module.declarations:
                raise VerilogError(f"{name} is declared twice", line)
            self._need("=")
            module.declarations[name] = _Declaration(name, "parameter", line, value=self._expression(), is_local=is_local)
            after = self._tokens[self._at + 1] if self._at + 1 < len(self._tokens) else self._token
            if is_header and after.kind != "name" or not self._take(","):
                return

    def _item(self, module: _Module, items: list[tuple[Any, ...]]) -> None:
        line, word = self._line, self._token.text
        if self._token.kind == "end":
            raise VerilogError("'endmodule' is missing", line)
        if self._is("input", "output", "inout"):
            pattern = self._type(self._direction())
            self._names(module, pattern, items)
        elif self._is("wire", "reg", "logic", "integer", "real", "int", "bit"):
            self._names(module, self._type(), items)
        elif self._take("genvar"):
            while True:
                name = self._name()
                module.declarations[name] = _Declaration(name, "genvar", line)
                if not self._take(","):
                    break
            self._need(";")
        elif self._take("parameter", "localparam"):
            self._parameters(module, is_local=word == "localparam")
            self._need(";")
        elif self._take("assign"):
            delay = self._delay()
            while True:
                target = self._target()
                self._need("=")
                items.append(("assign", line, target, self._expression(), delay))
                if not self._take(","):
                    break
            self._need(";")
        elif self._take("initial"):
            items.append(("initial", line, self._statement()))
        elif self._take("always", "always_ff", "always_comb", "always_latch"):
            body = self._statement()
            if word in ("always_comb", "always_latch"):
                body = ("wait", line, ("star",), body)
            items.append(("always", line, body))
        elif self._take("function", "task"):
            routine = self._routine(word == "task", line)
            module.routines[routine.name] = routine
        elif self._take("generate"):
            while not self._take("endgenerate"):
                self._item(module, items)
        elif self._is("for", "if", "begin"):
            items.append(self._generated(module))
        elif self._take(";"):
            pass
        elif self._token.kind == "name" and not word.startswith("$"):
            self._instances(items)
        else:
            raise VerilogError(f"unexpected {word!r}", line)

    def _names(self, module: _Module, pattern: _Declaration, items: list[tuple[Any, ...]]) -> None:
        while True:
            line, name = self._line, self._name()
            declaration = self._declare(module, pattern, name)
            declaration.array = self._range()
            if self._take("="):
                value = self._expression()
                kind = "assign" if declaration.kind == "wire" else "initial"
                assignment = ("name", line, name)
                items.append(("assign", line, assignment, value, None) if kind == "assign"
                             else ("initial", line, ("set", line, assignment, value, None, False)))  # fmt: skip
            if not self._take(","):
                break
        self._need(";")

    def _generated(self, module: _Module) -> tuple[Any, ...]:
        """Read a loop or condition around parts of a module."""
        line = self._line
        inside: list[tuple[Any, ...]] = []
        if self._take("begin"):
            if self._take(":"):
                self._name()
            while not self._take("end"):
                self._item(module, inside)
            return ("group", line, inside)
        if self._take("if"):
            self._need("(")
            condition = self._expression()
            self._need(")")
            self._item(module, inside)
            other: list[tuple[Any, ...]] = []
            if self._take("else"):
                self._item(module, other)
            return ("generate_if", line, condition, inside, other)
        self._need("for")
        self._need("(")
        self._take("genvar")
        name = self._name()
        module.declarations.setdefault(name, _Declaration(name, "genvar", line))
        self._need("=")
        start = self._expression()
        self._need(";")
        condition = self._expression()
        self._need(";")
        step = self._loop_step(name)
        self._need(")")
        self._item(module, inside)
        return ("generate_for", line, name, start, condition, step, inside)

    def _loop_step(self, name: str) -> Expr:
        line = self._line
        if self._name() != name:
            raise VerilogError(f"the loop must change {name}", line)
        self._need("=")
        return self._expression()

    def _routine(self, is_task: bool, line: int) -> _Routine:
        result = _Declaration("", "reg", line)
        if not is_task:
            self._take("automatic")
            result = self._type()
        name = self._name()
        result.name = name
        declarations: list[_Declaration] = []
        if self._take("("):
            pattern: _Declaration | None = None
            while not self._take(")"):
                if self._is("input", "output", "inout"):
                    pattern = self._type(self._direction())
                if pattern is None:
                    raise VerilogError("expected 'input'", self._line)
                declarations.append(_Declaration(self._name(), "reg", self._line, pattern.range, None, pattern.is_signed, pattern.direction))
                self._take(",")
        self._need(";")
        while self._is("input", "output", "inout", "reg", "integer", "logic", "int", "real"):
            direction = self._direction() if self._is("input", "output", "inout") else ""
            pattern = self._type(direction)
            while True:
                kind = "real" if pattern.kind == "real" else "reg"
                item = _Declaration(self._name(), kind, self._line, pattern.range, None, pattern.is_signed, direction)
                if pattern.kind == "integer":
                    item.range = (("number", line, 31, 32, True), ("number", line, 0, 32, True))
                declarations.append(item)
                if not self._take(","):
                    break
            self._need(";")
        body = self._statement()
        self._need("endtask" if is_task else "endfunction")
        return _Routine(name, line, is_task, result, declarations, body)

    def _instances(self, items: list[tuple[Any, ...]]) -> None:
        module = self._name()
        parameters: list[tuple[str, Expr]] = []
        if self._take("#"):
            self._need("(")
            parameters = [(name, value) for name, value in self._connections() if value is not None]
        while True:
            line, name = self._line, self._name()
            self._need("(")
            items.append(("instance", line, _Instance(module, name, line, parameters, self._connections())))
            if not self._take(","):
                break
        self._need(";")

    def _connections(self) -> list[tuple[str, Expr | None]]:
        found: list[tuple[str, Expr | None]] = []
        while not self._take(")"):
            if self._take("."):
                name = self._name()
                self._need("(")
                value = None if self._is(")") else self._expression()
                self._need(")")
                found.append((name, value))
            else:
                found.append(("", self._expression()))
            if not self._is(")"):
                self._need(",")
        return found

    # -- statements ---------------------------------------------------------- #

    def _delay(self) -> Expr | None:
        if not self._take("#"):
            return None
        if self._take("("):
            value = self._expression()
            self._need(")")
            return value
        return self._primary()

    def _events(self) -> tuple[Any, ...]:
        if self._take("*"):
            return ("star",)
        if not self._take("("):
            return ("edges", [("", ("name", self._line, self._name()))])
        if self._take("*"):
            self._need(")")
            return ("star",)
        edges = []
        while True:
            edge = "posedge" if self._take("posedge") else "negedge" if self._take("negedge") else ""
            edges.append((edge, self._expression()))
            if self._take(")"):
                return ("edges", edges)
            if not self._take("or", ","):
                self._need(")")

    def _statement(self) -> Stmt:
        line = self._line
        if self._take(";"):
            return ("block", line, [])
        if self._take("begin"):
            local: list[_Declaration] = []
            if self._take(":"):
                self._name()
            while self._is("reg", "integer", "logic", "int", "real"):
                raise VerilogError("declare variables in the module, not inside begin ... end", self._line)
            statements = []
            while not self._take("end"):
                if self._token.kind == "end" or self._is("endmodule"):
                    raise VerilogError("'end' is missing for this 'begin'", line)
                statements.append(self._statement())
            return ("block", line, statements, local)
        if self._take("if"):
            self._need("(")
            condition = self._expression()
            self._need(")")
            chosen = self._statement()
            return ("if", line, condition, chosen, self._statement() if self._take("else") else None)
        if self._is("case", "casez", "casex"):
            return self._case()
        if self._take("for"):
            self._need("(")
            first = self._assignment()
            self._need(";")
            condition = self._expression()
            self._need(";")
            step = self._assignment()
            self._need(")")
            return ("for", line, first, condition, step, self._statement())
        if self._take("while"):
            self._need("(")
            condition = self._expression()
            self._need(")")
            return ("while", line, condition, self._statement())
        if self._take("repeat"):
            self._need("(")
            count = self._expression()
            self._need(")")
            return ("repeat", line, count, self._statement())
        if self._take("forever"):
            return ("while", line, ("number", line, 1, 1, False), self._statement())
        if self._is("#"):
            delay = self._delay()
            return ("delay", line, delay, self._statement())
        if self._take("@"):
            events = self._events()
            return ("wait", line, events, self._statement())
        if self._take("wait"):
            self._need("(")
            condition = self._expression()
            self._need(")")
            return ("until", line, condition, self._statement())
        if self._token.kind == "name" and self._token.text.startswith("$"):
            name = self._token.text
            self._at += 1
            arguments = self._arguments() if self._take("(") else []
            self._need(";")
            return ("system", line, name, arguments)
        if self._token.kind == "name" and self._following() in (";", "("):
            name = self._name()
            arguments = self._arguments() if self._take("(") else []
            self._need(";")
            return ("call", line, name, arguments)
        found = self._assignment()
        self._need(";")
        return found

    def _following(self) -> str:
        return self._tokens[self._at + 1].text if self._at + 1 < len(self._tokens) else ""

    def _assignment(self) -> Stmt:
        line = self._line
        one: Expr = ("number", line, 1, 32, True)
        if self._is("++", "--"):
            sign = self._token.text[0]
            self._at += 1
            target = self._target()
            return ("set", line, target, ("binary", line, sign, target, one), None, False)
        target = self._target()
        word = self._token.text
        if self._take("++", "--"):
            return ("set", line, target, ("binary", line, word[0], target, one), None, False)
        if self._take("<<=", ">>=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^="):
            return ("set", line, target, ("binary", line, word[:-1], target, self._expression()), None, False)
        is_late = self._take("<=")
        if not is_late:
            self._need("=")
        delay = self._delay()
        return ("set", line, target, self._expression(), delay, is_late)

    def _case(self) -> Stmt:
        line, is_wild = self._line, self._token.text != "case"
        self._at += 1
        self._need("(")
        subject = self._expression()
        self._need(")")
        branches: list[tuple[list[Expr], Stmt]] = []
        default: Stmt | None = None
        while not self._take("endcase"):
            if self._token.kind == "end" or self._is("endmodule", "end"):
                raise VerilogError("'endcase' is missing for this 'case'", line)
            if self._take("default"):
                self._take(":")
                default = self._statement()
                continue
            labels = [self._expression()]
            while self._take(","):
                labels.append(self._expression())
            self._need(":")
            branches.append((labels, self._statement()))
        return ("case", line, subject, branches, default, is_wild)

    def _target(self) -> Expr:
        if self._is("{"):
            line = self._line
            self._at += 1
            parts = [self._target()]
            while self._take(","):
                parts.append(self._target())
            self._need("}")
            return ("concat", line, parts)
        line = self._line
        return self._selected(("name", line, self._name()))

    # -- expressions ---------------------------------------------------------- #

    def _expression(self) -> Expr:
        line = self._line
        condition = self._operation(1)
        if not self._take("?"):
            return condition
        first = self._expression()
        self._need(":")
        return ("choose", line, condition, first, self._expression())

    def _operation(self, lowest: int) -> Expr:
        left = self._unary()
        while self._token.kind == "operator" and (level := _LEVEL.get(self._token.text, 0)) >= lowest:
            line, operator = self._line, self._token.text
            self._at += 1
            left = ("binary", line, operator, left, self._operation(level + 1))
        return left

    def _unary(self) -> Expr:
        if self._token.kind == "operator" and self._token.text in _UNARY:
            line, operator = self._line, self._token.text
            self._at += 1
            return ("unary", line, operator, self._unary())
        return self._primary()

    def _arguments(self) -> list[Expr]:
        found: list[Expr] = []
        while not self._take(")"):
            found.append(self._expression())
            if not self._is(")"):
                self._need(",")
        return found

    def _primary(self) -> Expr:
        token, line = self._token, self._line
        if token.kind in ("number", "based", "real"):
            self._at += 1
            return _number(token)
        if token.kind == "string":
            self._at += 1
            return ("string", line, token.text[1:-1].encode().decode("unicode_escape"))
        if self._take("("):
            inner = self._expression()
            self._need(")")
            return inner
        if self._take("{"):
            first = self._expression()
            if self._take("{"):
                parts = [self._expression()]
                while self._take(","):
                    parts.append(self._expression())
                self._need("}")
                self._need("}")
                return ("repeat", line, first, ("concat", line, parts))
            parts = [first]
            while self._take(","):
                parts.append(self._expression())
            self._need("}")
            return ("concat", line, parts)
        if token.kind == "name" and token.text.startswith("$"):
            self._at += 1
            return ("system", line, token.text, self._arguments() if self._take("(") else [])
        name = self._name()
        if self._take("("):
            return ("call", line, name, self._arguments())
        return self._selected(("name", line, name))

    def _selected(self, inner: Expr) -> Expr:
        while self._take("["):
            line = self._line
            first = self._expression()
            if self._take(":"):
                inner = ("part", line, inner, first, self._expression())
            elif self._is("+:", "-:"):
                is_up = self._token.text == "+:"
                self._at += 1
                inner = ("slide", line, inner, first, self._expression(), is_up)
            else:
                inner = ("index", line, inner, first)
            self._need("]")
        return inner


def _number(token: _Token) -> Expr:
    text = token.text.replace("_", "")
    if token.kind == "real":
        return ("real", token.line, float(text))
    if token.kind == "number":
        return ("number", token.line, int(text), 32, True)
    size, _, rest = text.partition("'")
    is_signed = rest[0] in "sS"
    rest = rest[1:] if is_signed else rest
    base = {"b": 2, "o": 8, "d": 10, "h": 16}[rest[0].lower()]
    digits = rest[1:].strip()
    width = int(size) if size.strip() else 32
    if width < 1:
        raise VerilogError("a number needs at least one bit", token.line)
    bits = {2: 1, 8: 3, 16: 4}.get(base, 0)
    wild = 0  # bits written as z or ?, for casez
    if bits:
        for digit in digits:
            wild = wild << bits | ((1 << bits) - 1 if digit in "zZ?xX" else 0)
    try:
        value = int(re.sub(r"[xXzZ?]", "0", digits), base)
    except ValueError as exc:
        raise VerilogError(f"{token.text} is not a number", token.line) from exc
    return ("number", token.line, value & ((1 << width) - 1), width, is_signed, wild)


# --------------------------------------------------------------------------- #
# Simulation
# --------------------------------------------------------------------------- #

_MOST_STEPS = 200_000


class Simulator:
    """Values of all signals, and what is still to happen.

    Signals are numbered; ``values`` holds them as unsigned numbers. Time is
    counted in units of the time scale, as a float.
    """

    def __init__(self) -> None:
        self.values: list[Any] = []
        self.watchers: list[list[_Process]] = []  # of each signal
        self.queue: list[tuple[float, int, Callable[[], None]]] = []
        self.ready: list[_Process] = []
        self.late: list[Callable[[], None]] = []
        self.now = 0.0
        self.has_finished = False
        self.print: Callable[[str], None] = lambda _text: None
        self.random = random.Random(1)
        self._order = itertools.count()

    def add(self, value: Any) -> int:
        """Add a signal, and return its number."""
        self.values.append(value)
        self.watchers.append([])
        return len(self.values) - 1

    def set(self, number: int, value: Any) -> None:
        """Change a signal, and wake up what waits for it."""
        old = self.values[number]
        if old == value:
            return
        self.values[number] = value
        for process in self.watchers[number]:
            process.notice(number, old, value)

    def at(self, delay: float, action: Callable[[], None]) -> None:
        """Do something later."""
        heapq.heappush(self.queue, (self.now + max(delay, 0.0), next(self._order), action))

    @property
    def next_time(self) -> float:
        """When something happens by itself again; infinite if never."""
        return self.queue[0][0] if self.queue and not self.has_finished else math.inf

    def settle(self) -> None:
        """Carry out all that is to happen now."""
        steps = 0
        while (self.ready or self.late) and not self.has_finished:
            if self.ready:
                # First come, first served; what it wakes up comes in the next round.
                waiting, self.ready = self.ready, []
                for process in waiting:
                    process.is_ready = False
                    process.run()
                    steps += 1
            else:
                waiting_late, self.late = self.late, []
                for action in waiting_late:
                    action()
                steps += 1
            if steps > _MOST_STEPS:
                raise VerilogError("the signals never come to rest; there is a loop without a delay")

    def advance(self, time: float) -> None:
        """Carry out everything up to and including a time."""
        count = 0
        while self.next_time <= time:
            count = count + 1 if self.queue[0][0] <= self.now else 0
            if count > _MOST_STEPS:
                raise VerilogError("time does not go on; there is a loop with a delay of zero")
            self.now, _, action = heapq.heappop(self.queue)
            action()
            while self.queue and self.queue[0][0] <= self.now:
                heapq.heappop(self.queue)[2]()
            self.settle()
        self.now = max(self.now, time)


class _Process:
    """A process of the design. ``make`` returns a generator, or runs at once and returns None."""

    def __init__(self, simulator: Simulator, make: Callable[[], Any], repeats: bool) -> None:
        self._simulator, self._make, self._repeats = simulator, make, repeats
        self._generator: Iterator[Any] | None = None
        self._edges: dict[int, str] = {}
        self.is_ready = False
        self.has_ended = False

    def watch(self, edges: Mapping[int, str]) -> None:
        """Wake up when one of these signals changes."""
        for number in self._edges:
            if number not in edges:
                self._simulator.watchers[number].remove(self)
        for number in edges:
            if number not in self._edges:
                self._simulator.watchers[number].append(self)
        self._edges = dict(edges)

    def notice(self, number: int, old: Any, new: Any) -> None:
        """A watched signal has changed."""
        edge = self._edges[number]
        if edge and bool(old & 1) == bool(new & 1) or edge == "posedge" and not new & 1 or edge == "negedge" and new & 1:
            return
        self.wake()

    def wake(self) -> None:
        """Run in the next round."""
        if not self.is_ready and not self.has_ended:
            self.is_ready = True
            self._simulator.ready.append(self)

    def run(self) -> None:
        """Go on until it waits again."""
        rounds = 0
        while True:
            if self._generator is None:
                made = self._make()
                if made is None:
                    return  # a process that only calculates
                self._generator = made
            try:
                wanted = next(self._generator)
            except StopIteration:
                self._generator = None
                if not self._repeats:
                    self.has_ended = True
                    self.watch({})
                    return
                rounds += 1
                if rounds > 1000:
                    raise VerilogError("an 'always' without a delay or an event never ends") from None
                continue
            if isinstance(wanted, dict):
                self.watch(wanted)
            else:
                self.watch({})
                self._simulator.at(wanted, self.wake)
            return


# --------------------------------------------------------------------------- #
# Code
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class _Signal:
    number: int
    width: int
    is_signed: bool
    low: int = 0  # the number of the last bit
    is_descending: bool = True
    array: tuple[int, int] | None = None  # first and last address
    is_real: bool = False


@dataclass(frozen=True)
class _Value:
    """Python code for an expression, which gives an unsigned number of ``width`` bits."""

    code: str
    width: int
    is_signed: bool = False
    is_real: bool = False
    constant: Any = None

    def number(self) -> str:
        """Return code for the value with its sign."""
        return f"_s({self.code}, {self.width})" if self.is_signed and not self.is_real else self.code


def _signed(value: int, width: int) -> int:
    return value - (1 << width) if value >> (width - 1) & 1 else value


def _divide(a: Any, b: Any) -> Any:
    if isinstance(a, float) or isinstance(b, float):
        return a / b if b else 0.0
    if not b:
        return 0
    result = abs(a) // abs(b)
    return result if (a < 0) == (b < 0) else -result


def _remainder(a: Any, b: Any) -> Any:
    return a - b * _divide(a, b) if b else 0


def _power(a: Any, b: Any) -> Any:
    if isinstance(a, float) or isinstance(b, float):
        return float(a) ** b
    return a**b if 0 <= b < 4096 else 1 if a == 1 else 0


class _Scope:
    """One instance of a module."""

    def __init__(self, module: _Module, path: str) -> None:
        self.module, self.path = module, path
        self.signals: dict[str, _Signal] = {}
        self.constants: dict[str, Any] = {}
        self.locals: dict[str, tuple[str, int, bool, bool]] = {}  # inside a function: code, width, sign, real


class _Builder:
    """Turns modules into processes of a simulator."""

    def __init__(self, modules: dict[str, _Module], unit: float) -> None:
        self._modules, self._unit = modules, unit
        self.simulator = Simulator()
        self._names: dict[str, Any] = {
            "_v": self.simulator.values, "_set": self.simulator.set, "_s": _signed, "_div": _divide, "_mod": _remainder, "_pow": _power,
            "_sim": self.simulator, "_late": self._late, "_display": self._display, "_put": self._put, "_clog2": _clog2, "math": math,
        }  # fmt: skip
        self._count = itertools.count()
        self._reads: set[int] = set()
        self._waits = False
        self._depth = 0

    # -- helpers for the generated code ---------------------------------------- #

    def _late(self, delay: float, action: Callable[[], None]) -> None:
        if delay > 0:
            self.simulator.at(delay, lambda: self.simulator.late.append(action))
        else:
            self.simulator.late.append(action)

    def _put(self, number: int, width: int, value: int, low: int, part: int) -> None:
        """Change some bits of a signal."""
        if low >= width or low + part <= 0:
            return
        mask = ((1 << part) - 1) << low if low >= 0 else (1 << (part + low)) - 1
        mask &= (1 << width) - 1
        moved = value << low if low >= 0 else value >> -low
        self.simulator.set(number, self.simulator.values[number] & ~mask | moved & mask)

    def _display(self, *arguments: Any) -> str:
        """Return a text as $display prints it."""
        if not arguments:
            return ""
        first, *rest = arguments
        if not isinstance(first, str):
            return " ".join(str(item) for item in arguments)

        def fill(found: re.Match[str]) -> str:
            kind = found[2].lower()
            if kind == "%":
                return "%"
            if kind == "m":
                return "top"
            value = rest.pop(0) if rest else 0
            if kind in "dt":
                return f"{value:{found[1].split('.')[0].lstrip('0') or ''}}" if not isinstance(value, float) else f"{value:g}"
            if kind in "bohx":
                return f"{int(value):{'0' + found[1] if found[1] and found[1] != '0' else ''}{'x' if kind == 'h' else kind}}"
            if kind in "feg":
                return f"%{found[1]}{kind}" % value
            if kind == "c":
                return chr(int(value) & 0xFF)
            return str(value)

        text = re.sub(r"%([\d.]*)([a-zA-Z%])", fill, first)
        return " ".join([text, *map(str, rest)])

    # -- modules ------------------------------------------------------------- #

    def build(self, name: str, parameters: Mapping[str, float]) -> _Scope:
        """Build a module and everything in it."""
        module = self._modules[name]
        settable = {item.name for item in module.declarations.values() if item.kind == "parameter" and not item.is_local}
        if unknown := [key for key in parameters if key not in settable]:
            raise VerilogError(f"the module {name} has no parameter {unknown[0]}", module.line)
        given = {key: int(value) if float(value).is_integer() else value for key, value in parameters.items()}
        scope = self._scope(module, name, given)
        self._fill(scope)
        return scope

    def _scope(self, module: _Module, path: str, parameters: Mapping[str, Any]) -> _Scope:
        self._depth += 1
        if self._depth > 500:
            raise VerilogError("the modules contain each other without end", module.line)
        scope = _Scope(module, path)
        for item in module.declarations.values():
            if item.kind == "parameter":
                assert item.value is not None
                scope.constants[item.name] = parameters[item.name] if item.name in parameters else self._constant(item.value, scope)
        for item in module.declarations.values():
            if item.kind not in ("parameter", "genvar"):
                scope.signals[item.name] = self._signal(item, scope)
        for name in module.ports:
            if name not in scope.signals or not module.declarations[name].direction:
                raise VerilogError(f"the port {name} is neither input nor output", module.line)
        return scope

    def _shape(self, item: _Declaration, scope: _Scope) -> tuple[int, int, bool]:
        """Return width, number of the last bit, and whether the first bit has the highest number."""
        if item.kind == "integer":
            return 32, 0, True
        if item.range is None:
            return 1, 0, True
        high, low = (int(self._constant(bound, scope)) for bound in item.range)
        if abs(high - low) > 65535:
            raise VerilogError(f"{item.name} is too wide", item.line)
        return abs(high - low) + 1, low, high >= low

    def _signal(self, item: _Declaration, scope: _Scope) -> _Signal:
        width, low, is_descending = self._shape(item, scope)
        is_real = item.kind == "real"
        array = None
        value: Any = 0.0 if is_real else 0
        if item.array is not None:
            first, last = (int(self._constant(bound, scope)) for bound in item.array)
            array = (min(first, last), max(first, last))
            if array[1] - array[0] >= 1 << 22:
                raise VerilogError(f"the memory {item.name} is too large", item.line)
            value = [value] * (array[1] - array[0] + 1)
        return _Signal(self.simulator.add(value), width, item.is_signed, low, is_descending, array, is_real)

    def _fill(self, scope: _Scope) -> None:
        for routine in scope.module.routines.values():
            self._add_routine(routine, scope)
        self._add_items(scope.module.items, scope)

    def _add_items(self, items: Sequence[tuple[Any, ...]], scope: _Scope) -> None:
        for item in items:
            kind, line = item[0], item[1]
            if kind == "assign":
                self._add_assignment(item[2], item[3], item[4], line, scope)
            elif kind in ("initial", "always"):
                self._add_process(item[2], kind == "always", line, scope)
            elif kind == "instance":
                self._add_instance(item[2], scope)
            elif kind == "group":
                self._add_items(item[2], scope)
            elif kind == "generate_if":
                self._add_items(item[3] if self._constant(item[2], scope) else item[4], scope)
            else:
                _, _, name, start, condition, step, inside = item
                scope.constants[name] = self._constant(start, scope)
                for count in itertools.count():
                    if not self._constant(condition, scope):
                        break
                    if count > 65536:
                        raise VerilogError("the generate loop never ends", line)
                    self._add_items(inside, scope)
                    scope.constants[name] = self._constant(step, scope)
                del scope.constants[name]

    def _add_instance(self, item: _Instance, scope: _Scope) -> None:
        module = self._modules.get(item.module)
        if module is None:
            raise VerilogError(f"there is no module {item.module}", item.line)
        settable = [entry.name for entry in module.declarations.values() if entry.kind == "parameter" and not entry.is_local]
        parameters = {}
        for index, (name, value) in enumerate(item.parameters):
            if not name and index >= len(settable) or name and name not in settable:
                raise VerilogError(f"the module {module.name} has no such parameter: {name or index + 1}", item.line)
            parameters[name or settable[index]] = self._constant(value, scope)
        inner = self._scope(module, f"{scope.path}.{item.name}", parameters)
        if len(item.ports) > len(module.ports):
            raise VerilogError(f"{item.name} has {len(item.ports)} connections, but {module.name} has {len(module.ports)} ports", item.line)
        for index, (name, outer) in enumerate(item.ports):
            port = name or module.ports[index]
            if port not in module.ports:
                raise VerilogError(f"the module {module.name} has no port {port}", item.line)
            if outer is None:
                continue
            here: Expr = ("name", item.line, port)
            if module.declarations[port].direction == "input":
                self._add_assignment(here, outer, None, item.line, inner, scope)
            else:
                self._add_assignment(outer, here, None, item.line, scope, inner)
        self._fill(inner)

    def _add_assignment(
        self, target: Expr, value: Expr, delay: Expr | None, line: int, scope: _Scope, source: _Scope | None = None
    ) -> None:
        """Add a process that keeps a signal equal to an expression."""
        self._reads = set()
        needed = self._target_width(target, scope)
        found = self._expression(value, source or scope, needed)
        reads = set(self._reads)
        code = self._store(target, "_x", scope, line, is_wire=True)
        if delay is not None:
            pause = self._expression(delay, scope).number()
            body = [f"_x = {self._fitted(found, needed)}", f"def _do(_x=_x):\n        {code}", f"_sim.at({pause}, _do)"]
        else:
            body = [f"_x = {self._fitted(found, needed)}", code]
        self._start(self._function(body, line), repeats=True, reads=reads, waits=False)

    def _add_process(self, body: Stmt, repeats: bool, line: int, scope: _Scope) -> None:
        reads: set[int] | None = None
        if repeats and body[0] == "wait" and body[2][0] == "star" and not _has_pause(body[3]):
            # Pure logic: runs as a whole whenever one of its inputs changes.
            self._reads = set()
            self._waits = False
            lines = self._statement(body[3], scope, 1)
            reads = set(self._reads)
            self._start(self._function(lines, line), repeats=True, reads=reads, waits=False)
            return
        self._waits = False
        lines = self._statement(body, scope, 1)
        waits = self._waits
        if repeats and not waits:
            raise VerilogError("this 'always' has no event or delay, so it would never end", line)
        self._start(self._function(lines, line), repeats=repeats, reads=None, waits=waits)

    def _function(self, body: Sequence[str], line: int, name: str = "", arguments: str = "") -> Callable[..., Any]:
        name = name or f"_p{next(self._count)}"
        source = f"def {name}({arguments}):\n" + "\n".join(f"    {text}" for text in body or ["pass"])
        namespace = self._names
        exec(compile(source, f"<verilog line {line}>", "exec"), namespace)  # made here from the parsed source, so it can do no harm
        function: Callable[..., Any] = namespace[name]
        return function

    def _start(self, function: Callable[[], Any], repeats: bool, reads: set[int] | None, waits: bool) -> None:
        if reads is None and not waits:
            process = _Process(self.simulator, _once(function), repeats=False)
        else:
            process = _Process(self.simulator, function, repeats)
        if reads is not None:
            process.watch(dict.fromkeys(sorted(reads), ""))
        process.wake()

    # -- functions and tasks ----------------------------------------------------- #

    def _add_routine(self, routine: _Routine, scope: _Scope) -> None:
        inner = _Scope(scope.module, scope.path)
        inner.signals, inner.constants = scope.signals, scope.constants
        start = []
        width, _, _ = self._shape(routine.result, scope)
        if routine.result.kind == "integer":
            width = 32
        inner.locals[routine.name] = ("_result", width, routine.result.is_signed, routine.result.kind == "real")
        arguments = []
        for item in routine.declarations:
            size, _, _ = self._shape(item, scope)
            inner.locals[item.name] = (f"l_{item.name}", size, item.is_signed, item.kind == "real")
            if item.direction == "input":
                arguments.append(f"l_{item.name}")
            else:
                start.append(f"l_{item.name} = 0")
        self._waits = False
        body = [*start, "_result = 0", *self._statement(routine.body, inner, 1)]
        if self._waits:
            raise VerilogError(f"{routine.name} may not wait", routine.line)
        outputs = [f"l_{item.name}" for item in routine.declarations if item.direction in ("output", "inout")]
        body.append(f"return ({', '.join(outputs)},)" if routine.is_task and outputs else "return _result")
        self._function(body, routine.line, self._routine_name(routine.name, scope), ", ".join(arguments))

    @staticmethod
    def _routine_name(name: str, scope: _Scope) -> str:
        return "_f_" + re.sub(r"\W", "_", f"{scope.path}_{name}")

    def _call(self, name: str, arguments: Sequence[Expr], line: int, scope: _Scope) -> tuple[_Routine, str]:
        routine = scope.module.routines.get(name)
        if routine is None:
            raise VerilogError(f"there is no function or task {name}", line)
        inputs = [item for item in routine.declarations if item.direction == "input"]
        ports = [item for item in routine.declarations if item.direction]
        if len(arguments) != len(ports):
            raise VerilogError(f"{name} takes {len(ports)} argument{'s' if len(ports) != 1 else ''}", line)
        codes = []
        for item, argument in zip(ports, arguments):
            if item in inputs:
                width = self._shape(item, scope)[0]
                codes.append(self._fitted(self._expression(argument, scope, width), width, item.kind == "real"))
        return routine, f"{self._routine_name(name, scope)}({', '.join(codes)})"

    # -- statements ------------------------------------------------------------- #

    def _statement(self, item: Stmt | None, scope: _Scope, depth: int) -> list[str]:
        """Return lines of Python, indented relative to each other."""
        if item is None:
            return []
        kind, line = item[0], item[1]

        def inside(statement: Stmt | None) -> list[str]:
            return [f"    {text}" for text in self._statement(statement, scope, depth + 1) or ["pass"]]

        if kind == "block":
            return [text for statement in item[2] for text in self._statement(statement, scope, depth)]
        if kind == "set":
            return self._assignment(item, scope)
        if kind == "if":
            lines = [f"if {self._truth(item[2], scope)}:", *inside(item[3])]
            return [*lines, "else:", *inside(item[4])] if item[4] is not None else lines
        if kind == "case":
            return self._case(item, scope, inside)
        if kind == "for":
            first, step = self._statement(item[2], scope, depth), self._statement(item[4], scope, depth)
            body = [*inside(item[5]), *(f"    {text}" for text in step)]
            return [*first, *self._loop(f"while {self._truth(item[3], scope)}:", body, line, _has_pause(item[5]))]
        if kind == "while":
            return self._loop(f"while {self._truth(item[2], scope)}:", inside(item[3]), line, _has_pause(item[3]))
        if kind == "repeat":
            count = self._expression(item[2], scope).number()
            return self._loop(f"for _ in range(max(0, int({count}))):", inside(item[3]), line, True)
        if kind == "delay":
            self._waits = True
            return [f"yield float({self._expression(item[2], scope).number()})", *self._statement(item[3], scope, depth)]
        if kind == "wait":
            return self._wait(item, scope, depth)
        if kind == "until":
            self._waits = True
            before, self._reads = self._reads, set()
            condition = self._truth(item[2], scope)
            edges = {number: "" for number in sorted(self._reads)}
            self._reads = before | self._reads
            return [f"while not ({condition}):", f"    yield {edges!r}", *self._statement(item[3], scope, depth)]
        if kind == "call":
            routine, code = self._call(item[2], item[3], line, scope)
            ports = [entry for entry in routine.declarations if entry.direction]
            lines = [f"_r = {code}"]
            outputs = [argument for entry, argument in zip(ports, item[3]) if entry.direction != "input"]
            for index, target in enumerate(outputs):
                lines += self._store(target, f"_r[{index}]", scope, line).split("\n")
            return lines
        return self._system(item, scope)

    @staticmethod
    def _loop(head: str, body: list[str], line: int, waits: bool) -> list[str]:
        if waits:
            return [head, *body]
        # A loop that never ends would hang the simulation.
        guard = ["    _n += 1", f"    if _n > 10000000: raise RuntimeError('the loop in line {line} never ends')"]
        return ["_n = 0", head, *guard, *body]

    def _wait(self, item: Stmt, scope: _Scope, depth: int) -> list[str]:
        self._waits = True
        events = item[2]
        body = self._statement(item[3], scope, depth)
        before, self._reads = self._reads, set()
        edges: dict[int, str] = {}
        if events[0] == "star":
            self._statement(item[3], scope, depth)
            edges = dict.fromkeys(sorted(self._reads), "")
        else:
            for edge, expression in events[1]:
                self._reads = set()
                self._expression(expression, scope)
                for number in self._reads:
                    # A signal that is named with both edges is watched for any change.
                    edges[number] = edge if number not in edges else ""
        self._reads = before
        if not edges:
            raise VerilogError("there is nothing to wait for", item[1])
        return [f"yield {edges!r}", *body]

    def _case(self, item: Stmt, scope: _Scope, inside: Callable[[Stmt | None], list[str]]) -> list[str]:
        _, line, subject, branches, default, is_wild = item
        labels = [label for names, _ in branches for label in names]
        width = max([self._width(subject, scope), *(self._width(label, scope) for label in labels)])
        name = f"_c{line}"
        lines = [f"{name} = {self._fitted(self._expression(subject, scope, width), width)}"]
        word = "if"
        for names, body in branches:
            tests = []
            for label in names:
                code = self._fitted(self._expression(label, scope, width), width)
                wild = label[5] if is_wild and label[0] == "number" and len(label) > 5 else 0
                tests.append(f"({name} & {(1 << width) - 1 & ~wild}) == {code}" if wild else f"{name} == {code}")
            lines += [f"{word} {' or '.join(tests)}:", *inside(body)]
            word = "elif"
        if default is not None:
            lines += ["else:", *inside(default)] if branches else self._statement(default, scope, 0)
        return lines

    def _system(self, item: Stmt, scope: _Scope) -> list[str]:
        _, line, name, arguments = item
        if name in ("$display", "$write", "$strobe", "$monitor", "$error", "$warning", "$info"):
            codes = [repr(entry[2]) if entry[0] == "string" else self._expression(entry, scope).number() for entry in arguments]
            return [f"_sim.print(_display({', '.join(codes)}))"]
        if name in ("$finish", "$stop"):
            return ["_sim.has_finished = True", "return"]
        if name in ("$dumpfile", "$dumpvars", "$timeformat"):
            return []
        raise VerilogError(f"{name} is not supported", line)

    def _assignment(self, item: Stmt, scope: _Scope) -> list[str]:
        _, line, target, value, delay, is_late = item
        width = self._target_width(target, scope)
        found = self._expression(value, scope, width)
        code = self._fitted(found, width, self._is_real(target, scope))
        lines = [f"_x = {code}"]
        if not is_late:
            if delay is not None:
                self._waits = True
                lines.append(f"yield float({self._expression(delay, scope).number()})")
            return [*lines, *self._store(target, "_x", scope, line).split("\n")]
        pause = self._expression(delay, scope).number() if delay is not None else "0"
        # Where it goes is settled now, and not when the value arrives.
        places: list[str] = []
        store = self._store(target, "_x", scope, line, places=places)
        fixed = "".join(f", _i{index}=_i{index}" for index in range(len(places)))
        lines += [f"_i{index} = {place}" for index, place in enumerate(places)]
        lines += [f"def _do(_x=_x{fixed}):", *(f"    {text}" for text in store.split("\n")), f"_late({pause}, _do)"]
        return lines

    # -- where values go ----------------------------------------------------------- #

    def _find(self, name: str, line: int, scope: _Scope) -> _Signal:
        signal = scope.signals.get(name)
        if signal is None:
            raise VerilogError(f"{name} is not declared", line)
        return signal

    def _is_real(self, target: Expr, scope: _Scope) -> bool:
        while target[0] == "index":
            target = target[2]
        if target[0] != "name":
            return False
        if target[2] in scope.locals:
            return scope.locals[target[2]][3]
        return self._find(target[2], target[1], scope).is_real

    def _target_width(self, target: Expr, scope: _Scope) -> int:
        kind, line = target[0], target[1]
        if kind == "concat":
            return sum(self._target_width(part, scope) for part in target[2])
        if kind == "name":
            return scope.locals[target[2]][1] if target[2] in scope.locals else self._find(target[2], line, scope).width
        if kind == "index":
            inner = target[2]
            is_memory = inner[0] == "name" and inner[2] not in scope.locals and self._find(inner[2], line, scope).array is not None
            return self._find(inner[2], line, scope).width if is_memory else 1
        if kind == "part":
            return abs(int(self._constant(target[3], scope)) - int(self._constant(target[4], scope))) + 1
        if kind == "slide":
            return int(self._constant(target[4], scope))
        raise VerilogError("this cannot be assigned to", line)

    def _store(
        self, target: Expr, value: str, scope: _Scope, line: int, is_wire: bool = False, places: list[str] | None = None
    ) -> str:
        """Return a statement that puts a value into a signal.

        Args:
            places: Takes the code of indices, which are then called ``_i0``, ``_i1``...
        """

        def fixed(code: str) -> str:
            if places is None:
                return code
            places.append(code)
            return f"_i{len(places) - 1}"

        kind = target[0]
        if kind == "concat":
            lines = []
            position = self._target_width(target, scope)
            for part in target[2]:
                width = self._target_width(part, scope)
                position -= width
                lines.append(self._store(part, f"({value} >> {position} & {(1 << width) - 1})", scope, line, is_wire, places))
            return "\n".join(lines)
        if kind == "name" and target[2] in scope.locals:
            return f"{scope.locals[target[2]][0]} = {value}"
        base = target
        while base[0] in ("index", "part", "slide"):
            base = base[2]
        if base[0] != "name":
            raise VerilogError("this cannot be assigned to", line)
        if base[2] in scope.constants:
            raise VerilogError(f"{base[2]} is a constant", line)
        if base[2] in scope.locals:
            raise VerilogError(f"only all of {base[2]} can be assigned to inside a function", line)
        signal = self._find(base[2], line, scope)
        declared = scope.module.declarations[base[2]].kind
        if not is_wire and declared == "wire":
            raise VerilogError(f"{base[2]} is a wire; declare it as reg to assign to it here", line)
        if kind == "name":
            if signal.array is not None:
                raise VerilogError(f"{base[2]} is a memory; give an address", line)
            return f"_set({signal.number}, {value})"
        if signal.array is not None:
            if kind != "index" or target[2][0] != "name":
                raise VerilogError("only whole words of a memory can be assigned to", line)
            first, last = signal.array
            address = fixed(f"{self._expression(target[3], scope).number()} - {first}")
            # A new list, so that what reads the memory notices the change.
            size = last - first + 1
            return f"if 0 <= {address} < {size}: _m = _v[{signal.number}][:]; _m[{address}] = {value}; _set({signal.number}, _m)"
        low, width = self._place(target, signal, scope)
        return f"_put({signal.number}, {signal.width}, {value}, {fixed(low)}, {width})"

    def _place(self, item: Expr, signal: _Signal, scope: _Scope) -> tuple[str, int]:
        """Return the position of the lowest bit that is meant, and how many there are."""
        kind = item[0]

        def position(code: str) -> str:
            return f"({code} - {signal.low})" if signal.is_descending else f"({signal.low} - {code})"

        if kind == "index":
            return position(self._expression(item[3], scope).number()), 1
        if kind == "part":
            high, low = int(self._constant(item[3], scope)), int(self._constant(item[4], scope))
            if (high < low) == signal.is_descending and high != low:
                raise VerilogError("the bits are in the wrong order", item[1])
            return position(str(low)), abs(high - low) + 1
        width = int(self._constant(item[4], scope))
        start = self._expression(item[3], scope).number()
        lowest = start if item[5] == signal.is_descending else f"({start} {'-' if signal.is_descending else '+'} {width - 1})"
        return position(lowest), width

    # -- expressions --------------------------------------------------------------- #

    def _constant(self, item: Expr, scope: _Scope) -> Any:
        before, self._reads = self._reads, set()
        found = self._expression(item, scope)
        reads, self._reads = self._reads, before
        if reads:
            raise VerilogError("a constant is needed here", item[1])
        try:
            return eval(found.number(), dict(self._names))  # as in _function
        except (ArithmeticError, NameError, TypeError, ValueError) as exc:
            raise VerilogError(f"this constant cannot be calculated: {exc}", item[1]) from exc

    def _width(self, item: Expr, scope: _Scope) -> int:
        before = self._reads
        self._reads = set()
        width = self._expression(item, scope).width
        self._reads = before
        return width

    def _truth(self, item: Expr, scope: _Scope) -> str:
        return self._expression(item, scope).code

    @staticmethod
    def _fitted(value: _Value, width: int, is_real: bool = False) -> str:
        """Return code for a value with another number of bits."""
        if is_real:
            return f"float({value.number()})"
        if value.is_real:
            return f"(round({value.code}) & {(1 << width) - 1})"
        if value.width == width:
            return value.code
        if value.width < width and not value.is_signed:
            return value.code
        return f"({value.number()} & {(1 << width) - 1})"

    def _expression(self, item: Expr, scope: _Scope, wanted: int = 0) -> _Value:
        """Translate an expression. ``wanted`` is the width that the surroundings ask for."""
        kind, line = item[0], item[1]
        if kind == "number":
            _, _, number, width, is_signed, *_ = item
            size = max(width, wanted)
            return _Value(str((_signed(number, width) if is_signed else number) & ((1 << size) - 1)), size, is_signed)
        if kind == "real":
            return _Value(repr(item[2]), 64, True, True)
        if kind == "string":
            data = item[2].encode("latin-1", "replace") or b"\0"
            return _Value(str(int.from_bytes(data, "big")), 8 * len(data))
        if kind == "name":
            return self._named(item, scope)
        if kind in ("index", "part", "slide"):
            return self._bits(item, scope)
        if kind == "concat":
            parts = [self._expression(part, scope) for part in item[2]]
            total, position, codes = sum(part.width for part in parts), 0, []
            for part in reversed(parts):
                codes.append(f"{part.code} << {position}" if position else part.code)
                position += part.width
            return _Value(f"({' | '.join(f'({code})' for code in codes)})", total)
        if kind == "repeat":
            count, part = int(self._constant(item[2], scope)), self._expression(item[3], scope)
            if not 0 < count * part.width <= 65536:
                raise VerilogError("the number of repetitions makes no sense", line)
            factor = sum(1 << (index * part.width) for index in range(count))
            return _Value(f"({part.code} * {factor})", count * part.width)
        if kind == "unary":
            return self._unary(item, scope, wanted)
        if kind == "binary":
            return self._binary(item, scope, wanted)
        if kind == "choose":
            condition = self._truth(item[2], scope)
            first, second = self._alike(item[3], item[4], scope, wanted)
            return _Value(f"({first.code} if {condition} else {second.code})", first.width, first.is_signed, first.is_real)
        if kind == "call":
            routine, code = self._call(item[2], item[3], line, scope)
            if routine.is_task:
                raise VerilogError(f"{item[2]} is a task and gives no value", line)
            width = 32 if routine.result.kind == "integer" else self._shape(routine.result, scope)[0]
            return _Value(code, width, routine.result.is_signed, routine.result.kind == "real")
        return self._system_value(item, scope)

    def _named(self, item: Expr, scope: _Scope) -> _Value:
        _, line, name = item
        if name in scope.locals:
            code, width, is_signed, is_real = scope.locals[name]
            return _Value(code, width, is_signed, is_real)
        if name in scope.constants:
            value = scope.constants[name]
            if isinstance(value, float):
                return _Value(repr(value), 64, True, True)
            width = max(32, value.bit_length() + 1)
            return _Value(str(value & ((1 << width) - 1)), width, True)
        signal = self._find(name, line, scope)
        if signal.array is not None:
            raise VerilogError(f"{name} is a memory; give an address", line)
        self._reads.add(signal.number)
        return _Value(f"_v[{signal.number}]", signal.width, signal.is_signed, signal.is_real)

    def _bits(self, item: Expr, scope: _Scope) -> _Value:
        kind, line, inner = item[0], item[1], item[2]
        if inner[0] == "name" and inner[2] not in scope.locals and inner[2] not in scope.constants:
            signal = self._find(inner[2], line, scope)
            self._reads.add(signal.number)
            if signal.array is not None:
                if kind != "index":
                    raise VerilogError("a memory needs one address", line)
                first, last = signal.array
                address = self._expression(item[3], scope).number()
                code = f"(_v[{signal.number}][_a - {first}] if {first} <= (_a := {address}) <= {last} else 0)"
                return _Value(code, signal.width, signal.is_signed, signal.is_real)
            base = f"_v[{signal.number}]"
        else:
            found = self._expression(inner, scope)
            base, signal = found.code, _Signal(-1, found.width, False)
        low, width = self._place(item, signal, scope)
        # Bits that do not exist read as 0.
        return _Value(f"({base} >> max({low}, 0) & {(1 << width) - 1} if 0 <= {low} else 0)", width)

    def _alike(self, a: Expr, b: Expr, scope: _Scope, wanted: int) -> tuple[_Value, _Value]:
        """Return two operands with the same width; both count as signed only if both are."""
        width = max(self._width(a, scope), self._width(b, scope), wanted)
        first, second = self._expression(a, scope, width), self._expression(b, scope, width)
        if first.is_real or second.is_real:
            return _Value(f"float({first.number()})", 64, True, True), _Value(f"float({second.number()})", 64, True, True)
        is_signed = first.is_signed and second.is_signed
        size = max(width, first.width, second.width)

        def fit(value: _Value) -> _Value:
            plain = value if is_signed else _Value(value.code, value.width)
            return _Value(self._fitted(plain, size), size, is_signed)

        return fit(first), fit(second)

    def _unary(self, item: Expr, scope: _Scope, wanted: int) -> _Value:
        _, _, operator, inner = item
        if operator == "!":
            return _Value(f"(0 if {self._truth(inner, scope)} else 1)", 1)
        if operator in ("+", "-", "~"):
            value = self._expression(inner, scope, wanted)
            if value.is_real:
                return _Value(f"({operator}{value.code})", 64, True, True)
            size = max(value.width, wanted)
            code = self._fitted(value, size)
            return _Value(code if operator == "+" else f"({operator}{code} & {(1 << size) - 1})", size, value.is_signed)
        value = self._expression(inner, scope)
        full = (1 << value.width) - 1
        test = {"&": f"{value.code} == {full}", "|": f"{value.code} != 0", "^": f"({value.code}).bit_count() & 1"}[operator[-1] if operator != "^~" else "^"]
        return _Value(f"(1 if {test} else 0)" if operator in ("&", "|", "^") else f"(0 if {test} else 1)", 1)

    def _binary(self, item: Expr, scope: _Scope, wanted: int) -> _Value:
        _, line, operator, a, b = item
        if operator in ("&&", "||"):
            word = "and" if operator == "&&" else "or"
            return _Value(f"(1 if {self._truth(a, scope)} {word} {self._truth(b, scope)} else 0)", 1)
        if operator in ("==", "!=", "===", "!==", "<", "<=", ">", ">="):
            first, second = self._alike(a, b, scope, 0)
            return _Value(f"(1 if {first.number()} {operator[:2]} {second.number()} else 0)", 1)
        if operator in ("<<", ">>", "<<<", ">>>"):
            value = self._expression(a, scope, wanted)
            size = max(value.width, wanted)
            count = self._expression(b, scope).code
            code = self._fitted(value, size)
            if operator in ("<<", "<<<"):
                return _Value(f"({code} << min({count}, {size}) & {(1 << size) - 1})", size, value.is_signed)
            if operator == ">>>" and value.is_signed:
                return _Value(f"(_s({code}, {size}) >> {count} & {(1 << size) - 1})", size, True)
            return _Value(f"({code} >> {count})", size, value.is_signed)
        if operator == "**":
            first, second = self._expression(a, scope, wanted), self._expression(b, scope)
            if first.is_real or second.is_real:
                return _Value(f"_pow({first.number()}, {second.number()})", 64, True, True)
            size = max(first.width, wanted)
            return _Value(f"(_pow({first.number()}, {second.number()}) & {(1 << size) - 1})", size, first.is_signed)
        first, second = self._alike(a, b, scope, wanted)
        if first.is_real:
            if operator not in "+-*/":
                raise VerilogError(f"{operator} is not for real numbers", line)
            code = f"_div({first.code}, {second.code})" if operator == "/" else f"({first.code} {operator} {second.code})"
            return _Value(code, 64, True, True)
        size, mask = first.width, (1 << first.width) - 1
        if operator in ("/", "%"):
            name = "_div" if operator == "/" else "_mod"
            return _Value(f"({name}({first.number()}, {second.number()}) & {mask})", size, first.is_signed)
        if operator in ("~^", "^~"):
            return _Value(f"(~({first.code} ^ {second.code}) & {mask})", size, first.is_signed)
        code = f"({first.code} {operator} {second.code})"
        return _Value(code if operator in "&|^" else f"({code} & {mask})", size, first.is_signed)

    def _system_value(self, item: Expr, scope: _Scope) -> _Value:
        _, line, name, arguments = item
        if name in ("$time", "$stime"):
            return _Value("(int(_sim.now) & 0xFFFFFFFFFFFFFFFF)", 64)
        if name == "$realtime":
            return _Value("_sim.now", 64, True, True)
        if name in ("$random", "$urandom"):
            return _Value("_sim.random.getrandbits(32)", 32, name == "$random")
        if len(arguments) != 1:
            raise VerilogError(f"{name} is not supported" if name not in ("$signed", "$unsigned") else f"{name} takes one argument", line)
        value = self._expression(arguments[0], scope)
        if name in ("$signed", "$unsigned"):
            return _Value(value.code, value.width, name == "$signed")
        if name == "$clog2":
            return _Value(f"_clog2({value.code})", 32, True)
        if name == "$bits":
            return _Value(str(value.width), 32, True)
        if name == "$rtoi":
            return _Value(f"(int({value.number()}) & 0xFFFFFFFF)", 32, True)
        if name == "$itor":
            return _Value(f"float({value.number()})", 64, True, True)
        if name in ("$sin", "$cos", "$tan", "$exp", "$sqrt", "$floor", "$ceil", "$ln", "$log10"):
            function = {"$ln": "log"}.get(name, name[1:])
            return _Value(f"float(math.{function}({value.number()}))", 64, True, True)
        raise VerilogError(f"{name} is not supported", line)


def _clog2(value: int) -> int:
    return max(value - 1, 0).bit_length()


def _once(function: Callable[[], Any]) -> Callable[[], Any]:
    """Make a generator of a function that never waits, so that it runs only once."""

    def run() -> Iterator[Any]:
        function()
        yield from ()

    return run


def _has_pause(item: Any) -> bool:
    """Tell whether a statement waits somewhere."""
    if isinstance(item, tuple):
        if item and item[0] in ("delay", "wait", "until"):
            return True
        if len(item) == 6 and item[0] == "set" and item[4] is not None and not item[5]:
            return True
    return isinstance(item, (tuple, list)) and any(_has_pause(part) for part in item)


# --------------------------------------------------------------------------- #
# For the outside
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Port:
    """A port of a module."""

    name: str
    width: int
    is_input: bool
    is_real: bool = False


class Design:
    """A Verilog text that has been checked and can be simulated.

    Args:
        text: The source.
        top: The module to use; if omitted, the one that no other module uses.
        parameters: Values for the parameters of that module.

    Raises:
        VerilogError: if the source has a mistake.
    """

    def __init__(self, text: str, top: str = "", parameters: Mapping[str, float] | None = None) -> None:
        source, self.unit = _preprocess(text)
        self._modules = _Parser(source).parse()
        used = {name for module in self._modules.values() for name in _used_modules(module.items)}
        candidates = [name for name in self._modules if name not in used] or list(self._modules)
        if top and top not in self._modules:
            raise VerilogError(f"there is no module {top}", 1)
        self.top = top or candidates[-1]
        self._parameters = dict(parameters or {})
        module, scope, _ = self._built()
        self.parameters = {item.name: scope.constants[item.name] for item in module.declarations.values()
                           if item.kind == "parameter" and not item.is_local}  # fmt: skip
        if two_way := [name for name in module.ports if module.declarations[name].direction == "inout"]:
            raise VerilogError(f"{two_way[0]}: ports of the outermost module must be input or output", module.declarations[two_way[0]].line)
        self.ports = tuple(
            Port(name, scope.signals[name].width, module.declarations[name].direction == "input", scope.signals[name].is_real)
            for name in module.ports
        )

    def _built(self) -> tuple[_Module, _Scope, Simulator]:
        builder = _Builder(self._modules, self.unit)
        return self._modules[self.top], builder.build(self.top, self._parameters), builder.simulator

    def start(self, show: Callable[[str], None] | None = None) -> Running:
        """Return a simulation at time zero."""
        _, scope, simulator = self._built()
        if show is not None:
            simulator.print = show
        return Running(simulator, [scope.signals[port.name].number for port in self.ports], self.unit)


class Running:
    """A simulation of a design."""

    def __init__(self, simulator: Simulator, numbers: Sequence[int], unit: float) -> None:
        self._simulator, self._numbers, self._unit = simulator, numbers, unit
        self._is_new = True

    def get(self, port: int) -> Any:
        """Return the value of a port, by its place in :attr:`Design.ports`."""
        return self._simulator.values[self._numbers[port]]

    def advance(self, time: float, inputs: Mapping[int, float]) -> None:
        """Go on to a time in seconds, and then change some ports.

        Raises:
            VerilogError: if the design never comes to rest.
        """
        simulator = self._simulator
        if self._is_new:
            # The first inputs are there from the beginning.
            self._is_new = False
            for port, value in inputs.items():
                simulator.values[self._numbers[port]] = value
            simulator.settle()
        # Rounding must not leave an event for the next step.
        simulator.advance(time / self._unit * (1 + 1e-12) + 1e-9)
        for port, value in inputs.items():
            simulator.set(self._numbers[port], value)
        simulator.settle()

    @property
    def next_time(self) -> float:
        """When an output may change without a new input, in seconds."""
        return self._simulator.next_time * self._unit


def _used_modules(items: Any) -> Iterator[str]:
    for item in items:
        if isinstance(item, _Instance):
            yield item.module
        elif isinstance(item, (tuple, list)):
            yield from _used_modules(item)
