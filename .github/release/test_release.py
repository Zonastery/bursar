"""Exercise release recovery against local Git refs and a stub registry."""

import base64
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
TAG = "v3.0.0"


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.env = {**os.environ, "GITHUB_REF_NAME": TAG, "RUNNER_TEMP": temp.name}

    def command(self, *args, success=True):
        result = subprocess.run(args, cwd=self.directory, env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode == 0, success, f"{args}: {result.stdout}\n{result.stderr}")
        return result.stdout.strip()

    def archive(self, filename, member, content):
        data = content.encode()
        with tarfile.open(self.directory / filename, "w:gz") as archive:
            entry = tarfile.TarInfo(member)
            entry.size = len(data)
            archive.addfile(entry, io.BytesIO(data))

    def test_go_tag_recovery(self):
        self.command("git", "init", "--bare", "remote.git")
        self.command("git", "init", "-b", "main")
        self.command("git", "config", "user.name", "Release fixture")
        self.command("git", "config", "user.email", "ci@example.test")
        self.command("git", "remote", "add", "origin", str(self.directory / "remote.git"))
        self.command("git", "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "release")
        commit = self.command("git", "rev-parse", "HEAD")
        self.command("git", "-c", "tag.gpgsign=false", "tag", "-a", TAG, "-m", "root")
        self.command("git", "push", "origin", "main", f"refs/tags/{TAG}")

        core = f"refs/tags/golang/{TAG}"
        adapter = f"refs/tags/golang/integrations/googleadk/{TAG}"
        script = SCRIPTS / "go-tags.sh"
        self.command("bash", script, "check")
        self.assertEqual(self.command("git", "ls-remote", "origin", core, adapter), "")
        self.command("git", "-c", "tag.gpgsign=false", "tag", "-a", f"golang/{TAG}", "-m", "core")
        self.command("git", "push", "origin", core)
        self.command("bash", script, "publish")
        self.assertEqual(self.command("git", "ls-remote", "origin", adapter).split()[0], commit)
        self.command("bash", script, "publish")

        self.command("git", "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "different commit")
        self.command("bash", script, "publish", success=False)
        self.command("git", "push", "origin", f"+HEAD:{adapter}", f":{core}")
        self.command("git", "checkout", "--detach", commit)
        self.command("bash", script, "publish", success=False)
        self.assertEqual(self.command("git", "ls-remote", "origin", core), "")

    def test_npm_version_state(self):
        # Stub only the network boundary. Exercise tar metadata and digest comparison.
        curl = self.directory / "curl"
        curl.write_text(
            "#!/usr/bin/env python3\n"
            "import os, pathlib, sys\n"
            "pathlib.Path(sys.argv[sys.argv.index('--output') + 1]).write_text(os.environ['RESPONSE'])\n"
            "print(os.environ['HTTP_STATUS'])\n"
        )
        curl.chmod(0o755)
        self.env["PATH"] = str(self.directory) + os.pathsep + self.env["PATH"]
        tarball = self.directory / "package.tgz"
        self.archive(tarball, "package/package.json", json.dumps({"name": "@zonastery/bursar", "version": TAG[1:]}))
        script = SCRIPTS / "npm-state.sh"
        self.env.update(HTTP_STATUS="404", RESPONSE="{}")
        self.assertEqual(self.command("bash", script, tarball), "missing")
        self.env["HTTP_STATUS"] = "503"
        self.command("bash", script, tarball, success=False)
        self.env["HTTP_STATUS"] = "200"
        self.command("bash", script, tarball, success=False)
        digest = base64.b64encode(hashlib.sha512(tarball.read_bytes()).digest()).decode()
        self.env["RESPONSE"] = json.dumps({"dist": {"integrity": f"sha512-{digest}"}})
        self.assertEqual(self.command("bash", script, tarball), "published")
        self.env["RESPONSE"] = json.dumps({"dist": {"integrity": "sha512-different"}})
        self.command("bash", script, tarball, success=False)
        self.env["GITHUB_REF_NAME"] = "v3.0.1"
        self.env["HTTP_STATUS"] = "404"
        self.command("bash", script, tarball, success=False)

    def test_source_and_artifact_identity(self):
        for directory in ["python", "javascript", "golang/integrations/googleadk"]:
            (self.directory / directory).mkdir(parents=True)
        version = TAG[1:]
        core = "github.com/Zonastery/bursar/golang/v3"
        adapter = "github.com/Zonastery/bursar/golang/integrations/googleadk/v3"
        (self.directory / "python/pyproject.toml").write_text(f'[project]\nname="bursar"\nversion="{version}"\n')
        (self.directory / "javascript/package.json").write_text(
            json.dumps({"name": "@zonastery/bursar", "version": version})
        )
        (self.directory / "golang/go.mod").write_text(f"module {core}\n")
        (self.directory / "golang/integrations/googleadk/go.mod").write_text(
            f"module {adapter}\nrequire {core} {TAG}\n"
        )
        metadata = f"Metadata-Version: 2.4\nName: bursar\nVersion: {version}\n"
        with zipfile.ZipFile(self.directory / "bursar.whl", "w") as wheel:
            wheel.writestr(f"bursar-{version}.dist-info/METADATA", metadata)
        self.archive("bursar.tar.gz", f"bursar-{version}/PKG-INFO", metadata)
        script = SCRIPTS / "check-metadata.py"
        output = self.directory / "output"
        self.env["GITHUB_OUTPUT"] = str(output)
        self.command(sys.executable, script, ".")
        self.assertEqual(output.read_text(), "publish-go=true\n")
        self.archive("bursar.tar.gz", f"bursar-{version}/PKG-INFO", metadata.replace(version, "1.0.0"))
        self.command(sys.executable, script, ".", success=False)

        # Python and JavaScript v4 may ship while both Go modules remain on v3.
        self.env["GITHUB_REF_NAME"] = "v4.0.0"
        (self.directory / "python/pyproject.toml").write_text('[project]\nname="bursar"\nversion="4.0.0"\n')
        (self.directory / "javascript/package.json").write_text(
            json.dumps({"name": "@zonastery/bursar", "version": "4.0.0"})
        )
        (self.directory / "golang/integrations/googleadk/go.mod").write_text(
            f"module {adapter}\nrequire {core} v3.1.7\n"
        )
        metadata = "Metadata-Version: 2.4\nName: bursar\nVersion: 4.0.0\n"
        with zipfile.ZipFile(self.directory / "bursar.whl", "w") as wheel:
            wheel.writestr("bursar-4.0.0.dist-info/METADATA", metadata)
        self.archive("bursar.tar.gz", "bursar-4.0.0/PKG-INFO", metadata)
        output.write_text("")
        self.command(sys.executable, script, ".")
        self.assertEqual(output.read_text(), "publish-go=false\n")
        (self.directory / "golang/integrations/googleadk/go.mod").write_text(
            f"module {adapter}\nrequire {core} v3.1.6\n"
        )
        self.command(sys.executable, script, ".", success=False)
        core_v4 = core.replace("/v3", "/v4")
        adapter_v4 = adapter.replace("/v3", "/v4")
        (self.directory / "golang/go.mod").write_text(f"module {core_v4}\n")
        (self.directory / "golang/integrations/googleadk/go.mod").write_text(
            f"module {adapter_v4}\nrequire {core_v4} v4.0.0\n"
        )
        output.write_text("")
        self.command(sys.executable, script, ".")
        self.assertEqual(output.read_text(), "publish-go=true\n")


if __name__ == "__main__":
    unittest.main()
