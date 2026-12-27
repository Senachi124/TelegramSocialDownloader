# Takaneko Fanclub subscriptions

Each installation can poll the Fanclub using its operator's account and push new articles, original text and media to approved Telegram subscribers. Subscribers use their existing Bot accounts. A dedicated worker maintains the Fanclub session through its credential broker and records deliveries in its own database. The application wheel includes all three Takaneko components.

## Enable the provider

1. Complete the [standalone Linux installation](deployment.md), configure the Bot token, and start the Bot worker, broker and web console. Use the checkout for the release installed on the host.
2. Choose the mounted filesystem for Fanclub media and temporary downloads. Pass the exact root-owned mount point of a filesystem separate from the system root. A bind mount of a directory on that separate filesystem also works. The mount needs a stable filesystem UUID, traversable parent directories and at least 5 GiB free. Pick the HTTPS download prefix on your reverse proxy.
3. Run the provider installer with those two values. The following example uses a volume mounted at `/srv/media`.

   ```sh
   sudo python3 deploy/install_takaneko.py \
     --storage /srv/media \
     --link-base https://telegram.example.org/takaneko-download/
   ```

   The installer creates a dedicated service account, enables the local push transport and starts the provider's worker, broker and link server. It adds the provider to the web console and the GitHub Actions deployment configuration. If you already run another push provider, drain its active sends and stop the transport before first enabling this integration. The installer starts it again.
4. Route the exact path from `--link-base` to the provider link socket. Preserve the full path. For the example above, add this location to your HTTPS virtual host and reload nginx after checking its configuration.

   ```nginx
   location ^~ /takaneko-download/ {
       proxy_pass http://unix:/run/telegram-social-takaneko-links/web.sock;
       proxy_buffering off;
       access_log off;
   }
   ```

## Connect a Fanclub account

