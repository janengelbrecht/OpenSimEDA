"""Finds compilers, and turns the user's C, C++ and Verilog-A into machine code.

What has been compiled is kept in a folder of the user, under a name made from
the source, so each version is compiled once. The compilers are not part of the
program: a C compiler can be installed with ``pip install ziglang``, and
Verilog-A needs OpenVAF.
"""

from __future__ import annotations

import functools
import hashlib
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from core.library import portable_folder
from core.code.blocks import CodeError, Interface, c_types, interface, is_qspice, qspice_slots, renamed_module

HOME_VARIABLE = "OPENSIMEDA_HOME"
_FIRST_TIME = 1200.0
_MOST_ERRORS = 20
_OLDEST = 8  # the first gcc with all of C++17; clang 8 has it too
_VERSION = "1"  # to be changed with the wrapper
_SHARED = ".dll" if sys.platform == "win32" else ".so"

_SLOW = "The compiler builds its {} library the first time, which can take several minutes."

Log = Callable[[str], None]


@dataclass(frozen=True)
class CodeMessage:
    """What a compiler says about a line."""

    line: int
    text: str
    is_error: bool = True


class CompileError(CodeError):
    """The source could not be compiled."""

    def __init__(self, messages: Sequence[CodeMessage]) -> None:
        errors = [item for item in messages if item.is_error] or list(messages)
        first = errors[0]
        super().__init__(first.text, first.line)
        self.messages = tuple(messages)


def home() -> Path:
    """Return the folder of the program among the user's files."""
    chosen = os.environ.get(HOME_VARIABLE)
    return Path(chosen) if chosen else portable_folder() or Path.home() / "OpenSimEDA"


@functools.lru_cache
def _is_usable(compiler: str) -> bool:
    """Tell whether gcc or clang is new enough, and makes code that this process can load.

    Free Pascal, for one, puts a gcc from 1999 in PATH, which makes 32-bit code.
    """
    said = []
    for question in ("-dumpmachine", "-dumpversion"):
        try:
            done = subprocess.run(
                [compiler, question], capture_output=True, text=True, timeout=20, check=False, stdin=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )  # fmt: skip
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return False
        said.append(done.stdout.strip())
    machine, version = said
    major = re.match(r"\d+", version)
    is_wide = machine.startswith(("x86_64", "amd64", "aarch64", "arm64"))
    return major is not None and int(major[0]) >= _OLDEST and is_wide == (sys.maxsize > 2**32)


def c_compiler(is_cpp: bool = False) -> tuple[str, ...]:
    """Return the command of a C or C++ compiler, or nothing if there is none."""
    if chosen := os.environ.get("OPENSIMEDA_CXX" if is_cpp else "OPENSIMEDA_CC"):
        return (chosen,)
    if importlib.util.find_spec("ziglang") is not None:
        return sys.executable, "-m", "ziglang", "c++" if is_cpp else "cc"
    for name in ("g++", "clang++") if is_cpp else ("gcc", "clang"):
        # The first is not always one to use: old programs bring their own.
        for folder in os.get_exec_path():
            if (path := shutil.which(name, path=folder)) is not None and _is_usable(path):
                return (path,)
    if (path := shutil.which("zig")) is not None:
        return path, "c++" if is_cpp else "cc"
    return ()


def verilog_a_compiler() -> tuple[str, ...]:
    """Return the command of OpenVAF, or nothing if it is not there."""
    if chosen := os.environ.get("OPENSIMEDA_OPENVAF"):
        return (chosen,)
    ending = ".exe" if sys.platform == "win32" else ""
    for name in ("openvaf-r", "openvaf"):
        own = home() / "tools" / "openvaf" / f"{name}{ending}"
        if own.is_file():
            return (str(own),)
        if (path := shutil.which(name)) is not None:
            return (path,)
    return ()


def missing_compiler(language: str) -> str:
    """Return what the user has to install for a language, or an empty text."""
    if language in ("c", "cpp") and not c_compiler(language == "cpp"):
        return (
            "There is no C compiler. Install one with: python -m pip install ziglang. "
            "gcc and clang are used too, if they are in PATH."
        )
    if language == "veriloga" and not verilog_a_compiler():
        return f"There is no Verilog-A compiler. Unpack OpenVAF-Reloaded into {home() / 'tools' / 'openvaf'}, or put it in PATH."
    return ""


# --------------------------------------------------------------------------- #
# Wrapper of C
# --------------------------------------------------------------------------- #

_HEAD = """\
#include <math.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#ifdef __cplusplus
#define OPENSIM_C extern "C"
#else
#define OPENSIM_C
#endif
#ifdef _WIN32
#define OPENSIM_EXPORT OPENSIM_C __declspec(dllexport)
#else
#define OPENSIM_EXPORT OPENSIM_C __attribute__((visibility("default")))
#endif
OPENSIM_EXPORT char opensim_text[4096] = "";
static int opensim_message(const char *format, ...) {
    size_t used = strlen(opensim_text);
    va_list list;
    va_start(list, format);
    int count = vsnprintf(opensim_text + used, sizeof opensim_text - used, format, list);
    va_end(list);
    return count;
}
OPENSIM_EXPORT double opensim_limit = 0;
#define message opensim_message
#define max_step(time) (opensim_limit = (time))
#define PARAM(name, value) static double name = value; OPENSIM_EXPORT double *opensim_param_##name(void) { return &name; }
"""


