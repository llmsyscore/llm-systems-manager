"""Runs a shell script as root of a throwaway system: a user namespace with its own /etc, /opt, /usr/local, /run and /tmp.

Nothing outside is changed. The repo is at /repo (read-only), systemctl and visudo are stubs, sudo -u goes through runuser.
Users: svc (the agent's user) and other. available() is False where namespaces are not allowed.
"""
from __future__ import annotations

import functools
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
_UNSHARE = ["unshare", "--map-root-user", "--map-auto", "--mount", "--pid", "--fork", "--mount-proc"]

_SETUP = r"""
set -euo pipefail
PATH=/usr/sbin:/usr/bin:/sbin:/bin
umask 022
R=/mnt
mount -t tmpfs -o mode=755 box $R
mkdir -p $R/{usr,proc,dev,etc,opt,run,tmp,repo,root,home/svc,srv,var/lib,var/log}
for l in bin sbin lib lib64; do
  if [ -L /$l ]; then ln -s "$(readlink /$l)" $R/$l; elif [ -d /$l ]; then mkdir $R/$l; mount --rbind /$l $R/$l; fi
done
mount --rbind /usr $R/usr
mount -t tmpfs -o mode=755 local $R/usr/local
mount --rbind /proc $R/proc
mount --bind "$1" $R/repo
mount -o remount,bind,ro $R/repo
for d in null zero random urandom; do : > $R/dev/$d; mount --bind /dev/$d $R/dev/$d; done
ln -s /proc/self/fd $R/dev/fd
chmod 1777 $R/tmp
chmod 700 $R/root
printf 'root:x:0:0::/root:/bin/bash\nsvc:x:500:500::/home/svc:/bin/bash\nother:x:501:501::/:/bin/bash\nnobody:x:65534:65534::/:/bin/false\n' > $R/etc/passwd
printf 'root:x:0:\nsvc:x:500:\nother:x:501:\nnogroup:x:65534:\n' > $R/etc/group
printf 'passwd: files\ngroup: files\n' > $R/etc/nsswitch.conf
mkdir -p $R/etc/pam.d $R/etc/sudoers.d $R/etc/systemd/system $R/usr/local/{bin,sbin}
printf 'auth sufficient pam_rootok.so\naccount required pam_permit.so\nsession required pam_permit.so\n' > $R/etc/pam.d/runuser
[ ! -e /etc/alternatives ] || cp -a /etc/alternatives $R/etc/ 2>/dev/null || true
chown 500:500 $R/home/svc
printf '#!/bin/sh\necho "$*" >> /run/systemctl\n' > $R/usr/local/bin/systemctl
printf '#!/bin/sh\nexit 0\n' > $R/usr/local/bin/visudo
cat > $R/usr/local/bin/sudo <<'EOF'
#!/bin/bash
[ "$1" = -v ] && exit 0
if [ "$1" = -u ]; then u="$2"; shift 2; exec runuser -u "$u" -- "$@"; fi
exec "$@"
EOF
chmod 755 $R/usr/local/bin/*
cat > $R/run/script
cd $R/root
exec chroot $R /usr/bin/env -i PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin HOME=/root LANG=C.UTF-8 \
  LLMSYS_IGNORE_NATIVE_PACKAGE=1 LLMSYS_TELEMETRY=0 CI=1 bash -c 'cd /root; umask 022; exec bash /run/script </dev/null'
"""


def box(script: str, timeout: int = 180) -> subprocess.CompletedProcess:
    """Runs a bash script (set -euo pipefail) in the box, in /root."""
    return subprocess.run([*_UNSHARE, "bash", "-c", _SETUP, "box", str(REPO)], input="set -euo pipefail\n" + script,
                          capture_output=True, text=True, timeout=timeout)


@functools.lru_cache(maxsize=None)
def available() -> bool:
    try:
        r = box("runuser -u svc -- id -u", 60)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0 and r.stdout == "500\n"
