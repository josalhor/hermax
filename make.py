#!/usr/bin/env python3
from __future__ import annotations

import argparse
import io
import os
import re
import shutil
import subprocess
import sys
import tokenize
import uuid
from pathlib import Path


ROOT = Path(__file__).resolve().parent
WHEELHOUSE = ROOT / "wheelhouse"
DEFAULT_CPLEX_STUDIO = "/opt/ibm/ILOG/CPLEX_Studio2212"


def _run(cmd: list[str], *, cwd: Path = ROOT, env: dict[str, str] | None = None) -> int:
    print("+", " ".join(cmd))
    proc = subprocess.run(cmd, cwd=str(cwd), env=env)
    return int(proc.returncode)


def _require_cplex_env(env: dict[str, str]) -> tuple[str, str, str]:
    cplex_studio = (env.get("CPLEX_STUDIO") or DEFAULT_CPLEX_STUDIO).strip()
    cplex_inc_dir = (env.get("CPLEX_INC_DIR") or f"{cplex_studio}/cplex/include").strip()
    cplex_lib_dir = (
        env.get("CPLEX_LIB_DIR") or f"{cplex_studio}/cplex/lib/x86-64_linux/static_pic"
    ).strip()

    cplex_h = Path(cplex_inc_dir) / "ilcplex" / "cplex.h"
    if not cplex_h.is_file():
        raise FileNotFoundError(f"Missing CPLEX header: {cplex_h}")

    lib_dir = Path(cplex_lib_dir)
    libs = list(lib_dir.glob("libcplex*")) if lib_dir.is_dir() else []
    if not libs:
        raise FileNotFoundError(f"Missing CPLEX library under: {cplex_lib_dir}")

    return cplex_studio, cplex_inc_dir, cplex_lib_dir


def _cibw_cplex_env(
    *,
    current_python_only: bool,
    extra: list[str],
) -> tuple[dict[str, str], list[str]]:
    env = os.environ.copy()
    env.setdefault("HERMAX_NATIVE_BUILD_SESSION", uuid.uuid4().hex)
    cplex_studio, cplex_inc_dir, cplex_lib_dir = _require_cplex_env(env)

    env["CIBW_CONTAINER_ENGINE"] = f"podman; create_args: --volume {cplex_studio}:{cplex_studio}:ro"
    env["CIBW_ENVIRONMENT_LINUX"] = (
        f"CPLEX_INC_DIR={cplex_inc_dir} "
        f"CPLEX_LIB_DIR={cplex_lib_dir} "
        "HERMAX_ENABLE_MAXHS=on "
        "HERMAX_ENABLE_IMAXHS=on "
        "SKIP_MAXHS=0 "
        "SKIP_IMAXHS=0 "
        f"HERMAX_CIBW_TEST_PROFILE={env.get('HERMAX_CIBW_TEST_PROFILE', 'full')} "
        f"HERMAX_CIBW_ALLOW_TEST_FAILURE={env.get('HERMAX_CIBW_ALLOW_TEST_FAILURE', '1')} "
        f"HERMAX_CIBW_COMPLIANCE_TIMEOUT={env.get('HERMAX_CIBW_COMPLIANCE_TIMEOUT', '180')}"
    )
    if current_python_only:
        py_tag = f"cp{sys.version_info.major}{sys.version_info.minor}-manylinux_x86_64"
        env["CIBW_BUILD"] = py_tag

    cmd = [
        sys.executable,
        "-m",
        "cibuildwheel",
        "--output-dir",
        str(WHEELHOUSE),
    ]
    cmd.extend(extra)
    return env, cmd


def _remove_path(path: Path) -> None:
    if not path.exists() and not path.is_symlink():
        return
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()
    print(f"removed {path.relative_to(ROOT)}")


def _forward_wheel_build_env(env: dict[str, str]) -> None:
    """Pass host build switches explicitly into Linux wheel containers."""
    env.setdefault("HERMAX_NATIVE_BUILD_SESSION", uuid.uuid4().hex)

    # Linux wheels run in a container, so explicitly whitelist host variables.
    # Do not override CIBW_ENVIRONMENT_LINUX: doing so replaces the toolchain
    # settings declared in pyproject.toml. macOS and Windows builds run on the
    # host and inherit these values normally.
    key = "CIBW_ENVIRONMENT_PASS_LINUX"
    names = env.get(key, "").split()
    for name in (
        "HERMAX_REUSE_NATIVE_CORES",
        "HERMAX_SOLVER_INCLUDE",
        "HERMAX_NATIVE_BUILD_SESSION",
        "GITHUB_RUN_ID",
        "GITHUB_RUN_ATTEMPT",
        "GITHUB_JOB",
    ):
        if name == "HERMAX_SOLVER_INCLUDE" and not env.get(name, "").strip():
            continue
        if name not in names:
            names.append(name)
    env[key] = " ".join(names)


