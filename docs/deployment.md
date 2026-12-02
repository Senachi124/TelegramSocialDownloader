# Linux installation and GitHub Actions deployments

The optional [server browser and noVNC deployment](maintenance-desktop.md) is installed and updated separately from the Python release. The [NotSena maintenance guide](maintenance.md) covers device pairing, sign-in, cookie review dates, incident alerts and revocation.

The bot, web console and credential broker run as systemd services. The optional push service accepts submissions from registered providers. GitHub hosts the source, tests and release distributions. Each installation owns its environment, credentials, media and SQLite state.

## Install a new instance

Use a Linux host with systemd, Python 3.11 or newer with venv support, FFmpeg, ffprobe, a TLS reverse proxy, and Deno for YouTube extraction. The bootstrap script uses the `www-data` group for access to the web socket. Create that group on distributions that use a different proxy identity and add the proxy worker to it.

On a trusted workstation, select a published release and download its source and wheel. The following commands use the GitHub CLI and a clean checkout. They select the latest published release.

```sh
repo=Senachi124/TelegramSocialDownloader
tag=$(gh api "repos/$repo/releases/latest" --jq .tag_name)
git clone --depth 1 --branch "$tag" "https://github.com/$repo.git" telegram-app
cd telegram-app
gh release download "$tag" --repo "$repo" --pattern '*.whl' --dir packages
wheel=$(find packages -name '*.whl' -type f -print -quit)
expected=$(gh api "repos/$repo/releases/tags/$tag" --jq '.assets[] | select(.name | endswith(".whl")) | .digest')
test "$expected" = "sha256:$(sha256sum "$wheel" | cut -d' ' -f1)"
```

On the host, from the verified checkout with its `packages` directory, run the installer once. It creates dedicated service accounts, installs the package in an isolated versioned directory, creates the host configuration and registers the systemd units. The installer uses binary Python packages under an unprivileged build account. Select a host architecture and Python version with wheels for the pinned dependencies.

```sh
sudo ./deploy/install.sh packages/*.whl "$(git rev-parse HEAD)"
/opt/telegram-social-downloader/current/.venv/bin/python -m media_bot.admin_auth
sudoedit /etc/telegram-social-downloader/.env
```

Copy the password verifier into `MEDIA_BOT_ADMIN_PASSWORD_HASH`. Set `MEDIA_BOT_OWNER_ID` to the numeric Telegram owner ID and `MEDIA_BOT_ORIGIN` to the external HTTPS origin. Set `MEDIA_BOT_BASE` for a path prefix such as `/telegram/` and update `health_path` in `/etc/telegram-social-deploy/config.json` to match, for example `/telegram/healthz`. Put the data directory on the intended filesystem before starting the units. Set `MEDIA_BOT_STORAGE_UUID` if the service needs a specific mount. The [configuration example](../.env.example) lists optional Telegram API settings.

Configure your TLS reverse proxy to forward the service prefix to the web socket. This nginx example serves the bot at the root of a dedicated HTTPS virtual host. The TLS virtual host and certificate are supplied by the operator.

```nginx
location / {
    proxy_pass http://unix:/run/telegram-social-web/web.sock;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header Authorization "";
    client_max_body_size 300000;
    client_body_buffer_size 320k;
    proxy_buffering off;
    access_log off;
}
```

Start the broker and web console. Sign in through HTTPS and configure the BotFather token and platform accounts. Then start the worker and check the health endpoint.

```sh
sudo systemctl enable --now telegram-social-broker.service telegram-social-web.service
sudo systemctl enable --now telegram-social-worker.service
curl --fail --silent --unix-socket /run/telegram-social-web/web.sock http://localhost/healthz
```

Run the socket check as a user in the web socket group and adjust its URL to the configured base path.

## Connect GitHub Actions

Use the repository that owns the release workflow. An installation following a fork should use that fork's name. From the release checkout run the connection helper on the host. Replace the example repository and HTTPS URL with your own.

```sh
sudo python3 deploy/enable_actions.py \
  --repo OWNER/REPO \
  --health-url https://telegram.example.org/deployment-status \
  --config /etc/telegram-social-deploy/config.json
```

If your v1.0.1 or v1.0.2 controller was installed with `--preview-user`, run the connection helper above from v1.0.3 or newer before updating the application. This replaces the old controller and removes its release announcement helper.

On GitHub, configure the repository that will deploy your installation.

