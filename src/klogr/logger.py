"""Rich-based logger: :class:`LoggingRich`, :class:`LoggingTable`, :func:`get_logger`."""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import tempfile
from collections.abc import Sized
from contextvars import ContextVar
from dataclasses import field
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from time import monotonic, perf_counter
from typing import TYPE_CHECKING, Any

import dotenv
from pydantic import ConfigDict
from pydantic.dataclasses import dataclass
from rich.box import ROUNDED, Box
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from klogr import _progress
from klogr._dashboard import Dashboard, DashboardRow, dashboard_scope
from klogr._source import enable_plain_source
from klogr._streams import FileMode, MessageRoute, StreamMirror
from klogr._streams import StdoutDuplicator as _StdoutDuplicator
from klogr._waiting import TimedStatus
from klogr.events import ProgressEvent, report_progress
from klogr.time import get_elapsed_time

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable
    from typing import TextIO, TypeVar

    from rich.console import RenderableType
    from rich.status import Status
    from typing_extensions import Unpack

    _T = TypeVar("_T")

SECRET_PLACEHOLDERS = {"INFISICAL", "AWS-SECRET"}
IterationsPerSecondColumn = _progress.IterationsPerSecondColumn
StdoutDuplicator = _StdoutDuplicator


def _load_non_secret_dotenv() -> None:
    """Load logging config while leaving credential placeholders untouched."""
    dotenv_file = dotenv.find_dotenv(usecwd=True)
    if not dotenv_file:
        return
    for key, raw_value in dotenv.dotenv_values(dotenv_file).items():
        if raw_value is None:
            continue
        if raw_value.strip().upper() in SECRET_PLACEHOLDERS:
            continue
        os.environ.setdefault(key, raw_value)


_load_non_secret_dotenv()
DISABLE_LOGGING = os.getenv("DISABLE_LOGGING", "False") == "True"
LOG_DEBUG = os.getenv("LOG_DEBUG", "False") == "True"
LOG_WARNING = os.getenv("LOG_WARNING", "True") == "True"
JSON_FORMATTER = os.getenv("JSON_FORMATTER", "False") == "True"
RICH_OMIT_REPEATED_TIMES = (
    os.getenv("RICH_OMIT_REPEATED_TIMES", "False") == "True"
)

DEFAULT_VERBOSITY = {
    "info": not DISABLE_LOGGING,
    "debug": LOG_DEBUG and not DISABLE_LOGGING,
    "warning": LOG_WARNING and not DISABLE_LOGGING,
    "error": not DISABLE_LOGGING,
    "success": not DISABLE_LOGGING,
    "rule": not DISABLE_LOGGING,
    "log": not DISABLE_LOGGING,
    "print": not DISABLE_LOGGING,
    "save_image": not DISABLE_LOGGING,
    "make_image_grid": not DISABLE_LOGGING,
}


