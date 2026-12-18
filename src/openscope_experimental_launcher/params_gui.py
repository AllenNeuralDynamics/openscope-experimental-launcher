"""Desktop parameter-pack selector for starting one or more launchers."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any, Iterable


REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_LAUNCHER_SCRIPT = REPO_ROOT / "run_launcher.py"
DEFAULT_SUBJECT_ID = "test_subject"
DEFAULT_USER_ID = "test_user"
START_DISABLED_COLOR = "#9ba6a0"
START_READY_COLOR = "#16834b"
START_ACTIVE_COLOR = "#116b3d"
STARTED_COLOR = "#315f49"
CONSOLE_TITLE_ENV = "OPENSCOPE_LAUNCHER_CONSOLE_TITLE"
LAUNCH_CONFIRMATION_DELAY_MS = 1000


def _console_python_executable() -> Path:
    """Return a console interpreter even when the GUI uses pythonw.exe."""
    executable = Path(sys.executable).resolve()
    if os.name == "nt" and executable.name.casefold() == "pythonw.exe":
        console_executable = executable.with_name("python.exe")
        if console_executable.exists():
            return console_executable
    return executable


class ParamPackError(ValueError):
    """Raised when a selected file is not a usable parameter pack."""


def _launcher_identity(payload: dict[str, Any]) -> str | None:
    """Return the pack's identity: participant_id, falling back to launcher."""
    for key in ("participant_id", "launcher"):
        identity = str(payload.get(key) or "").strip()
        if identity:
            return identity
    return None


def _pack_display_label(param_path: Path, payload: dict[str, Any] | None) -> str:
    """Return ``stem (identity)`` for a pack, or just the stem."""
    identity = _launcher_identity(payload) if payload else None
    return f"{param_path.stem} ({identity})" if identity else param_path.stem


def load_param_pack(path: Path | str) -> dict[str, Any]:
    """Load a JSON parameter pack and require a top-level object."""
    param_path = Path(path)
    try:
        with param_path.open(encoding="utf-8") as stream:
            payload = json.load(stream)
    except (OSError, json.JSONDecodeError) as exc:
        raise ParamPackError(
            f"Unable to load {param_path.name}: {exc}"
        ) from exc
    if not isinstance(payload, dict):
        raise ParamPackError("A parameter pack must contain a JSON object")
    if not str(payload.get("launcher") or "").strip():
        raise ParamPackError(
            "The selected parameter pack has no 'launcher' value"
        )
    return payload


def start_launcher_processes(
    param_files: Iterable[Path | str],
    launcher_script: Path | str = DEFAULT_LAUNCHER_SCRIPT,
    *,
    subject_id: str | None = None,
    user_id: str | None = None,
) -> list[subprocess.Popen]:
    """Start all selected launchers concurrently in independent consoles."""
    script_path = Path(launcher_script).resolve()
    creation_flags = (
        getattr(subprocess, "CREATE_NEW_CONSOLE", 0) if os.name == "nt" else 0
    )
    processes = []
    for param_file in param_files:
        param_path = Path(param_file).resolve()
        command = [
            str(_console_python_executable()),
            str(script_path),
            str(param_path),
        ]
        if subject_id:
            command.extend(("--subject_id", subject_id))
        if user_id:
            command.extend(("--user_id", user_id))
        if os.name == "nt":
            # Pass arguments individually so Popen quotes them exactly
            # once; pre-joining with list2cmdline double-escapes values
            # containing spaces (e.g. user names).
            command = [
                os.environ.get("COMSPEC", "cmd.exe"),
                "/d",
                "/k",
                *command,
            ]
        child_environment = os.environ.copy()
        try:
            payload = load_param_pack(param_path)
        except ParamPackError:
            payload = None
        child_environment[CONSOLE_TITLE_ENV] = (
            "OpenScope Experiment Launcher: "
            f"{_pack_display_label(param_path, payload)}"
        )
        process = subprocess.Popen(
            command,
            cwd=str(script_path.parent),
            creationflags=creation_flags,
            env=child_environment,
        )
        processes.append(process)
    return processes


