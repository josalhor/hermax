"""Persistent RGGT domains preserve the original tree and CNF."""

from tests.isolated_runner import run_isolated
import hashlib
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from hermax.internal import _pbamo


def domain_case(n, mode):
    if mode == "radix":
        weights = (
            list(range(1, n)) + [n * i for i in range(1, n)] + [n * n * i for i in range(1, n)]
        )
        size = n - 1
    else:
        w = list(range(100, 100 + n)) + list(range(10000, 10000 + n))
        size = len(w)
        weights = w * 3 if mode == "clusters" else w + [7 * x for x in w] + w
    lits = list(range(1, len(weights) + 1))
    groups = [lits[j * size : (j + 1) * size] for j in range(3)]
    bound = sum(max(weights[l - 1] for l in group) for group in groups) - 2
    return list(zip(lits, weights)), groups, bound, len(lits)


@pytest.mark.parametrize(
    "n,mode,op,count,top,digest",
    [
        (
            260,
            "radix",
            "leq",
            5,
            780,
            "a39e460be5e6cdddc10214898cafdf9c493755288c6d80e5c94207bd889305f2",
        ),
        (
            260,
            "radix",
            "eq",
            777,
            777,
            "63ddae49897af53ed2ffc4ccf0b344a4e8920284a970cded6c02220cf4da0fd7",
        ),
        (
            260,
            "clusters",
            "leq",
            7,
            1563,
            "19e875599f59b3cd4ef2372ed1fac87c1cdf16321812b282b01d976dcdd8df67",
        ),
        (
            260,
            "clusters",
            "eq",
            1578,
            1565,
            "190fa282e316010f438bad85ba10a91a30b0bbf220e02b8eeef5bb06ebdebd15",
        ),
        (
            260,
            "mixed",
            "leq",
            5,
            1562,
            "ddf5dd2343beb5f23b07d5bc18b1cd997ea3bb2d8fc27164c23f9458f4613523",
        ),
        (
            260,
            "mixed",
            "eq",
            1566,
            1562,
            "665efbabc89fee7dc405f0f9603439668ccf9fc46ecb112a3c64ce83dd7c169a",
        ),
        (
            550,
            "radix",
            "leq",
            5,
            1650,
            "a82f6899db5c46a44c67a44104d38a25f236b710123dbe650a5dfed65db3206a",
        ),
        (
            550,
            "radix",
            "eq",
            1647,
            1647,
            "cbda9f8c0dde76e617ec61f7c2b276456da610d70fa570abebb9dc13e7e81f46",
        ),
        (
            550,
            "clusters",
            "leq",
            7,
            3303,
            "9e0f02a35c83f1a8271f6b6884e1ff6065cdda830c7be03f9bdf0b666ae1bf92",
        ),
        (
            550,
            "clusters",
            "eq",
            3318,
            3305,
            "3c009dc1ca980b9e1861a2fa0e12ee26f57b6e9290220bf745b10528c9d82822",
        ),
        (
            550,
            "mixed",
            "leq",
            5,
            3302,
            "c00696770ac5372c34b6b5c330093c52e9b41e484e9b669634218de8c5a8242e",
        ),
        (
            550,
            "mixed",
            "eq",
            3306,
            3302,
            "aa27350cd9d0e095277acd9e551afc344cb4e0d46ccf1166a2e741bd8a6c7d64",
        ),
    ],
)
def test_compressed_domain_snapshot(n, mode, op, count, top, digest):
    args = domain_case(n, mode)
    encode = getattr(_pbamo, "encode_" + op)
    clauses, nv = encode(*args, "rggt", False)
    result = hashlib.sha256()
    for clause in clauses:
        result.update((str(tuple(clause)) + "\n").encode())
    assert (len(clauses), nv, result.hexdigest()) == (count, top, digest)


@pytest.mark.parametrize("op", ["leq", "eq"])
def test_mixed_radix_domain_does_not_expand(op):
    # Three AMO groups represent base-n digits. The first merge has
    # n**2 reachable sums but the final constraint has tiny support.
    # A subprocess bounds peak address space independently of pytest.
    run_isolated(_probe_mixed_radix_domain_does_not_expand, op, timeout=30)


def _probe_mixed_radix_domain_does_not_expand(op):
    import sys
    from pysat.solvers import Solver
    from hermax.internal import _pbamo

    n = 1000
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (512 * 1024**2, 512 * 1024**2))
        n = 10000
    except (ImportError, ValueError, OSError):
        pass
    weights = list(range(1, n)) + [n * i for i in range(1, n)] + [n * n * i for i in range(1, n)]
    lits = list(range(1, len(weights) + 1))
    groups = [lits[i * (n - 1) : (i + 1) * (n - 1)] for i in range(3)]
    bound = sum(weights[g[-1] - 1] for g in groups) - 1
    encode = getattr(_pbamo, "_encode_" + op + "_packed")
    clauses, top = encode(list(zip(lits, weights)), groups, bound, len(lits), "rggt", False)
    assert (len(clauses), top - len(lits)) == ((3, 2) if op == "leq" else (len(lits), 0))
    chosen = {g[-1] for g in groups}
    with Solver(bootstrap_with=clauses) as solver:
        for selected in (
            chosen,
            (chosen - {groups[0][-1]}) | {groups[0][-2]},
            chosen - {groups[1][-1]},
            set(),
        ):
            w = sum(weights[l - 1] for l in selected)
            assumptions = [l if l in selected else -l for l in lits]
            assert solver.solve(assumptions=assumptions) == (
                w <= bound if op == "leq" else w == bound
            )


@pytest.mark.parametrize(
    "probe",
    [
        "test_domain",
        "test_large_domain",
        "test_mixed_lattice",
        "test_partition",
        "test_ratio_queue",
    ],
)
def test_native_domain_oracle(probe, tmp_path):
    compiler = shutil.which("c++") or shutil.which("g++") or shutil.which("clang++")
    if compiler is None:
        pytest.skip("C++17 compiler unavailable")
    root = Path(__file__).resolve().parents[1]
    src = root / "encodings" / "pbamo" / "src"
    include = root / "encodings" / "pbamo" / "include"
    source = Path(__file__).with_name("encoder") / "rggt_domain_oracles" / (probe + ".cpp")
    if not (src / "compressed_domain.hpp").is_file():
        pytest.skip("PBAMO C++ sources unavailable")
    exe = tmp_path / (probe + (".exe" if os.name == "nt" else ""))
    build = subprocess.run(
        [
            compiler,
            "-std=c++17",
            "-O2",
            "-I",
            str(src),
            "-I",
            str(include),
            str(source),
            "-o",
            str(exe),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert build.returncode == 0, build.stderr
    result = subprocess.run([str(exe)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