1. Sign in to your [Fanclub account](https://takanekofc.com/). In your browser’s developer tools, open **Application → Local Storage**, select the Fanclub origin and copy the value of `refreshToken`.
2. Open **Takaneko subscriptions** in the bot web console, paste the value into **Refresh token** and choose **Save refresh token**. The provider uses it to obtain an access token, saves a replacement refresh token when the Fanclub issues one, and immediately resets the next poll timer (`takaneko_next_poll`) and pending post `retry_at` timestamps so recovery polling runs without waiting for the 5-minute interval.
3. Choose **Test connection** to check the saved login immediately. The test requests the Fanclub notification count (retrying once with a token refresh on HTTP 401 or 403 so expired sessions accurately report `unauthorized`) and works even when polling and delivery are paused.

To switch Fanclub accounts, save the new account’s refresh token in the same field. To check the new login before polling, pause **Takaneko Fanclub** in **Features** first. Saving replaces the previous Fanclub credentials and preserves Telegram subscriptions, pending deliveries and the existing article inventory. When polling resumes, articles visible for the first time can be sent to existing subscribers, including older posts exclusive to the new account.

In **Users & groups**, approve each Telegram user who should receive updates. In **Takaneko subscriptions**, choose **Subscribe** next to that user. Open **Features** and choose **Enable** beside **Takaneko Fanclub** to start polling and delivery. A new installation starts paused. You can leave it paused without adding a session. The first complete poll establishes the starting inventory. Subsequent polls normally run every five minutes and enqueue newly discovered posts for current subscribers. Delivery rechecks both Bot access and the subscription.

Choose **Pause** in **Features** to suspend polling and delivery while keeping the Fanclub session, subscriptions and pending deliveries. Choose **Enable** to resume. To remove one recipient, choose **Unsubscribe** in **Takaneko subscriptions**. This cancels eligible outstanding deliveries and revokes the user's download links.

### Post format and translation

Each delivered post message starts with a clickable Telegram sender hashtag (for example `#松本ももな`) above the `標題：` / `發送者：` / `日期：` metadata header, followed by the original Japanese body, optional Traditional Chinese translation, and ordered media. The hashtag is derived from the resolved sender name (including any `TAKANEKO_SENDERS_FILE` mapping) with non-word characters stripped for valid Telegram hashtags, is omitted when the sender is empty or `未提供`, and is kept outside the AI translation payload so models cannot alter tags.

The provider sends original text by default. To enable automatic Traditional Chinese translation (defaulting to Gemini `gemini-4-carbon` with `medium` reasoning, falling back to OpenAI when configured, and segmenting paragraphs line-by-line so `<p>`, `<br>`, `<hr>`, and blank lines are preserved), supply `gemini_keys` and/or `openai_keys` in the provider credential object (or point `TAKANEKO_SHARED_TRANSLATION_SECRETS` at the root-owned bot `secrets.json` file). An example schema is shown below. Use your own session and keys. An import replaces the provider credentials, including the active Fanclub session and translation-key lists.

```json
{
  "session": {"refreshToken": "<your Fanclub refresh token>"},
  "gemini_keys": [{"id": "g-primary", "key": "<your Gemini API key>", "enabled": true}],
  "primary_gemini_key": "g-primary",
  "openai_keys": [{"id": "primary", "key": "<your OpenAI fallback API key>", "enabled": true}],
  "primary_key": "primary"
}
```

```sh
sudo env TAKANEKO_SECRET_SOCKET=/run/telegram-social-takaneko-broker/broker.sock \
  /opt/telegram-social-downloader/current/.venv/bin/python -IB -m takaneko_telegram credentials \
  < /path/to/private/credentials.json
```

## Services and operations

### Read delivery errors

Open **Error log** in the admin console to see the source and error message. A Fanclub login or polling error occurs while the provider is reading Fanclub. A missing Telegram receipt occurs later, during delivery to a subscriber. Telegram may already have accepted that send. The worker holds the affected delivery and continues with other eligible subscribers.

When **Owner failure alerts** are enabled, the bot sends deduplicated owner Telegram alerts on state transitions for actionable Fanclub health errors:

- **Expired refresh token (`fanclub_session_expired`, `fanclub_unauthorized`, `fanclub_poll_http_401`, `fanclub_read_http_401`)**: Raised when `/auth/refresh` fails with HTTP 400 and no usable access token remains (including when FaveConnect rejects an expired access token with HTTP 403 or 401) or when polling/content fetches receive HTTP 401. Paste a fresh `refreshToken` in **Takaneko subscriptions** to trigger immediate recovery polling.
- **Expired 30-day `messageBox` agreement (`fanclub_agreement_required` / `fanclub_empty_content`)**: When FaveConnect's periodic 30-day agreement expires, `GET /auth/notifications/<id>` can return a stripped HTTP 200 response with no title, text or media. The provider verifies content before caching, probes `GET /auth/agreements`, holds affected posts in `pending` without delivering empty stubs, and recovers them automatically after you re-accept the agreement on `takanekofc.com/mypage`.

Use **Takaneko subscriptions** to update the Fanclub session or manage recipients.

### Service commands

| Component | Purpose |
| --- | --- |
| `telegram-social-takaneko.service` | Polls new articles, prepares media, manages subscriptions and delivery checkpoints |
| `telegram-social-takaneko-broker.service` | Stores credentials and serializes session updates |
| `telegram-social-takaneko-links.service` | Serves time-limited downloads after validating the capability and current access |
| `telegram-social-push.service` | Checks the requesting provider and recipient and sends through the Bot |

To inspect delivery problems, run the provider CLI under its service account with its own environment:

```sh
sudo systemd-run --quiet --wait --pipe --collect \
  -p User=telegram-takaneko -p Group=telegram-push \
  -p SupplementaryGroups=telegram-takaneko \
  -p EnvironmentFile=/etc/telegram-social-takaneko/.env \
  /opt/telegram-social-downloader/current/.venv/bin/python -IB -m takaneko_telegram pending
```

Substitute `retry ID` for `pending` to retry a definite rejection. For a missing receipt, `pending` lists the recipient, part, position and attempt. After checking that part with the recipient, use `resolve ID sent --position POSITION --attempt TOKEN` or `resolve ID retry --position POSITION --attempt TOKEN`. Copy the zero-based position and attempt from the same row. If another operator has already handled it, run `pending` again and check the current part before making a new decision.

The provider's settings and SQLite delivery state live in `/var/lib/telegram-social-takaneko`; credentials live in the root-only `/var/lib/telegram-takaneko-credentials`. Its unit environment is `/etc/telegram-social-takaneko/.env`. The selected volume contains `telegram-social-takaneko/media` and `telegram-social-takaneko/tmp`. Include these locations in your host backup. During GitHub Actions upgrades the controller drains active provider work, checkpoints the provider and Bot databases, and switches all components to the same release. Pending work resumes from the service-owned database.

When upgrading an existing v1.1.0 installation, refresh the host deployment controller from the verified v1.1.1 checkout. Use the connection command in [Connect GitHub Actions](deployment.md#connect-github-actions) with your existing repository, branch and status URL. Do this before requesting the deployment. The controller checks both the installed v1.1.0 services and the new version after activation. For later releases that change the host controller, repeat this step with that release's checkout.
