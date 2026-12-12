import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

RUNNER = Path(__file__).with_name("review_gate.py").resolve()


class GateTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = self.root / ".paseo/checks.json"
        self.config.parent.mkdir()
        self.tracked = self.root / "tracked"
        self.tracked.write_text("initial")
        (self.root / ".gitignore").write_text("cache/\n")
        for args in (["init", "-q"], ["add", "tracked", ".gitignore"],
                     ["-c", "user.email=test@example.org", "-c", "user.name=test", "commit", "-qm", "init"]):
            subprocess.run(["git", *args], cwd=self.root, check=True)

    def declare(self, *commands):
        self.config.write_text(json.dumps({"schema": "paseo-checks/1", "gate": {"commands": commands}}))

    def python(self, code, **kwargs):
        return {"name": "check", "run": [sys.executable, "-c", code], **kwargs}

    def check(self, status, local=False):
        p = subprocess.run([sys.executable, RUNNER, *(["--local"] if local else [])],
                           env={**os.environ, "PLAYBOOK_WORKSPACE": str(self.root), "PLAYBOOK_RUN_ID": "test"},
                           capture_output=True, text=True, timeout=25)
        self.assertEqual(p.returncode, {"error": 3, "fail": 1}.get(status, 0) if local else 0, p.stderr)
        report = p.stdout.strip()
        if not local:
            result = json.loads(report.splitlines()[-1])
            self.assertEqual(result["outcome"], "success")
            self.assertEqual(result["outputs"]["gate_status"], status, report[:500])
            report = result["outputs"]["gate_report"]
        self.assertLessEqual(len(report), 12000)
        self.assertTrue(report.startswith("审查前门禁：" + status))
        self.assertTrue(report.endswith("review_gate.py --local"))
        return report

    def test_optional(self):
        self.check("skipped")
        self.config.write_text('{"schema":"paseo-checks/1"}')
        self.check("skipped", True)

    def test_invalid(self):
        for raw in ["{", "[]", '{"schema":"wrong"}', '{"schema":"paseo-checks/1","extra":1}',
                    '{"schema":"paseo-checks/1","ui":{}}', '{"schema":"paseo-checks/1","gate":{}}']:
            self.config.write_text(raw)
            self.check("error")
        self.declare()
        self.check("error", True)
        for invalid in ({"name": "../x"}, {"run": []}, {"timeout_s": True}, {"timeout_s": 2401},
                        {"infra_exit_codes": [0]}, {"infra_exit_codes": [256]}):
            self.declare({**self.python("print(1)"), **invalid})
            self.check("error")

    def test_success(self):
        self.declare(self.python("import os; assert os.environ['REVIEW_GATE']=='1'"))
        self.check("pass")
        self.check("pass", True)
        self.assertEqual(len(list(self.root.glob(".git/paseo-gate/test/*/01-check.log"))), 2)

    def test_fail_and_tail(self):
        self.declare(self.python("print('x'*15000+'end1'); exit(1)"),
                     self.python("import sys; print('y'*15000+'end2',file=sys.stderr); exit(3)", infra_exit_codes=[3]))
        report = self.check("fail")
        for tail in ("end1", "end2"):
            self.assertIn(tail, report)
        self.check("fail", True)

    def test_infra(self):
        self.declare(self.python("exit(3)", infra_exit_codes=[3]))
        self.check("error")
        self.declare({"name": "absent", "run": ["./missing"]})
        self.check("error")
        self.declare({"name": "permission", "run": ["./tracked"]})
        self.check("error")

    def test_timeout_kills_group(self):
        child = "import signal; signal.signal(signal.SIGTERM,signal.SIG_IGN); signal.pause()"
        self.declare(self.python("import subprocess,sys; p=subprocess.Popen([sys.executable,'-c',"
                                 + repr(child) + "]); print(p.pid,flush=True); p.wait()", timeout_s=1))
        self.assertIn("超时", self.check("fail"))
        pid = int(next(self.root.glob(".git/paseo-gate/test/*/01-check.log")).read_text())
        stat = Path(f"/proc/{pid}/stat")
        if stat.exists():
            self.assertEqual(stat.read_text().split()[2], "Z")

    def test_mutation(self):
        for name, data in (("tracked", "new"), ("tracked", "again"), ("extra", "other"), ("extra", "updated")):
            self.declare(self.python(f"open('{name}','w').write('{data}')"))
            self.assertIn(name, self.check("fail"))
        self.declare(self.python("import os; os.mkdir('cache'); open('cache/out','w').write('ok')"))
        self.check("pass")

    def test_head_change_without_content_change(self):
        self.declare({"name": "new-head", "run": [
            "git", "-c", "user.email=test@example.org", "-c", "user.name=test",
            "commit", "--allow-empty", "-qm", "changed",
        ]})
        self.assertIn("HEAD 变化", self.check("fail"))

    def test_nested_cwd_and_no_shell(self):
        self.declare({"name": "literal", "run": [
            sys.executable, "-c", "import sys; print(sys.argv[1]); exit(1)", "$HOME",
        ]})
        env = os.environ.copy()
        env.pop("PLAYBOOK_WORKSPACE", None)
        env.pop("PLAYBOOK_RUN_ID", None)
        result = subprocess.run([sys.executable, RUNNER, "--local"], cwd=self.config.parent,
                                env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 1)
        self.assertIn("paseo-gate/local", result.stdout)
        self.assertIn("$HOME", result.stdout)


if __name__ == "__main__":
    unittest.main()
