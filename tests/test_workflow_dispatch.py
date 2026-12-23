import os
import subprocess
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / ".github/workflows/scripts/dispatch-model-updated.sh"


class WorkflowDispatchTests(unittest.TestCase):
    def run_dispatch(self, pat, token, gh_exit):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            gh = path / "gh"
            gh.write_text(
                '#!/bin/sh\nprintf "%s\\n" "$GH_TOKEN" "$@" > "$CAPTURE"\n'
                'exit "$GH_EXIT"\n',
                encoding="utf-8",
            )
            gh.chmod(0o755)
            env = {
                **os.environ,
                "PATH": f"{directory}:{os.environ['PATH']}",
                "GH_PAT": pat,
                "GITHUB_TOKEN": token,
                "GH_EXIT": str(gh_exit),
                "CAPTURE": str(path / "capture"),
            }
            result = subprocess.run(
                ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=35
            )
            return result, (path / "capture").read_text(encoding="utf-8").splitlines()

    def test_pat_dispatches_after_publish(self):
        result, args = self.run_dispatch("cross-repo-token", "default-token", 0)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(args, [
            "cross-repo-token", "api", "--silent", "--method", "POST",
            "repos/eookodik/Cross-Sport-Parlay-Builder/dispatches",
            "-f", "event_type=model-updated",
        ])

    def test_default_token_failure_warns(self):
        result, args = self.run_dispatch("", "default-token", 1)
        self.assertEqual(args[0], "default-token")
        self.assertEqual(result.returncode, 0)
        self.assertIn("::warning::", result.stdout)

    def test_configured_pat_failure_fails(self):
        result, _ = self.run_dispatch("cross-repo-token", "default-token", 1)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("::error::", result.stdout)


if __name__ == "__main__":
    unittest.main()
