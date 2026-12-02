#!/bin/sh
# Build a new private browser image; install.py accepts its completed path.
set -eu
if [ "$(id -u)" != 0 ] || [ "$#" != 1 ]; then
    echo 'Usage (as root): build-rootfs.sh /absolute/path/to/new-rootfs' >&2
    exit 2
fi
case "$1" in /*) ;; *) exit 2 ;; esac
root=$1
test ! -e "$root" || { echo 'Choose a new rootfs path.' >&2; exit 1; }
mkdir -m 755 "$root"
debootstrap --variant=minbase --keyring="${DEBIAN_ARCHIVE_KEYRING:-/usr/share/keyrings/debian-archive-keyring.gpg}" \
    --include=ca-certificates trixie "$root" https://deb.debian.org/debian
cat > "$root/etc/apt/sources.list" <<'REPOS'
deb https://deb.debian.org/debian trixie main
deb https://deb.debian.org/debian-security trixie-security main
REPOS
printf '#!/bin/sh\nexit 101\n' > "$root/usr/sbin/policy-rc.d"
chmod 755 "$root/usr/sbin/policy-rc.d"
chroot "$root" /usr/bin/apt-get update
chroot "$root" /usr/bin/env DEBIAN_FRONTEND=noninteractive /usr/bin/apt-get -y --no-install-recommends install \
    chromium chromium-sandbox tigervnc-standalone-server novnc python3 fonts-liberation fonts-noto-cjk
chroot "$root" /usr/bin/apt-get clean
# Resolve any distro symlinks from inside the image before serving assets.
chroot "$root" /bin/sh -ec 'mkdir -p /opt/novnc; cp -RL /usr/share/novnc/core /usr/share/novnc/vendor /opt/novnc/; test -f /opt/novnc/core/rfb.js'
mkdir -p "$root/opt/desktop" "$root/profile" "$root/bridge" "$root/egress" "$root/control" "$root/etc/chromium/policies/managed"
touch "$root/etc/chromium/policies/managed/maintenance.json"
echo "Browser image ready: $root"
