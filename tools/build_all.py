"""Build every finder in this repo, in the order and under the rules the workflow uses.

    python tools/build_all.py                  build all; an unreachable finder keeps its
                                               previous data.json (exit code 4 of a build)
    python tools/build_all.py --no-fallback    one fetch attempt in refresh-data.yml: stop
                                               at the first unreachable finder and exit 75
                                               so the workflow tries again on another runner
    python tools/build_all.py --keep-previous REASON
                                               every attempt was unreachable: keep all
                                               previous data.json files and warn
    python tools/build_all.py --outputs        print GITHUB_OUTPUT lines (rc, stale,
                                               too_old, …) from the last of the above

Each build runs as its own process, as before. All builds of one invocation share one
CarMall retry budget (CARMALL_RETRY_DEADLINE, see carmall.py).

The first three write tools/build-result.json: {"rc": worst exit code, "stale": [finders
that kept their previous data]}. rc follows the build exit codes (see finder_build.py):
0 published; 1 a finder refused; 3 published with problems. It travels with the data.json
files from the fetch job to the job that commits, which then goes red for a 1 or a 3.

Why 75 (EX_TEMPFAIL): since 2026-12-17 CarMall resets every connection from GitHub's AWS
us-west-2 runners for the runner's whole life, so retrying on the same runner rarely helps;
a new job gets a new runner. Same contract as .github/workflows/fetch-attempt.yml, shared
with carmall-ngk-finder.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

import carmall
import finder_build
import freshness

TOOLS = os.path.dirname(os.path.abspath(__file__))
RESULT = os.path.join(TOOLS, "build-result.json")
FINDERS = ["filters", "pads", "tires"]
EXIT_UNREACHABLE = 75


def worst(codes: list[int]) -> int:
    """1 beats 3 beats 0; a 4 (kept previous) counts as 0 here — freshness handles it."""
    if any(c not in (0, 3, finder_build.UNREACHABLE) for c in codes):
        return 1
    return 3 if 3 in codes else 0


def write_result(rc: int, stale: list[str]) -> None:
    with open(RESULT, "w", encoding="utf-8") as f:
        json.dump({"rc": rc, "stale": stale}, f)
        f.write("\n")


def build(no_fallback: bool) -> int:
    env = dict(os.environ)
    env.setdefault("CARMALL_RETRY_DEADLINE", str(time.time() + carmall.RETRY_BUDGET))
    if no_fallback:
        env["CARMALL_NO_FALLBACK"] = "1"
    codes, stale = [], []
    for b in FINDERS:
        rc = subprocess.call([sys.executable, os.path.join(TOOLS, f"build_{b}.py")], env=env)
        print(f"build_{b} exit {rc}", flush=True)
        if rc == finder_build.UNREACHABLE:
            if no_fallback and worst(codes) == 0:
                # This runner can't reach CarMall; the rest would only burn time failing.
                # Nothing is handed on, so the next attempt rebuilds every finder.
                print(f"{b}: unreachable from this runner; skipping the rest, next attempt rebuilds all")
                return EXIT_UNREACHABLE
            if no_fallback:
                # An earlier finder already refused or had PROBLEMs (exit 1/3). Handing this
                # attempt to another runner would throw that away, and if every runner were
                # unreachable the run could end green. Finish here instead: this and later
                # unreachable finders keep their previous data, and the run goes red.
                no_fallback = False
                env.pop("CARMALL_NO_FALLBACK", None)
                rc = finder_build.keep_previous(f"{b}/data.json", freshness.load(b),
                                                "unreachable after an earlier finder's data problem")
            if rc == finder_build.UNREACHABLE:
                stale.append(b)
        codes.append(rc)
    write_result(worst(codes), stale)
    return 0


def keep_all(reason: str) -> int:
    codes = []
    for b in FINDERS:
        out_rel = f"{b}/data.json"
        previous = freshness.load(b)
        rc = finder_build.keep_previous(out_rel, previous, reason)
        print(f"{b}: kept previous (exit {rc})")
        codes.append(rc)
    write_result(worst(codes), [b for b, c in zip(FINDERS, codes) if c == finder_build.UNREACHABLE])
    return 0


def outputs() -> int:
    with open(RESULT, encoding="utf-8") as f:
        r = json.load(f)
    print(f"rc={int(r['rc'])}")
    for k, v in freshness.outputs(list(r["stale"])).items():
        print(f"{k}={v}")
    return 0


def main(args: list[str]) -> int:
    if args == []:
        return build(no_fallback=False)
    if args == ["--no-fallback"]:
        return build(no_fallback=True)
    if args[:1] == ["--keep-previous"]:
        return keep_all(" ".join(args[1:]) or "every attempt was unreachable")
    if args == ["--outputs"]:
        return outputs()
    print("usage: build_all.py [--no-fallback | --keep-previous REASON | --outputs]", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
