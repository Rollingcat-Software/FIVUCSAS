import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "deploy-site-release.sh"
BASH = shutil.which("bash")

FAKE_DOCKER = """#!/usr/bin/env bash
set -u
echo "docker $*" >> "$FAKE_LOG"
action=""
file=""
prev=""
for arg in "$@"; do
  if [ "$prev" = "-f" ]; then file="$arg"; fi
  case "$arg" in
    build|up) action="$arg" ;;
  esac
  prev="$arg"
done
if [ "$action" = "build" ] && [ -n "${FAKE_DOCKER_FAIL_BUILD_MATCH:-}" ]; then
  case "$file" in
    *"$FAKE_DOCKER_FAIL_BUILD_MATCH"*) echo "fake docker: build failed" >&2; exit 1 ;;
  esac
fi
if [ "$action" = "up" ] && [ -n "${FAKE_DOCKER_FAIL_UP_MATCH:-}" ]; then
  case "$file" in
    *"$FAKE_DOCKER_FAIL_UP_MATCH"*) echo "fake docker: up failed" >&2; exit 1 ;;
  esac
fi
exit 0
"""

FAKE_CURL = """#!/usr/bin/env bash
set -u
echo "curl $*" >> "$FAKE_LOG"
if [ "${FAKE_CURL_MODE:-ok}" = "fail" ]; then
  exit 22
fi
exit 0
"""


def _posix(path):
    return path.as_posix()


@unittest.skipIf(BASH is None, "bash is required")
class DeploySiteReleaseTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self._write_tool("docker", FAKE_DOCKER)
        self._write_tool("curl", FAKE_CURL)
        self.site = self.root / "landing-website"
        self.releases = self.site / "releases"
        self.releases.mkdir(parents=True)
        self.log = self.root / "calls.log"

    def tearDown(self):
        self._tmp.cleanup()

    def _write_tool(self, name, body):
        path = self.bin / name
        path.write_text(body, encoding="utf-8", newline="\n")
        path.chmod(0o755)

    def _make_release(self, release_id, marker):
        release = self.releases / release_id
        (release / "dist").mkdir(parents=True)
        for name in ("Dockerfile", "nginx.conf", ".dockerignore", "docker-compose.prod.yml"):
            (release / name).write_text(f"# {marker}\n", encoding="utf-8")
        (release / "dist" / "index.html").write_text(f"<h1>{marker}</h1>\n", encoding="utf-8")
        return release

    def _set_current(self, release_id):
        (self.site / "CURRENT").write_text(f"releases/{release_id}\n", encoding="utf-8")

    def _current(self):
        current = self.site / "CURRENT"
        if not current.exists():
            return None
        return current.read_text(encoding="utf-8").strip()

    def _calls(self):
        if not self.log.exists():
            return []
        return self.log.read_text(encoding="utf-8").splitlines()

    def _run(self, release_id="new-release", env_extra=None):
        env = os.environ.copy()
        env["PATH"] = f"{_posix(self.bin)}{os.pathsep}{env.get('PATH', '')}"
        env["FAKE_LOG"] = _posix(self.log)
        if env_extra:
            env.update(env_extra)
        command = [
            BASH,
            _posix(SCRIPT),
            "--site-dir",
            _posix(self.site),
            "--release",
            release_id,
            "--domain",
            "fivucsas.com",
            "--health-retries",
            "1",
            "--health-interval",
            "0",
            "--require",
            "dist/index.html",
        ]
        return subprocess.run(command, env=env, capture_output=True, text=True)

    def test_deploy_WhenBuildAndHealthPass_ShouldSwapToNewReleaseAndKeepPrevious(self):
        self._make_release("previous-release", "old")
        self._make_release("new-release", "new")
        self._set_current("previous-release")
        (self.site / "docker-compose.prod.migrated.yml").write_text(
            "services: {}\n", encoding="utf-8"
        )

        result = self._run()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self._current(), "releases/new-release")
        self.assertTrue(
            (self.releases / "previous-release" / "dist" / "index.html").is_file()
        )
        self.assertIn(
            "<h1>new</h1>",
            (self.releases / "new-release" / "dist" / "index.html").read_text(
                encoding="utf-8"
            ),
        )
        calls = self._calls()
        builds = [c for c in calls if c.split()[-1] == "build"]
        self.assertEqual(len(builds), 1)
        self.assertIn("releases/new-release/docker-compose.prod.yml", builds[0])
        self.assertIn("docker-compose.prod.migrated.yml", builds[0])
        self.assertIn("-p landing-website", builds[0])
        self.assertTrue(any(" up " in f" {c} " for c in calls))
        self.assertFalse(any("releases/previous-release" in c for c in calls))
        self.assertTrue(any("--resolve fivucsas.com:443:127.0.0.1" in c for c in calls))

    def test_deploy_WhenBuildFails_ShouldKeepPreviousReleaseCurrent(self):
        self._make_release("previous-release", "old")
        self._make_release("new-release", "new")
        self._set_current("previous-release")

        result = self._run(env_extra={"FAKE_DOCKER_FAIL_BUILD_MATCH": "new-release"})

        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self._current(), "releases/previous-release")
        calls = self._calls()
        self.assertTrue(
            any(
                c.split()[-1] == "build" and "releases/new-release" in c
                for c in calls
            )
        )
        self.assertFalse(any(" up " in f" {c} " for c in calls))
        self.assertFalse(any("releases/previous-release" in c for c in calls))
        self.assertIn("build failed", result.stdout + result.stderr)

    def test_deploy_WhenHealthCheckFails_ShouldRestoreAndRestartPreviousRelease(self):
        self._make_release("previous-release", "old")
        self._make_release("new-release", "new")
        self._set_current("previous-release")

        result = self._run(env_extra={"FAKE_CURL_MODE": "fail"})

        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self._current(), "releases/previous-release")
        calls = self._calls()
        builds = [c for c in calls if c.split()[-1] == "build"]
        self.assertEqual(len(builds), 2)
        self.assertIn("releases/new-release/docker-compose.prod.yml", builds[0])
        self.assertIn("releases/previous-release/docker-compose.prod.yml", builds[1])
        new_up = [
            c for c in calls if " up " in f" {c} " and "releases/new-release" in c
        ]
        previous_up = [
            c
            for c in calls
            if " up " in f" {c} " and "releases/previous-release" in c
        ]
        self.assertEqual(len(new_up), 1)
        self.assertEqual(len(previous_up), 1)
        self.assertIn("restored", result.stdout + result.stderr)

    def test_deploy_WhenRequiredFileMissing_ShouldFailBeforeSwapping(self):
        self._make_release("previous-release", "old")
        new_release = self._make_release("new-release", "new")
        (new_release / "dist" / "index.html").unlink()
        self._set_current("previous-release")

        result = self._run()

        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self._current(), "releases/previous-release")
        self.assertEqual(self._calls(), [])
        self.assertIn("missing dist/index.html", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