def prompt_for_identity(
    root: tk.Tk,
    subject_id: str | None = None,
    user_id: str | None = None,
) -> tuple[str, str] | None:
    """Prompt once for session identity, returning ``None`` on cancel."""
    dialog = tk.Toplevel(root)
    dialog.title("Session Identity")
    dialog.transient(root)
    dialog.resizable(False, False)

    subject_var = tk.StringVar(value=subject_id or DEFAULT_SUBJECT_ID)
    user_var = tk.StringVar(value=user_id or DEFAULT_USER_ID)
    result: list[tuple[str, str]] = []

    body = ttk.Frame(dialog, padding=22)
    body.grid(row=0, column=0, sticky="nsew")
    body.columnconfigure(1, weight=1)
    ttk.Label(
        body,
        text="Session Identity",
        font=("Segoe UI Semibold", 16),
    ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 6))
    ttk.Label(
        body,
        text="These values will be passed to every launcher instance.",
        foreground="#526159",
    ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(0, 18))
    ttk.Label(body, text="Mouse ID").grid(
        row=2, column=0, sticky="w", padx=(0, 14), pady=6
    )
    subject_entry = ttk.Entry(body, textvariable=subject_var, width=34)
    subject_entry.grid(row=2, column=1, sticky="ew", pady=6)
    ttk.Label(body, text="Operator ID").grid(
        row=3, column=0, sticky="w", padx=(0, 14), pady=6
    )
    ttk.Entry(body, textvariable=user_var, width=34).grid(
        row=3, column=1, sticky="ew", pady=6
    )

    buttons = ttk.Frame(body)
    buttons.grid(row=4, column=0, columnspan=2, sticky="e", pady=(18, 0))

    def accept() -> None:
        result.append((subject_var.get().strip(), user_var.get().strip()))
        dialog.destroy()

    ttk.Button(buttons, text="Cancel", command=dialog.destroy).grid(
        row=0, column=0, padx=(0, 8)
    )
    ttk.Button(buttons, text="OK", command=accept).grid(row=0, column=1)
    dialog.bind("<Return>", lambda _event: accept())
    dialog.bind("<Escape>", lambda _event: dialog.destroy())
    dialog.protocol("WM_DELETE_WINDOW", dialog.destroy)
    dialog.update_idletasks()
    dialog.geometry(f"+{root.winfo_rootx() + 80}+{root.winfo_rooty() + 80}")
    dialog.wait_visibility()
    dialog.lift()
    subject_entry.focus_set()
    dialog.grab_set()
    root.wait_window(dialog)
    return result[0] if result else None


