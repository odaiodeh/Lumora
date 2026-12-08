"""Compare installed platform/receiver Python sources with the exact local build inputs (v4)."""

import argparse
import hashlib
import json
import subprocess
from pathlib import Path

CHECK = """
import hashlib
import json
import os
import shutil
import sys
import sysconfig
from importlib.util import find_spec
from pathlib import Path

from lumora.bootstrap.receiver import ZeroVaultReceiverSettings, invoke_zero_vault_from_run_engine
from lumora.catalog import Catalog
from lumora.executions.gateway import FORBIDDEN_ZERO_VAULT_ENV_VARS
from lumora.programs import LocalProgramRuntime
from lumora.sdk import OwnedEnvironmentSpec

payload = json.load(sys.stdin)
expected = payload["files"]
is_receiver = bool(payload["is_receiver"])
site = Path(sysconfig.get_paths()["purelib"])

different = []
for name, digest in expected.items():
    target = Path(name) if name.startswith("/") else (site / name)
    if not target.is_file() or hashlib.sha256(target.read_bytes()).hexdigest() != digest:
        different.append(name)
if different:
    raise SystemExit("Missing or changed installed sources: " + ", ".join(different[:20]))

assert Catalog.__module__.startswith("lumora.catalog")
assert LocalProgramRuntime.__module__ == "lumora.programs.runtime"
assert OwnedEnvironmentSpec.__module__ == "lumora.sdk.environments"
assert invoke_zero_vault_from_run_engine.__module__ == "lumora.bootstrap.receiver"

for retired in (
    "mas",
    "unifai",
    "unifai_plugins",
    "flareward",
    "flareward_plugins",
    "lumora_plugins",
    "lumora.elements",
    "lumora.bootstrap.cli",
):
    assert find_spec(retired) is None, "Retired namespace is still installed: " + retired
assert shutil.which("mas") is None, "Replaced console command is still installed"

if is_receiver:
    # ADR-0002 S-05: Zero-Vault receiver image has zero DB drivers and zero vault env vars.
    assert find_spec("pymongo") is None, "Zero-Vault receiver must not install pymongo"
    assert find_spec("redis") is None, "Zero-Vault receiver must not install redis"
    forbidden_fields = {
        "mongo_uri",
        "mongo_database",
        "redis_url",
        "redis_uri",
        "credential_encryption_key",
        "attempt_token_signing_key",
        "secret_key",
    }
    assert not (set(ZeroVaultReceiverSettings.model_fields) & forbidden_fields)
    leaked = [k for k in os.environ if k.upper() in FORBIDDEN_ZERO_VAULT_ENV_VARS]
    assert not leaked, f"Leaked vault env vars in receiver image: {leaked!r}"

print(
    json.dumps(
        {
            "matched_python_files": len(expected),
            "retired_paths_absent": True,
            "zero_vault_verified": is_receiver,
        }
    )
)
"""


def main() -> None:
    application = Path(__file__).resolve().parents[3]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-engine", type=Path, default=application.parent / "run-engine")
    parser.add_argument("--image", action="append")
    parser.add_argument(
        "--platform",
        action="store_true",
        help="Check a production Control Plane / Temporal worker image without receiver fixtures",
    )
    arguments = parser.parse_args()
    mappings = {
        arguments.run_engine.resolve() / "src/runengine": "runengine",
        application / "packages/service-support/src/global_utils": "global_utils",
        application / "platform/src/lumora": "lumora",
        application / "platform/src/plugins": "plugins",
    }
    if not arguments.platform:
        mappings[application / "platform/tests/support"] = "/opt/test-fixtures/support"
    expected: dict[str, str] = {}
    for source, package in mappings.items():
        if not source.is_dir():
            parser.error(f"Missing build source directory: {source}")
        for path in source.rglob("*.py"):
            expected[str(Path(package) / path.relative_to(source))] = hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
    images = arguments.image or [
        "lumora-receiver:v4-m8",
        "lumora-sandbox:v4-m8",
    ]
    for name in images:
        identity = subprocess.check_output(
            ["docker", "image", "inspect", "--format", "{{.Id}}", name], text=True
        ).strip()
        result = subprocess.run(
            ["docker", "run", "--rm", "-i", "--entrypoint", "python", name, "-c", CHECK],
            input=json.dumps({"files": expected, "is_receiver": not arguments.platform}),
            text=True,
            capture_output=True,
            check=False,
        )
        if result.returncode:
            raise SystemExit(f"{name}: {result.stderr.strip()}")
        print(json.dumps({"image": name, "identity": identity, **json.loads(result.stdout)}))


if __name__ == "__main__":
    main()
