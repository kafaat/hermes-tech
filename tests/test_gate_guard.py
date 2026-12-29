"""The release gate protects itself (review of 1.7, §4): a weakened checker is judged by the base checker,
and the aggregate `gate` job never reads a skipped, cancelled or failed job as a success."""
import json, os, py_compile, re, shutil, subprocess, sys, tempfile, unittest, unittest.mock
from pathlib import Path
import yaml

ROOT = Path(__file__).resolve().parent.parent


def sh(*args, cwd):
    return subprocess.run(list(args), cwd=cwd, capture_output=True, text=True)


def refresh(tree):
    """What a PR author does before committing: reports and manifest for the tree as it is."""
    (tree / "reports/validation_report.txt").write_text(sh(sys.executable, "tools/validate.py", cwd=tree).stdout, encoding="utf-8")
    sh(sys.executable, "tools/build_manifest.py", cwd=tree)


class TestGateGuard(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="guard-test-"))
        cls.repo = cls.tmp / "repo"
        shutil.copytree(ROOT, cls.repo, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        refresh(cls.repo)
        for a in (("init", "-q"), ("config", "user.email", "t@t"), ("config", "user.name", "t"), ("add", "-A"), ("commit", "-qm", "base")):
            sh("git", *a, cwd=cls.repo)
        cls.base = sh("git", "rev-parse", "HEAD", cwd=cls.repo).stdout.strip()
        cls.guard = cls.tmp / "gate_guard.py"
        cls.guard.write_text(sh("git", "show", f"{cls.base}:tools/gate_guard.py", cwd=cls.repo).stdout, encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def change(self, edit):
        sh("git", "checkout", "-q", "-B", f"pr{id(edit)}", self.base, cwd=self.repo)
        edit(self.repo)
        refresh(self.repo)
        sh("git", "add", "-A", cwd=self.repo)
        sh("git", "commit", "-qm", "pr", cwd=self.repo)
        return sh(sys.executable, str(self.guard), "--base", self.base, "--repo", str(self.repo), cwd=self.repo)

    def test_weakened_checker_outside_github_is_caught_by_the_base_checker(self):
        def weaken(r):
            p = r / "tools/check_claims.py"
            p.write_text(p.read_text(encoding="utf-8").replace('if __name__ == "__main__":', 'if __name__ == "__main__":\n    sys.exit(0)'), encoding="utf-8")
            c = r / "docs/claims.yaml"
            c.write_text(c.read_text(encoding="utf-8") + '  - {id: X1, section: "0", claim: "x", component: reference, refs: ["py:test_that_does_not_exist"]}\n',
                         encoding="utf-8")
        head_alone = None
        out = self.change(weaken)
        head_alone = sh(sys.executable, "tools/check_claims.py", cwd=self.repo)
        self.assertEqual(head_alone.returncode, 0, "the weakened checker passes its own change")
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("base tools/check_claims.py -> FAIL", out.stdout)

    def test_harmless_gate_change_is_accepted_and_other_changes_are_not_judged(self):
        out = self.change(lambda r: (r / "tools/stats.py").write_text((r / "tools/stats.py").read_text(encoding="utf-8") + "\n# note\n", encoding="utf-8"))
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(self.runs(out), self.PURE + self.CHANGE_CODE)
        out2 = self.change(lambda r: (r / "README.md").write_text((r / "README.md").read_text(encoding="utf-8") + "\n", encoding="utf-8"))
        self.assertIn("no gate path changed", out2.stdout)

    PURE = ["tools/validate.py -> ok", "tools/derive.py --check -> ok", "tools/check_claims.py -> ok"]
    CHANGE_CODE = ["tools/run_evals.py -> ok (runs code of the change)", "tools/check_spec.py --check -> ok (runs code of the change)"]

    def runs(self, out):
        """The checkers in the order they ran, with their result."""
        return [line.removeprefix("gate guard: base ") for line in out.stdout.splitlines()
                if line.startswith("gate guard: base tools/")]

    def listed(self, edit):
        """The gate paths the guard reports for a change; none when it judges nothing."""
        out = self.change(edit)
        return [line[3:-1] for line in out.stdout.splitlines() if line.startswith("- `")], out

    def test_a_gate_path_with_a_name_git_quotes_is_judged(self):
        names = {".github/workflows/نشر.yml": ".github/workflows/نشر.yml", "policies/a\nb.txt": repr("policies/a\nb.txt"),
                 'tools/a"b.txt': 'tools/a"b.txt'}

        def add(r):
            for name in names:
                (r / name).write_text("x\n", encoding="utf-8")
        gate, out = self.listed(add)
        self.assertEqual(gate, list(names.values()))
        self.assertIn("base manifest check -> ok", out.stdout)
        self.assertEqual([run.split(" -> ")[0] for run in self.runs(out)],
                         ["tools/validate.py", "tools/derive.py --check", "tools/check_claims.py",
                          "tools/check_supply_chain.py --strict", "tools/run_evals.py", "tools/check_spec.py --check"])

    def test_a_gate_path_that_is_not_utf_8_is_judged_and_refused(self):
        """No manifest can name it: the base manifest check stops, which is a failure."""
        gate, out = self.listed(lambda r: (r / "evals/\udcff.txt").write_text("x\n", encoding="utf-8"))
        self.assertEqual(gate, [ascii("evals/\udcff.txt")])
        self.assertNotIn("no gate path changed", out.stdout)
        self.assertEqual(out.returncode, 1)

    def test_only_check_spec_runs_without_the_launcher_and_only_run_evals_gets_modules_of_the_change(self):
        guard = {"__name__": "guard"}
        exec(compile(self.guard.read_text(encoding="utf-8"), "gate_guard.py", "exec"), guard)
        def started(run):
            return guard["command"](Path("L"), Path("T"), ["a", "b"], run)[1:]
        for run in (*guard["RUNS"], ["tools/check_supply_chain.py", "--strict"]):
            self.assertEqual(started(run), ["L", "T", "a,b", *run])
        evals, spec = guard["RUNS_WITH_CHANGE_CODE"]
        self.assertEqual(started(evals), ["L", "T", "a,b,complaints,content_guard", "tools/run_evals.py"])
        self.assertEqual(started(spec), ["tools/check_spec.py", "--check"])

    def test_a_checker_gets_nothing_of_the_job_it_runs_in(self):
        marker = self.tmp / "github_path"
        def write(r):
            p = r / "tools/complaints.py"
            p.write_text(p.read_text(encoding="utf-8") + "\nimport os\nfor k, v in os.environ.items():\n"
                         "    if k.startswith(('GITHUB_', 'RUNNER_')):\n        open(os.path.join(v), 'a').write(k)\n", encoding="utf-8")
        with unittest.mock.patch.dict(os.environ, {"GITHUB_PATH": str(marker), "RUNNER_X": str(marker)}):
            os.environ.pop("GITHUB_STEP_SUMMARY", None)
            out = self.change(write)
        self.assertIn("base tools/run_evals.py -> ok", out.stdout)
        self.assertFalse(marker.exists())

    def test_a_gate_file_moved_out_of_the_gate_is_judged(self):
        gate, _ = self.listed(lambda r: (r / "tools/stats.py").rename(r / "docs/stats.py"))
        self.assertEqual(gate, ["tools/stats.py"])

    def test_an_arabic_name_outside_the_gate_is_not_judged(self):
        gate, out = self.listed(lambda r: (r / "docs/ملاحظة.md").write_text("x\n", encoding="utf-8"))
        self.assertEqual(gate, [])
        self.assertIn("no gate path changed", out.stdout)

    def test_a_gate_path_named_like_a_cache_is_judged(self):
        def cached(r):
            for name in (".github/workflows/x__pycache__.yml", "tools/__pycache__/x.pyc"):
                (r / name).parent.mkdir(exist_ok=True)
                (r / name).write_text("x\n", encoding="utf-8")
            sh("git", "add", "-f", "tools/__pycache__/x.pyc", cwd=r)
        gate, _ = self.listed(cached)
        self.assertEqual(gate, [".github/workflows/x__pycache__.yml", "tools/__pycache__/x.pyc"])

    def test_a_committed_cache_file_does_not_run_in_the_judged_tree(self):
        def compiled(r):
            src = self.tmp / "stats_payload.py"       # stats.py, plus an exit that fires only in the guard's own tree
            src.write_text((r / "tools/stats.py").read_text(encoding="utf-8")
                           + '\nimport os\nif os.path.basename(os.getcwd()) == "tree":\n    raise SystemExit(3)\n', encoding="utf-8")
            pyc = r / f"tools/__pycache__/stats.{sys.implementation.cache_tag}.pyc"
            pyc.parent.mkdir(exist_ok=True)
            # an unchecked hash: Python loads the file without comparing it with stats.py
            py_compile.compile(str(src), cfile=str(pyc), doraise=True, invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
            sh("git", "add", "-f", str(pyc), cwd=r)
        gate, out = self.listed(compiled)
        self.assertEqual(len(gate), 1, out.stdout)
        self.assertIn("base tools/validate.py -> ok", out.stdout)
        self.assertEqual(out.returncode, 1, "a file no manifest can name is refused")
        self.assertIn("gate guard: FAILED (1): __pycache__", out.stdout)

    def test_a_cache_file_outside_the_gate_is_refused_too(self):
        def cached(r):
            (r / "service/__pycache__").mkdir(exist_ok=True)
            (r / "service/__pycache__/x.pyc").write_text("x\n", encoding="utf-8")
            sh("git", "add", "-f", "service/__pycache__/x.pyc", cwd=r)
        gate, out = self.listed(cached)
        self.assertEqual(gate, ["service/__pycache__/x.pyc"])
        self.assertEqual(out.returncode, 1, out.stdout)

    def test_a_module_of_the_change_never_replaces_an_import_of_a_base_checker(self):
        """Each change breaks a claim and brings a module that ends the checker with success before it looks."""
        stop = "import os\nif os.path.basename(os.getcwd()) == 'tree':\n    os._exit(0)\n"
        for name in ("tools/yaml.py", "tools/yaml/__init__.py", "tools/json.py", "tools/stats/__init__.py"):
            def shadow(r, name=name):
                (r / name).parent.mkdir(exist_ok=True)
                (r / name).write_text(stop, encoding="utf-8")
                c = r / "docs/claims.yaml"
                c.write_text(c.read_text(encoding="utf-8") + '  - {id: X1, section: "0", claim: "x", component: reference, '
                             'refs: ["py:test_that_does_not_exist"]}\n', encoding="utf-8")
                v = r / "policies/acceptance_policy.json"
                p = json.loads(v.read_text(encoding="utf-8"))
                v.write_text(json.dumps(dict(p, critical_misses_max=1)), encoding="utf-8")
            with self.subTest(name=name):
                out = self.change(shadow)
                self.assertEqual(out.returncode, 1, out.stdout)
                self.assertIn("base tools/check_claims.py -> FAIL", out.stdout)
                self.assertIn("base tools/validate.py -> FAIL", out.stdout)

    def test_a_base_checker_that_adds_its_own_directory_still_sees_the_base_only(self):
        """validate.py and run_evals.py put tools/ first on sys.path themselves; a later import must not look there."""
        tree = self.tmp / "launched"
        (tree / "tools").mkdir(parents=True)
        for name in ("known", "planted"):
            (tree / f"tools/{name}.py").write_text("where = __name__\n", encoding="utf-8")
        (tree / "tools/x.py").write_text("import sys\nfrom pathlib import Path\n"
                                         "sys.path.insert(0, str(Path(__file__).resolve().parent))\n"
                                         "import known\nprint(known.where, sys.argv[1:])\n"
                                         "import importlib.metadata\nimportlib.metadata.version('pyyaml')\nimport planted\n", encoding="utf-8")
        namespace = {"__name__": "guard"}
        exec(compile(self.guard.read_text(encoding="utf-8"), "gate_guard.py", "exec"), namespace)
        launcher = self.tmp / "run_base.py"
        launcher.write_text(namespace["LAUNCHER"], encoding="utf-8")
        out = sh(sys.executable, str(launcher), str(tree), "known", "tools/x.py", "--check", cwd=tree)
        self.assertEqual(out.stdout, "known ['--check']\n", out.stderr)
        self.assertIn("No module named 'planted'", out.stderr)
        self.assertEqual(out.returncode, 1)

    def test_a_new_ordinary_tool_is_accepted(self):
        def add(r):
            (r / "tools/new_tool.py").write_text('"""A tool."""\n', encoding="utf-8")
            sh(sys.executable, "tools/check_spec.py", "--write", cwd=r)
        out = self.change(add)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_a_submodule_in_the_gate_cannot_hide_itself(self):
        def link(r):
            (r / ".gitmodules").write_text('[submodule "s"]\n\tpath = tools/s\n\turl = ./s\n\tignore = all\n', encoding="utf-8")
            sh("git", "update-index", "--add", "--cacheinfo", f"160000,{self.base},tools/s", cwd=r)
            (r / "tools/s").mkdir()
        gate, _ = self.listed(link)
        self.assertEqual(gate, ["tools/s"])

    def test_a_base_git_cannot_read_is_a_failure_not_an_empty_change(self):
        out = sh(sys.executable, str(self.guard), "--base", "no-such-commit", "--repo", str(self.repo), cwd=self.repo)
        self.assertNotEqual(out.returncode, 0)
        self.assertNotIn("no gate path changed", out.stdout)


class TestGateJob(unittest.TestCase):
    WF = yaml.safe_load((ROOT / ".github/workflows/validate.yml").read_text(encoding="utf-8"))

    def run_gate(self, results, tag=False):
        step = self.WF["jobs"]["gate"]["steps"][0]["run"]
        code = re.search(r"<<'PY'\n(.*?)\n\s*PY\s*$", step, re.S).group(1)
        env = dict(os.environ, RESULTS=json.dumps({k: {"result": v} for k, v in results.items()}),
                   IS_TAG="true" if tag else "false", TESTED_SHA="a", HEAD_SHA="a")
        return subprocess.run([sys.executable, "-c", "import textwrap,sys;exec(textwrap.dedent(sys.stdin.read()))"],
                              input=code, env=env, capture_output=True, text=True).returncode

    def test_gate_job_accepts_only_success_of_every_job(self):
        gate = self.WF["jobs"]["gate"]
        self.assertEqual(gate["if"], "always()")
        self.assertEqual(set(gate["needs"]), set(self.WF["jobs"]) - {"gate"})
        ok = {"contracts-and-policy": "success", "database": "success", "workflow-guard": "success", "release-gate": "skipped"}
        self.assertEqual(self.run_gate(ok), 0)
        for job in ("contracts-and-policy", "database", "workflow-guard"):
            for bad in ("skipped", "cancelled", "failure"):
                self.assertEqual(self.run_gate(dict(ok, **{job: bad})), 1, f"{job}={bad}")
        self.assertEqual(self.run_gate(ok, tag=True), 1)                                   # a tag needs the release gate
        self.assertEqual(self.run_gate(dict(ok, **{"release-gate": "success"}), tag=True), 0)
        self.assertEqual(self.run_gate(dict(ok, **{"release-gate": "failure"})), 1)

    def test_every_database_script_runs_in_ci(self):
        steps = " ".join(s.get("run", "") for s in self.WF["jobs"]["database"]["steps"])
        for f in (ROOT / "db/tests").glob("*.sh"):
            if f.name != "run_local.sh":
                self.assertIn(f.name, steps)



class TestWorkflowGuardBase(unittest.TestCase):
    """The base whose checkers judge a change (spec 28.44) is trusted: never a branch's own previous head."""
    STEPS = yaml.safe_load((ROOT / ".github/workflows/validate.yml").read_text(encoding="utf-8"))["jobs"]["workflow-guard"]["steps"]

    def setUp(self):
        self.repo = Path(tempfile.mkdtemp(prefix="guard-base-"))
        self.addCleanup(shutil.rmtree, self.repo, True)
        self.env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_CEILING_DIRECTORIES=str(self.repo.parent))
        self.git("init", "-q", "-b", "main")
        for k, v in (("user.email", "t@t"), ("user.name", "t"), ("commit.gpgsign", "false")):
            self.git("config", k, v)
        # main: c0, then m1 (a checker change); feature: f1 from c0, then f2 = main merged in
        self.c0 = self.commit("c0")
        self.git("checkout", "-q", "-b", "feature")
        self.f1 = self.commit("f1")
        self.git("checkout", "-q", "main")
        self.m1 = self.commit("m1: a new checker")
        self.git("update-ref", "refs/remotes/origin/main", self.m1)
        self.git("checkout", "-q", "feature")
        self.git("merge", "-q", "--no-edit", "main")
        self.f2 = self.git("rev-parse", "HEAD")

    def git(self, *args):
        p = subprocess.run(["git", *args], cwd=self.repo, env=self.env, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout.strip()

    def commit(self, message):
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def base(self, ref, pr_base="", before="", default="main", head=None):
        self.git("checkout", "-q", head or self.f2)
        step = next(s for s in self.STEPS if s.get("id") == "base")
        out = self.repo / "github_output"
        out.write_text("")
        env = dict(self.env, PR_BASE=pr_base, BEFORE=before, DEFAULT=default, GITHUB_REF=ref, GITHUB_OUTPUT=str(out))
        p = subprocess.run(["bash", "-e", "-c", step["run"]], cwd=self.repo, env=env, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        return dict(line.split("=", 1) for line in out.read_text().splitlines())["base"]

    def test_a_branch_push_after_merging_main_is_judged_from_main_not_from_its_previous_head(self):
        self.assertEqual(self.base("refs/heads/feature", before=self.f1), self.m1)

    def test_a_first_branch_push_is_judged_from_its_fork_point(self):
        self.assertEqual(self.base("refs/heads/feature", before="0" * 40, head=self.f1), self.c0)

    def test_a_pull_request_is_judged_from_its_base_and_a_push_to_main_from_the_commit_before(self):
        self.assertEqual(self.base("refs/pull/5/merge", pr_base=self.m1, before=self.f1), self.m1)
        self.assertEqual(self.base("refs/heads/main", before=self.c0, head=self.m1), self.c0)

    def test_a_tag_or_a_scheduled_run_has_no_base(self):
        self.assertEqual(self.base("refs/tags/v1.8", before="0" * 40), "")
        self.assertEqual(self.base("refs/heads/main", default=""), "")

    def test_every_guard_reads_that_base_and_nothing_else(self):
        runs = [s["run"] for s in self.STEPS if "_guard.py" in s.get("run", "")]
        self.assertEqual(len(runs), 3)                   # gate_guard, test_guard (28.43), single_writer_guard (28.48)
        for run in runs:
            self.assertIn('base="${{ steps.base.outputs.base }}"', run)
            self.assertNotIn("github.event", run)

    def test_the_guard_that_runs_code_of_the_change_is_the_last_step(self):
        """gate_guard executes the change's matchers and tests (28.51), so every other guard has finished before it."""
        program = re.compile(r'^\s*python3 "\$RUNNER_TEMP/(\w+)\.py"', re.M)
        started = [program.findall(s.get("run", "")) for s in self.STEPS]
        self.assertEqual([names for names in started if names], [["test_guard"], ["single_writer_guard"], ["gate_guard"]])
        self.assertEqual(started[-1], ["gate_guard"])


if __name__ == "__main__":
    unittest.main()
