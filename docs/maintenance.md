# Instagram and YouTube maintenance

## 本人手動管理

在 HTTPS 管理介面開啟 **Accounts** (`/media-bot/accounts`)。在 **Account settings** 選擇平台，每張卡都顯示一個帳戶的登入方式及狀態。使用匯入 cookies 的 Instagram 帳戶可在 **Credential dates** 查看更新和覆核日期，下載媒體時才會使用 cookies。使用瀏覽器登入的帳戶可在 **Sign-in checks and dates** 驗證登入。**Manage account** 可更名、啟用或停用該帳戶。

1. **使用瀏覽器**。在目標帳戶的 **Download sign-in method** 區域開啟專屬 noVNC 並登入。回到同一張卡，按 **Switch to browser**，核對按鈕上的瀏覽器編號。完成登入後關閉 noVNC。若瀏覽器仍被佔用，切換請求會在原有的十分鐘期限內等候；按 **Refresh switch status** 可查看進度。驗證成功後才會改用瀏覽器並清除先前匯入的 cookies。
2. **使用 cookies**。在同一帳戶選擇匯入。Instagram 接受 Cookie header 或 Netscape 格式；YouTube 支援貼上或上載 Netscape `cookies.txt`。從瀏覽器切回 cookies 時，需要提供新的匯入資料。帳戶仍保有原來的專屬瀏覽器。
3. **新增與刪除**。在平台分頁新增帳戶，可使用自己的 cookies 或登入獨立瀏覽器。主機配置可用容量，已用盡時介面會提示。刪除前核對帳戶名稱並確認。服務會封鎖原有瀏覽器連結，等待作用中的瀏覽器或下載結束，再清除該帳戶在 VM 上的瀏覽資料。只有清理成功的瀏覽器才可重新分配。刪除操作只影響本服務內的帳戶。
4. **更新登入**。使用瀏覽器的帳戶請重新開啟同一個 noVNC、登入原有平台身分，然後按驗證。每個瀏覽器只屬於一個帳戶。工作程序在下載前再次核對平台身分。

主機啟用公開 HTTPS 網域後，Instagram 的 noVNC 可以跟隨登入頁跳轉到其他網站。若已開啟的桌面仍顯示 **This page is blocked**，可關閉 noVNC 分頁，再從同一張帳戶卡重新開啟，沿用該帳戶已儲存的登入狀態。

切換 Instagram 瀏覽器時，等候中或冷卻中的 **Switch to browser** 按鈕會暫停接受新請求。按同一張卡的 **Refresh switch status** 可查看進度或下次可重試時間。驗證失敗時，畫面會顯示服務記錄的步驟、原因及可用的 HTTP 狀態碼。帳戶卡上的 **Download sign-in method** 會顯示目前實際使用的方式。

## Instagram 冷卻狀態

在 **General settings → Instagram** 可查看共用冷卻原因、香港時間的截止時間，以及每個帳戶的下載登入方式和最近狀態。**Refresh now** 會從 VM 重新讀取這些紀錄。冷卻期間會顯示 **Cancel cooldown**，可立即取消畫面上那次本機暫停。若 Instagram 在下一次請求再次要求暫停，頁面會顯示新的冷卻。

如果遠端桌面已顯示 Chromium，而頁面顯示 **HTTP ERROR 429**，Instagram 正在限制來自伺服器的請求。關閉 noVNC 分頁，在 **General settings → Instagram** 回報 429 並暫停請求。服務會保留目前登入來源，在冷卻期間延後新工作和登入檢查。已記錄的下次重試時間以香港時間顯示。排程登入檢查收到 429 後也會通知其他下載工作，並遵守平台提供的較長等候時間。冷卻結束後可用同一帳戶再開啟一次，平台決定實際恢復時間。

## Sign-in checks and download checks

Open **Accounts** in the owner's HTTPS console. A registered host supplies one persistent browser per Instagram or YouTube account. The saved source changes after a successful browser check or a fresh cookie import. A verified browser binding stores its slot and an identity fingerprint. Subsequent captures compare the signed-in identity. To validate a specific media item, use the platform's **Test download** control with a link the account is allowed to access. A successful sign-in can coexist with a restricted media item.

The console shows the most recent credential update and successful sign-in verification for the current revision in Hong Kong time. Review is due seven days after the applicable check or update, or earlier if the last stored sign-in cookie expires. The provider can request sign-in earlier. Previously unrecorded dates appear as unknown. Open **General settings** and choose a platform to set its primary or rotation policy or to test a download. **Across all platforms** contains the shared login incident history.

Owners can request a sign-in check for a linked browser or a YouTube cookie account and retry eligible jobs after verification. The existing platform cooldown and thirty-minute job recovery policy apply. Jobs with uncertain delivery receipts are protected against duplicate sends. The homepage shows recent errors, and **Error log** contains the longer history.

## Optional paired operator

Set `MEDIA_BOT_MAINTENANCE_PAIRED_ACCESS=0` on the web service for human-only maintenance. A host that explicitly enables paired operators can use the separate `/media-bot/maintenance/` operator interface. From the intended computer, select **Request device pairing**. An authenticated owner can approve the displayed code in account maintenance. Return to the operator computer and select **Sign in after approval**. The operator session lasts up to three days. Device approval expires after ninety days and can be revoked by the owner. Only the owner can manage account-bound browsers and import credentials.

## Grok instructions and notifications

In the conversation for the intended Bot, give it the fixed maintenance URL and these instructions:

> Use the paired maintenance browser to review Instagram and YouTube account status. Notify me once for a new login incident or due review. Identify the platform and the displayed date. When the provider requires my password or identity check, open the correct noVNC page and let me take over. After the downloader confirms the account, retry eligible work once and report the result. Keep credential values out of messages.

Grok can watch the authenticated page with a routine in the paired browser. For push notifications instead, the host operator may configure the worker environment with `MEDIA_BOT_GROK_ROUTINE_URL` and `MEDIA_BOT_GROK_ROUTINE_TOKEN_FILE`. Store the routine-specific bearer key in a private file readable by the worker. A webhook carries an event ID, platform and fixed reason. Use the event ID for deduplication. An accepted webhook records delivery to the routine, while the incident remains open until the service receives a verified recovery. Without webhook credentials the incidents remain available in the maintenance console.
