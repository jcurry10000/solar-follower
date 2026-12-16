"""The package layout: the repository root is found, and every module that a service file,
a provisioning script or the docs start with `python3 -m` exists.

A wrong root means the environment file is not found, the unit's DevCode is missing, and
every service crash-loops under Restart=always. A wrong module path means a dead service.
"""
import glob, importlib.util, os, re, sys, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "src"))
from solar_follower.common import env  # noqa: E402

MODULE_RE = re.compile(r"python3?\s+(?:-\w+\s+)*-m\s+([A-Za-z_][\w.]*)")


def _text_files():
    root = env.repo_root()
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x not in (".git", "__pycache__", ".venv")]
        for f in files:
            p = os.path.join(d, f)
            if f.startswith("." + "env") or f.endswith((".png", ".jpg", ".db", ".pyc")):
                continue
            yield p


class OldRepositoryName(unittest.TestCase):
    def test_no_file_names_the_old_repository(self):
        # The driver's own protocol notes may tell the project's history; nothing else may.
        allowed = {os.path.join("docs", "drivers", "pomcube-protocol.md"),
                   os.path.join("tests", "test_layout.py")}
        bad = []
        for p in _text_files():
            rel = os.path.relpath(p, env.repo_root())
            if rel in allowed:
                continue
            try:
                text = open(p, encoding="utf-8").read()
            except (UnicodeDecodeError, OSError):
                continue
            if "pomcube-local" in text:
                bad.append(rel)
        self.assertEqual(bad, [])


class Layout(unittest.TestCase):
    def test_repo_root_is_the_folder_with_pyproject(self):
        self.assertEqual(os.path.realpath(env.repo_root()), os.path.realpath(ROOT))
        self.assertTrue(os.path.exists(os.path.join(env.repo_root(), "pyproject.toml")))

    def test_every_python_m_module_named_in_units_scripts_and_docs_exists(self):
        files = (glob.glob(os.path.join(ROOT, "deploy", "**", "*"), recursive=True)
                 + glob.glob(os.path.join(ROOT, "docs", "**", "*.md"), recursive=True)
                 + [os.path.join(ROOT, n) for n in ("README.md", "CONTRIBUTING.md")])
        seen = 0
        for path in files:
            if not os.path.isfile(path):
                continue
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read()
            for mod in MODULE_RE.findall(text):
                if mod in ("pip", "unittest", "venv", "compileall", "http"):
                    continue
                seen += 1
                with self.subTest(file=os.path.relpath(path, ROOT), module=mod):
                    self.assertIsNotNone(importlib.util.find_spec(mod), mod)
        self.assertGreater(seen, 5)

    def test_no_old_package_name_is_left(self):
        old = re.compile(r"pomcube_(common|control|logger|adaptive|climate|ev|report)\b")
        hits = []
        for dp, dn, fn in os.walk(ROOT):
            dn[:] = [d for d in dn if d not in (".git", "__pycache__")]
            for f in fn:
                p = os.path.join(dp, f)
                try:
                    with open(p, encoding="utf-8") as fh:
                        for i, line in enumerate(fh, 1):
                            if old.search(line):
                                hits.append(f"{os.path.relpath(p, ROOT)}:{i}")
                except (UnicodeDecodeError, OSError):
                    continue
        hits = [h for h in hits if not h.startswith("tests/test_layout.py")]
        self.assertEqual(hits, [])


if __name__ == "__main__":
    unittest.main()
