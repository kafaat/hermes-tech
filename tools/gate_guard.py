#!/usr/bin/env python3
"""Judge a change to the release gate with the gate AS IT WAS before the change (v1.8, review of 1.7 §4).

CI runs THIS FILE FROM THE BASE COMMIT (git show "$base:tools/gate_guard.py"), never from the PR:

  1. list the files the change touches; if none is a gate path, stop (nothing to judge);
  2. build a temporary tree = the PR's files, with every checker program replaced by the BASE version;
  3. run the base checkers on the PR's data: a PR that weakens a checker (anywhere, not only under
     .github/) is judged by the checker it tried to weaken; policy/claims/inventory edits must still
     satisfy the unweakened rules. They import nothing else from the change's tree, except run_evals and check_spec,
     which execute the change's matchers and tests, run last and say so;
  4. changes under .github/ or to dependencies also run the supply-chain check in --strict mode;
  5. the gate-path diff is written to the job summary for the owner to read.
A new checker introduced by the PR has no base version and is not trusted until it is on the base branch.
"""
from __future__ import annotations
import argparse, os, shutil, subprocess, sys, tempfile
from pathlib import Path

GATE_PATHS = (".github/", "tools/", "policies/", "evals/", "db/migrations/", "db/tests/", "db/local/", "docs/claims.yaml",
              "docs/error_codes.yaml", "docs/security_definer_inventory.md", "requirements-ci.txt", "VERSION")
# MANIFEST.json is not a gate path by itself (it changes with every commit); the guard checks it whenever it runs.
CHECKERS = ("validate.py", "validate_schema.py", "sql_state.py", "check_claims.py", "check_supply_chain.py", "check_spec.py",
            "run_evals.py", "acceptance.py", "stats.py", "admission.py", "build_manifest.py", "derive.py", "gate_guard.py")
RUNS = [["tools/validate.py"], ["tools/derive.py", "--check"], ["tools/check_claims.py"]]
# These two execute code of the change by design, so their result is no stronger than that code. They run LAST:
# run_evals measures the change's own matchers; check_spec counts the change's own tests, which imports them.
CHANGE_CODE = {"tools/run_evals.py": ("complaints", "content_guard")}
RUNS_WITH_CHANGE_CODE = [["tools/run_evals.py"], ["tools/check_spec.py", "--check"]]
# Runs a base checker on the change's tree so that an import finds the base checkers, the installed packages and the
# standard library, and nothing else the tree holds: a tools/yaml.py of the change is data, never a module.
LAUNCHER = '''
import importlib.machinery, importlib.util, os, runpy, sys
tree, names, script, *args = sys.argv[1:]
tree = os.path.realpath(tree)
names = names.split(",")


class BaseOnly:
    find_distributions = importlib.machinery.PathFinder.find_distributions   # package versions: data, not code

    @staticmethod
    def find_spec(name, path=None, target=None):
        if path is None and name in names:
            return importlib.util.spec_from_file_location(name, os.path.join(tree, "tools", name + ".py"))
        where = sys.path if path is None else path
        outside = [p for p in where if os.path.commonpath([tree, os.path.realpath(p)]) != tree]
        return importlib.machinery.PathFinder.find_spec(name, outside, target)


sys.meta_path[:] = [BaseOnly if f is importlib.machinery.PathFinder else f for f in sys.meta_path]
assert BaseOnly in sys.meta_path
sys.argv = [os.path.join(tree, script), *args]
runpy.run_path(sys.argv[0], run_name="__main__")
'''


