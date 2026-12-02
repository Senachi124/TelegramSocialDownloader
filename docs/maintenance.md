# Instagram and YouTube maintenance

### 本人手動管理

將網站服務的環境變數 `MEDIA_BOT_MAINTENANCE_PAIRED_ACCESS` 設為 `0`，再於下次啟動該網站服務時載入。開啟 `/media-bot/maintenance/` 後以原有管理員帳戶登入。每個已安裝的瀏覽器設定檔可供一個下載帳戶使用。

1. 開啟指定設定檔的 noVNC 連結，在 Instagram 或 YouTube 確認帳戶身分，然後關閉遠端分頁。
2. 在現有下載帳戶選擇該設定檔，按 **Use and verify this profile**。如要新增帳戶，先填寫名稱並按 **Add browser account**。新帳戶會等待驗證。
3. 驗證成功後，該帳戶會顯示已綁定的設定檔，下載器會在支援的工作中使用這個登入。切換前的 Cookie 匯入資料會從帳戶池清除。驗證失敗時會保留原設定。之後可用 **Check downloader sign-in** 複查。

如果在同一設定檔切換了平台帳戶，身分核對會失敗。請在該設定檔登入原帳戶，或為新身分選擇另一個設定檔並重新驗證。需要改回 Cookie 匯入時，在 **Account pools** 編輯該帳戶，勾選 **Switch this account to imported cookies** 並提供新的 Cookie。

Owner-only mode disables device enrollment and approvals and denies existing operator sessions access to the dashboard, desktop and account actions. The default value is `1` for installations using paired devices. Existing device registrations keep their original expiration dates. Outgoing routine notifications use their separate worker configuration.

### 已啟用裝置配對時登入

1. 在 Grok 的 NotSena 電腦開啟服務的 `/media-bot/maintenance/`。選 **Request device pairing**，在你自己已登入的管理員瀏覽器核對畫面上的配對碼，然後選 **Approve device**。
2. 返回 Grok 電腦，按 **Sign in after approval**，再按 **Open Instagram in noVNC** 或 **Open YouTube in noVNC**。如要求密碼、雙重驗證或手機批准，由你接手該畫面並完成。每次可開一個遠端畫面。
3. 完成後關閉遠端頁籤。下次開啟同一平台會使用 VM1 原有的瀏覽器設定檔。**Account pools** 保留 HTTPS Cookie 匯入；維護頁另外列出下載器使用的憑證更新、核實及覆核日期。回到服務首頁可查看錯誤歷史。

Open **Account pools → Account maintenance** in the HTTPS console. For a service mounted at `/media-bot/`, its maintenance entry is `/media-bot/maintenance/`. The existing owner-only cookie importer remains in **Account pools**. The service homepage shows recent download and platform errors. **Error log** contains the longer history.

## Pair NotSena

1. From the intended NotSena cloud computer, visit the fixed maintenance URL and choose **Request device pairing**. A short code appears for ten minutes.
2. From a separate browser already signed into the service owner account, open **Account maintenance**. Enter the code displayed on the intended computer and choose **Approve device**.
3. On NotSena's computer, choose **Sign in after approval**. The cookie is Secure, HttpOnly and scoped to the maintenance path. The device must explicitly sign in again after three days. Device registration expires after ninety days.
4. To withdraw access, use **Revoke device** in the owner view. Revocation invalidates all its maintenance sessions and closes an active remote display on the gateway's next authorization check.

The operator may see Instagram and YouTube account health and login incident history, open the two server-browser desktops, and retry recent eligible sign-in failures bound to a verified account. Service settings, credential import, other accounts and device approvals require owner sign-in. Grok Bots belonging to the same user can share cloud-browser sessions. Pair a computer whose other users and Bots you trust.

## Sign in on VM1

Install the [separate desktop package](maintenance-desktop.md), sign in to **Account maintenance**, and choose **Open Instagram in noVNC** or **Open YouTube in noVNC**. Each link opens a dedicated browser profile on the host for one assigned platform account. When the platform requests a password or identity check, the owner takes over the screen, completes the platform's normal sign-in, and returns control. The owner can also open the same maintenance URL from a trusted browser after the existing viewer disconnects. Store the credentials only in the platform's sign-in form. The service does not need them in a chat, issue, alert, URL or log.

The browser profile keeps its own sign-in. An owner can bind an installed profile to a downloader account after verification. The broker records the slot, revision and a private digest used to check the provider account identity. Owner-registered profiles are accessible only through owner sign-in. Installations with the original two unregistered desktops can still use paired access. For a full download check, use an authorized item that requires the intended account.

### Assign the browser to a downloader account

1. In **Account maintenance**, open a numbered noVNC browser for the platform. Sign in to the intended provider account, then close the remote tab so Chromium finishes saving the profile.
2. Under **Downloader accounts**, find the account by name. To add another one, choose the platform, enter a name and click **Add browser account**. The new account waits for verification before accepting jobs.
3. In that account's **Downloader browser profile** menu, choose the browser you just used and click **Use and verify this profile**. Refresh the maintenance page to see the result. A successful check displays the assigned profile and the last verified time. A failed first-time check leaves the existing download credential active.
4. For an additional account, repeat with a separate browser on the same platform. To renew a login, reopen the assigned profile, sign in as the same provider account, and verify it again. **Check downloader sign-in** also checks the current binding.

The existing scheduled maintenance run also queues sign-in checks for enabled, linked accounts. The provider browser keeps its own login across restarts.

The installed downloader uses its built-in Chromium profile authentication inside the service account that owns that profile. The broker stores the binding and an identity fingerprint. On a successful switch from imported cookies, it clears the previous imported credentials. The HTTPS cookie editor remains available to the owner. A **Test download** checks a specific authorized link separately from the sign-in check.

## Review dates and job recovery

The console displays the last credential update and the last successful sign-in check for that credential revision in Hong Kong time. An unknown historical date stays unknown. The seven-day review reminder is calculated from the applicable check or update; a platform can end access earlier. Review the platform's reported result before replacing credentials. Limits, transient network errors and login failures have different recovery paths.

After a repair, select **Check downloader sign-in** for the affected account. Refresh the maintenance page to see the request time and outcome. Platform cooldowns apply to manual checks as well as scheduled checks. After verification, **Retry eligible jobs** considers assigned sign-in failures under the existing thirty-minute recovery policy. Jobs with uncertain delivery receipts are protected against duplicate sending. An owner may review longer operation history in the full Error log.

## Grok instructions and notifications

In the conversation for the intended Bot, give it the fixed maintenance URL and these instructions:

> Use the paired maintenance browser to review Instagram and YouTube account status. Notify me once for a new login incident or due review. Identify the platform and the displayed date. When the provider requires my password or identity check, open the correct noVNC page and let me take over. After the downloader confirms the account, retry eligible work once and report the result. Keep credential values out of messages.

Grok can watch the authenticated page with a routine in the paired browser. For push notifications instead, the host operator may configure the worker environment with `MEDIA_BOT_GROK_ROUTINE_URL` and `MEDIA_BOT_GROK_ROUTINE_TOKEN_FILE`. Store the routine-specific bearer key in a private file readable by the worker. A webhook carries an event ID, platform and fixed reason. Use the event ID for deduplication. An accepted webhook records delivery to the routine, while the incident remains open until the service receives a verified recovery. Without webhook credentials the incidents remain available in the maintenance console.
