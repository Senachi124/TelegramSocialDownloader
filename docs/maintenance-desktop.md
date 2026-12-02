# Server-side sign-in for maintenance operators

Open the assigned account’s browser from the signed-in maintenance page. The page streams Chromium running on the server. Sign in on the provider’s own website, complete its verification prompts and check the account identity shown there. The web application enforces owner-only or delegated access for the selected account. Keep passwords and verification codes out of chat and links.

The installer provisions four independent accounts per platform by default. Slot one on each platform keeps the original profile in place. Closing the viewer closes Chromium, releases its permit and keeps the profile for the next opening. The provider decides when to refresh the login or require another sign-in. Device-bound passkeys may require another verification method offered by the provider. [Chromium profile documentation](https://chromium.googlesource.com/chromium/src/+/HEAD/docs/user_data_dir.md) · [Google sign-in requirements](https://support.google.com/accounts/answer/7675428)

The viewer supports interactive sign-in and normal website operations. Chromium’s file picker and file downloads are disabled. A separately installed account operation service can use the selected profile with the application’s stock client. This requires a matching application release supporting profile-bound requests. Existing HTTPS cookie-import and credential-broker jobs retain their own account records.

## Install on Linux

Use a Linux host with systemd, functioning unprivileged Chromium sandbox support, an active web Unix socket, and a TLS reverse proxy. The installer targets Debian or Ubuntu hosts with `debootstrap`, `debian-archive-keyring`, `ca-certificates` and `python3-aiohttp`. Keep a few GiB free for each browser image. Build a fresh image on a root-owned local filesystem. Existing instances can continue to use their previous image during the build. The script checks the Debian archive signatures and installs security updates from `trixie-security`.

```sh
sudo install -d -m 0755 /var/lib/telegram-maintenance/images
sudo sh deploy/maintenance/build-rootfs.sh /var/lib/telegram-maintenance/images/trixie-01
sudo python3 -B deploy/maintenance/install.py --check \
  --rootfs /var/lib/telegram-maintenance/images/trixie-01 \
  --origin https://telegram.example.org --base /media-bot/ \
  --web-socket /run/telegram-social-web/web.sock
sudo python3 -B deploy/maintenance/install.py \
  --rootfs /var/lib/telegram-maintenance/images/trixie-01 \
  --origin https://telegram.example.org --base /media-bot/ \
  --web-socket /run/telegram-social-web/web.sock
```

Use the instance’s actual HTTPS origin, base, and web socket path. `--proxy-group` grants nginx access to the gateway socket. `--web-group` grants the gateway access to the application socket. Both default to `www-data`. The web application must support `GET <base>maintenance/desktop-auth/{slot}` and return 204 only while the supplied web session authorizes that exact slot. `--check` validates local inputs and dependencies. When Ubuntu restricts unprivileged user namespaces, installation loads an AppArmor profile for the dedicated service and its root-owned image binary. [Chromium AppArmor guidance](https://chromium.googlesource.com/chromium/src/+/main/docs/security/apparmor-userns-restrictions.md)

Include `/etc/telegram-maintenance/nginx-location.conf` in the existing **HTTPS** virtual host, validate with `nginx -t` and reload through the instance’s deployment procedure. Each account has its own path, such as `/media-bot/maintenance/desktop/youtube/` or `/media-bot/maintenance/desktop/youtube-2/`. Use the links from the signed-in maintenance page. Both the page and the WebSocket require the authorized web session. URLs with query parameters are rejected. [noVNC deployment](https://novnc.com/noVNC/docs/EMBEDDING.html)

The desktop nginx location sends one Content Security Policy for the viewer and its WebSocket. A portal can keep a stricter policy on its other pages. If the virtual host sets site-specific response headers such as HSTS, repeat those site-specific headers in the desktop location. Check the public viewer response for a single policy allowing same-origin scripts and the configured WSS origin.

## Account inventory and native operations

The installer publishes root-owned `/etc/telegram-maintenance/profiles.json` with the public slot ID, platform and display label. The web application's `MEDIA_BOT_MAINTENANCE_PROFILES` should refer to this manifest. Each slot has a dedicated Linux UID, a mode-0700 data directory under `/var/lib/telegram-maintenance` and a fixed egress policy. Keep each assigned provider identity in its own slot. Use `--profiles-per-platform N` to set the count, between 1 and 32. On a matching installation, repeat the same deployment options with `--expand-only --profiles-per-platform N` to add new slots while existing viewers are open. Shrinking the registry requires a separate decommission procedure.

To enable private downloader requests, add `--app-python /opt/private-media-bot/current/.venv/bin/python --worker-group mediabot` to the installer commands. This option requires systemd 257+, host FFmpeg/ffprobe, the release Deno binary at `tools/deno` (or `--deno /absolute/path`) and a root-owned release venv with the supported profile service installed. The ordinary standalone desktop install requires none of these operation settings.

Each socket `/run/tsm-profile-ops/<slot>.sock` is mode 0660 and owned by root and the configured worker group. The service validates the caller's effective GID, inherits the listening FD, and executes as the selected profile's UID. The sandbox mounts that single profile read-only, the platform egress socket, one shared operation lock and the trusted runtime. It has private network and PID namespaces and a fresh 512 MiB tmpfs for all temporary inputs and outputs combined. One operation can hold the lock at a time. A media conversion can require space for its input streams and its final file. A new service activation discards the old scratch area.

The installer creates one random 32-byte identity-comparison key per operation slot in the root-only directory `/etc/telegram-maintenance/identity-keys`. Each key is mode 0440, owned by root and its slot group, and mounted read-only as `/profile-identity.key` only for that slot's operation. Reinstallation preserves the key and rejects unexpected permissions. Losing the key requires the account owner to verify and relink any identity derived from it. Keep key material out of catalog exports, logs and issue reports.

## Runtime and verification

- `/run/tsm-gateway/web.sock` is the nginx upstream. The gateway validates the public Host, HTTPS transport declaration and WebSocket Origin. It checks the application session before the RFB connection and again every two seconds during viewing. A two-second timeout or a failed authorization ends the stream. Access logging on this location is off.
- Up to two different profiles can open concurrently, with one viewer per profile. Admission checks for at least 1.5 GiB of available RAM and 5 GiB of free profile disk space. Browser and operation units share a 2 GiB cgroup with a 1600 MiB memory-pressure threshold. The original two units keep their local listeners. Additional browsers use socket activation and exit after the viewer disconnects. A busy or unavailable desktop can be reopened after the other operator closes it or resources become available.
- A dedicated per-platform proxy accepts only HTTPS CONNECT to the configured first-party allowlist. It validates DNS results as public addresses and connects to the validated address. A private network namespace blocks direct connections from Chromium to the host, LAN and cloud metadata. Chromium verifies the provider’s TLS certificate. The site may request another first-party origin as its login flow evolves; review that domain before changing the allowlist.
- Run `python3 -B deploy/maintenance/test_desktop.py -v` on Linux with aiohttp for offline authorization, WebSocket and network-boundary checks. On the deployed host, confirm two different test profiles show independent desktops, duplicate access to either is busy, a third desktop waits for capacity, and revoking the operator’s web access closes an open viewer. Verify a retained provider login with the account holder. Check `journalctl -u tsm-browser@instagram -u tsm-egress@instagram -u tsm-gateway` for service start failures.

## Update or roll back

Build the next rootfs in a new directory. For an initial multi-account upgrade, retain the current image and source revision. Have the operator close every viewer and wait for outstanding operations to finish. Stop the gateway, all provisioned browser/operation socket units, browser/operation services, and the two maintenance egress services. Run the installer and repeat verification. An upgrade preserves the original `instagram` and `youtube` UIDs and directories, validates their existing ownership, and creates separate empty directories for the additional slots.

For rollback, drain viewers and jobs, disable and stop all newly provisioned socket units, stop the maintenance services, and reinstall the previous gateway source and compatible browser image. If restoring a release predating the registry, move its public manifest aside and keep every private profile directory and UID in place. A browser downgrade can require a new sign-in. To disable the desktop entirely, remove its nginx include, validate and reload nginx, then disable the maintenance listeners. Leave the private account profiles in place.
