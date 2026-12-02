# Server-side sign-in for maintenance operators

An owner or paired maintenance operator can open **Instagram browser** or **YouTube browser** from the maintenance page. The page streams the screen of a Chromium instance on the server. Sign in to the designated account on the provider’s own website, complete its verification prompts and check the account identity shown there. A Grok Bot operator can open the same HTTPS page on its computer. The account holder can take control for a private login step. Keep passwords and verification codes out of chat and links.

Each platform has one pilot account and a separate persistent browser profile. Closing the viewer closes Chromium gracefully, releases the shared browser slot and keeps the profile for the next opening. A login accepted by the provider can survive browser restarts. The provider decides when to issue an update, expire a session, or demand a new sign-in. A device-bound passkey may require a device near the server; use another verification method offered by the provider if available. [Chromium profile documentation](https://chromium.googlesource.com/chromium/src/+/HEAD/docs/user_data_dir.md) · [Google sign-in requirements](https://support.google.com/accounts/answer/7675428) · [Grok Bot computer and apps](https://docs.grok.com/grok-bot/computer-and-apps)

The browser supports interactive sign-in and normal website operations. The pilot keeps browser credentials inside Chromium. The downloader’s existing HTTPS cookie-import and credential-broker flows continue independently. A successful desktop login does not renew a credential saved by the downloader. The desktop does not deliver files into download jobs. File downloads are disabled until there is an account- and job-bound handoff for an official provider download. The operator should report which account and workflow actually recovered.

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

Use the instance’s actual HTTPS origin, base, and web socket path. `--proxy-group` grants nginx access to the new gateway socket. `--web-group` grants the gateway access to the application socket. Both default to `www-data`. The web application must already support `GET <base>maintenance/desktop-auth/{platform}`. It must return 204 only while the supplied web session authorizes that platform. The installer creates the dedicated units and starts their listeners. `--check` only validates local inputs and dependencies. When Ubuntu restricts unprivileged user namespaces, installation loads an AppArmor profile for the dedicated service and its root-owned image binary. [Chromium AppArmor guidance](https://chromium.googlesource.com/chromium/src/+/main/docs/security/apparmor-userns-restrictions.md)

Include `/etc/telegram-maintenance/nginx-location.conf` in the existing **HTTPS** virtual host, validate with `nginx -t` and reload through the instance’s deployment procedure. For a `/media-bot/` mount the two public paths end in `/media-bot/maintenance/desktop/instagram/` and `/media-bot/maintenance/desktop/youtube/`. Use the links from the signed-in maintenance page. Both the page and the WebSocket require the operator’s current web session. Pass that session using its secure cookie. URLs with query parameters are rejected. [noVNC deployment](https://novnc.com/noVNC/docs/EMBEDDING.html)

The desktop nginx location sends one Content Security Policy for the viewer and its WebSocket. A portal can keep a stricter policy on its other pages. If the virtual host sets site-specific response headers such as HSTS, repeat those site-specific headers in the desktop location. Check the public viewer response for a single policy allowing same-origin scripts and the configured WSS origin.

## Runtime and verification

- `/run/tsm-gateway/web.sock` is the nginx upstream. The gateway validates the public Host, HTTPS transport declaration and WebSocket Origin. It checks the application session before the RFB connection and again every two seconds during viewing. A two-second timeout or a failed authorization ends the stream. Access logging on this location is off.
- The `tsm-browser@instagram` and `tsm-browser@youtube` units use separate unprivileged UIDs, private networks, a read-only image, no desktop shell and a persistent profile per platform under `/var/lib/telegram-maintenance`. The viewers and RFB servers use local Unix sockets. Chromium has no remote debugging listener. Only one operator can use a browser at once. A busy or unavailable desktop should be reopened from the maintenance page after the other operator closes it.
- A dedicated per-platform proxy accepts only HTTPS CONNECT to the configured first-party allowlist. It validates DNS results as public addresses and connects to the validated address. A private network namespace blocks direct connections from Chromium to the host, LAN and cloud metadata. Chromium verifies the provider’s TLS certificate. The site may request another first-party origin as its login flow evolves; review that domain before changing the allowlist.
- Run `python3 -B deploy/maintenance/test_desktop.py -v` on Linux with aiohttp for offline synthetic authorization, WebSocket and network-boundary checks. On the deployed host, confirm both login pages display, a second simultaneous viewer is busy, the signed-in identity survives close/reopen, and revoking the operator’s web access disconnects an already-open viewer. Check `journalctl -u tsm-browser@instagram -u tsm-egress@instagram -u tsm-gateway` for service start failures. Browser output, typed text and displays are not recorded by these units.

## Update or roll back

Build the next rootfs in a new directory with the same helper. After the operator closes the desktop, stop `tsm-gateway`, `tsm-browser@instagram`, `tsm-browser@youtube`, `tsm-egress@instagram` and `tsm-egress@youtube`. Run the installer against the new image and repeat the verification. Keep the previous image and the source revision used to install its gateway. For a software rollback stop those units and reinstall the previous gateway revision and image. Chromium can reject profiles used by a newer major version. Preserve the current profile and, if a compatible backup is unavailable, use a fresh dedicated profile and have the operator sign in again. Profile backups contain private account data and require explicit handling outside this repository.

To disable the feature, remove its nginx include, validate and reload nginx, then disable and stop the gateway and both browser units and stop both related egress units. The main application and its credential broker retain their original deployment paths. The persistent profiles stay in their dedicated private directories.