def wrapper(source: str, found: Interface, file: str) -> str:
    """Return C code that includes the user's file, and offers a function of a fixed form.

    ``opensim_step(time, inputs, outputs)`` tells whether there is a message.
    """
    if is_qspice(source):
        # A union of 8 bytes for each pin, as in the user's own file.
        head = _HEAD.replace("#define message opensim_message\n", "")
        slots = qspice_slots(source)
        number_in = number_out = 0
        after = []
        body = [f"    static union uData data[{len(slots)}];", "    static bool is_new = true;",
                f"    if (is_new) {{ memset(data, 0, sizeof data); {_display(source)}is_new = false; }}"]  # fmt: skip
        given = []
        for index, slot in enumerate(slots):
            here = f"data[{index}].{slot.member}"
            if slot.is_parameter:
                given.append(f"static double opensim_value_{slot.name} = 0;\n"
                             f"OPENSIM_EXPORT double *opensim_param_{slot.name}(void) {{ return &opensim_value_{slot.name}; }}\n")  # fmt: skip
                body.append(f"    {here} = opensim_value_{slot.name};")
            elif slot.is_input:
                body.append(f"    {here} = in[{number_in}]{' != 0' if slot.member == 'b' else ''};")
                number_in += 1
            else:
                after.append(f"    out[{number_out}] = (double){here};")
                number_out += 1
        if re.search(r"\bdouble\s+MaxExtStepSize\s*\(", source):
            after.append("    if (state) opensim_limit = MaxExtStepSize(state, time);")
        kind = re.search(rf"\b{found.name}\s*\(\s*(struct\s+\w+|void)\s*\*\s*\*", source)
        step = "\n".join([*body, f"    static {kind[1] if kind else 'void'} *state = 0;", f"    {found.name}(&state, time, data);", *after])
        return (
            f'{head}#include "{file}"\n{"".join(given)}'
            f"OPENSIM_EXPORT int opensim_step(double time, const double *in, double *out) {{\n{step}\n"
            "    return opensim_text[0];\n}\n"
        )
    arguments, before, after = [], [], []
    number_in = number_out = 0
    for port, kind_name in zip(found.ports, c_types(source)):
        if port.is_input:
            arguments.append(f"in[{number_in}] != 0" if port.is_digital else f"in[{number_in}]")
            number_in += 1
        else:
            before.append(f"    static {kind_name} o{number_out};")
            arguments.append(f"{'' if _takes_reference(source, port.name) else '&'}o{number_out}")
            after.append(f"    out[{number_out}] = {f'o{number_out} != 0' if port.is_digital else f'(double)o{number_out}'};")
            number_out += 1
    step = "\n".join([*before, f"    step({', '.join(['time', *arguments])});", *after])
    return (
        f'{_HEAD}#include "{file}"\n'
        f"OPENSIM_EXPORT int opensim_step(double time, const double *in, double *out) {{\n{step}\n"
        "    return opensim_text[0];\n}\n"
    )


def _display(source: str) -> str:
    """Let code for QSPICE print, if it wants to; QSPICE itself fills this pointer in."""
    return "Display = (decltype(Display))opensim_message; " if re.search(r"\(\s*\*\s*Display\s*\)", source) else ""


def _takes_reference(source: str, name: str) -> bool:
    match = re.search(r"\bvoid\s+step\s*\(([^)]*)\)", source)
    return match is not None and re.search(rf"&\s*{name}\b", match[1]) is not None


# --------------------------------------------------------------------------- #
# Compiling
# --------------------------------------------------------------------------- #


def compile_c(source: str, language: str, log: Log | None = None) -> Path:
    """Compile a block in C or C++, unless that has been done, and return the library.

    Raises:
        CompileError: with all messages, if the source has mistakes.
        CodeError: if there is no compiler.
    """
    is_cpp = language == "cpp"
    if missing := missing_compiler(language):
        raise CodeError(missing)
    command = c_compiler(is_cpp)
    found = interface(language, source)
    file = "block.cpp" if is_cpp else "block.c"
    text = wrapper(source, found, file)
    key = hashlib.sha256("\n".join((_VERSION, *command, text, source)).encode()).hexdigest()[:24]
    target = home() / "code" / f"{key}{_SHARED}"
    if target.is_file():
        return target
    main = f"opensim_main{Path(file).suffix}"
    options = ["-shared", "-O2", "-g0", "-w", "-std=c++17" if is_cpp else "-std=gnu11", "-o", f"out{_SHARED}", main]
    if sys.platform != "win32":
        options += ["-fPIC", "-lm"]
    elif "g++" in Path(command[0]).name or "gcc" in Path(command[0]).name:
        options.append("-static")
    is_zig = "ziglang" in command or Path(command[0]).stem == "zig"
    zig = home() / "code" / "zig"
    files, result, read = {file: source, main: text}, f"out{_SHARED}", _c_messages(file)
    if log is not None and is_zig and not zig.is_dir():
        log(_SLOW.format("C"))
    if is_cpp and is_zig:
        # Zig builds the library of C++ too, but few blocks need it.
        try:
            _build(target, [*command, "-nostdlib++", "-fno-exceptions", "-fno-rtti", *options], files, result, read)
            return target
        except CompileError as exc:
            if not any(word in item.text for item in exc.messages for word in ("file not found", "not defined", "exceptions", "rtti")):
                raise
        if log is not None and not (zig / "cpp").exists():
            log(_SLOW.format("C++"))
    _build(target, [*command, *options], files, result, read)
    if is_cpp and is_zig:
        (zig / "cpp").touch()
    return target


