import os
import shutil
import subprocess
import tempfile
import time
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
  if [ "$prev" = "-f" ]; then
    case "$arg" in
      */docker-compose.prod.yml) file="$arg" ;;
    esac
  fi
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
if [ -n "${FAKE_DOCKER_HOLD_FILE:-}" ] && [ ! -f "$FAKE_DOCKER_HOLD_FILE" ]; then
  while [ ! -f "$FAKE_DOCKER_HOLD_FILE" ]; do sleep 0.1; done
fi
if [ -n "${FAKE_DOCKER_TERM_ON:-}" ] && [ "$action" = "$FAKE_DOCKER_TERM_ON" ]; then
  case "$file" in
    *"${FAKE_DOCKER_TERM_MATCH:-}"*)
      kill -TERM "$PPID" 2>/dev/null || true
      sleep 0.5
      exit 0
      ;;
  esac
fi
if [ "$action" = "up" ] && [ -n "${FAKE_STATE:-}" ] && [ -n "$file" ]; then
  basename "$(dirname "$file")" > "$FAKE_STATE"
fi
exit 0
"""

FAKE_CURL = """#!/usr/bin/env bash
set -u
echo "curl $*" >> "$FAKE_LOG"
url="${!#}"
domain="${url#https://}"
domain="${domain%%/*}"
state_id=""
if [ -n "${FAKE_STATE:-}" ] && [ -f "$FAKE_STATE" ]; then
  state_id=$(tr -d '[:space:]' < "$FAKE_STATE")
fi
if [ "${FAKE_CURL_MODE:-ok}" = "fail" ]; then
  printf 'unhealthy\\n%s' "503"
  exit 0
fi
if [ -n "${FAKE_CURL_FAIL_RELEASE:-}" ] && [ "$state_id" = "$FAKE_CURL_FAIL_RELEASE" ]; then
  printf 'unhealthy\\n%s' "503"
  exit 0
fi
if [ -z "$state_id" ]; then
  printf 'no release\\n%s' "200"
  exit 0
