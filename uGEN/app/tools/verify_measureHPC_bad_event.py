#!/usr/bin/env python3
"""Deterministic verification for measure_HPC's bad-perf-event recovery.

WHY THIS EXISTS
---------------
In a normal S2/S4 run the LLM may happen to pick only valid perf events, so the
bad-event recovery path would never fire and a live run could pass vacuously.
This script forces the exact failure condition WITHOUT the LLM (and without the
Docker container): `perf` rejects an unknown event at the PARSE stage, before it
ever touches the PMU or needs PERFMON, so the real error can be reproduced on any
host just by requesting a bogus event.

It loads the REAL functions from measureHPC.py via AST (not a re-implementation),
so the test cannot drift from the shipped code.

USAGE
-----
    python3 verify_measureHPC_bad_event.py              # tests measureHPC.py next to this file
    python3 verify_measureHPC_bad_event.py /path/to/measureHPC.py

On the RISC-V tree the generated PoC and perf run on the C910 board, so to test
the board's PMU/perf-output format, run this script ON the board (or point it at a
measureHPC.py whose _supported_perf_events() targets the remote host).

Exit code 0 = all checks passed, 1 = a check failed.
"""
import ast
import os
import re
import subprocess
import sys

# Resolve the measureHPC.py under test: argv[1], else the one next to this script.
SRC = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.abspath(__file__)), "measureHPC.py")

# --- load the REAL functions/constants from the source (no re-implementation) ---
_ns = {
    "re": re,
    "subprocess": subprocess,
    "log": type("L", (), {m: staticmethod(lambda *a, **k: None) for m in ("error", "warning", "info")})(),
}
_want = {
    "_PERF_BAD_EVENT_MARKERS", "_PERF_EVENT_LIST_CAP", "_PERF_EVENT_NAME_RE",
    "_is_bad_event_error", "_parse_perf_list_events",
    "_supported_perf_events", "_augment_bad_event_stderr",
}
_mod = ast.parse(open(SRC).read())
for _node in _mod.body:
    if isinstance(_node, ast.FunctionDef) and _node.name in _want:
        exec(compile(ast.Module([_node], []), SRC, "exec"), _ns)
    elif isinstance(_node, ast.Assign) and isinstance(_node.targets[0], ast.Name) and _node.targets[0].id in _want:
        exec(compile(ast.Module([_node], []), SRC, "exec"), _ns)

is_bad = _ns["_is_bad_event_error"]
augment = _ns["_augment_bad_event_stderr"]
supported = _ns["_supported_perf_events"]


def check(label, cond):
    print(f"  [{'PASS' if cond else 'FAIL'}] {label}")
    return cond


def main():
    print(f"Testing: {SRC}\n")
    ok = True
    BOGUS = "made_up_bogus_event_xyz"

    print("=== 1. REAL perf emits a bad-event error for a bogus event ===")
    r = subprocess.run(["perf", "stat", "-e", f"{BOGUS},cache-misses", "/bin/true"],
                       capture_output=True, timeout=20)
    real_stderr = r.stderr.decode("utf-8", "replace")
    print("  --- real perf stderr (first 300 chars) ---")
    print("  " + real_stderr[:300].replace("\n", "\n  "))
    ok &= check("perf returned non-zero (run aborted)", r.returncode != 0)
    ok &= check("detector flags the REAL perf stderr", is_bad(real_stderr))

    print("\n=== 2. Negative control: a clean measurement is NOT flagged ===")
    clean = "         1,234      cache-misses\n       0.00123 seconds time elapsed"
    ok &= check("detector does NOT flag clean output", not is_bad(clean))

    print("\n=== 3. Recovery augments the error with this machine's real events ===")
    sup = supported()
    aug = augment(real_stderr, [BOGUS, "cache-misses"], sup)
    ok &= check(f"perf list returned >0 supported events (got {len(sup)})", len(sup) > 0)
    ok &= check("augmented text contains the SUPPORTED list header", "SUPPORTED perf events on THIS machine" in aug)
    ok &= check("augmented text echoes the bogus request", BOGUS in aug)
    ok &= check("augmented text carries the 'choose ONLY from this list' instruction",
               "choose ONLY from this" in aug and "Do not request any event name that is not" in aug)
    ok &= check("original perf error preserved at top of augmented text", aug.startswith(real_stderr))

    print("\n=== 4. What the AGENT actually sees (the augmented tool output) ===")
    print("  " + aug.replace("\n", "\n  "))

    print("\n=== RESULT:", "ALL CHECKS PASSED" if ok else "SOME CHECKS FAILED", "===")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