def compile_verilog_a(source: str, module: str) -> Path:
    """Compile a Verilog-A module under another name, unless that has been done.

    Raises:
        CompileError: with all messages, if the source has mistakes.
        CodeError: if there is no compiler.
    """
    if missing := missing_compiler("veriloga"):
        raise CodeError(missing)
    target = home() / "code" / f"{module}.osdi"
    if not target.is_file():
        command = [*verilog_a_compiler(), "block.va", "-o", "out.osdi"]
        _build(target, command, {"block.va": renamed_module(source, module)}, "out.osdi", _verilog_a_messages, _link)
    return target


def _link(folder: Path, run: Callable[[Sequence[str]], tuple[int, str]]) -> str:
    """Do the last step of OpenVAF, which it leaves out if it finds no linker; returns what went wrong."""
    parts = sorted(folder.glob("out.o[0-9]*")) + sorted(folder.glob("out.o"))
    if not parts:
        return ""
    if not (compiler := c_compiler()):
        return f"OpenVAF needs a linker. {missing_compiler('c')}"
    names = []
    for number, part in enumerate(parts):
        names.append(f"part{number}.o")
        part.rename(folder / names[-1])
    status, said = run([*compiler, "-shared", "-g0", "-o", "out.osdi", *names])
    return said.strip()[-600:] if status else ""


def _build(
    target: Path, command: Sequence[str], files: Mapping[str, str], result: str, read: Callable[[str], list[CodeMessage]],
    finish: Callable[[Path, Callable[[Sequence[str]], tuple[int, str]]], str] | None = None,
) -> None:  # fmt: skip
    """Run a compiler in an empty folder, and keep what it makes."""
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=target.parent, ignore_cleanup_errors=True) as name:
            folder = Path(name)
            for file, text in files.items():
                (folder / file).write_text(text, encoding="utf-8", newline="\n")
            environment = {**os.environ, "NO_COLOR": "1", "ZIG_GLOBAL_CACHE_DIR": str(target.parent / "zig"),
                           "ZIG_LOCAL_CACHE_DIR": str(folder / "cache")}  # fmt: skip
            hidden = getattr(subprocess, "CREATE_NO_WINDOW", 0)

            def run(command: Sequence[str]) -> tuple[int, str]:
                done = subprocess.run(
                    command, cwd=folder, env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT, timeout=_FIRST_TIME, creationflags=hidden, check=False,
                )  # fmt: skip
                return done.returncode, done.stdout.decode("utf-8", "replace")

            status, said = run(command)
            if finish is not None and not (folder / result).is_file() and not read(said):
                status, said = 0, finish(folder, run) or said
            if status != 0 or not (folder / result).is_file():
                raise CompileError(read(said) or [CodeMessage(0, said.strip()[-600:] or "the compiler failed without a message")])
            os.replace(folder / result, target)
    except subprocess.TimeoutExpired as exc:
        raise CodeError("the compiler did not finish") from exc
    except OSError as exc:
        raise CodeError(f"the compiler could not be used: {exc}") from exc


def _c_messages(file: str) -> Callable[[str], list[CodeMessage]]:
    pattern = re.compile(rf"^(?:.*[\\/])?({re.escape(file)}|opensim_main\.c\w*):(\d+)(?::\d+)?: (?:fatal )?(error|warning): (.*)$", re.MULTILINE)

    def read(said: str) -> list[CodeMessage]:
        found = [CodeMessage(int(line) if name == file else 0, text, kind == "error") for name, line, kind, text in pattern.findall(said)]
        undefined = re.findall(r"undefined (?:symbol|reference)[: ]+[`'\"]?([\w:~()]+)", said)
        found += [CodeMessage(0, f"{name} is used, but is not defined anywhere") for name in dict.fromkeys(undefined)]
        return found[:_MOST_ERRORS]

    return read


def _verilog_a_messages(said: str) -> list[CodeMessage]:
    found: dict[CodeMessage, None] = {}  # it says some things twice
    for kind, text, line in re.findall(r"^(error|warning)[^:\n]*: ([^\n]*)\n\s*--> [^\n]*:(\d+):\d+\s*$", said, re.MULTILINE):
        found[CodeMessage(int(line), text, kind == "error")] = None
    return sorted(found, key=lambda item: item.line)[:_MOST_ERRORS]
