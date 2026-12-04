import argparse
import json
import os
import sys

# Ensure we can import the package from this repo checkout (./src layout)
REPO_ROOT = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.join(REPO_ROOT, "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

# Map launcher names to their import paths and run functions
LAUNCHER_MAP = {
    "base": (
        "openscope_experimental_launcher.launchers.base_launcher",
        "run_from_params",
    ),
    "bonsai": (
        "openscope_experimental_launcher.launchers.bonsai_launcher",
        "run_from_params",
    ),
    "matlab": (
        "openscope_experimental_launcher.launchers.matlab_launcher",
        "run_from_params",
    ),
    "python": (
        "openscope_experimental_launcher.launchers.python_launcher",
        "run_from_params",
    ),
}
CONSOLE_TITLE_ENV = "OPENSCOPE_LAUNCHER_CONSOLE_TITLE"


def _set_console_title_from_environment():
    title = os.environ.get(CONSOLE_TITLE_ENV)
    if os.name != "nt" or not title:
        return
    import ctypes

    ctypes.windll.kernel32.SetConsoleTitleW(title)


def _parse_bool(value):
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise argparse.ArgumentTypeError("expected true or false")


def _run_params_gui(param_pack_folder=None, subject_id=None, user_id=None):
    from openscope_experimental_launcher.params_gui import run_params_gui

    return run_params_gui(
        param_pack_folder,
        subject_id=subject_id,
        user_id=user_id,
    )


def main():
    _set_console_title_from_environment()
    parser = argparse.ArgumentParser(description="Unified OpenScope Launcher")
    parser.add_argument(
        "param_file", nargs="?", help="Path to parameter JSON file"
    )
    parser.add_argument(
        "--param_file",
        dest="named_param_file",
        help="Path to parameter JSON file",
    )
    parser.add_argument(
        "--params_gui",
        "--params-gui",
        nargs="?",
        const=True,
        default=False,
        type=_parse_bool,
        help="Open the parameter-pack launcher GUI (default: false)",
    )
    parser.add_argument(
        "--param_pack_folder",
        "--param-pack-folder",
        help="Initial folder for the parameter-pack file picker",
    )
    parser.add_argument(
        "--subject_id",
        "--subject-id",
        "--mouse_id",
        "--mouse-id",
        dest="subject_id",
        help="Mouse/subject ID override",
    )
    parser.add_argument(
        "--user_id",
        "--user-id",
        "--operator_id",
        "--operator-id",
        dest="user_id",
        help="Operator/user ID override",
    )
    args = parser.parse_args()

    if args.param_file and args.named_param_file:
        parser.error(
            "parameter file must be supplied either positionally or with "
            "--param_file, not both"
        )
    param_file = args.named_param_file or args.param_file

    if args.params_gui:
        if param_file:
            parser.error(
                "parameter files are selected inside --params_gui mode"
            )
        if args.param_pack_folder and not os.path.isdir(
            args.param_pack_folder
        ):
            parser.error("--param_pack_folder must be an existing directory")
        return _run_params_gui(
            args.param_pack_folder,
            subject_id=args.subject_id,
            user_id=args.user_id,
        )

    if args.param_pack_folder:
        parser.error("--param_pack_folder requires --params_gui")
    if not param_file:
        parser.error("parameter file is required")

    # Load params
    with open(param_file, "r") as f:
        params = json.load(f)

    log_level = params.get("log_level")

    # Determine launcher
    launcher_name = params.get("launcher")
    if not launcher_name:
        print("ERROR: 'launcher' key must be specified in the parameter file.")
        sys.exit(1)
    if launcher_name not in LAUNCHER_MAP:
        print(
            f"ERROR: Unknown launcher '{launcher_name}'. Valid options: {list(LAUNCHER_MAP.keys())}"
        )
        sys.exit(1)

    module_path, func_name = LAUNCHER_MAP[launcher_name]
    # Dynamic import
    import importlib

    launcher_module = importlib.import_module(module_path)
    run_func = getattr(launcher_module, func_name)

    # Call the launcher
    overrides = {
        key: value
        for key, value in {
            "subject_id": args.subject_id,
            "user_id": args.user_id,
        }.items()
        if value is not None
    }
    success = run_func(
        param_file,
        log_level=log_level,
        overrides=overrides or None,
    )
    return 0 if success else 1


if __name__ == "__main__":
    raise SystemExit(main())
