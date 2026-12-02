# Server-side sign-in for maintenance operators

Open the browser beside the intended account on the owner’s Accounts page. The page streams Chromium running on the server. Sign in on the provider’s own website, complete its verification prompts and check the account identity shown there. Keep passwords and verification codes out of chat and links.

The installer provisions four isolated browser slots per platform by default. The application assigns a clean slot to each new account. Existing signed-in directories stay in place during a host upgrade. Closing a viewer releases its permit and preserves the account’s profile. The provider decides when to refresh the login or require another sign-in. Device-bound passkeys may require another verification method offered by the provider. [Chromium profile documentation](https://chromium.googlesource.com/chromium/src/+/HEAD/docs/user_data_dir.md) · [Google sign-in requirements](https://support.google.com/accounts/answer/7675428)

The viewer supports interactive sign-in and normal website operations. Chromium’s file picker and file downloads are disabled. A separately installed account operation service can use the selected profile with the application’s stock client. This requires a matching application release supporting profile-bound requests. Existing HTTPS cookie-import and credential-broker jobs retain their own account records.

Instagram desktops default to the provider domains in `deploy/maintenance/platforms.py`, including Facebook Login and Meta Accounts Center. To support sign-in flows that redirect to other sites, pass `--instagram-viewer-public-https` to the host installer. Every interactive Instagram desktop can then open public HTTPS domains on port 443 through a dedicated local proxy. YouTube desktops, automated account checks and downloads continue to use their platform allowlists. Reopen the desktop from its account card after a policy change.

## Install on Linux

Use a Linux host with systemd, functioning unprivileged Chromium sandbox support, an active web Unix socket, and a TLS reverse proxy. The installer targets Debian or Ubuntu hosts with `debootstrap`, `debian-archive-keyring`, `ca-certificates` and `python3-aiohttp`. Keep a few GiB free for each browser image. Build a fresh image on a root-owned local filesystem. Existing instances can continue to use their previous image during the build. The script checks the Debian archive signatures and installs security updates from `trixie-security`.

```sh
sudo install -d -m 0755 /var/lib/telegram-maintenance/images
sudo sh deploy/maintenance/build-rootfs.sh /var/lib/telegram-maintenance/images/trixie-01
sudo python3 -B deploy/maintenance/install.py --check \
  --rootfs /var/lib/telegram-maintenance/images/trixie-01 \
  --origin https://telegram.example.org --base /media-bot/ \
  --app-python /opt/private-media-bot/current/.venv/bin/python --worker-group mediabot \
  --web-socket /run/telegram-social-web/web.sock
sudo python3 -B deploy/maintenance/install.py \
  --rootfs /var/lib/telegram-maintenance/images/trixie-01 \
  --origin https://telegram.example.org --base /media-bot/ \
  --app-python /opt/private-media-bot/current/.venv/bin/python --worker-group mediabot \
  --web-socket /run/telegram-social-web/web.sock
```

Use the instance’s actual HTTPS origin, base, and web socket path. `--proxy-group` grants nginx access to the gateway socket. `--web-group` grants the gateway access to the application socket. Both default to `www-data`. The web application must support `GET <base>maintenance/desktop-auth/{slot}` and return 204 only while the supplied web session authorizes that exact slot. `--check` validates local inputs and dependencies. When Ubuntu restricts unprivileged user namespaces, installation loads an AppArmor profile for the dedicated service and its root-owned image binary. [Chromium AppArmor guidance](https://chromium.googlesource.com/chromium/src/+/main/docs/security/apparmor-userns-restrictions.md)

Include `/etc/telegram-maintenance/nginx-location.conf` in the existing **HTTPS** virtual host, validate with `nginx -t` and reload through the instance’s deployment procedure. Managed account links use `<base>maintenance/desktop/<slot>/<generation>/`. The gateway supplies that generation to the private auth route in `X-Maintenance-Generation`. Both the page and the WebSocket require the authorized web session. A saved link expires when its account is retired. Reopen the link from the current Accounts page. [noVNC deployment](https://novnc.com/noVNC/docs/EMBEDDING.html)

The desktop nginx location sends one Content Security Policy for the viewer and its WebSocket. A portal can keep a stricter policy on its other pages. If the virtual host sets site-specific response headers such as HSTS, repeat those site-specific headers in the desktop location. Check the public viewer response for a single policy allowing same-origin scripts and the configured WSS origin.

## Account inventory and native operations

The installer publishes root-owned `/etc/telegram-maintenance/profiles.json` with the public slot ID, platform and display label. The web application's `MEDIA_BOT_MAINTENANCE_PROFILES` should refer to this manifest. Each slot has a dedicated Linux UID, a mode-0700 data directory under `/var/lib/telegram-maintenance` and a fixed egress policy. Keep each assigned provider identity in its own slot. Use `--profiles-per-platform N` to set the count, between 1 and 32. On a matching installation, repeat the same deployment options with `--expand-only --profiles-per-platform N` to add new slots while existing viewers are open. Shrinking the registry requires a separate decommission procedure.

For the Accounts workflow, set `--app-python` to the installed application interpreter and `--worker-group` to the download worker’s group, as shown above. This option requires systemd 257+, host FFmpeg/ffprobe, the release Deno binary at `tools/deno` (or `--deno /absolute/path`) and a root-owned release venv with the supported profile service installed. A viewer-only installation with its own compatible authorization service may omit these settings. The per-account workflow requires the operation and lifecycle sockets.

Each socket `/run/tsm-profile-ops/<slot>.sock` is mode 0660 and owned by root and the configured worker group. The service validates the caller's effective GID, inherits the listening FD, and executes as the selected profile's UID. The sandbox mounts that single profile read-only, the platform egress socket, one shared operation lock and the trusted runtime. It has private network and PID namespaces and a fresh 512 MiB tmpfs for all temporary inputs and outputs combined. One operation can hold the lock at a time. A media conversion can require space for its input streams and its final file. A new service activation discards the old scratch area.

The installer creates one random 32-byte identity-comparison key per operation slot in the root-only directory `/etc/telegram-maintenance/identity-keys`. Each key is mode 0440, owned by root and its slot group, and mounted read-only as `/profile-identity.key` only for that slot's operation. Reinstallation preserves the key and rejects unexpected permissions. Losing the key requires the account owner to verify and relink any identity derived from it. Keep key material out of catalog exports, logs and issue reports.

## Runtime and verification

### Account deletion and reuse

For a host using private downloader operations, the installer adds one `tsm-profile-lifecycle@<slot>.socket` per slot. The worker submits only a reset operation and the expected and replacement generations to `/run/tsm-profile-lifecycle/<slot>.sock`. The listener accepts root or the configured worker effective GID. Its filesystem grants write access to the selected profile, its lifecycle directory and the corresponding identity key.

On account deletion, the application retires that assignment and withdraws its authorization. Viewers and running private operations hold a shared lease throughout use. A reset returns busy while either is active. After both release the lease, the reset takes it exclusively, persists a pending marker, removes the profile contents and rotates its identity key. The new generation is published only after the operation finishes. A retry with the same generations acknowledges a completed reset, including when the next occupant is using the slot. A partial reset stays unavailable until that same operation completes. Do not manually remove the pending marker, reset the ledger, or restore an old key.

The public inventory records an initial generation and whether the installer originally created the profile directory for automatic account assignment. Pre-existing profiles keep their contents and remain reserved unless an existing account already owns them. Hosts upgrading with all old slots reserved can increase `--profiles-per-platform` to create genuinely empty slots. Keep the per-slot controls under `/var/lib/telegram-maintenance/lifecycle/<slot>` with their corresponding profile/key across upgrades.

- `/run/tsm-gateway/web.sock` is the nginx upstream. The gateway validates the public Host, HTTPS transport declaration and WebSocket Origin. It checks the application session before the RFB connection and again every two seconds during viewing. A two-second timeout or a failed authorization ends the stream. Access logging on this location is off.
- Up to two different profiles can open concurrently, with one viewer per profile. Admission checks for at least 1.5 GiB of available RAM and 5 GiB of free profile disk space. Browser and operation units share a 2 GiB cgroup with a 1600 MiB memory-pressure threshold. The original two units keep their local listeners. Additional browsers use socket activation and exit after the viewer disconnects. A busy or unavailable desktop can be reopened after the other operator closes it or resources become available.
- Each proxy validates the DNS results before connecting to a public address on port 443. The browser runs in a private network namespace, and Chromium checks the site's TLS certificate. The public HTTPS option grants access to the extra proxy socket only to Instagram desktop services.
- Run `python3 -B deploy/maintenance/test_desktop.py -v` on Linux with aiohttp for offline authorization, WebSocket and network-boundary checks. On the deployed host, confirm two different test profiles show independent desktops, duplicate access to either is busy, a third desktop waits for capacity, and revoking the operator’s web access closes an open viewer. Verify a retained provider login with the account holder. Check `journalctl -u tsm-browser@instagram -u tsm-egress@instagram -u tsm-gateway` for service start failures.

## Update or roll back

The installer retains the current Instagram viewer policy during an upgrade or slot expansion. To change it, use a full maintenance installation and pass `--instagram-viewer-public-https` to enable public HTTPS or `--no-instagram-viewer-public-https` to restore the provider allowlist. The dedicated proxy uses the unit `tsm-egress@instagram-viewer.service`.

Build the next rootfs in a new directory. For an initial multi-account upgrade, retain the current image and source revision. Have the operator close every viewer and wait for outstanding operations to finish. Stop the gateway, all provisioned browser/operation socket units, browser/operation services, and the two maintenance egress services. Run the installer and repeat verification. An upgrade preserves the original `instagram` and `youtube` UIDs and directories, validates their existing ownership, and creates separate empty directories for the additional slots.

For rollback, drain viewers, operations and pending account resets. Disable and stop the new socket units before restoring compatible host files and web authorization together. Preserve every profile directory, lifecycle record and current key. If an account was deleted, its previous browser login cannot be recovered by reverting code. A release that predates account ownership can expose all configured slots to an owner; keep its desktop gateway disabled until authorizations and assignments have been reviewed. A browser downgrade can require a new sign-in.