def _iter_build_artifacts() -> list[Path]:
    targets: list[Path] = [
        ROOT / "build",
        ROOT / "dist",
        ROOT / "wheelhouse",
        ROOT / "hermax.egg-info",
        ROOT / ".pytest_cache",
        ROOT / "__pycache__",
    ]

    for pattern in ("*.so", "*.pyd", "*.dylib"):
        targets.extend(ROOT.glob(pattern))
        targets.extend((ROOT / "hermax").rglob(pattern))

    targets.extend(ROOT.rglob("__pycache__"))

    seen: set[Path] = set()
    unique_targets: list[Path] = []
    for path in targets:
        try:
            rel = path.relative_to(ROOT)
        except ValueError:
            continue
        if ".git" in rel.parts or "venv" in rel.parts or ".venv" in rel.parts:
            continue
        if path in seen:
            continue
        seen.add(path)
        unique_targets.append(path)
    return unique_targets


def cmd_clean(_args: argparse.Namespace) -> int:
    for path in _iter_build_artifacts():
        _remove_path(path)
    return 0


def cmd_current_wheel(args: argparse.Namespace) -> int:
    py_tag = f"cp{sys.version_info.major}{sys.version_info.minor}-*"
    return _build_wheels(args.extra, py_tag=py_tag)


def _python_version_tag(value: str) -> str:
    if re.fullmatch(r"3\.(0|[1-9][0-9]*)", value) is None:
        raise argparse.ArgumentTypeError("Expected a Python version such as 3.15.")
    return f"cp{value.replace('.', '')}-*"


def cmd_wheel_version(args: argparse.Namespace) -> int:
    return _build_wheels(args.extra, py_tag=args.version)


def cmd_wheels(args: argparse.Namespace) -> int:
    return _build_wheels(args.extra)


def _build_wheels(extra: list[str], *, py_tag: str | None = None) -> int:
    WHEELHOUSE.mkdir(exist_ok=True)
    env = os.environ.copy()
    env.setdefault("HERMAX_NATIVE_BUILD_SESSION", uuid.uuid4().hex)
    if py_tag is not None:
        env["CIBW_BUILD"] = py_tag
    # cibuildwheel does not automatically inherit arbitrary host variables.
    _forward_wheel_build_env(env)
    cmd = [
        sys.executable,
        "-m",
        "cibuildwheel",
        "--output-dir",
        str(WHEELHOUSE),
    ]
    cmd.extend(extra)
    return _run(cmd, env=env)


def cmd_cibw_full_cplex(args: argparse.Namespace) -> int:
    WHEELHOUSE.mkdir(exist_ok=True)
    env, cmd = _cibw_cplex_env(current_python_only=False, extra=args.extra)
    _forward_wheel_build_env(env)
    return _run(cmd, env=env)


def cmd_cibw_full_cplex_current(args: argparse.Namespace) -> int:
    WHEELHOUSE.mkdir(exist_ok=True)
    env, cmd = _cibw_cplex_env(current_python_only=True, extra=args.extra)
    _forward_wheel_build_env(env)
    return _run(cmd, env=env)


def cmd_tests(args: argparse.Namespace) -> int:
    cmd = [
        sys.executable,
        "tests/run_compliance_matrix.py",
        "--timeout",
        str(args.timeout),
    ]
    cmd.extend(args.extra)
    return _run(cmd)


