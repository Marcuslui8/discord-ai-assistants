# 設定說明

主機的環境變數放在 `.env`（從 [`.env.example`](../.env.example) 複製）。改完後執行：

```bash
cd ~/butler-agent && docker-compose up -d
```

## 必填

| 變數 | 說明 |
|---|---|
| `ANTHROPIC_API_KEY` | Anthropic API Key |
| `BUTLER_TOKEN` / `FINANCE_TOKEN` / `WORK_TOKEN` | 三個 Discord Bot 的 Token |
| `OWNER_ID` | 你的 Discord 使用者 ID。助手只回應這個人 |

## 助手名字與稱呼

| 變數 | 預設 | 說明 |
|---|---|---|
| `BUTLER_NAME` | 阿福 | 管家的預設名字 |
| `FINANCE_NAME` | 錢董 | 財務助手的預設名字 |
| `WORK_NAME` | 老王 | 工作助手的預設名字 |
| `OWNER_TITLE` | 少爺 | 管家怎麼稱呼你（例如：老闆、小姐、主人） |

在 Discord 對該助手說「以後你叫〔新名字〕」即可更改自己與其他助手對它的稱呼。新名字去掉前後空白後須為 1～32 字，且不能與其他助手目前的名字相同。SQLite 會保留新名字，重新啟動後仍優先於 `.env` 的預設名字。若 Discord 伺服器暱稱同步失敗，可手動修改或給 Bot「更改暱稱」權限。

持股由對話建立，例如對財務助手說「我持有〔美股或台股名稱／代號〕〔股數〕股，均價〔均價〕」。

### 改性格

性格、口頭禪與職責寫在 [`assistants/personas.py`](../assistants/personas.py)，直接修改文字即可。例如把財務助手從「毒舌交易員」改成「溫和的理財規劃師」，只要改 `FINANCE` 那段的「性格」那一行。文字中的 `{butler}`、`{finance}`、`{work}`、`{title}` 會自動換成你設定的名字。

改完後執行 `bash deploy/update.sh`（或 `docker-compose up -d --build`）。

## 頻道

| 變數 | 預設 | 說明 |
|---|---|---|
| `CHANNEL_BUTLER` | 管家 | 管家的頻道：在這裡直接說話，管家就會回應；匯報與提醒也發在這裡 |
| `CHANNEL_FINANCE` | 財務 | 財務助手的頻道 |
| `CHANNEL_WORK` | 工作 | 工作助手的頻道 |
| `CHANNEL_COUNCIL` | 助手會議室 | 助手互相詢問的對話、三人週報都發在這裡 |

在其他頻道 @ 助手，或私訊助手，也會回應。

## 模型

| 變數 | 預設 | 用在哪裡 |
|---|---|---|
| `MODEL_DEFAULT` | `claude-haiku-5-5` | 日常對話、每日匯報、週報各段落 |
| `MODEL_DEEP` | `claude-sonnet-5-5` | 週報總結、月報 |

想要更聰明（也更貴）的日常對話，可以把 `MODEL_DEFAULT` 改成 `claude-sonnet-5-5`。

## 時間與匯報

所有時間是 24 小時制，時區由 `TIMEZONE` 決定（預設 `Asia/Taipei`）。

| 變數 | 預設 | 說明 |
|---|---|---|
| `BUTLER_MORNING` | 07:30 | 管家晨報：今日行程、待辦 |
| `BUTLER_EVENING` | 21:30 | 管家明日預告 |
| `REMIND_BEFORE_MINUTES` | 30 | 行程開始前幾分鐘提醒（不經過 AI，免費） |
| `FINANCE_TW_PRE` | 08:30 | 週一到週五：台股盤前＋昨夜美股 |
| `FINANCE_TW_CLOSE` | 14:00 | 週一到週五：台股收盤 |
| `FINANCE_US_PRE` | 21:00 | 週一到週五：美股盤前 |
| `ALERT_CHECK_MINUTES` | 5 | 價格警報檢查間隔 |
| `WEEKLY_REPORT` | 20:00 | 每週日：三人聯合週報 |

