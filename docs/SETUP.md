# 安裝教學

從零開始大約 40 分鐘。完成後三位助手會 24 小時在線，不需要開著你的電腦。

> **金鑰和 Token 不要貼到任何聊天、Issue 或截圖裡**，只填在主機上的 `.env`。

**目錄**

1. [取得程式碼](#步驟-1取得程式碼)
2. [建立 Discord 伺服器與頻道](#步驟-2建立-discord-伺服器與頻道)
3. [建立 3 個 Discord Bot](#步驟-3建立-3-個-discord-bot)
4. [申請 Anthropic API Key](#步驟-4申請-anthropic-api-key)
5. [建立免費主機](#步驟-5建立-google-cloud-免費主機)
6. [在主機上安裝](#步驟-6在主機上安裝)
7. [試試看](#步驟-7試試看)
8. [日常維護](#日常維護)
9. [常見問題](#常見問題)

---

## 步驟 1：取得程式碼

在 GitHub 上按 **Fork**（或 Use this template），把 repo 複製到你自己的帳號。之後要改設定或程式，都在你自己的 repo 裡改。

- **公開 repo**：主機可以直接 `git clone`。
- **私人 repo**：主機需要一把唯讀的 deploy key，步驟 6 會說明。

## 步驟 2：建立 Discord 伺服器與頻道

1. Discord 左側「＋」→「建立我的伺服器」→「僅供我和我的朋友使用」。
2. 建立 4 個文字頻道（名稱要和 `.env` 的 `CHANNEL_*` 一致，預設如下）：
   `管家`、`財務`、`工作`、`助手會議室`
3. 取得你自己的使用者 ID：
   - 使用者設定 → 進階 → 開啟「**開發者模式**」。
   - 對自己的頭像按右鍵 →「複製使用者 ID」，這就是 `OWNER_ID`。

## 步驟 3：建立 3 個 Discord Bot

到 <https://discord.com/developers/applications>，**以下重複 3 次**（管家、財務、工作）：

1. 右上「New Application」→ 輸入名字（例如 `阿福`）→ Create。
2. 左側「**Bot**」：
   - 可以在這裡改頭像與名字（Username）。
   - 往下找到 **Privileged Gateway Intents**，打開「**MESSAGE CONTENT INTENT**」→ Save Changes。**沒開的話 Bot 讀不到你的訊息。**
   - 按「**Reset Token**」→ 複製 Token，分別是 `BUTLER_TOKEN`、`FINANCE_TOKEN`、`WORK_TOKEN`。
3. 左側「**OAuth2**」→「OAuth2 URL Generator」：
   - Scopes 勾 `bot`。
   - Bot Permissions 勾：`View Channels`、`Send Messages`、`Read Message History`、`Embed Links`、`Attach Files`。
   - 若希望助手改名時也能同步伺服器暱稱，加勾 `Change Nickname`（更改暱稱）。
   - 複製最下面的網址，用瀏覽器打開 → 選你的伺服器 → 授權。

## 步驟 4：申請 Anthropic API Key

1. 到 <https://console.anthropic.com> 註冊並登入。
2. **Billing**：先儲值 US$5–10。
3. **Limits**：設定每月花費上限，建議 **US$10**。
4. **API Keys** → Create Key → 複製（`sk-ant-` 開頭，只會顯示一次），這是 `ANTHROPIC_API_KEY`。

## 步驟 5：建立 Google Cloud 免費主機

任何能跑 Docker 的 Linux 主機都可以；以下以 Google Cloud 免費方案為例。

1. 到 <https://console.cloud.google.com>，啟用帳單（需要信用卡驗證；符合免費方案就不會扣款）。
2. 選單 → **Compute Engine** → VM 執行個體 →「建立執行個體」。
3. 設定**一定要符合免費方案**：

   | 項目 | 設定 |
   |---|---|
   | 區域 | `us-west1`、`us-central1` 或 `us-east1` 擇一（Zone 隨便選一個） |
   | 機器類型 | 系列 **E2** → **e2-micro** |
   | 開機磁碟 | **Debian 12 (bookworm) x86/64**、**Standard persistent disk**、**30 GB** |
   | 快照排程 | 關閉 |

   右側的月費估算**不會扣掉免費額度**，看到 $6–7 是正常的。免費方案細節以 Google 官方「Free Tier」頁面為準。
4. 建議到「帳單 → 預算與快訊」設一個 **US$1 預算提醒**，有任何費用都會通知你。
5. 建好後，按該主機的「**SSH**」按鈕開啟終端機。

## 步驟 6：在主機上安裝

### 6-1 安裝 Docker

在 SSH 視窗貼上以下指令（把 `<你的帳號>` 換掉）：

```bash
curl -fsSL -o setup-vm.sh https://raw.githubusercontent.com/<你的帳號>/discord-ai-assistants/main/deploy/setup-vm.sh
bash setup-vm.sh
```

**私人 repo** 的 raw 網址下載不到，改成這樣：在 GitHub 打開 `deploy/setup-vm.sh` →「Raw」→ 全選複製 → 在 SSH 輸入 `nano setup-vm.sh` 貼上存檔（`Ctrl+O`、Enter、`Ctrl+X`）→ 執行：

```bash
bash setup-vm.sh --deploy-key
```

最後會印出一行 `ssh-ed25519 ...`，貼到 GitHub repo → **Settings → Deploy keys → Add deploy key**（**不要**勾 Allow write access）。

### 6-2 下載程式並設定

**關掉 SSH 視窗再重新開一次**（讓 docker 權限生效），然後：

```bash
# 公開 repo
git clone https://github.com/<你的帳號>/discord-ai-assistants.git ~/butler-agent
# 私人 repo（用 deploy key）
# git clone git@github.com:<你的帳號>/discord-ai-assistants.git ~/butler-agent

cd ~/butler-agent
cp .env.example .env
nano .env
```

填入必填的 5 個值（`ANTHROPIC_API_KEY`、三個 Token、`OWNER_ID`）。`=` 前後不要有空格、不要加引號。沒有使用 AI office 的話，確認 `OFFICE_ENABLED=false`。其他設定見 [CONFIGURATION.md](CONFIGURATION.md)。

存檔後啟動：

```bash
docker-compose up -d --build
docker-compose logs -f
```

看到三行「上線」就成功了（`Ctrl+C` 離開記錄畫面，Bot 會繼續在背景執行）。

> 記錄裡的 `PyNaCl is not installed` 警告可以忽略，那是語音功能用的。

## 步驟 7：試試看

在 `#管家`：

- 「明天下午三點跟客戶開會，在信義區」
- 「提醒我週五前繳電話費」
- 「這週有什麼行程？」

在 `#財務` 用對話建立持股。這些句子是範例，請換成你的美股或台股名稱／代號、股數與均價。持股、波段追蹤與價格警報都空白時，財務助手會在上線後發一次歡迎訊息。

- 「我的目標是 3 年存到 100 萬」
- 「我持有〔股票〕〔股數〕股，均價〔均價〕」
- 「〔股票〕跌破〔價位〕通知我」
- 「午餐 150」、「餐飲預算每月 6000」、「這個月花了多少？」

在 `#助手會議室` @管家：「請問財務那邊我的存錢目標是什麼？」看他們互相溝通。

---

## 日常維護

**平常不需要做任何事**：匯報、提醒、同步都會自動執行，主機重開機後也會自動啟動。

| 想做什麼 | 指令（在 SSH 視窗） |
|---|---|
| 更新到 GitHub 上的最新版 | `bash ~/butler-agent/deploy/update.sh` |
| 改了 `.env` 後套用 | `cd ~/butler-agent && docker-compose up -d` |
| 看記錄 | `cd ~/butler-agent && docker-compose logs --tail 100` |
| 重新啟動 | `cd ~/butler-agent && docker-compose restart` |
| 備份資料 | 下載 `~/butler-agent/data/assistants.db` |
| 安全地檢查設定（遮住密鑰） | `sed -E 's/(KEY\|TOKEN)=(.{6}).*/\1=\2****/' ~/butler-agent/.env` |

只有在你改了程式或 `.env` 時才需要更新。

## 常見問題

**Bot 在線但不回應**
- 確認 Developer Portal 的 **MESSAGE CONTENT INTENT** 有打開。
- 確認 `OWNER_ID` 是你自己的使用者 ID。
- 在自己的頻道直接說話就會回應；在其他頻道要 @它。

**記錄顯示「找不到」頻道**
頻道名稱要和 `.env` 的 `CHANNEL_*` 完全一樣。

**財務助手說查不到報價**
報價來自免費的非官方介面，偶爾會被限流。看記錄裡的 `報價 ... 失敗` 訊息；通常過幾分鐘就恢復。

**Token 或 API Key 外洩了**
立刻重設：Discord Developer Portal → Bot → Reset Token；Anthropic Console → API Keys 刪除舊的、建立新的。更新 `.env` 後執行 `docker-compose up -d --force-recreate`。

**想換掉助手的名字或稱呼**
直接對該助手說「以後你叫〔新名字〕」。對話中設定的名字會保留，`.env` 提供預設名字。若暱稱同步失敗，可以手動更改伺服器暱稱，或給 Bot「更改暱稱」權限。[名字與稱呼設定](CONFIGURATION.md#助手名字與稱呼)
