# openscope-experimental-launcher

[![License](https://img.shields.io/badge/license-MIT-brightgreen)](LICENSE)
![Python](https://img.shields.io/badge/python->=3.10-blue?logo=python)
![Platform](https://img.shields.io/badge/platform-Windows-blue?logo=windows)
[![Documentation](https://img.shields.io/badge/docs-latest-blue)](https://allenneuraldynamics.github.io/openscope-experimental-launcher/)

Windows-first orchestration for OpenScope experiments.

The launcher merges rig configuration with a JSON parameter file, prompts for missing values, executes an acquisition subprocess (Bonsai/MATLAB/Python), and writes `launcher_metadata/processed_parameters.json` plus end/debug state artifacts for downstream tooling.

## Install

Reproducible install (recommended — uses the committed `uv.lock` so every
machine gets identical dependency versions):

```bash
uv sync                      # launcher, including the SLAP2 metadata editor and uploader
uv sync --extra slap2        # supported compatibility command for existing SLAP2 rigs
uv sync --extra dev          # development: adds test/lint tooling
```

Plain pip continues to work (unlocked — versions resolve fresh):

```bash
pip install -e .             # includes the SLAP2 metadata editor and uploader
pip install -e ".[slap2]"    # supported compatibility command for existing SLAP2 rigs
```

To update the pinned `slap2_onprem_handling` commit after it changes upstream:

```bash
uv lock --upgrade-package slap2_onprem_handling
```

Requirements: Python 3.10+, Windows 10 or 11,
rig configuration TOML, and a parameter JSON file.

## Run a Session

1. Start from a template in `params/` (for example `params/example_minimalist_params.json`).
2. Ensure your parameter file sets a `launcher` (one of: `base`, `bonsai`, `matlab`, `python`).
3. Launch:

   ```bash
   python run_launcher.py --param_file params/example_minimalist_params.json
   ```

   The parameter file can also be supplied positionally:

   ```bash
   python run_launcher.py params/example_minimalist_params.json
   ```

The launcher creates a session folder under `output_root_folder` and writes metadata into `launcher_metadata/`.

## Pipeline step failures

By default, failed pre/post-acquisition pipeline steps are logged and the launcher continues.

You can override failure behavior per step by adding `on_failure` to a pipeline entry (default: `continue`):

```json
{
   "module_type": "launcher_module",
   "module_path": "disk_space_check",
   "on_failure": "abort",
   "module_parameters": {"required_free_gb": 1000}
}
```

Supported values: `continue`, `abort`, `prompt`.

## Documentation

Keep this README high level; the full guides live at:

- https://allenneuraldynamics.github.io/openscope-experimental-launcher/

## License

MIT – see [LICENSE](LICENSE).

