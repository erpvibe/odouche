"""A command's result as a table or as JSON, rendered once for every `osh` command.

Only the result goes to stdout. The JSON keys are the library models' attribute names, so the
library's reference documents the shape.
"""

import json
import os
import re
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, fields, is_dataclass
from datetime import datetime
from enum import Enum, StrEnum
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network
from typing import Annotated, TextIO, cast

import typer
from rich import box
from rich.console import Console
from rich.table import Table
from rich.text import Text

from odouche import strip_line_control


# Wide enough that a piped table is never wrapped or truncated.
_PLAIN_WIDTH = 100_000

# C0, DEL and C1, then the bidirectional controls, which can reorder what a terminal shows.
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_CONTROL_SPACE = re.compile(r"[\t\n\v\f\r\u2028\u2029]+")
_JSON_UNESCAPED = re.compile(r"[\x7f-\x9f]")


class Format(StrEnum):
    """How a result is printed."""

    TABLE = "table"
    JSON = "json"


FormatOption = Annotated[
    Format,
    typer.Option("--format", help="How to print the result."),
]


@dataclass(frozen=True, slots=True)
class Column[T]:
    """One column of a table: its header, how to read the cell from a row, and how to style it.

    A value that is a list or a tuple is a cell with one line for each item.
    """

    header: str
    value: Callable[[T], object]
    style: Callable[[T], str | None] | None = None
    """The cell's Rich style, which shows on a terminal only. The cell's text has to say it too."""


def strip_control(text: str) -> str:
    """Remove the control characters, which are C0 with ESC, DEL, C1 and the bidirectional ones: they can drive a terminal.

    A run of those that are whitespace, and of the Unicode line and paragraph separators, becomes one space.
    """
    return _CONTROL.sub("", _CONTROL_SPACE.sub(" ", text))


def to_json(value: object) -> object:
    """Turn a model into what `json` can dump, refusing any type it does not know."""
    if value is None or isinstance(value, (bool, int, float)):
        return value

    if isinstance(value, Enum):
        return to_json(value.value)

    if isinstance(value, (str, IPv4Address, IPv6Address, IPv4Network, IPv6Network)):
        return str(value)

    if isinstance(value, datetime):
        if value.utcoffset() is None:
            msg = "A datetime without an offset cannot be printed as JSON."
            raise ValueError(msg)

        return value.isoformat()

    if isinstance(value, (list, tuple)):
        return [to_json(item) for item in value]  # pyright: ignore[reportUnknownVariableType]

    if is_dataclass(value) and not isinstance(value, type):
        return {field.name: to_json(getattr(value, field.name)) for field in fields(value)}

    # The type only: the value could be a secret.
    msg = f"{type(value).__name__} cannot be printed as JSON."

    raise TypeError(msg)


@dataclass(frozen=True, slots=True)
class Output:
    """Prints results in the format the user chose."""

    format: Format = Format.TABLE

    def rows[T](self, items: Iterable[T], columns: Sequence[Column[T]], *, empty: str) -> None:
        """Print a list of models. With none, a table is the `empty` line on stderr."""
        items = list(items)

        if self.format is Format.JSON:
            _echo_json(items, indent=2)
            return

        if not items:
            typer.echo(empty, err=True)
            return

        plain = _plain()
        table = Table(box=None if plain else box.SIMPLE_HEAD, pad_edge=not plain)

        for column in columns:
            table.add_column(Text(column.header))

        for item in items:
            table.add_row(*(_cell(column, item) for column in columns))

        _print(table, plain=plain)

    def one[T](self, item: T, columns: Sequence[Column[T]]) -> None:
        """Print one model, as a table of its columns' headers and values."""
        if self.format is Format.JSON:
            _echo_json(item, indent=2)
            return

        table = Table(box=None, show_header=False, pad_edge=False)
        table.add_column(style="bold")
        table.add_column()

        for column in columns:
            table.add_row(Text(column.header), _cell(column, item))

        _print(table, plain=_plain())

    def stream[T](self, items: Iterable[T], line: Callable[[T], str]) -> None:
        """Print models as they arrive: one JSON object per line, or `line` of each."""
        for item in items:
            if self.format is Format.JSON:
                _echo_json(item, indent=None)
            else:
                typer.echo(strip_control(line(item)))

    def lines[T](self, items: Iterable[T], text: Callable[[T], str], *, strip: bool | None = None) -> None:
        """Print lines of text that is not ours as they arrive: as a stream of JSON, or `text` of each.

        A terminal gets them without their escape sequences and control characters, tabs kept, and
        anything else gets them as they are. `strip` forces one or the other. Each line is flushed.
        """
        if self.format is Format.JSON:
            self.stream(items, text)
            return

        if strip is None:
            strip = _is_terminal()

        for item in items:
            _echo_line(strip_line_control(text(item)) if strip else text(item))


def _echo_json(value: object, *, indent: int | None) -> None:
    dumped = json.dumps(to_json(value), indent=indent, ensure_ascii=False)

    try:
        dumped.encode(sys.stdout.encoding or "utf-8")
    except (UnicodeEncodeError, LookupError):
        dumped = json.dumps(to_json(value), indent=indent)

    # `json` escapes C0 and leaves DEL and C1 as they are.
    typer.echo(_JSON_UNESCAPED.sub(lambda found: f"\\u{ord(found[0]):04x}", dumped))


def _echo_line(text: str) -> None:
    stream = _stdout()
    # A character the stream cannot encode is escaped: the error would quote it.
    encoding = stream.encoding or "utf-8"
    # `color` keeps click from removing the escape sequences when stdout is not a terminal.
    typer.echo(text.encode(encoding, "backslashreplace").decode(encoding), file=stream, color=True)


def _cell[T](column: Column[T], item: T) -> Text:
    """Make a cell of literal text, so a value holding `[bold]` or an escape sequence is not obeyed.

    The only line breaks are between the items of a list: one inside a value is a space, as any other control.
    """
    value = column.value(item)
    style = column.style(item) if column.style else None
    lines = cast("Sequence[object]", value) if isinstance(value, (list, tuple)) else [] if value is None else [value]

    return Text("\n".join(strip_control(str(line)) for line in lines), style=style or "")


# What the tests replace: where the lines go.
def _stdout() -> TextIO:
    return sys.stdout


def _is_terminal() -> bool:
    return sys.stdout.isatty()


def _plain() -> bool:
    """Whether to print without colour or box drawing."""
    return bool(os.environ.get("NO_COLOR")) or not _is_terminal()


def _print(table: Table, *, plain: bool) -> None:
    if not plain:
        Console(file=sys.stdout, highlight=False).print(table)
        return

    # Not a terminal even where colour is forced, as it is on a CI runner.
    console = Console(file=sys.stdout, force_terminal=False, no_color=True, width=_PLAIN_WIDTH, highlight=False)

    with console.capture() as capture:
        console.print(table)

    # Rich pads every cell to its column's width.
    for line in capture.get().removesuffix("\n").split("\n"):
        typer.echo(line.rstrip())
