"""The agent package's files: root's copies outside the agent's folder, the detectors the agent imports inside it."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DETECTORS = {"detect_llama.py", "detect_lms.py", "detect_vllm.py"}
# Keeps a copy of the staged files and writes an empty package.
FPM = """#!/bin/bash
while (( $# )); do
  case "$1" in -C) cp -a "$2" "$OUT/stage"; shift ;; -p) : > "$2"; shift ;; --before-*|--after-*) cp "$2" "$OUT/"; shift ;; esac
  shift
done
"""


def test_scripts_read_from_the_share_folder(tmp_path):
    fake = tmp_path / "bin"
    fake.mkdir()
    for name, text in (("fpm", FPM), ("rpmbuild", "#!/bin/sh\n"), ("agent", "#!/bin/sh\n")):
        (fake / name).write_text(text)
        (fake / name).chmod(0o755)
    r = subprocess.run(["bash", str(REPO / "tools/packaging/build-agent-package.sh"), "--binary", str(fake / "agent"),
                        "--version", "0.0.1", "--formats", "rpm", "--out", str(tmp_path / "dist")],
                       capture_output=True, text=True, timeout=120,
                       env=dict(os.environ, OUT=str(tmp_path), PATH=f"{fake}:/usr/bin:/bin"))
    assert (tmp_path / "stage").is_dir(), r.stdout + r.stderr
    share, own = tmp_path / "stage/usr/share/llm-systems-agent", tmp_path / "stage/opt/llm-systems-agent"
    templates = {"llm-svcconfig-apply.sh.tmpl", "llm-systems-agent.sudoers.tmpl"}
    assert {f.name for f in share.iterdir()} == DETECTORS | templates | {"agent_config.yaml.example"}
    assert {f.name for f in (own / "install").iterdir()} == DETECTORS
    for f in share.iterdir():
        src = REPO / "agent" / ("install" if f.name != "agent_config.yaml.example" else "") / f.name
        assert f.read_bytes() == src.read_bytes() and f.stat().st_mode & 0o777 == 0o644
    assert share.stat().st_mode & 0o777 == 0o755
    for script in tmp_path.glob("rpm-*.esc"):
        assert "LLMSYS_AGENT_DIR/install/" not in script.read_text()