def manifest_problems(tree: Path) -> list[str]:
    """The base guard's own manifest check, on the change's tree BEFORE any checker is swapped (a PR cannot
    weaken it by editing tools/build_manifest.py)."""
    import hashlib, json
    m = json.loads((tree / "MANIFEST.json").read_text(encoding="utf-8"))
    actual = {str(p.relative_to(tree)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(tree.rglob("*"))
              if p.is_file() and p.name != "MANIFEST.json" and not ({"__pycache__", ".git"} & set(p.relative_to(tree).parts))}
    sid = hashlib.sha256("\n".join(f"{k} {v}" for k, v in sorted(actual.items())).encode()).hexdigest()
    diff = sorted({k for k, _ in set(m["files"].items()) ^ set(actual.items())})
    return diff[:20] + (["source_id"] if m.get("source_id") != sid else [])


def git(*args, cwd="."):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


def changed_files(base: str, repo: Path) -> list[str]:
    """Every path the change touches, as it is. Without -z git quotes a name with a byte outside ASCII, and the quoted
    '".github/..."' starts with no gate path; without --no-renames a gate file moved elsewhere is listed by its new path
    alone."""
    out = subprocess.run(["git", "diff", "-z", "--no-renames", "--ignore-submodules=none", "--name-only", base, "HEAD"], cwd=repo,
                         capture_output=True, check=True).stdout
    return [f for f in out.decode("utf-8", "surrogateescape").split("\0") if f]


def shown(path: str) -> str:
    """A name with a line break or a byte that is not UTF-8 can neither add a line to the report nor stop it."""
    return path if path.isprintable() else ascii(path)


def command(launcher: Path, tree: Path, base_modules: list[str], run: list[str]) -> list[str]:
    """check_spec runs plainly, because it imports the change's tests; every other checker runs through the launcher."""
    if run[0] == "tools/check_spec.py":
        return [sys.executable, *run]
    return [sys.executable, str(launcher), str(tree), ",".join([*base_modules, *CHANGE_CODE.get(run[0], ())]), *run]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True)
    ap.add_argument("--repo", default=".")
    a = ap.parse_args()
    repo = Path(a.repo).resolve()
    changed = changed_files(a.base, repo)
    cached = [f for f in changed if "__pycache__" in Path(f).parts and os.path.lexists(repo / f)]
    gate = [f for f in changed if f.startswith(GATE_PATHS) or f in cached]
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if not gate:
        print("gate guard: no gate path changed")
        return 0
    report = ["### Gate paths changed (judged by the base checkers)", *[f"- `{shown(f)}`" for f in gate]]
    if summary:
        Path(summary).open("a", encoding="utf-8").write("\n".join(report) + "\n")
    print("\n".join(report))
    tmp = Path(tempfile.mkdtemp(prefix="gate-"))
    try:
        # without __pycache__: a compiled file the change commits would run in place of a base checker's module
        shutil.copytree(repo, tmp / "tree", ignore=shutil.ignore_patterns(".git", "__pycache__"))
        tree = tmp / "tree"
        failed = []
        mp = manifest_problems(tree)
        print("gate guard: base manifest check ->", "ok" if not mp else f"FAIL {mp}")
        if mp:
            failed.append("manifest")
        if cached:                 # the manifest skips __pycache__, so a file committed there is in no manifest
            print(f"gate guard: FAIL {len(cached)} committed file(s) under __pycache__")
            failed.append("__pycache__")
        base_modules = []
        for name in CHECKERS:
            try:
                src = git("show", f"{a.base}:tools/{name}", cwd=repo)
            except subprocess.CalledProcessError:
                if (tree / "tools" / name).exists():
                    print(f"gate guard: tools/{name} is new in this change; it is not trusted until merged, removing it")
                    (tree / "tools" / name).unlink()
                continue
            (tree / "tools" / name).write_text(src, encoding="utf-8")
            base_modules.append(name.removesuffix(".py"))
        runs = [r for r in RUNS if (tree / r[0]).exists()]
        if any(f.startswith((".github/", "requirements")) for f in gate):
            runs.append(["tools/check_supply_chain.py", "--strict"])
        runs += [r for r in RUNS_WITH_CHANGE_CODE if (tree / r[0]).exists()]
        launcher = tmp / "launcher" / "run_base.py"
        launcher.parent.mkdir()
        launcher.write_text(LAUNCHER, encoding="utf-8")
        # a checker needs nothing of the job it runs in: not its files for later steps, nor its summary
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GITHUB_", "RUNNER_"))}
        for r in runs:
            p = subprocess.run(command(launcher, tree, base_modules, r), cwd=tree, env=env, capture_output=True, text=True)
            status = "ok" if p.returncode == 0 else "FAIL"
            note = " (runs code of the change)" if r in RUNS_WITH_CHANGE_CODE else ""
            print(f"gate guard: base {' '.join(r)} -> {status}{note}")
            if p.returncode:
                failed.append(" ".join(r))
                print(p.stdout[-3000:], p.stderr[-2000:])
        if failed:
            print(f"gate guard: FAILED ({len(failed)}): " + "; ".join(failed))
            return 1
        print("gate guard: the base checkers accept this change")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
