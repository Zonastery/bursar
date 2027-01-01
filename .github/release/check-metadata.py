"""Check the stable release tag, SDK manifests and tested Python distributions."""

import json
import os
import re
import sys
import tarfile
import tomllib
import zipfile
from email.parser import BytesParser
from pathlib import Path

tag = os.environ["GITHUB_REF_NAME"]
number = r"(?:0|[1-9][0-9]*)"
if not re.fullmatch(rf"v{number}\.{number}\.{number}", tag):
    sys.exit(f"Expected a stable vX.Y.Z release tag, received {tag!r}")

version = tag[1:]
python = tomllib.loads(Path("python/pyproject.toml").read_text())["project"]
javascript = json.loads(Path("javascript/package.json").read_text())
if (python["name"], python["version"]) != ("bursar", version):
    sys.exit(f"Unexpected Python package identity for {tag}")
if (javascript["name"], javascript["version"]) != ("@zonastery/bursar", version):
    sys.exit(f"Unexpected JavaScript package identity for {tag}")

major = version.split(".")[0]
core_prefix = "github.com/Zonastery/bursar/golang"
core_mod = Path("golang/go.mod").read_text()
# Until the Go v4 follow-up lands, v4 releases publish Python and JavaScript
# only. Require the known v3 module and adapter versions; do not tag Go v4.
go_deferred = major == "4" and re.search(rf"^module[ \t]+{re.escape(core_prefix)}/v3[ \t]*$", core_mod, re.MULTILINE)
go_major = "3" if go_deferred else major
go_version = "v3.1.7" if go_deferred else tag
core = f"{core_prefix}/v{go_major}"
adapter = f"{core_prefix}/integrations/googleadk/v{go_major}"
for filename, expected in [("golang/go.mod", core), ("golang/integrations/googleadk/go.mod", adapter)]:
    go_mod = Path(filename).read_text()
    if not re.search(rf"^module[ \t]+{re.escape(expected)}[ \t]*$", go_mod, re.MULTILINE):
        sys.exit(f"{filename} must declare {expected}")
    if expected == adapter and not re.search(
        rf"^(?:require[ \t]+|[ \t]+){re.escape(core)}[ \t]+{re.escape(go_version)}(?:[ \t]|$)", go_mod, re.MULTILINE
    ):
        sys.exit(f"{filename} must require {core} {go_version}")

directory = Path(sys.argv[1])
wheels = list(directory.glob("*.whl"))
sdists = list(directory.glob("*.tar.gz"))
if len(wheels) != 1 or len(sdists) != 1:
    sys.exit("Expected exactly one tested wheel and one source distribution")
with zipfile.ZipFile(wheels[0]) as wheel:
    files = [name for name in wheel.namelist() if name.endswith(".dist-info/METADATA")]
    if len(files) != 1:
        sys.exit("Wheel must have exactly one METADATA file")
    wheel_metadata = wheel.read(files[0])
with tarfile.open(sdists[0], "r:gz") as sdist:
    files = [entry for entry in sdist.getmembers() if entry.name.count("/") == 1 and entry.name.endswith("/PKG-INFO")]
    if len(files) != 1 or not files[0].isfile():
        sys.exit("Source distribution must have exactly one root PKG-INFO file")
    sdist_metadata = sdist.extractfile(files[0]).read()
for data in (wheel_metadata, sdist_metadata):
    metadata = BytesParser().parsebytes(data)
    if (metadata["Name"], metadata["Version"]) != ("bursar", version):
        sys.exit(f"Unexpected distribution identity {metadata['Name']} {metadata['Version']} for {tag}")

if output := os.environ.get("GITHUB_OUTPUT"):
    with open(output, "a", encoding="utf-8") as file:
        file.write(f"publish-go={'false' if go_deferred else 'true'}\n")
