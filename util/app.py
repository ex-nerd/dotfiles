"""app.py — CLI/GUI application framework for progress reporting, logging, and file discovery."""

from __future__ import annotations

import argparse
import os
import queue
import shutil
import signal
import subprocess
import sys
import threading
from collections.abc import Callable, Collection, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO, TypeVar

from .helpers import natural_sort

CONFIRM_CLOSE_CHOICES = ("never", "always", "issues")
DEFAULT_CONFIRM_CLOSE = "issues"
EXCLUDED_DIR_NAMES: frozenset[str] = frozenset({"#recycle", "@eadir"})

# Callback signature: (completed, total_or_none, message) -> continue_running
OnProgressCallback = Callable[[int, int | None, str], bool | None]

SetupT = TypeVar("SetupT")
ResultT = TypeVar("ResultT")


def detect_gui_default(*, stdin: TextIO | None = None) -> bool:
    """Auto-detect whether GUI should be used when neither --gui nor --console is set.

    Returns True when not attached to an interactive terminal (e.g., Automator,
    cron, or launchd), and False when running in a standard TTY console.
    """
    stream = stdin if stdin is not None else sys.stdin
    try:
        is_tty = bool(stream and stream.isatty())
    except Exception:  # noqa: BLE001
        is_tty = False

    term = os.environ.get("TERM", "").strip().lower()
    return bool(not is_tty or term in ("", "dumb"))


def _is_excluded_part(part: str, *, skip_dotfiles: bool = True) -> bool:
    """Return True if a path component is a dotfile/dotdir or an excluded directory."""
    if skip_dotfiles and part.startswith("."):
        return True
    return part.lower() in EXCLUDED_DIR_NAMES


def _has_excluded_component(
    path: Path, root: Path | None = None, *, skip_dotfiles: bool = True
) -> bool:
    """Return True if any path component is excluded or a dotfile/dotdir."""
    parts: tuple[str, ...]
    if root is not None:
        try:
            parts = path.relative_to(root).parts
        except ValueError:
            parts = (path.name,)
    else:
        parts = path.parts

    return any(_is_excluded_part(part, skip_dotfiles=skip_dotfiles) for part in parts)


def _normalize_extensions(
    extensions: Collection[str] | None,
) -> frozenset[str] | None:
    """Normalize allowed extensions to lowercase strings with a leading dot."""
    if extensions is None:
        return None
    return frozenset(
        ext.lower() if ext.startswith(".") else f".{ext.lower()}" for ext in extensions
    )


def _is_allowed_extension(
    path: Path, normalized_extensions: frozenset[str] | None
) -> bool:
    """Return True if `path` matches `normalized_extensions` or no filter is provided."""
    if normalized_extensions is None:
        return True
    return path.suffix.lower() in normalized_extensions


def _scan_for_files(
    raw_paths: Sequence[str | Path],
    app: App,
    *,
    recursive: bool = False,
    allowed_extensions: Collection[str] | None = None,
    skip_dotfiles: bool = True,
    error_if_unsupported: bool = True,
) -> list[Path]:
    """Expand files and directories into a deduplicated, naturally sorted list of file paths."""
    normalized_extensions = _normalize_extensions(allowed_extensions)
    collected: dict[Path, Path] = {}

    for raw in raw_paths:
        target = Path(raw)
        if not target.exists():
            app.error(f"Path not found: {target}")
            continue

        if target.is_file():
            if skip_dotfiles and target.name.startswith("."):
                msg = f"Skipping {target} (dotfiles are unsupported)"
                if error_if_unsupported:
                    app.error(msg)
                else:
                    app.warn(msg)
                continue

            if not _is_allowed_extension(target, normalized_extensions):
                ext_label = target.suffix or "no extension"
                msg = f"Skipping {target} ({ext_label} is unsupported)"
                if error_if_unsupported:
                    app.error(msg)
                else:
                    app.warn(msg)
                continue

            collected.setdefault(target.resolve(), target)
            continue

        if target.is_dir():
            if skip_dotfiles and target.name.startswith("."):
                msg = f"Skipping {target} (dotfile directories are unsupported)"
                if error_if_unsupported:
                    app.error(msg)
                else:
                    app.warn(msg)
                continue

            candidates = target.rglob("*") if recursive else target.iterdir()
            for candidate in candidates:
                if not candidate.is_file():
                    continue
                if _has_excluded_component(
                    candidate, target, skip_dotfiles=skip_dotfiles
                ):
                    continue
                if not _is_allowed_extension(candidate, normalized_extensions):
                    ext_label = candidate.suffix or "no extension"
                    app.warn(f"Skipping {candidate} ({ext_label} is unsupported)")
                    continue
                collected.setdefault(candidate.resolve(), candidate)

    return sorted(collected.values(), key=lambda p: natural_sort(str(p)))


