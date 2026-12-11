# Concept: Mukesh Kesharwani
# Contact: mukesh.kesharwani@adobe.com

import os
import re
import subprocess
from pathlib import Path


DEPLOY = Path(__file__).parents[1] / "deploy/deploy.sh"


def test_full_deploy_runs_gateway_after_physical_network_settles(tmp_path):
    source = DEPLOY.read_text()
    main = re.search(r"^main\(\) \{.*?^\}", source, re.M | re.S).group()
    names = set(re.findall(r"^    ([a-z_]+)$", main, re.M)) - {"esac", "shift"}
    declarations = "\n".join(f'{name}() {{ printf "%s\\n" "{name}"; }}' for name in set(names) | {"preflight", "log"})
    script = declarations + "\nSKIP_DEPS=0\nONLY=''\n" + main + "\nmain\n"
    result = subprocess.run(["bash"], input=script, text=True, capture_output=True, check=True)
    stages = result.stdout.splitlines()
    assert "configure_gateway" in stages
    assert "verify_gateway" in stages
    assert stages.index("configure_gateway") > stages.index("configure_wifi")
    assert stages.index("verify_gateway") > stages.index("configure_gateway")


def test_default_configure_gateway_preserves_ssh_alias_and_external_input(tmp_path):
    source = DEPLOY.read_text()
    found = re.search(r"^configure_gateway\(\) \{.*?^\}", source, re.M | re.S)
    assert found, "gateway deploy stage missing"
    # Execute only the new orchestrator with fake remote and enrollment boundaries.
    private = tmp_path / "private.yaml"
    private.write_text("synthetic: private")
    events = tmp_path / "events"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    python = bin_dir / "python3"
    python.write_text('#!/bin/sh\ncase "$1" in\n*enroll.py) printf "enrollment\\n" >> "$EVENTS";;\n*) exec "$REAL_PYTHON" "$@";;\nesac\n')
    python.chmod(0o755)
    import sys
    env = os.environ | {"PATH": str(bin_dir) + ":" + os.environ["PATH"], "REAL_PYTHON": sys.executable,
                        "EVENTS": str(events)}
    setup = f"""
set -eu
PI_HOST=pi@example.test
HOST_KEY_ALIAS=example.test
REPO_ROOT=/project
SKIP_DEPS=0
TAILSCALE_TAILNET=example.net
TAILSCALE_PASS_ENTRY=vault/api
GATEWAY_LAN_INTERFACE=''
GATEWAY_LAN_ROUTES=''
ADGUARD_REPLACE_CONFIG=0
ADGUARD_CONFIG='{private}'
log() {{ :; }}
remote_with() {{
  cat >/dev/null
  printf '%s\\n' '{{"device_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","adguard_supported":true,"backend":"docker"}}'
}}
pi_ssh() {{
  case "$*" in
    *stage-config*) cat >/dev/null; printf 'stage-private\\n' >> "$EVENTS";;
    *configure-adguard*) printf 'configure-private\\n' >> "$EVENTS";;
    *) printf 'unexpected remote command\\n' >&2; return 1;;
  esac
}}
"""
    result = subprocess.run(["bash"], input=setup + found.group() + "\nconfigure_gateway\n",
                            text=True, capture_output=True, env=env)
    assert result.returncode == 0, result.stderr
    assert events.read_text().splitlines() == ["enrollment", "stage-private", "configure-private"]
    assert "synthetic: private" not in result.stdout + result.stderr