| `NOTABLE_MOVE_PCT` | 3 | 有持股漲跌超過這個 %、或當天有警報／技術訊號／即將除息時，才請 AI 寫完整匯報；否則只發一行摘要（不耗 token） |
| `NEWS_MOVE_PCT` | 5 | 持股或追蹤中的股票漲跌超過這個 % 時，上網搜尋原因（每檔每個交易日一次） |
| `NEWS_DAILY_LIMIT` | 3 | 每天最多搜尋幾次新聞；設 0 關閉。額度優先給對持倉影響最大的股票 |
| `NEWS_MAX_SEARCHES` | 1 | 每次新聞查詢最多搜尋幾次網路 |
| `MODEL_NEWS` | （空） | 新聞查詢用的模型；留空沿用 `MODEL_DEEP`，填 `claude-haiku-5-5` 更省 |
| `DIVIDEND_REMIND` | 19:30 | 已公告的除息日，前一天提醒 |
| `TECH_TW` | 14:10 | 週一到週五：台股收盤後檢查技術訊號 |
| `TECH_US` | 05:30 | 台灣時間週二到週六清晨：美股收盤後檢查技術訊號 |

| `TW_FEE_RATE` | 0.001425 | 台股手續費率 |
| `TW_FEE_DISCOUNT` | 1 | 手續費折扣（6 折填 0.6） |
| `TW_MIN_FEE` | 1 | 最低手續費（零股通常 1 元、整股通常 20 元） |

- 台股未實現損益會**扣掉預估賣出費用**（手續費＋證交稅：個股 0.3%、ETF 0.1%、債券 ETF 免稅），和券商 App「不含息」的總損益算法相同。持倉均價請用含買進手續費的成本（總成本 ÷ 股數）。
- 財務的每日匯報**只有在你輸入過持倉後才會發送**；美股盤前只有持有美股時才發。
- 技術訊號：創 52 週新高／新低、站上／跌破季線（60 日均線）、爆量（2 倍於 20 日均量）。有訊號才通知。
- 每月 1 號 09:00 固定發送上個月的收支月報。
- 主機重啟時，錯過 60 分鐘內的匯報會補發。
- 想立刻看某份匯報：對管家說「現在產生週報／晨報／明日預告」。

## 選用：Notion 同步

| 變數 | 說明 |
|---|---|
| `NOTION_TOKEN` | Notion 整合的密鑰（`ntn_` 開頭）。不填就不同步 |
| `NOTION_PARENT_PAGE` | 資料庫要建在哪個頁面底下（頁面網址或 32 碼 ID） |
| `NOTION_SYNC_MINUTES` | 同步間隔，預設 15 分鐘 |

見 [NOTION.md](NOTION.md)。

## 選用：AI office

| 變數 | 預設 | 說明 |
|---|---|---|
| `OFFICE_ENABLED` | `true`（`.env.example` 裡是 `false`） | 是否啟用 AI office 工具。沒有使用 AI office 請設為 `false`，工作助手會變成一般的專案經理 |
| `CHANNEL_RELAY` | office-relay | 工作助手與橋接程式溝通的私人頻道 |
| `WORK_EVENING` | 18:30 | AI office 每日工作總結（當天沒有事件就不發） |

見 [OFFICE_BRIDGE.md](OFFICE_BRIDGE.md)。

## 進階

| 變數 | 預設 | 說明 |
|---|---|---|
| `DB_PATH` | `/data/assistants.db` | SQLite 資料庫位置。Docker 裡對應到主機的 `~/butler-agent/data/` |

## 怎麼省 token

設計原則：**程式負責「盯」，AI 負責「想」**。

| 不耗 token（程式） | 耗 token（AI） |
|---|---|
| 價格警報、波段追蹤、技術訊號、除息提醒、行程提醒、平靜日的一行摘要、Notion 同步 | 對話、有事時的匯報、週報、月報、大漲大跌找原因（Sonnet＋網路搜尋） |

想知道花了多少：問任何一位助手「這週 AI 花了多少錢？」，週報裡也會附上。

## 費用估算

以每天約 30 次對話、15 份匯報估算：

| 項目 | 每月 |
|---|---|
| Claude API（Haiku 為主，週報與月報用 Sonnet） | 約 US$3–8 |
| Google Cloud e2-micro（免費方案） | US$0 |
| 股價資料、Notion、Discord | US$0 |

實際用量可以在 Anthropic Console 的 Usage 頁面查看。務必在 Console 設定每月花費上限。
