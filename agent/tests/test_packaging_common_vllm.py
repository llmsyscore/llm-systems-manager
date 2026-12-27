"""vLLM in the package maintainer scripts: the shell test, the call order and the shipped files."""
import pathlib
import re
import shutil
import subprocess

import pytest

PACKAGING = pathlib.Path(__file__).resolve().parents[2] / "tools/packaging"
SCRIPT = PACKAGING / "tests/test_agent_common_vllm.sh"


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash required")
def test_common_sh_vllm_cases():
    r = subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True, timeout=90)
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.parametrize("name", ["deb/postinst", "rpm/post"])
def test_both_post_install_scripts_detect_vllm_last(name):
    text = (PACKAGING / "agent/scripts" / name).read_text()
    calls = re.findall(r"^\s*(llmsys_agent_(?:detect_\w+|configure))\b", text, re.M)
    assert calls[:4] == ["llmsys_agent_detect_llama", "llmsys_agent_detect_lms", "llmsys_agent_detect_vllm",
                         "llmsys_agent_configure"]


def test_configure_gives_log_access_after_the_config_and_before_the_service_step():
    text = (PACKAGING / "agent/scripts/common.sh").read_text()
    body = text[text.index("llmsys_agent_configure() {"):]
    assert body.index("  llmsys_agent_write_config\n") < body.index('  llmsys_agent_journal_access "$upgrade"\n') \
        < body.index("  llmsys_systemd_ready || return 0\n")


def test_package_ships_every_detector():
    text = (PACKAGING / "build-agent-package.sh").read_text()
    m = re.search(r"^for f in (.*); do\n\s+install -m 0644 \"\$REPO_ROOT/agent/install/\$f\"", text, re.M)
    assert m and {"detect_llama.py", "detect_lms.py", "detect_vllm.py"} <= set(m.group(1).split())