fi
printf '<!-- fivucsas-release:%s:%s -->\\n%s' "$domain" "$state_id" "200"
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
        self.state = self.root / "running-release"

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
        (release / "dist" / "index.html").write_text(
            f"<html><head><title>{marker}</title></head><body>{marker}</body></html>\n",
            encoding="utf-8",
        )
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

    def _env(self, env_extra=None):
        env = os.environ.copy()
        env["PATH"] = f"{_posix(self.bin)}{os.pathsep}{env.get('PATH', '')}"
        env["FAKE_LOG"] = _posix(self.log)
        env["FAKE_STATE"] = _posix(self.state)
        if env_extra:
            env.update(env_extra)
        return env

    def _command(self, release_id):
        return [
            BASH,
            _posix(SCRIPT),
            "--site-dir",
            _posix(self.site),
            "--release",
            release_id,
            "--domain",
            "fivucsas.com",
            "--project",
            "landing-website",
            "--index",
            "dist/index.html",
            "--health-retries",
            "1",
            "--health-interval",
            "0",
            "--require",
            "dist/index.html",
        ]

    def _run(self, release_id="new-release", env_extra=None, timeout=30):
        return subprocess.run(
            self._command(release_id),
            env=self._env(env_extra),
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def _output(self, result):
        return result.stdout + result.stderr

    def test_deploy_WhenBuildAndHealthPass_ShouldPointCurrentOnlyAfterHealth(self):
        self._make_release("previous-release", "old")
        new_release = self._make_release("new-release", "new")
        self._set_current("previous-release")
        (self.site / "docker-compose.prod.migrated.yml").write_text(
            "services: {}\n", encoding="utf-8"
        )

        result = self._run()

        self.assertEqual(result.returncode, 0, self._output(result))
        self.assertEqual(self._current(), "releases/new-release")
        self.assertEqual(self.state.read_text(encoding="utf-8").strip(), "new-release")
        page = (new_release / "dist" / "index.html").read_text(encoding="utf-8")
        marker = "fivucsas-release:fivucsas.com:new-release"
        self.assertIn(marker, page)
        self.assertLess(page.index(marker), page.index("</head>"))
        self.assertTrue(
            (self.releases / "previous-release" / "dist" / "index.html").is_file()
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
        self.assertIn("release marker matched", self._output(result))

    def test_deploy_WhenBuildFails_ShouldLeavePreviousCurrentAndUntouched(self):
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
        self.assertIn("build failed", self._output(result))

    def test_deploy_WhenHealthCheckFails_ShouldRestoreAndHealthCheckPrevious(self):
        self._make_release("previous-release", "old")
        self._make_release("new-release", "new")
        self._set_current("previous-release")

        result = self._run(env_extra={"FAKE_CURL_FAIL_RELEASE": "new-release"})

        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self._current(), "releases/previous-release")
        self.assertEqual(self.state.read_text(encoding="utf-8").strip(), "previous-release")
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
        self.assertIn("restored and healthy", self._output(result))
        previous_page = (
            self.releases / "previous-release" / "dist" / "index.html"
        ).read_text(encoding="utf-8")
        self.assertIn("fivucsas-release:fivucsas.com:previous-release", previous_page)

    def test_deploy_WhenStartFails_ShouldRestoreAndHealthCheckPrevious(self):
        self._make_release("previous-release", "old")
        self._make_release("new-release", "new")
        self._set_current("previous-release")
        self.state.write_text("previous-release\n", encoding="utf-8")

        result = self._run(env_extra={"FAKE_DOCKER_FAIL_UP_MATCH": "new-release"})

        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self._current(), "releases/previous-release")
        self.assertEqual(self.state.read_text(encoding="utf-8").strip(), "previous-release")
        calls = self._calls()
        builds = [c for c in calls if c.split()[-1] == "build"]
        self.assertEqual(len(builds), 2)
        self.assertIn("releases/new-release/docker-compose.prod.yml", builds[0])
        self.assertIn("releases/previous-release/docker-compose.prod.yml", builds[1])
        previous_up = [
            c
            for c in calls
            if " up " in f" {c} " and "releases/previous-release" in c
        ]
        self.assertEqual(len(previous_up), 1)
        self.assertIn("start failed", self._output(result))
        self.assertIn("restored and healthy", self._output(result))

    def test_deploy_WhenSignalledDuringStart_ShouldRollBackAndLeavePreviousCurrent(self):
        self._make_release("previous-release", "old")
        self._make_release("new-release", "new")
        self._set_current("previous-release")
        self.state.write_text("previous-release\n", encoding="utf-8")

        result = self._run(
            env_extra={
                "FAKE_DOCKER_TERM_ON": "up",
                "FAKE_DOCKER_TERM_MATCH": "new-release",
            }
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self._current(), "releases/previous-release")
        self.assertEqual(self.state.read_text(encoding="utf-8").strip(), "previous-release")
        calls = self._calls()
        previous_up = [
            c
            for c in calls
            if " up " in f" {c} " and "releases/previous-release" in c
        ]
        self.assertEqual(len(previous_up), 1)
        self.assertIn("interrupted", self._output(result))
        self.assertIn("restored and healthy", self._output(result))

    def test_deploy_WhenLegacyPlainFolderFirstRun_ShouldSnapshotLayoutAsPrevious(self):
        for name in ("Dockerfile", "nginx.conf", ".dockerignore", "docker-compose.prod.yml"):
            (self.site / name).write_text(f"# legacy {name}\n", encoding="utf-8")
        (self.site / "dist").mkdir()
        (self.site / "dist" / "index.html").write_text(
            "<html><head><title>legacy</title></head><body>legacy</body></html>\n",
            encoding="utf-8",
        )
        self._make_release("new-release", "new")

        result = self._run()

        self.assertEqual(result.returncode, 0, self._output(result))
        self.assertEqual(self._current(), "releases/new-release")
        legacy_dirs = list(self.releases.glob("legacy-*"))
        self.assertEqual(len(legacy_dirs), 1)
        self.assertTrue((legacy_dirs[0] / "Dockerfile").is_file())
        self.assertIn(
            "legacy",
            (legacy_dirs[0] / "dist" / "index.html").read_text(encoding="utf-8"),
        )
        self.assertIn("captured the existing layout", self._output(result))

    def test_deploy_WhenRequiredFileMissing_ShouldFailBeforeDocker(self):
        self._make_release("previous-release", "old")
        new_release = self._make_release("new-release", "new")
        (new_release / "dist" / "index.html").unlink()
        self._set_current("previous-release")

        result = self._run()

        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self._current(), "releases/previous-release")
        self.assertEqual(self._calls(), [])
        self.assertIn("missing dist/index.html", self._output(result))

    def test_deploy_WhenTwoRunAtOnce_ShouldRejectTheSecondWithTheLockHeld(self):
        self._make_release("previous-release", "old")
        self._make_release("new-release", "new")
        self._make_release("second-release", "second")
        self._set_current("previous-release")
        hold = self.root / "hold"
        first = subprocess.Popen(
            self._command("new-release"),
            env=self._env({"FAKE_DOCKER_HOLD_FILE": _posix(hold)}),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 10
            reached_build = False
            while time.monotonic() < deadline:
                if self.log.exists() and any(
                    line.rstrip().endswith(" build")
                    for line in self.log.read_text(encoding="utf-8").splitlines()
                ):
                    reached_build = True
                    break
                time.sleep(0.05)
            if not reached_build:
                first.kill()
                self.fail("first deploy did not reach build")

            second = self._run("second-release", timeout=10)

            self.assertNotEqual(second.returncode, 0)
            self.assertIn("another deploy", self._output(second))
            self.assertEqual(self._current(), "releases/previous-release")
            hold.write_text("go", encoding="utf-8")
            out, err = first.communicate(timeout=20)
            self.assertEqual(first.returncode, 0, out + err)
            self.assertEqual(self._current(), "releases/new-release")
        finally:
            if first.poll() is None:
                first.kill()
                first.communicate()

    def test_deploy_WhenOlderReleasesExist_ShouldKeepThreeNewestAndPruneOthers(self):
        self._make_release("previous-release", "old")
        old2 = self._make_release("old-release-2", "old2")
        old1 = self._make_release("old-release-1", "old1")
        new = self._make_release("new-release", "new")
        self._set_current("previous-release")
        base = time.time() - 1000
        timestamps = {
            old1: base,
            old2: base + 10,
            self.releases / "previous-release": base + 20,
            new: base + 30,
        }
        for path, ts in timestamps.items():
            os.utime(path, (ts, ts))

        result = self._run()

        self.assertEqual(result.returncode, 0, self._output(result))
        self.assertEqual(self._current(), "releases/new-release")
        self.assertFalse(old1.exists())
        self.assertTrue(old2.exists())
        self.assertTrue((self.releases / "previous-release").exists())
        self.assertTrue(new.exists())
        self.assertIn("pruning old release old-release-1", self._output(result))


if __name__ == "__main__":
    unittest.main()