1. In a fork, open **Actions** and enable workflows. Put the release and deployment workflows on the default branch before creating the first version tag.
2. Open **Settings → Environments → production → Environment secrets**. Set the secret `DEPLOY_STATUS_URL` to the same HTTPS URL as the connection helper.
3. Open **Settings → Secrets and variables → Actions → Variables**. Set the repository variable `ENABLE_PRODUCTION_DEPLOY` to `true`.

The host polls GitHub for deployment requests from the release workflow and reports the installed release through that URL. Bot tokens, API keys and platform cookies stay on the host. The installation needs outbound HTTPS to GitHub and its release asset servers. GitHub-hosted runners need HTTPS access to the status URL.

To deploy a published release, open **Actions**, select the production deployment workflow, choose **Run workflow** on the default branch and enter its tag. Check the job and the installation's HTTPS status endpoint for the deployed revision. Include the service prefix in `DEPLOY_STATUS_URL`.

The default separates repository releases from host activation. An installation that explicitly wants automatic activation on successful release tags can also set the repository variable `AUTO_DEPLOY_RELEASE_TAGS=true`. Leave it unset for independently scheduled service updates. The optional noVNC host component always has a separate installation lifecycle.

### Test a development build on one installation

The same production workflow can install a tested development build on a host you select. The package version must end in `.devN`, for example `1.2.0.dev0`. Increment N for each different build of that version. Trial deployments use the existing bot configuration, accounts, subscriptions and queues. The current stable installation must have its wheel digest in its release manifest or its original release wheel in the release directory. For older installations missing both, first install a newer published stable release through Actions. Refresh the host controller with the connection helper above from the reviewed commit before its first trial.

1. Push the commit to your default branch and wait for **Test and release** to pass. Select the successful default-branch push run for that exact commit. On the host, use GitHub CLI as a repository reader to stage the original distribution archive. Replace the repository and run ID below.

   ```sh
   set -e
   repo=OWNER/REPO
   run=123456789
   sha=$(gh api "repos/$repo/actions/runs/$run" --jq '.head_sha')
   artifact=$(gh api "repos/$repo/actions/runs/$run/artifacts" --jq '.artifacts[] | select(.name == "distribution" and (.expired | not)) | .id')
   archive=$(mktemp)
   trap 'rm -f "$archive"' EXIT
   gh api "repos/$repo/actions/artifacts/$artifact/zip" > "$archive"
   sudo install -d -o root -g root -m 0700 /var/lib/telegram-social-deploy/trials
   sudo install -o root -g root -m 0600 "$archive" "/var/lib/telegram-social-deploy/trials/$sha.zip"
   ```

2. In **Deploy to production**, run the workflow on the default branch with the full current commit SHA in **trial_sha** and an empty **tag**. The host compares the staged ZIP's SHA-256 to GitHub's successful CI artifact, installs the wheel and reports its normal production health receipt. This creates a GitHub Deployment only. Pushing to the branch alone runs CI.
3. To leave the trial, deploy the next stable release as usual. To return early, manually run the same workflow with the published tag that was installed before the trial. The controller verifies its original commit and wheel digest, drains work, and switches code while retaining live databases. An older release applies the features it supports. Before returning to a release without individual platform or translation controls, pause global polling in **Bot connection** if those features must stay paused. Your saved feature selections persist for a later upgrade. A failed cutover automatically restores the previous code and admission state.

## Optional subscription delivery

For Takaneko Fanclub updates, follow the [bundled provider installation](takaneko.md). The installer registers the provider and transport together.

Configure `MEDIA_BOT_PUSH_PROVIDERS` in the environment. Give each provider account access to the transport socket through the `telegram-push` group, restart its process so it picks up the new group, and configure its control socket for access by the bot. See the [provider protocol](push.md).

Add `"push": "telegram-social-push.service"` to the deployment configuration to include the transport in upgrades. Start the unit and restart the web console so it loads the provider map.

```sh
sudo systemctl enable --now telegram-social-push.service
sudo systemctl restart telegram-social-web.service
```

## Service paths

| Purpose | Fresh installation |
| --- | --- |
| Active release | `/opt/telegram-social-downloader/current` |
| Versioned environments | `/opt/telegram-social-downloader/releases/` |
| Service environment | `/etc/telegram-social-downloader/.env` |
| Upgrade configuration | `/etc/telegram-social-deploy/config.json` |
| Bot control state, downloads and temporary files | `/var/lib/telegram-social-downloader` |
| Broker-managed credentials | `/var/lib/telegram-social-credentials` |
| Privileged rollback records | `/var/backups/telegram-social-downloader` |

For an existing installation use its established paths, units and service identities in the upgrade configuration. Run the first-install script only for a fresh instance.