def override_from_dotenv(
    env_var_name: str,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Override decorator that overrides self.verbosity with the value from the specified environment variable.

    This decorator checks if the specified environment variable exists and has a non-empty value.
    If it does, it attempts to parse the value as JSON and replace self.verbosity with the parsed dictionary.
    If the environment variable is not found or parsing fails, it falls back to the original method behavior.

    Args:
        env_var_name: The name of the environment variable to check for verbosity configuration.

    Returns:
        The decorated function with potentially overridden verbosity.

    Example:
        >>> @override_from_dotenv("LOG_DEBUG")
        >>> def debug(self, msg: str, **kwargs: Any) -> None:
        ...     # self.verbosity will be overridden if LOG_DEBUG env var is set
        ...     pass

    """

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        def wrapper(self: LoggingRich, *args: Any, **kwargs: Any) -> Any:
            # Check if the environment variable exists and has a value
            env_value = os.getenv(env_var_name)
            if env_value is None:
                dotenv_file = dotenv.find_dotenv(usecwd=True)
                if dotenv_file:
                    env_value = dotenv.dotenv_values(dotenv_file).get(
                        env_var_name
                    )
            if env_value and env_value.strip():
                name = env_var_name.split("_")[1].lower()
                if name not in self.verbosity:
                    msg = f"{name=} not in {self.verbosity=}"
                    raise ValueError(msg)
                self.verbosity[name] = env_value.lower() == "true"

            # Call the original function
            return func(self, *args, **kwargs)

        return wrapper

    return decorator


@dataclass(config=ConfigDict(arbitrary_types_allowed=True))
class LoggingTable:
    """Describe a Rich table."""

    columns: list[str] = field(default_factory=list)
    """Columns of the table."""
    colors: list[str] = field(default_factory=list)
    """Colors of the table. Same length as columns."""
    rows: list[list[str]] = field(default_factory=list)
    """Rows of the table. Same length as columns."""
    title: str = ""
    """Title of the table."""
    box: Box = ROUNDED
    """Box style of the table. Default is ROUNDED."""


@dataclass(config=ConfigDict(arbitrary_types_allowed=True, extra="forbid"))
class LoggingRich:
    """LoggingRich class."""

    # https://rich.readthedocs.io/en/stable/appendix/colors.html#appendix-colors
    modes: dict[str, str] = field(
        default_factory=lambda: {
            "info": "[white][[INFO]] {}[/white]",
            "debug": "[blue][[:hedgehog:DEBUG]] {}[/blue]",
            "warning": "[italic yellow][[:warning: WARNING]] {}[/italic yellow]",
            "error": "[bold red][[:x:ERROR]] {}[/bold red]",
            "success": "[bold green][[:white_check_mark:SUCCESS]] {}[/bold green]",
            "log": "{}",
        },
    )
    """ Modes for logging. """

    stack_offset: int = 2
    """ Offset for the stack trace. """

    console: Console = field(default_factory=Console)
    """ Rich console. """

    verbosity: dict[str, bool] = field(
        default_factory=lambda: DEFAULT_VERBOSITY,
    )
    """ Verbosity levels. """

    id: str = ""
    """ ID for the logger. """

    stdout_duplicator: _StdoutDuplicator | None = None
    """ Standard stream duplicator for file output when enabled. """

    plain_source: bool = field(default=False, kw_only=True)
    """Show absolute source locations without embedded terminal links."""

    _stream_mirror: StreamMirror | None = field(
        default=None, init=False, repr=False
    )

    _route: ContextVar[MessageRoute | None] = field(
        default_factory=lambda: ContextVar("klogr_route", default=None),
        init=False,
        repr=False,
    )
    _dashboard: ContextVar[_progress.DashboardDisplay | None] = field(
        default_factory=lambda: ContextVar("klogr_dashboard", default=None),
        init=False,
        repr=False,
    )
    _wait_display: _progress.DashboardDisplay | None = field(
        default=None, init=False, repr=False
    )

    _logged_once: set[str] = field(default_factory=set)
    """ Set of messages that have been logged once. """

    def __post_init__(self) -> None:
        """Disable the omission of repeated times in console's log render."""
        self.console._log_render.omit_repeated_times = RICH_OMIT_REPEATED_TIMES
        # default is True, i.e. omit timestamp if it's the same as last log line
        # https://github.com/Textualize/rich/issues/459

    def __hash__(self) -> int:
        """Hash the logger."""
        return hash((self.id, frozenset(self.verbosity.items())))

    def __eq__(self, other: object) -> bool:
        """Check if the logger is equal to another object."""
        return (
            isinstance(other, LoggingRich)
            and self.id == other.id
            and self.verbosity == other.verbosity
        )

    def set_id(self, _id: str, /) -> None:
        """Set the ID for the logger."""
        self.id = _id

    def get_modes(self) -> dict[str, str]:
        """Get the modes for the logger."""
        modes = self.modes.copy()
        if self.id:
            modes["log"] = (
                f"[uu slate_blue1]ID:{self.id}[/uu slate_blue1] "
                + modes["log"]
            )
        return modes

    def is_file_enabled(self) -> bool:
        """Check if the logging file is enabled."""
        stream = self.console.file
        return self.stdout_duplicator is not None or (
            stream is not sys.stdout and stream is not sys.stderr
        )

    def track(
        self,
        iterable: Iterable[_T],
        /,
        *,
        description: str,
        total: int | None = None,
        transient: bool = False,
        **kwargs: Any,
    ) -> Iterable[_T]:
        """Track an iterable with a progress bar showing elapsed and remaining time.

        Args:
            iterable: The iterable to track.
            description: Description shown next to the progress bar.
            total: Total number of items. If None, attempts to get len(iterable).
            transient: If True, the progress bar disappears after completion.
            **kwargs: Additional keyword arguments passed to Progress.

        Yields:
            Items from the iterable.

        """
        if total is None and isinstance(iterable, Sized):
            total = len(iterable)

        console = kwargs.pop("console", self.console)
        with _progress.make_progress(
            console=console,
            display=self._dashboard_for(console),
            transient=transient,
            **kwargs,
        ) as prog:
            task_id = prog.add_task(description, total=total)
            for item in iterable:
                yield item
                prog.update(task_id, advance=1)

    def progress(self) -> _progress.Progress:
        """Create and return a Rich Progress context manager with a custom progress bar.

        Returns:
            progress.Progress: A Rich Progress context manager configured with
                description, bar, percentage, time remaining, and time elapsed columns.

        Example:
            with logger.progress() as prog:
                task = prog.add_task("Processing", total=100)
                for i in range(100):
                    # do work
                    prog.update(task, advance=1)

        """
        return _progress.make_progress(
            console=self.console, display=self._dashboard_for(self.console)
        )

    def _dashboard_for(
        self, console: Console
    ) -> _progress.DashboardDisplay | None:
        display = self._dashboard.get()
        if (
            display is not None
            and display.interactive
            and console is display.console
            and any(
                destination is console
                for destination in self._message_consoles
            )
        ):
            return display
        return None

    def panel(
        self,
        msg: list[str],
        *,
        title: str,
        subtitle: str | None = None,
        border_style: str = "none",
        style: str = "none",
    ) -> None:
        """Print a panel with a title and border style."""
        self.print(
            Panel(
                "\n".join(msg),
                title=title,
                subtitle=subtitle,
                border_style=border_style,
                style=style,
            )
        )

    def table(self, table: LoggingTable) -> None:
        """Print a table with a title and border style."""
        logging_table = Table(title=table.title, box=table.box)

        for column, color in zip(table.columns, table.colors, strict=False):
            logging_table.add_column(column, style=color)

        for row in table.rows:
            logging_table.add_row(*row)

        self.print(logging_table)

    def success_once(
        self, msg: str, *, force: bool = False, **kwargs: Any
    ) -> None:
        """Log a success message once."""
        if msg in self._logged_once:
            return
        self._logged_once.add(msg)
        stack_offset = kwargs.pop("stack_offset", 0)
        stack_offset += 1
        self.success(msg, force=force, stack_offset=stack_offset, **kwargs)

    def success(self, msg: str, *, force: bool = False, **kwargs: Any) -> None:
        """Log a success message."""
        self._emit_level("success", msg, force=force, options=kwargs)

    def error(self, msg: str, *, force: bool = False, **kwargs: Any) -> None:
        """Log an error message."""
        self._emit_level("error", msg, force=force, options=kwargs)

    def warning_once(
        self, msg: str, *, force: bool = False, **kwargs: Any
    ) -> None:
        """Log a warning message once."""
        if msg in self._logged_once:
            return
        self._logged_once.add(msg)
        stack_offset = kwargs.pop("stack_offset", 0)
        stack_offset += 1
        self.warning(msg, force=force, stack_offset=stack_offset, **kwargs)

    def warning(self, msg: str, *, force: bool = False, **kwargs: Any) -> None:
        """Log a warning message."""
        self._emit_level("warning", msg, force=force, options=kwargs)

    def info_once(
        self, msg: str, *, force: bool = False, **kwargs: Any
    ) -> None:
        """Log an informational message once."""
        if msg in self._logged_once:
            return
        self._logged_once.add(msg)
        stack_offset = kwargs.pop("stack_offset", 0)
        stack_offset += 1
        self.info(msg, force=force, stack_offset=stack_offset, **kwargs)

    def info(self, msg: str, *, force: bool = False, **kwargs: Any) -> None:
        """Log an informational message."""
        self._emit_level("info", msg, force=force, options=kwargs)

    def __jsonize(self, msg: str) -> str:
        """Format JSON with Rich markup for terminal display."""
        # Parse and reformat with consistent indentation
        jsonize = json.dumps(json.loads(msg), indent=4)
        # Color the keys blue and values gold3 in the JSON string
        jsonize = re.sub(r'(".*?"): ', r"[blue]\1[/blue]: ", jsonize)
        jsonize = re.sub(r': (".*?")', r": [gold3]\1[/gold3]", jsonize)
        jsonize = re.sub(
            r": ([-+]?\d*\.?\d+)", r": [gold3]\1[/gold3]", jsonize
        )
        jsonize = re.sub(
            r": (true|false|null)", r": [gold3]\1[/gold3]", jsonize
        )
        return jsonize.replace("\\n", "\n")

    def info_json(
        self, msg: str, *, force: bool = False, **kwargs: Any
    ) -> None:
        """Log an informational message in JSON format.

        This method logs a message in JSON format.
        """
        if not self.verbosity["log"] and not force:
            return
        stack_offset = kwargs.pop("stack_offset", 0)
        self.info(
            "\n" + self.__jsonize(msg),
            stack_offset=stack_offset + 1,
            force=force,
            **kwargs,
        )

    def error_json(
        self, msg: str, *, force: bool = False, **kwargs: Any
    ) -> None:
        """Log an error message in JSON format.

        This method logs a message in JSON format.
        """
        if not self.verbosity["error"] and not force:
            return
        stack_offset = kwargs.pop("stack_offset", 0)
        self.error(
            "\n" + self.__jsonize(msg),
            force=force,
            stack_offset=stack_offset + 1,
            **kwargs,
        )

    @override_from_dotenv("LOG_DEBUG")
    def debug(
        self,
        msg: str | Callable[[], str],
        *,
        force: bool = False,
        **kwargs: Any,
    ) -> None:
        """Log debug text or build it on demand when enabled."""
        self._emit_level("debug", msg, force=force, options=kwargs)

    def _emit_level(
        self,
        level: str,
        message: str | Callable[[], str],
        *,
        force: bool,
        options: dict[str, Any],
    ) -> None:
        if not (force or self.verbosity[level]):
            return
        if not isinstance(message, str):
            message = message()
        stack_offset = options.pop("stack_offset", 0) + self.stack_offset + 2
        if level == "debug":
            stack_offset += 1  # The dotenv decorator adds a frame.
        if JSON_FORMATTER:
            self.log_json(
                message,
                level=level,
                force=force,
                stack_offset=stack_offset - 1,
                **options,
            )
            return
        self.log(
            self.get_modes()[level].format(message),
            stack_offset=stack_offset,
            force=force,
            **options,
        )

    def convert_list_to_bullets(self, l_string: str) -> str:
        """Convert a string containing a list into a formatted string with bullets."""
        # convert list to bullets
        l_string = l_string.replace("[", "").replace("]", "")
        # each entry is separated with quotes
        l_list = l_string[1:-1].split("', '")
        l_string = "\n".join([f"- {x}" for x in l_list])
        return "\n" + l_string

    def preprocess_msg(self, msg: str) -> str:
        """Return the message before rendering."""
        return msg

    def print_once(self, msg: Any, **kwargs: Any) -> None:
        """Print a preprocessed message to the console once."""
        key = str(msg)
        if key in self._logged_once:
            return
        self._logged_once.add(key)
        self.print(msg, **kwargs)

    def print(self, msg: Any, *, force: bool = False, **kwargs: Any) -> None:
        """Print a preprocessed message to the console."""
        if not self.verbosity["print"] and not force:
            return
        if isinstance(msg, str):
            msg = self.preprocess_msg(msg)
        for console in self._message_consoles:
            console.print(msg, **kwargs)

    def input(self, msg: str, **kwargs: Any) -> str:
        """Input a message to the console.

        This method takes a message as input and returns the input from the
            console.
        """
        if isinstance(msg, str):
            msg = self.preprocess_msg(msg)
        return self.console.input(msg, **kwargs)

    def log_json(
        self,
        msg: Any,
        /,
        *,
        level: str,
        force: bool = False,
        indent: int = 4,
        sort_keys: bool = True,
        **kwargs: Any,
    ) -> None:
        """Log a message in JSON format."""
        if not self.verbosity[level] and not force:
            return
        stack_offset = kwargs.pop("stack_offset", 0)
        filename, line_no, _ = self.console._caller_frame_info(stack_offset)
        with contextlib.suppress(ValueError):
            filename = Path(filename).relative_to(Path.cwd()).as_posix()
        data = {
            "filename": f"{filename}:{line_no}",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "message": msg,
            "level": level.upper(),
        }
        if self.id:
            data["trace_id"] = self.id
        rendered_data = json.dumps(data)
        for console in self._message_consoles:
            console.print_json(
                rendered_data, indent=indent, sort_keys=sort_keys
            )

    def log(
        self,
        msg: Any,
        /,
        *,
        stack_offset: int | None = None,
        progress: _progress.Progress | None = None,
        force: bool = False,
        **kwargs: Any,
    ) -> None:
        """Log a message with an optional stack offset and additional keyword arguments."""
        if not self.verbosity["log"] and not force:
            return
        kwargs["_stack_offset"] = (
            self.stack_offset if stack_offset is None else stack_offset
        )
        if isinstance(msg, str):
            msg = self.preprocess_msg(msg)
        if JSON_FORMATTER:
            stack_offset = kwargs.pop("_stack_offset")
            self.log_json(
                msg,
                level="log",
                stack_offset=stack_offset,
                force=force,
                **kwargs,
            )
            return
        _msg = self.get_modes()["log"].format(msg)
        if progress is not None and self._active_route is None:
            kwargs["_stack_offset"] = (
                self.stack_offset if stack_offset is None else stack_offset + 1
            )
            progress.console._log_render.omit_repeated_times = (
                RICH_OMIT_REPEATED_TIMES
            )
            if self.plain_source:
                enable_plain_source(progress.console)
            progress.console.log(_msg, **kwargs)
        else:
            for console in self._message_consoles:
                if self.plain_source:
                    enable_plain_source(console)
                console.log(_msg, **kwargs)

    def log_unittest(
        self,
        msg: str,
        stack_offset: int | None = None,
        **kwargs: Any,
    ) -> None:
        """Log a unit test message with a specified message and stack offset."""
        # log only to a file - no console output - means the Unittest is running
        # make double sure that the log file is set
        kwargs["_stack_offset"] = (
            self.stack_offset if stack_offset is None else stack_offset
        )
        msg = self.preprocess_msg(str(msg))
        if not self.is_file_enabled():
            return
        self.log(msg, **kwargs)

    def rule(self, msg: str, **kwargs: Any) -> None:
        """Log a message with rule-based formatting."""
        if not self.verbosity["rule"]:
            return
        msg = self.preprocess_msg(msg)
        for console in self._message_consoles:
            console.rule(msg, **kwargs)

    def print_exception(
        self,
        msg: str | None = None,
        stack_offset: int = 1,
        **kwargs: Any,
    ) -> None:
        """Print an error message and exception details if an exception is raised."""
        if msg is not None:
            self.error(msg, stack_offset=stack_offset)
        # check if already inside an exception
        if sys.exc_info()[0] is not None:
            for console in self._message_consoles:
                console.print_exception(**kwargs)

    def exception(
        self, msg: str, stack_offset: int = 1, **kwargs: Any
    ) -> None:
        """Log an exception message with a specified message and additional keyword arguments."""
        self.print_exception(msg, stack_offset=stack_offset + 1, **kwargs)

    def status(
        self, msg: RenderableType, **kwargs: Unpack[_progress.StatusOptions]
    ) -> Status:
        """Display a Rich status, sharing the active live display when present."""
        display = self._dashboard_for(self.console)
        if display is None:
            return self.console.status(msg, **kwargs)
        return _progress.DashboardStatus(msg, display=display, **kwargs)

    def live_dashboard(
        self,
        title: str,
        *,
        render: Callable[[tuple[DashboardRow, ...]], RenderableType]
        | None = None,
    ) -> contextlib.AbstractContextManager[Dashboard]:
        """Track independently changing operations in a scoped dashboard."""
        return dashboard_scope(self, title, render=render)

    @contextlib.contextmanager
    def timed_status(
        self,
        label: str,
        *,
        enabled: bool | None = None,
        entry: bool = False,
        completion: bool = True,
        interval: float | None = None,
    ) -> Generator[TimedStatus, None, None]:
        """Show a live timer and optionally report text updates on the active route."""
        visible = (
            self.verbosity.get("info", True) if enabled is None else enabled
        )
        display = self._dashboard_for(self.console) if visible else None
        if (
            visible
            and display is None
            and self.console.is_terminal
            and self.console.is_interactive
            and any(
                console is self.console for console in self._message_consoles
            )
        ):
            if self._wait_display is None:
                self._wait_display = _progress.DashboardDisplay(
                    self.console, transient=True
                )
            display = self._wait_display

        def write(message: str, *, persistent: bool) -> None:
            if visible:
                for console in self._message_consoles:
                    if (
                        persistent
                        or display is None
                        or console is not display.console
                    ):
                        console.print(message, markup=False, highlight=False)

        status = TimedStatus(
            label, clock=monotonic, write=write, interval=interval
        )
        token = self._dashboard.set(display) if display is not None else None
        try:
            if display is not None:
                display.add_status(status)
            with status.outcomes(entry=entry, completion=completion):
                yield status
        finally:
            if token is not None:
                self._dashboard.reset(token)
            if display is not None:
                if sys.exc_info()[0] is None:
                    self._remove_wait_status(display, status)
                else:
                    with contextlib.suppress(Exception):
                        self._remove_wait_status(display, status)

    def _remove_wait_status(
        self, display: _progress.DashboardDisplay, status: TimedStatus
    ) -> None:
        try:
            display.remove_status(status)
        finally:
            if display is self._wait_display and not display.has_statuses:
                self._wait_display = None
                display.close()

    @property
    def _active_route(self) -> MessageRoute | None:
        route = self._route.get()
        while route is not None and not route.active:
            route = route.previous
        return route

    @property
    def _message_consoles(self) -> tuple[Console, ...]:
        route = self._active_route
        return (self.console,) if route is None else route.consoles()

    @contextlib.contextmanager
    def route(
        self, *streams: TextIO, terminal: bool = True
    ) -> Generator[LoggingRich, None, None]:
        """Route messages to open text streams and optionally the console.

        Each nested scope replaces the previous route for the current
        execution context. Exiting restores the previous route. Additional
        streams receive plain text and stay open. Interactive progress and
        prompts continue to use the logger's original console.
        """
        route = MessageRoute(
            self.console,
            streams,
            terminal=terminal,
            previous=self._active_route,
        )
        token = self._route.set(route)
        try:
            yield self
        finally:
            route.active = False
            self._route.reset(token)

    @contextlib.contextmanager
    def route_file(
        self,
        path: str | Path,
        *,
        mode: FileMode,
        terminal: bool = True,
        encoding: str = "utf-8",
    ) -> Generator[LoggingRich, None, None]:
        """Route messages to a file opened with the requested creation mode."""
        with (
            Path(path).open(FileMode(mode).value, encoding=encoding) as file,
            self.route(file, terminal=terminal),
        ):
            yield self

    @contextlib.contextmanager
    def progress_events(
        self,
        *,
        dashboard: Callable[[ProgressEvent], RenderableType] | None = None,
        jsonl: TextIO | None = None,
        interval: float = 1.0,
    ) -> Generator[Callable[[ProgressEvent], None], None, None]:
        """Publish progress events to the active route and optional JSON Lines."""
        display = (
            _progress.DashboardDisplay(self.console)
            if dashboard is not None
            else None
        )
        publish = report_progress(
            destinations=lambda: self._message_consoles,
            display=display,
            dashboard=dashboard,
            jsonl=jsonl,
            interval=interval,
        )
        if display is None:
            yield publish
            return
        with contextlib.closing(display), self._bind_dashboard(display):
            yield publish

    @contextlib.contextmanager
    def _bind_dashboard(
        self, display: _progress.DashboardDisplay
    ) -> Generator[None, None, None]:
        token = self._dashboard.set(display)
        try:
            yield
        finally:
            self._dashboard.reset(token)

    def unittest_logger(self, file_str: str) -> None:
        """Initialize a console object for logging unit test results."""
        self.console = Console(
            file=Path(file_str).open("w"),
            no_color=True,
            emoji=False,
            log_time=False,
            width=200,
            log_path=False,
        )

    def temporal_file_logger(self, **kwargs: Any) -> None:
        """Create a temporary file with a .log extension and initialize a console object with it."""
        temp_file = tempfile.NamedTemporaryFile(
            delete=False,
            encoding="utf-8",
            mode="w",
            suffix=".log",
        )
        self.console = Console(file=temp_file, **kwargs)

    def enable_dual_output(self, file_path: str | Path, **kwargs: Any) -> None:
        """Enable logging to both console and file simultaneously.

        Args:
            file_path: Path to the log file
            **kwargs: Additional arguments passed to Console constructor

        """
        mirror = StreamMirror(
            self.console,
            file_path,
            previous=self._stream_mirror,
            console_options=kwargs,
        )
        self._stream_mirror = mirror
        self.stdout_duplicator = mirror.duplicator
        self.console = mirror.console
        self.console._log_render.omit_repeated_times = RICH_OMIT_REPEATED_TIMES

    def disable_dual_output(self) -> None:
        """Disable logging to both console and file simultaneously."""
        mirror = self._stream_mirror
        if mirror is None:
            return
        self.stdout_duplicator = None
        self._stream_mirror = None
        self.console = mirror.original_console
        mirror.close()

    @contextlib.contextmanager
    def to_file(
        self,
        file_path: str | Path,
        **kwargs: Any,
    ) -> Any:
        """Context-manager form of :meth:`enable_dual_output`.

        Mirror every log line to ``file_path`` for the duration of the
        ``with`` block, then restore console-only output on exit.

        Example:
            >>> with logger.to_file("step.log"):
            ...     logger.info("written to console AND step.log")

        """
        self.enable_dual_output(file_path, **kwargs)
        try:
            yield self
        finally:
            self.disable_dual_output()

    @contextlib.contextmanager
    def timed(self, description: str) -> Generator[None, None, None]:
        """Log how long a block of work takes.

        Logs ``▶ {description}`` on entry and
        ``✓ {description} — Hd : Hh : Mm : Ss`` on exit, using the
        :func:`get_elapsed_time` formatter.

        Example:
            >>> with logger.timed("train epoch"):
            ...     train_one_epoch()

        """
        self.info(f"▶ {description}")
        start = perf_counter()
        try:
            yield
        finally:
            formatted = get_elapsed_time(perf_counter() - start)
            self.success(f"✓ {description} — {formatted}")

    def kv(self, **fields: Any) -> None:
        """Log a single line of key=value pairs at INFO level.

        Renders ``epoch=12 lr=3e-4 loss=0.21`` with the keys colored
        blue and values colored gold. Common pattern for ML training
        scripts where each step emits one structured line.

        Example:
            >>> logger.kv(epoch=12, lr=3e-4, loss=0.214)

        """
        pairs = " ".join(
            f"[blue]{k}[/blue]=[gold3]{v}[/gold3]" for k, v in fields.items()
        )
        self.info(pairs)

    def get_last_line(self, name: str, msg: str) -> str:
        """Read and format the last line from a file with colors and styles based on its content."""
        if not self.is_file_enabled():
            return ""

        log_file = (
            self.stdout_duplicator.file_handle
            if self.stdout_duplicator is not None
            else self.console.file
        )
        with Path(log_file.name).open(encoding="utf-8") as f:
            last_line = f.readlines()[-1].strip()
        splitname = last_line.split(msg)
        time = f"[cyan] {splitname[0]} [/cyan]" if len(splitname) > 1 else ""
        level = self.get_modes()[name].format("")
        filename = (
            splitname[1].split()[0] if len(splitname) > 1 else splitname[0]
        )
        filename = f"[dim italic]{filename}[/dim italic]"
        if time:
            color_msg = [time, level, msg, filename]
        else:
            color_msg = [level, msg, filename]
        return " ".join(color_msg)


def get_logger(
    verbosity: dict[str, bool] | None = None,
    *,
    stderr: bool = False,
    plain_source: bool = False,
) -> LoggingRich:
    """Return a cached logger with optional verbosity overrides and stderr."""
    levels = DEFAULT_VERBOSITY | (verbosity or {})
    return _get_cached_logger(
        frozenset(levels.items()), stderr=stderr, plain_source=plain_source
    )


@lru_cache(maxsize=128)
def _get_cached_logger(
    levels: frozenset[tuple[str, bool]], *, stderr: bool, plain_source: bool
) -> LoggingRich:
    return LoggingRich(
        verbosity=dict(levels),
        console=Console(stderr=stderr),
        plain_source=plain_source,
    )


# Preserve the runtime cache controls exposed by the previous decorator.
vars(get_logger).update(
    cache_clear=_get_cached_logger.cache_clear,
    cache_info=_get_cached_logger.cache_info,
    cache_parameters=_get_cached_logger.cache_parameters,
)