@dataclass
class _UiUpdate:
    """Thread-safe payload sent from worker/caller threads to the Tkinter UI."""

    done: bool | None = None
    completed: int | None = None
    total: int | None = None
    message: str | None = None
    log_line: str | None = None
    is_issue: bool = False
    reset_progress: bool = False


class _TkinterProgressDialog:
    """Lightweight Tkinter progress + log dialog managed by App."""

    def __init__(
        self,
        *,
        app_name: str,
        task_name: str,
        total: int | None,
        completed: int,
        cancel_event: threading.Event,
        confirm_close: str = DEFAULT_CONFIRM_CLOSE,
    ) -> None:
        import tkinter as tk
        from tkinter import ttk

        self._tk = tk
        self._app_name: str = app_name
        self._task_name: str = task_name
        self._total: int | None = total if (total is None or total > 0) else None
        self._completed: int = max(completed, 0)
        self._message: str = task_name
        self._cancel_event: threading.Event = cancel_event
        self._confirm_close: str = (
            confirm_close
            if confirm_close in CONFIRM_CLOSE_CHOICES
            else DEFAULT_CONFIRM_CLOSE
        )
        self._queue: queue.Queue[_UiUpdate] = queue.Queue()
        self._finished: bool = False
        self._has_issues: bool = False

        self.root = tk.Tk()
        self.root.withdraw()
        self.root.title(self._app_name)
        self.root.resizable(True, True)
        self.root.attributes("-topmost", True)
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(0, weight=1)

        frame = ttk.Frame(self.root, padding=16)
        frame.grid(row=0, column=0, sticky="nsew")
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(2, weight=1)

        self._status_var = tk.StringVar(value=self._format_status())

        ttk.Label(
            frame, textvariable=self._status_var, font=("TkDefaultFont", 12, "bold")
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 8))

        self._progress = ttk.Progressbar(
            frame,
            orient="horizontal",
            length=440,
            mode="determinate",
            maximum=100,
        )
        self._progress.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(0, 12))
        self._sync_progress_bar()

        log_frame = ttk.Frame(frame)
        log_frame.grid(row=2, column=0, columnspan=2, sticky="nsew", pady=(0, 12))
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)

        self._log_text = tk.Text(
            log_frame,
            width=58,
            height=7,
            wrap="word",
            state="disabled",
            font=("TkFixedFont", 10),
        )
        scrollbar = ttk.Scrollbar(
            log_frame, orient="vertical", command=self._log_text.yview
        )
        self._log_text.configure(yscrollcommand=scrollbar.set)

        self._log_text.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")

        self._action_btn = ttk.Button(
            frame, text="Cancel", command=self._on_button_click
        )
        self._action_btn.grid(row=3, column=1, sticky="e")

        self.root.protocol("WM_DELETE_WINDOW", self._on_window_close)
        self._center_and_lock_min_size()
        self.root.deiconify()

    def _format_status(self) -> str:
        msg = self._message if self._message else self._task_name
        if self._total is not None and self._total > 0:
            pct = min(int((self._completed / self._total) * 100), 100)
            return f"({pct}%) {self._completed}/{self._total} ➡️ {msg}"
        return msg

    def _sync_progress_bar(self) -> None:
        if self._total is not None and self._total > 0:
            self._progress.stop()
            self._progress.configure(
                mode="determinate",
                maximum=self._total,
                value=min(self._completed, self._total),
            )
        else:
            self._progress.configure(mode="indeterminate", maximum=100)
            if not self._finished:
                self._progress.start(15)

    def _center_and_lock_min_size(self) -> None:
        self.root.update_idletasks()
        width = self.root.winfo_width()
        height = self.root.winfo_height()
        self.root.minsize(width, height)
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        x = max((screen_w - width) // 2, 0)
        y = max((screen_h - height) // 3, 0)
        self.root.geometry(f"+{x}+{y}")

    def _apply_cancelling_state(self) -> None:
        try:
            self._message = "Cancelling..."
            self._status_var.set(self._format_status())
            self._action_btn.configure(state="disabled")
        except self._tk.TclError:
            pass

    def mark_cancelling(self) -> None:
        """Update UI from any thread when cancellation occurs externally."""
        try:
            self.root.after(0, self._apply_cancelling_state)
        except self._tk.TclError:
            pass

    def _on_button_click(self) -> None:
        if self._finished:
            self._dismiss()
            return
        self._cancel_event.set()
        self._apply_cancelling_state()

    def _on_window_close(self) -> None:
        if self._finished:
            self._dismiss()
            return
        self._cancel_event.set()
        self._apply_cancelling_state()

    def _dismiss(self) -> None:
        try:
            self._progress.stop()
            self.root.quit()
            self.root.destroy()
        except self._tk.TclError:
            pass

    def _should_confirm_close(self) -> bool:
        if self._confirm_close == "always":
            return True
        if self._confirm_close == "never":
            return False
        return self._has_issues

    def enqueue(self, update: _UiUpdate) -> None:
        self._queue.put(update)

    def _append_log_now(self, line: str) -> None:
        self._log_text.configure(state="normal")
        self._log_text.insert("end", f"{line}\n")
        self._log_text.see("end")
        self._log_text.configure(state="disabled")

    def _apply_update(self, update: _UiUpdate) -> None:
        try:
            if update.log_line:
                if update.is_issue:
                    self._has_issues = True
                self._append_log_now(update.log_line)

            if update.total is not None:
                self._total = update.total if update.total > 0 else None

            if update.completed is not None:
                self._completed = max(update.completed, 0)

            if update.message is not None:
                self._message = update.message

            if (
                update.total is not None
                or update.completed is not None
                or update.reset_progress
            ):
                self._sync_progress_bar()

            if (
                update.total is not None
                or update.completed is not None
                or update.message is not None
                or update.reset_progress
            ):
                self._status_var.set(self._format_status())

            if update.done:
                self._finished = True
                self._progress.stop()
                if self._should_confirm_close():
                    self._action_btn.configure(text="Close", state="normal")
                else:
                    self._dismiss()
        except self._tk.TclError:
            pass

    def _poll(self) -> None:
        try:
            while True:
                update = self._queue.get_nowait()
                self._apply_update(update)
        except queue.Empty:
            pass

        try:
            self.root.after(50, self._poll)
        except self._tk.TclError:
            pass

    def run(self) -> None:
        self.root.after(50, self._poll)
        self.root.mainloop()


class App:
    """CLI/GUI application runner with progress reporting, logging, and file helpers."""

    def __init__(
        self,
        name: str,
        *,
        argv: Sequence[str] | None = None,
        confirm_close: str = DEFAULT_CONFIRM_CLOSE,
        log_file: Path | None = None,
        required_tools: Collection[str] | None = None,
        cancel_event: threading.Event | None = None,
        console_stream: TextIO | None = None,
    ) -> None:
        self.name: str = name
        self.argv: list[str] | None = list(argv) if argv is not None else None
        self.task_name: str = "Working"
        self.total: int | None = None
        self.completed: int = 0
        self.confirm_close: str = (
            confirm_close
            if confirm_close in CONFIRM_CLOSE_CHOICES
            else DEFAULT_CONFIRM_CLOSE
        )
        self.log_file: Path | None = log_file
        self.required_tools: tuple[str, ...] = (
            tuple(required_tools) if required_tools else ()
        )
        self.cancel_event: threading.Event = cancel_event or threading.Event()
        self.args: argparse.Namespace | None = None

        self.parser: argparse.ArgumentParser = argparse.ArgumentParser(prog=name)
        mode_group = self.parser.add_mutually_exclusive_group()
        mode_group.add_argument(
            "-g",
            "--gui",
            action="store_true",
            help="Force a GUI progress window",
        )
        mode_group.add_argument(
            "-C",
            "--console",
            action="store_true",
            help="Force console output instead of a GUI window",
        )
        self.parser.add_argument(
            "--confirm-close",
            choices=CONFIRM_CLOSE_CHOICES,
            default=self.confirm_close,
            help=(
                "When to require clicking Close after GUI finishes: "
                "'never', 'always', or 'issues' (default: %(default)s)"
            ),
        )
        self.parser.add_argument(
            "--log-file",
            type=Path,
            default=self.log_file,
            help="Optional path to write a persistent log file",
        )
        self.parser.add_argument(
            "files",
            nargs="*",
            default=[],
            help="Input files or directories",
        )

        self.gui: bool = False
        self._console_stream: TextIO = (
            console_stream if console_stream is not None else sys.stderr
        )
        self._state_lock: threading.Lock = threading.Lock()
        self._io_lock: threading.Lock = threading.Lock()
        self._file_handle: TextIO | None = None
        self._dialog: _TkinterProgressDialog | None = None
        self._is_closed: bool = False

    @property
    def is_closed(self) -> bool:
        """True once the app has been closed."""
        return self._is_closed

    @property
    def console(self) -> bool:
        """True when running in console mode (GUI not active)."""
        return not self.gui

    @property
    def has_gui(self) -> bool:
        """True when the Tkinter dialog was successfully initialized."""
        return self._dialog is not None

    def run_cmd(self, cmd: list[str], quiet: bool = False) -> bool:
        """Execute a subprocess command and optionally report stderr on failure."""
        result = subprocess.run(
            cmd,
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        if result.returncode != 0 and not quiet and result.stderr.strip():
            self.error(result.stderr.strip())
        return result.returncode == 0

    def scan_for_files(
        self,
        raw_paths: Sequence[str | Path] | None = None,
        *,
        recursive: bool = False,
        allowed_extensions: Collection[str] | None = None,
        skip_dotfiles: bool = True,
        error_if_unsupported: bool = True,
    ) -> list[Path]:
        """Scan paths for files using `self` for logging/error reporting."""
        paths = (
            list(raw_paths)
            if raw_paths is not None
            else list(getattr(self.args, "files", ()))
        )
        return _scan_for_files(
            paths,
            self,
            recursive=recursive,
            allowed_extensions=allowed_extensions,
            skip_dotfiles=skip_dotfiles,
            error_if_unsupported=error_if_unsupported,
        )

    def _init_outputs(self) -> None:
        parsed = self.args
        if parsed is not None:
            confirm = getattr(parsed, "confirm_close", self.confirm_close)
            self.confirm_close = (
                confirm if confirm in CONFIRM_CLOSE_CHOICES else DEFAULT_CONFIRM_CLOSE
            )
            log_path = getattr(parsed, "log_file", self.log_file)
            self.log_file = Path(log_path) if log_path is not None else None
            if getattr(parsed, "gui", False):
                self.gui = True
            elif getattr(parsed, "console", False):
                self.gui = False
            else:
                self.gui = detect_gui_default()
        else:
            self.gui = detect_gui_default()

        if self.log_file is not None and self._file_handle is None:
            self.log_file.parent.mkdir(parents=True, exist_ok=True)
            self._file_handle = self.log_file.open("a", encoding="utf-8")

        if self.gui and self._dialog is None:
            try:
                self._dialog = _TkinterProgressDialog(
                    app_name=self.name,
                    task_name=self.task_name,
                    total=self.total,
                    completed=self.completed,
                    cancel_event=self.cancel_event,
                    confirm_close=self.confirm_close,
                )
            except Exception as exc:  # noqa: BLE001
                self.gui = False
                self.warn(
                    f"Unable to initialize Tkinter GUI ({exc}); falling back to CLI."
                )

    def _check_required_tools(self) -> bool:
        if not self.required_tools:
            return True
        missing = [tool for tool in self.required_tools if shutil.which(tool) is None]
        if not missing:
            return True
        for tool in missing:
            self.error(f"Missing required tool: {tool} (install via Homebrew)")
        self.finish("Missing required tools", cancelled=True)
        if self.has_gui:
            self.run_gui()
        return False

    def set_total(self, total: int | None, *, reset_completed: bool = False) -> None:
        """Update total items or switch between determinate (int > 0) and indeterminate (None)."""
        with self._state_lock:
            self.total = total if (total is not None and total > 0) else None
            if reset_completed:
                self.completed = 0
            elif self.total is not None and self.completed > self.total:
                self.total = self.completed
            cur_total = self.total
            cur_completed = self.completed

        if self._dialog is not None:
            self._dialog.enqueue(
                _UiUpdate(
                    total=cur_total,
                    completed=cur_completed,
                    reset_progress=reset_completed,
                )
            )

    def set_task_name(self, task_name: str, *, total: int | None = None) -> None:
        """Update task_name and optionally set a new total (or None for indeterminate)."""
        with self._state_lock:
            self.task_name = task_name
            if total is not None or self.total is None:
                self.total = total if (total is not None and total > 0) else None
                if self.total is None:
                    self.completed = 0
            cur_total = self.total
            cur_completed = self.completed

        if self._dialog is not None:
            self._dialog.enqueue(
                _UiUpdate(
                    message=task_name,
                    total=cur_total,
                    completed=cur_completed,
                    reset_progress=True,
                )
            )

    def _write_text(self, line: str, *, to_console: bool = True) -> None:
        with self._io_lock:
            if to_console and self.console:
                self._console_stream.write(f"{line}\n")
                self._console_stream.flush()
            if self._file_handle is not None:
                self._file_handle.write(f"{line}\n")
                self._file_handle.flush()

    def info(self, message: str) -> None:
        """Record an informational message across console, log file, and GUI."""
        self._write_text(message, to_console=True)
        if self._dialog is not None:
            self._dialog.enqueue(_UiUpdate(log_line=message, is_issue=False))

    def warn(self, message: str) -> None:
        """Record a warning across console, log file, and GUI."""
        formatted = f"⚠️ Warning: {message}"
        self._write_text(formatted, to_console=True)
        if self._dialog is not None:
            self._dialog.enqueue(_UiUpdate(log_line=formatted, is_issue=True))

    def error(self, message: str) -> None:
        """Record an error across console, log file, and GUI."""
        formatted = f"❌ Error: {message}"
        self._write_text(formatted, to_console=True)
        if self._dialog is not None:
            self._dialog.enqueue(_UiUpdate(log_line=formatted, is_issue=True))

    def created(self, name: str) -> None:
        """Shortcut to record a newly created output item across console, log file, and GUI."""
        line = f"Created: {name}"
        self._write_text(line, to_console=True)
        if self._dialog is not None:
            self._dialog.enqueue(_UiUpdate(log_line=line, is_issue=False))

    def mark_cancelling(self) -> None:
        """Notify GUI that cancellation has been requested."""
        if self._dialog is not None:
            self._dialog.mark_cancelling()

    def progress(self, message: str = "", completed: int | None = None) -> bool:
        """Report progress; returns False if cancellation has been requested."""
        if self.cancel_event.is_set():
            return False

        with self._state_lock:
            is_determinate = self.total is not None and self.total > 0
            if completed is not None:
                self.completed = max(completed, 0)
            elif is_determinate:
                self.completed += 1

            if (
                is_determinate
                and self.total is not None
                and self.completed > self.total
            ):
                self.total = self.completed

            cur_completed = self.completed
            cur_total = self.total
            display_msg = message if message else self.task_name

        if self.console and display_msg:
            if cur_total is not None and cur_total > 0:
                pct = min(int((cur_completed / cur_total) * 100), 100)
                width = len(str(cur_total))
                self._write_text(
                    f"({pct:>3}%) {cur_completed:>{width}}/{cur_total} ➡️ {display_msg}",
                    to_console=True,
                )
            else:
                self._write_text(display_msg, to_console=True)

        if self._dialog is not None:
            self._dialog.enqueue(
                _UiUpdate(
                    done=False,
                    completed=cur_completed,
                    total=cur_total,
                    message=display_msg,
                )
            )

        return True

    def finish(
        self,
        message: str = "Done",
        *,
        completed: int | None = None,
        cancelled: bool = False,
    ) -> None:
        """Mark processing finished; GUI stays open if confirm_close requires it."""
        with self._state_lock:
            if completed is not None:
                self.completed = max(completed, 0)
            elif not cancelled and self.total is not None and self.total > 0:
                self.completed = self.total

            cur_completed = self.completed
            cur_total = self.total

        final_message = "Cancelled" if (cancelled and message == "Done") else message

        if self.console and final_message:
            self._write_text(final_message, to_console=True)

        if self._dialog is not None:
            self._dialog.enqueue(
                _UiUpdate(
                    done=True,
                    completed=cur_completed,
                    total=cur_total,
                    message=final_message,
                )
            )

    def as_progress_callback(self) -> OnProgressCallback:
        """Return a callback compatible with (completed, total, message) callers."""

        def _cb(completed: int, total: int | None, message: str) -> bool:
            if total is not None and total != self.total:
                self.set_total(total)
            return self.progress(message, completed=completed)

        return _cb

    def run_gui(self) -> None:
        """Run the Tkinter event loop until the dialog is dismissed."""
        if self._dialog is not None:
            self._dialog.run()

    def run(
        self,
        worker: Callable[[App, SetupT | None], ResultT],
        setup: Callable[[App], SetupT] | None = None,
    ) -> ResultT | None:
        """Parse args, check tools, run optional setup, execute worker under SIGINT/GUI, and close."""
        self.args = self.parser.parse_args(self.argv)
        self._init_outputs()

        try:
            if not self._check_required_tools():
                return None

            if setup is not None:
                setup_data: SetupT = setup(self)
            else:
                setup_data = None  # type: ignore[assignment]

            with sigint_cancel_handler(self):
                if self.has_gui:
                    holder: list[ResultT] = []
                    errors: list[BaseException] = []

                    def _worker() -> None:
                        try:
                            holder.append(worker(self, setup_data))
                        except BaseException as exc:  # noqa: BLE001
                            errors.append(exc)

                    thread = threading.Thread(target=_worker, daemon=True)
                    thread.start()
                    self.run_gui()
                    thread.join()

                    if errors:
                        raise errors[0]
                    return holder[0] if holder else None

                return worker(self, setup_data)
        finally:
            self.close()

    def close(self) -> None:
        """Close any open file handles and mark the app as closed."""
        with self._io_lock:
            if self._file_handle is not None:
                self._file_handle.close()
                self._file_handle = None
        self._is_closed = True


@contextmanager
def sigint_cancel_handler(app: App) -> Generator[None, None, None]:
    """First Ctrl-C requests graceful stop after current file; second Ctrl-C force-quits."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def _on_sigint(signum: int, frame: object) -> None:
        del signum, frame
        if not app.cancel_event.is_set():
            app.cancel_event.set()
            app.warn(
                "Cancelling after current file (press Ctrl-C again to force quit)..."
            )
            app.mark_cancelling()
        else:
            print(f"\n{app.name}: Force quitting immediately.", file=sys.stderr)
            os._exit(130)

    prev_handler = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGINT, _on_sigint)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, prev_handler)