def cmd_format(args: argparse.Namespace) -> int:
    """Format owned Python and native sources, never vendored or generated code."""
    uv = shutil.which("uv")
    if uv is None:
        print("Formatting requires uv (for pinned, isolated formatter tools).", file=sys.stderr)
        return 2

    def git_paths(*command: str) -> set[str]:
        output = subprocess.check_output(["git", *command, "-z"], cwd=ROOT)
        return {os.fsdecode(path) for path in output.split(b"\0") if path}

    untracked = git_paths("ls-files", "--others", "--exclude-standard")
    if args.changed:
        paths = git_paths("diff", "--name-only", "HEAD") | untracked
    else:
        paths = git_paths("ls-files") | untracked
    native_dirs = (
        "bindings/",
        "encodings/pbamo/",
        "encodings/common/",
        "encodings/integer_sum/",
        "encodings/pblib/src/",
        "hermax/internal/native/",
        "tests/encoder/rggt_domain_oracles/",
    )
    excluded_python_dirs = (
        ".git/",
        "build/",
        "dist/",
        "wheelhouse/",
        "venv/",
        ".venv/",
        "DCP-Rosetta/",
        "cpmpy/",
        "pindakaas/",
        "pysat/",
        "imxsat/",
        "solvers/",
        "encodings/pblib/",
    )
    native_suffixes = {".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx"}
    python_files, native_files = [], []
    for path in sorted(paths):
        if not (ROOT / path).is_file():
            continue
        suffix = Path(path).suffix
        excluded = path.startswith(excluded_python_dirs)
        if (
            suffix == ".py"
            and not excluded
            and (
                args.scope in ("all", "python")
                or (args.scope == "tests" and path.startswith("tests/"))
            )
        ):
            python_files.append(path)
        if suffix in native_suffixes and (
            path.startswith(native_dirs) or path == "tests/core/ctrlc_guard_probe.cpp"
        ):
            native_files.append(path)
    commands = []
    if python_files:
        commands.append(
            (
                [
                    uv,
                    "tool",
                    "run",
                    "--from",
                    "ruff==0.11.13",
                    "ruff",
                    "format",
                    "--line-length",
                    "100",
                    *(["--check"] if args.check else []),
                ],
                python_files,
            )
        )
    if args.scope in ("all", "cpp") and native_files:
        commands.append(
            (
                [
                    uv,
                    "tool",
                    "run",
                    "--from",
                    "clang-format==20.1.8",
                    "clang-format",
                    *(["--dry-run", "--Werror"] if args.check else ["-i"]),
                ],
                native_files,
            )
        )
    rc = 0
    for cmd, files in commands:
        # Keep argv bounded on Windows as well as POSIX.
        for start in range(0, len(files), 80):
            rc = _run(cmd + files[start : start + 80]) or rc

    if python_files:
        semicolon_hits = []
        for path in python_files:
            source = (ROOT / path).read_text(encoding="utf-8")
            try:
                tokens = tokenize.generate_tokens(io.StringIO(source).readline)
                for token in tokens:
                    if token.type == tokenize.OP and token.string == ";":
                        semicolon_hits.append(f"{path}:{token.start[0]}")
            except (SyntaxError, tokenize.TokenError):
                continue
        if semicolon_hits:
            print(
                "Semicolon-separated Python statements found:",
                ", ".join(semicolon_hits),
                file=sys.stderr,
            )
            rc = 1
    return rc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Cross-platform Hermax task runner.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    format_p = sub.add_parser("format", help="Format owned Python and C++ sources.")
    format_p.add_argument("--scope", choices=("all", "python", "tests", "cpp"), default="all")
    format_p.add_argument("--check", action="store_true", help="Check without editing files.")
    format_p.add_argument(
        "--changed", action="store_true", help="Only staged, modified and new files."
    )
    format_p.set_defaults(func=cmd_format)

    clean_p = sub.add_parser("clean", help="Remove local build/test artifacts.")
    clean_p.set_defaults(func=cmd_clean)

    current_p = sub.add_parser(
        "current-wheel",
        aliases=["current_wheel"],
        help="Build a wheel for the current Python interpreter.",
    )
    current_p.add_argument(
        "extra", nargs=argparse.REMAINDER, help="Extra args passed to python -m cibuildwheel."
    )
    current_p.set_defaults(func=cmd_current_wheel)

    version_p = sub.add_parser(
        "wheel-version",
        help="Build wheels for a specific Python version (e.g. 3.15).",
    )
    version_p.add_argument(
        "version", type=_python_version_tag, help="Target Python version, e.g. 3.15."
    )
    version_p.add_argument(
        "extra", nargs=argparse.REMAINDER, help="Extra args passed to python -m cibuildwheel."
    )
    version_p.set_defaults(func=cmd_wheel_version)

    wheels_p = sub.add_parser(
        "wheels",
        help="Build all configured wheels via cibuildwheel.",
    )
    wheels_p.add_argument(
        "extra", nargs=argparse.REMAINDER, help="Extra args passed to python -m cibuildwheel."
    )
    wheels_p.set_defaults(func=cmd_wheels)

    cplex_full_p = sub.add_parser(
        "cibw-full-cplex",
        aliases=["cibw_full_cplex"],
        help="Build cibuildwheel matrix with CPLEX+MaxHS/iMaxHS enabled.",
    )
    cplex_full_p.add_argument(
        "extra", nargs=argparse.REMAINDER, help="Extra args passed to python -m cibuildwheel."
    )
    cplex_full_p.set_defaults(func=cmd_cibw_full_cplex)

    cplex_curr_p = sub.add_parser(
        "cibw-full-cplex-current",
        aliases=["cibw_full_cplex_current", "cibw-full-cplex-currentpython"],
        help="Build CPLEX-enabled wheel for current Python only (cpXY-manylinux_x86_64).",
    )
    cplex_curr_p.add_argument(
        "extra", nargs=argparse.REMAINDER, help="Extra args passed to python -m cibuildwheel."
    )
    cplex_curr_p.set_defaults(func=cmd_cibw_full_cplex_current)

    tests_p = sub.add_parser(
        "tests",
        help="Run the primary local compliance test entrypoint.",
    )
    tests_p.add_argument(
        "--timeout",
        type=int,
        default=180,
        help="Per-solver timeout passed to tests/run_compliance_matrix.py.",
    )
    tests_p.add_argument(
        "extra", nargs=argparse.REMAINDER, help="Extra args passed to the test runner."
    )
    tests_p.set_defaults(func=cmd_tests)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