class ParamsGuiApp:
    """Tkinter application for selecting and starting parameter packs."""

    def __init__(
        self,
        root: tk.Tk,
        param_pack_folder: Path | str | None = None,
        *,
        subject_id: str | None = None,
        user_id: str | None = None,
    ) -> None:
        self.root = root
        self.initial_folder = Path(param_pack_folder or REPO_ROOT).resolve()
        self.param_files: list[Path] = []
        self.processes: list[subprocess.Popen] = []
        self.subject_id = subject_id
        self.user_id = user_id
        self._opened_param_files: set[Path] = set()
        self._pending_processes: dict[Path, subprocess.Popen] = {}
        self._tab_paths: dict[ttk.Frame, Path] = {}
        self._last_pack_tab: str | None = None
        self._next_instance_number = 1

        self.root.title("OpenScope Launcher")
        self.root.geometry("1080x760")
        self.root.minsize(820, 580)
        self.root.configure(background="#f3f5f4")

        self._configure_styles()
        self._build_layout()
        self._update_state()

    def _configure_styles(self) -> None:
        style = ttk.Style(self.root)
        style.configure("App.TFrame", background="#f3f5f4")
        style.configure(
            "Title.TLabel",
            background="#f3f5f4",
            foreground="#17221c",
            font=("Segoe UI Semibold", 20),
        )
        style.configure(
            "Subtitle.TLabel",
            background="#f3f5f4",
            foreground="#526159",
            font=("Segoe UI", 10),
        )
        style.configure("Action.TButton", font=("Segoe UI Semibold", 10))
        style.configure("PackTitle.TLabel", font=("Segoe UI Semibold", 15))
        style.configure("PackMeta.TLabel", foreground="#526159")
        style.configure(
            "Launcher.TNotebook",
            background="#f3f5f4",
            tabmargins=(0, 8, 0, 0),
        )
        style.configure(
            "Launcher.TNotebook.Tab",
            font=("Segoe UI Semibold", 11),
            padding=(24, 12),
        )
        style.map(
            "Launcher.TNotebook.Tab",
            background=[("selected", "#dcefe4")],
            foreground=[("selected", "#0f5d36")],
        )

    def _build_layout(self) -> None:
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(1, weight=1)

        header = ttk.Frame(
            self.root, style="App.TFrame", padding=(24, 20, 24, 12)
        )
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(0, weight=1)
        ttk.Label(
            header, text="OpenScope Launcher", style="Title.TLabel"
        ).grid(row=0, column=0, sticky="w")
        ttk.Label(
            header,
            text="Choose parameter packs, inspect their settings, and start them together.",
            style="Subtitle.TLabel",
        ).grid(row=1, column=0, sticky="w", pady=(3, 0))

        content = ttk.Frame(
            self.root, style="App.TFrame", padding=(24, 0, 24, 16)
        )
        content.grid(row=1, column=0, sticky="nsew")
        content.columnconfigure(0, weight=1)
        content.rowconfigure(0, weight=1)

        self.notebook = ttk.Notebook(
            content,
            style="Launcher.TNotebook",
        )
        self.notebook.grid(row=0, column=0, sticky="nsew")
        self.new_launcher_tab = ttk.Frame(self.notebook)
        self.notebook.add(self.new_launcher_tab, text="+ New Launcher")
        self.notebook.bind(
            "<<NotebookTabChanged>>",
            self._on_notebook_tab_changed,
        )

        self.empty_state = ttk.Frame(content, padding=48)
        self.empty_state.grid(row=0, column=0, sticky="nsew")
        self.empty_state.columnconfigure(0, weight=1)
        self.empty_state.rowconfigure(0, weight=1)
        empty_content = ttk.Frame(self.empty_state)
        empty_content.grid(row=0, column=0)
        ttk.Label(
            empty_content,
            text="No parameter packs selected",
            font=("Segoe UI Semibold", 16),
        ).grid(row=0, column=0, pady=(0, 8))
        ttk.Label(
            empty_content,
            text="Select a JSON parameter pack to configure the first launcher.",
            foreground="#526159",
        ).grid(row=1, column=0, pady=(0, 18))
        ttk.Button(
            empty_content,
            text="Select Param Pack",
            style="Action.TButton",
            command=self._select_param_pack,
        ).grid(row=2, column=0)

        footer = ttk.Frame(
            self.root, style="App.TFrame", padding=(24, 12, 24, 22)
        )
        footer.grid(row=2, column=0, sticky="ew")
        footer.columnconfigure(0, weight=1)
        self.status_label = ttk.Label(footer, style="Subtitle.TLabel")
        self.status_label.grid(row=0, column=0, sticky="w")
        self.start_button = tk.Button(
            footer,
            text="Start Launcher(s)",
            command=self._start_launchers,
            background=START_DISABLED_COLOR,
            activebackground=START_DISABLED_COLOR,
            foreground="white",
            activeforeground="white",
            disabledforeground="#d8e5dd",
            font=("Segoe UI Semibold", 14),
            relief="flat",
            padx=34,
            pady=13,
            cursor="arrow",
        )
        self.start_button.grid(row=0, column=1, sticky="e")

    def _select_param_pack(self) -> None:
        selected = filedialog.askopenfilename(
            parent=self.root,
            title="Select Parameter Pack",
            initialdir=str(self.initial_folder),
            filetypes=(
                ("JSON parameter packs", "*.json"),
                ("All files", "*.*"),
            ),
        )
        if not selected:
            return
        path = Path(selected).resolve()
        try:
            payload = load_param_pack(path)
        except ParamPackError as exc:
            messagebox.showerror(
                "Invalid Parameter Pack", str(exc), parent=self.root
            )
            return

        if path in self.param_files:
            tab = next(
                tab
                for tab, tab_path in self._tab_paths.items()
                if tab_path == path
            )
            self.notebook.select(tab)
            return

        self.param_files.append(path)
        instance_number = self._next_instance_number
        self._next_instance_number += 1
        self._add_param_tab(path, payload, instance_number)
        self._update_state()

    def _add_param_tab(
        self,
        path: Path,
        payload: dict[str, Any],
        instance_number: int,
    ) -> None:
        tab = ttk.Frame(self.notebook, padding=18)
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(2, weight=1)
        self._tab_paths[tab] = path
        pack_label = _pack_display_label(path, payload)

        heading = ttk.Frame(tab)
        heading.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        heading.columnconfigure(0, weight=1)
        ttk.Label(
            heading,
            text=pack_label,
            style="PackTitle.TLabel",
        ).grid(row=0, column=0, sticky="w")
        ttk.Button(
            heading,
            text="Remove",
            command=lambda current_tab=tab: self._remove_tab(current_tab),
        ).grid(row=0, column=1, sticky="e")
        ttk.Label(
            tab,
            text=f"Launcher instance {instance_number}  |  {payload.get('launcher')} launcher  |  {path}",
            style="PackMeta.TLabel",
        ).grid(row=1, column=0, sticky="w", pady=(0, 12))

        tree_frame = ttk.Frame(tab)
        tree_frame.grid(row=2, column=0, sticky="nsew")
        tree_frame.columnconfigure(0, weight=1)
        tree_frame.rowconfigure(0, weight=1)
        tree = ttk.Treeview(
            tree_frame,
            columns=("value",),
            show="tree headings",
            selectmode="browse",
        )
        tree.heading("#0", text="Parameter")
        tree.heading("value", text="Value")
        tree.column("#0", width=360, minwidth=180)
        tree.column("value", width=560, minwidth=240)
        vertical = ttk.Scrollbar(
            tree_frame, orient="vertical", command=tree.yview
        )
        horizontal = ttk.Scrollbar(
            tree_frame, orient="horizontal", command=tree.xview
        )
        tree.configure(
            yscrollcommand=vertical.set, xscrollcommand=horizontal.set
        )
        tree.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")

        self._populate_tree(tree, "", payload)
        new_tab_index = len(self.notebook.tabs()) - 1
        self.notebook.insert(
            new_tab_index,
            tab,
            text=pack_label,
        )
        self.notebook.select(tab)

    def _on_notebook_tab_changed(self, _event: tk.Event) -> None:
        selected = self.notebook.select()
        if not selected:
            return
        if selected != str(self.new_launcher_tab):
            self._last_pack_tab = selected
            return

        if not self.param_files:
            return
        if self._last_pack_tab in self.notebook.tabs():
            self.notebook.select(self._last_pack_tab)
        self.root.after_idle(self._select_param_pack)

    def _prompt_for_identity(self) -> None:
        if self.subject_id and self.user_id:
            return
        self.root.deiconify()
        self.root.update_idletasks()
        self.root.lift()
        identity = prompt_for_identity(
            self.root,
            subject_id=self.subject_id,
            user_id=self.user_id,
        )
        if identity is not None:
            self.subject_id, self.user_id = identity

    def _populate_tree(
        self,
        tree: ttk.Treeview,
        parent: str,
        value: Any,
    ) -> None:
        items = value.items() if isinstance(value, dict) else enumerate(value)
        for key, item in items:
            label = str(key)
            if isinstance(item, (dict, list)):
                node = tree.insert(
                    parent, "end", text=label, values=("",), open=False
                )
                self._populate_tree(tree, node, item)
            else:
                display = json.dumps(item) if item is not None else "null"
                tree.insert(parent, "end", text=label, values=(display,))

    def _remove_tab(self, tab: ttk.Frame) -> None:
        path = self._tab_paths.pop(tab)
        self.param_files.remove(path)
        self._opened_param_files.discard(path)
        self._pending_processes.pop(path, None)
        self.notebook.forget(tab)
        tab.destroy()
        remaining_tabs = [str(candidate) for candidate in self._tab_paths]
        if remaining_tabs:
            self._last_pack_tab = remaining_tabs[0]
            self.notebook.select(self._last_pack_tab)
        else:
            self._last_pack_tab = None
        self._update_state()

    def _start_launchers(self) -> None:
        unopened = [
            path
            for path in self.param_files
            if path not in self._opened_param_files
        ]
        if not unopened:
            return
        failed: list[Path] = []
        for path in unopened:
            try:
                process = start_launcher_processes(
                    [path],
                    subject_id=self.subject_id,
                    user_id=self.user_id,
                )[0]
            except OSError:
                failed.append(path)
                continue
            self.processes.append(process)
            self._pending_processes[path] = process

        self._set_start_button_state("confirming")
        self.status_label.configure(
            text="Confirming launcher windows opened..."
        )
        self.root.after(
            LAUNCH_CONFIRMATION_DELAY_MS,
            lambda: self._confirm_launchers_started(unopened, failed),
        )

    def _confirm_launchers_started(
        self,
        attempted: list[Path],
        failed: list[Path],
    ) -> None:
        failed_set = set(failed)
        for path in attempted:
            process = self._pending_processes.pop(path, None)
            if process is None:
                continue
            if process.poll() is None:
                self._opened_param_files.add(path)
            else:
                failed_set.add(path)

        opened = [
            path
            for path in self.param_files
            if path in self._opened_param_files
        ]
        failed = [path for path in attempted if path in failed_set]
        status_lines = []
        if opened:
            status_lines.append(
                f"Started {len(opened)} launcher"
                f"{'s' if len(opened) != 1 else ''}: "
                + ", ".join(path.stem for path in opened)
            )
        if failed:
            status_lines.append(
                f"Failed to start {len(failed)} launcher"
                f"{'s' if len(failed) != 1 else ''}: "
                + ", ".join(path.stem for path in failed)
            )
        self.status_label.configure(text="\n".join(status_lines))

        if len(self._opened_param_files) == len(self.param_files):
            self.root.destroy()
        else:
            self._set_start_button_state("retry")

    def _set_start_button_state(self, state: str, count: int = 0) -> None:
        if state in {"ready", "retry"}:
            self.start_button.configure(
                text=(
                    "Retry Unopened Launcher(s)"
                    if state == "retry"
                    else "Start Launcher(s)"
                ),
                state="normal",
                background=START_READY_COLOR,
                activebackground=START_ACTIVE_COLOR,
                cursor="hand2",
            )
        elif state == "confirming":
            self.start_button.configure(
                text="Confirming Launcher(s)...",
                state="disabled",
                background=START_ACTIVE_COLOR,
                activebackground=START_ACTIVE_COLOR,
                cursor="arrow",
            )
        elif state == "started":
            label = "Launcher Started" if count == 1 else "Launchers Started"
            self.start_button.configure(
                text=label,
                state="disabled",
                background=STARTED_COLOR,
                activebackground=STARTED_COLOR,
                cursor="arrow",
            )
        else:
            self.start_button.configure(
                text="Select Launcher(s)",
                state="disabled",
                background=START_DISABLED_COLOR,
                activebackground=START_DISABLED_COLOR,
                cursor="arrow",
            )

    def _update_state(self) -> None:
        count = len(self.param_files)
        if count:
            self.notebook.tkraise()
            if len(self._opened_param_files) == count:
                self._set_start_button_state("started", count)
            else:
                self.status_label.configure(
                    text=f"{count} launcher{'s' if count != 1 else ''} ready"
                )
                self._set_start_button_state("ready", count)
        else:
            self.empty_state.tkraise()
            self.status_label.configure(
                text="Select at least one parameter pack"
            )
            self._set_start_button_state("disabled")


def run_params_gui(
    param_pack_folder: Path | str | None = None,
    *,
    subject_id: str | None = None,
    user_id: str | None = None,
) -> int:
    """Open the parameter-pack GUI and block until its window closes."""
    root = tk.Tk()
    app = ParamsGuiApp(
        root,
        param_pack_folder,
        subject_id=subject_id,
        user_id=user_id,
    )
    root.after_idle(app._prompt_for_identity)
    root.mainloop()
    return 0
