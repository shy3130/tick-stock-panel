"""Select and sync the source checkout's backend from either dev launcher."""

import hashlib
import os
import subprocess
import sys
from pathlib import Path

PYTHON = Path("Scripts/python.exe" if os.name == "nt" else "bin/python")


def compatible(python: Path) -> bool:
    # Probe the binary, not pyvenv.cfg. Upgrades can leave broken links or a
    # free-threaded interpreter, which cannot load the standard abi3 wheel.
    check = (
        "import sys, sysconfig; "
        "sys.exit(not (sys.implementation.name == 'cpython' "
        "and (3, 11) <= sys.version_info[:2] < (3, 15) "
        "and not sysconfig.get_config_var('Py_GIL_DISABLED')))"
    )
    try:
        result = subprocess.run(
            [str(python.absolute()), "-I", "-S", "-c", check],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def select_environment() -> tuple[Path, Path]:
    available = None
    for folder in (Path(".venv"), Path(".uv/.venv")):
        if not folder.exists() and not folder.is_symlink():
            available = available or folder
            continue
        python = folder / PYTHON
        if (folder / "pyvenv.cfg").is_file() and compatible(python):
            return folder, python
        print(f"[dev] Keeping incompatible {folder} untouched.", file=sys.stderr)
    if available is None:
        raise RuntimeError("Check the interpreters in backend/.venv and backend/.uv/.venv.")
    return available, Path(sys.executable)


def prepare(extras: list[str]) -> Path:
    folder, python = select_environment()
    stamp = folder / ".tsp-deps-stamp"
    fingerprint = hashlib.sha256()
    for source in ("uv.lock", "pyproject.toml"):
        fingerprint.update(Path(source).read_bytes())
    fingerprint.update("\0".join(extras).encode())
    digest = fingerprint.hexdigest().encode("ascii")
    if not extras:
        try:
            if stamp.read_bytes() == digest:
                return folder
        except OSError:
            pass  # Missing or unreadable stamps always require a sync.

    # Pin both ends. A global UV_PROJECT_ENVIRONMENT or .python-version must
    # never make uv replace a different environment or change interpreters.
    print(f"[dev] Syncing Python dependencies in backend/{folder} ...", file=sys.stderr)
    command = ["uv", "sync", "--frozen", "--inexact", "--python", str(python.absolute())]
    for extra in extras:
        command.extend(["--extra", extra])
    env = {**os.environ, "UV_PROJECT_ENVIRONMENT": str(folder.absolute())}
    env.pop("VIRTUAL_ENV", None)
    subprocess.run(command, env=env, stdout=sys.stderr, check=True)
    if not (folder / PYTHON).is_file():
        raise RuntimeError(f"Missing Python interpreter in {folder} after uv sync")
    try:
        stamp.write_bytes(digest)
    except OSError as exc:
        print(f"[dev] Could not save {stamp}: {exc}", file=sys.stderr)
    return folder


if __name__ == "__main__":
    os.chdir(Path(__file__).resolve().parents[1] / "backend")
    try:
        # Stdout is reserved for the relative directory consumed by both shells.
        print(prepare(sys.argv[1:]).as_posix())
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        sys.exit(f"[dev] Backend setup failed: {exc}")
