"""scripts/lint_rules.py: each rule fires on a bad snippet, stays quiet on a good one."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("lint_rules", ROOT / "scripts" / "lint_rules.py")
lint = importlib.util.module_from_spec(_spec)
sys.modules["lint_rules"] = lint
_spec.loader.exec_module(lint)


def rules(rel: str, src: str) -> list[str]:
    return [v.rule for v in lint.check_source(rel, src)]


def test_subprocess_run_needs_timeout():
    assert rules("actions/x.py", "import subprocess\nsubprocess.run(['ls'])\n") == ["subprocess-timeout"]
    assert rules("actions/x.py", "import subprocess\nsubprocess.run(['ls'], timeout=3)\n") == []
    assert rules("actions/x.py", "import subprocess as sp\nsp.check_output(['ls'])\n") == ["subprocess-timeout"]
    assert rules("actions/x.py", "from subprocess import call\ncall(['ls'])\n") == ["subprocess-timeout"]


def test_popen_wait_and_communicate_need_timeout():
    bad = "import subprocess\np = subprocess.Popen(['x'])\np.wait()\n"
    assert rules("core/x.py", bad) == ["subprocess-timeout"]
    assert rules("core/x.py", bad.replace("p.wait()", "p.wait(timeout=2)")) == []
    assert rules("core/x.py", bad.replace("p.wait()", "p.communicate(b'x')")) == ["subprocess-timeout"]
    assert rules("core/x.py", bad.replace("p.wait()", "p.communicate(b'x', timeout=1)")) == []
    attr = "import subprocess\nclass A:\n    def f(self):\n        self.p = subprocess.Popen(['x'])\n        self.p.wait()\n"
    assert rules("core/x.py", attr) == ["subprocess-timeout"]
    assert rules("core/x.py", "import threading\ne = threading.Event()\ne.wait()\n") == []


def test_terminal_names():
    assert rules("actions/x.py", "T = ['kitty', '-e']\n") == ["terminal"]
    assert rules("actions/x.py", "T = ['xdg-terminal-exec']\n") == []
    assert rules("actions/x.py", '"""kitty is mentioned in a docstring."""\nX = 1\n') == []
    assert rules("actions/x.py", "T = ['kitty']  # lint-rules: allow terminal fallback list\n") == []
    assert rules("actions/x.py", "T = ['kitty']  # lint-rules: allow hyprctl wrong rule\n") == ["terminal"]


def test_hyprctl_only_in_hypr_module():
    assert rules("actions/x.py", "C = ['hyprctl', 'clients']\n") == ["hyprctl"]
    assert rules("actions/_hypr.py", "C = ['hyprctl', 'clients']\n") == []


def test_rules_file_owners():
    assert rules("actions/x.py", "P = '~/.config/kurek/rules.toml'\n") == ["rules-file"]
    assert rules("core/dream_cycle.py", "x = rules.RULES_PATH\n") == ["rules-file"]
    assert rules("core/dream_cycle.py", "x = RULES_PATH\n") == ["rules-file"]
    assert rules("core/rules.py", "RULES_PATH = '~/.config/kurek/rules.toml'\n") == []
    assert rules("actions/x.py", "P = '~/.config/kurek/camera.json'\n") == []


def test_ledger_writes():
    src = "from memory import ledger\nledger.append('fact', 't', 's')\n"
    assert rules("core/x.py", src) == ["ledger-write"]
    assert rules("actions/memory_tool.py", src) == []
    assert rules("memory/recall_index.py", src) == []
    assert rules("core/x.py", "from memory import ledger as L\nL.retract(1, 'r', 's')\n") == ["ledger-write"]
    assert rules("core/x.py", "from memory.ledger import append\nappend('f', 't', 's')\n") == ["ledger-write"]
    assert rules("core/x.py", "from memory import ledger\nledger.active()\n") == []
    assert rules("core/x.py", "items = []\nitems.append(1)\n") == []


def test_os_branches():
    assert rules("actions/x.py", "import sys\nif sys.platform == 'darwin':\n    pass\n") == ["os-branch", "os-branch"]
    assert rules("actions/x.py", "import platform\nOS = platform.system()\n") == ["os-branch"]
    assert rules("actions/x.py", "import winreg\n") == ["os-branch"]
    assert rules("actions/x.py", "OS = 'Linux'\n") == []


def test_secrets_only_via_config_manager():
    assert rules("core/x.py", "import os\nk = os.environ.get('XAI_API_KEY')\n") == ["secret-read"]
    assert rules("core/x.py", "import os\nk = os.getenv('DEEPSEEK_API_KEY', '')\n") == ["secret-read"]
    assert rules("core/x.py", "import os\nk = os.environ['KUREK_REMOTE_TOKEN']\n") == ["secret-read"]
    assert rules("core/x.py", "import os\nk = os.environ.get('HOME')\n") == []
    assert rules("memory/config_manager.py", "import os\nk = os.environ.get('XAI_API_KEY')\n") == []
    assert rules("core/x.py", "P = 'config/api_keys.json'\n") == ["secret-read"]


def test_module_level_home_only():
    assert rules("core/x.py", "from pathlib import Path\nH = Path.home()\n") == ["module-home"]
    assert rules("core/x.py", "from pathlib import Path\ndef f():\n    return Path.home()\n") == []


def test_tests_are_exempt_and_syntax_errors_ignored():
    assert rules("tests/test_x.py", "import subprocess\nsubprocess.run(['ls'])\n") == []
    assert rules("actions/x.py", "def (:\n") == []
    assert rules("scripts/lint_rules.py", "C = ['hyprctl', 'kitty']\n") == []   # the checker names every forbidden thing


def _git(cwd, *a):
    subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, timeout=30)


def test_baseline_only_new_violations_fail(tmp_path):
    (tmp_path / "actions").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "actions" / "old.py").write_text("import subprocess\nsubprocess.run(['ls'])\n")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    run = lambda *a: subprocess.run([sys.executable, str(ROOT / "scripts" / "lint_rules.py"), "--root", str(tmp_path), *a],
                                    capture_output=True, text=True, timeout=60)
    assert run().returncode == 1                       # no baseline yet: the old violation is NEW
    assert run("--update-baseline").returncode == 0
    base = json.loads((tmp_path / "scripts" / "lint_rules_baseline.json").read_text())
    assert base == {"subprocess-timeout": {"actions/old.py": 1}}
    assert run("--strict").returncode == 0             # today's violations pass
    (tmp_path / "actions" / "new.py").write_text("import subprocess\nsubprocess.run(['ls'])\n")
    _git(tmp_path, "add", "-A")
    r = run()
    assert r.returncode == 1 and "actions/new.py" in r.stderr   # a NEW violation fails
    (tmp_path / "actions" / "new.py").unlink()
    (tmp_path / "actions" / "old.py").write_text("X = 1\n")
    assert run().returncode == 0                       # fixing is fine by default
    assert run("--strict").returncode == 1             # ...but --strict wants the baseline lowered


def test_tracked_backup_files_fail(tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "core").mkdir()
    (tmp_path / "core" / "a.py.bak.1").write_text("x")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    assert [v.rule for v in lint.collect(tmp_path, None)] == ["stray-backup"]
