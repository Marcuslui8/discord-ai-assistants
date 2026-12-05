# Discord AI Assistants

**住在你 Discord 伺服器裡的三位私人 AI 助手**：管家、財務顧問、專案經理，大腦是 Claude。他們會定時向你匯報，被呼叫時馬上回應，也會互相溝通合作。

[English →](README.md)

| 助手 | 角色 | 能做什麼 |
|---|---|---|
| 🤵 **阿福** | 管家 | 用自然語言記錄行程與待辦、檢查時間衝突、**行程前 30 分鐘提醒**、**07:30 晨報**、**21:30 明日預告** |
| 💰 **錢董** | 財務 | 美股＋台股即時報價、持倉與損益（自動換算台幣）、交易紀錄、**價格警報**、**波段追蹤**（從高點回落／低點反彈 N% 通知）、**技術訊號**（新高新低、季線、爆量）、**配息行事曆**與除息提醒、現金流預估、大漲大跌自動上網找原因、記帳與每月預算；**台股盤前／收盤、美股盤前匯報**（平靜的日子只發一行摘要）、每月 1 號月報 |
| 💼 **老王** | 工作 | 把想法整理成清楚的任務並追蹤進度。**選用**：連接電腦上的 AI office，從 Discord 派工並即時收到通知 |

在 Discord 對任何一位助手說「以後你叫〔新名字〕」就能改名。新名字存入 SQLite，重新啟動後仍優先於 `.env` 的預設名字。對你的稱呼和匯報時間可在 `.env` 調整。

## 特色

- **自然對話**：「明天下午三點跟客戶開會」、「午餐 150」、「〔股票〕跌破〔價位〕通知我」。
- **用對話建立持股**：告訴財務助手每檔美股或台股的名稱或代號、股數與均價。如果啟動時沒有持股、波段追蹤或價格警報，財務頻道會收到一次歡迎訊息。
- **定時匯報**：晨報、盤前盤後報告，以及每週日的**三人聯合週報**（三位各寫自己的部分，管家主持並給出跨領域建議）。
- **互相合作**：助手可以互相詢問，對話公開在 `#助手會議室`。
- **長期記憶**：記得你的偏好、習慣與目標。
- **Notion 同步（選用）**：行程、待辦、記帳、持倉、週報每 15 分鐘同步到 Notion 資料庫。
- **便宜**：日常用 Claude Haiku，只有深度分析用 Sonnet；啟用提示詞快取；提醒不經過 AI。一般用量每月 **約 US$3–8**，主機可用 Google Cloud 免費方案。
- **只聽你的**：助手只回應一位 Discord 使用者（你）。

## 運作方式

```
               你的 Discord 伺服器
 ┌─────────┬─────────┬─────────┬──────────────┐
 │ #管家    │ #財務    │ #工作    │ #助手會議室    │
 └────┬────┴────┬────┴────┬────┴──────┬───────┘
      │         │         │           │
   🤵 管家    💰 財務    💼 工作  ◄── 互相詢問
      └─────────┼─────────┘
        一個 Python 程式（Docker，24 小時運行）
        ├─ Claude API＋工具呼叫（大腦）
        ├─ 排程器（匯報、提醒、價格警報）
        ├─ SQLite（行程、待辦、帳務、持倉、記憶）
        └─ 選用：Notion 同步、AI office 橋接
```

架構細節與如何新增工具：[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)

## 快速開始

需要：Discord 帳號、[Anthropic API Key](https://console.anthropic.com)、一台能跑 Docker 的主機（Google Cloud e2-micro 免費方案就夠）。

```bash
git clone https://github.com/<你的帳號>/discord-ai-assistants.git
cd discord-ai-assistants
cp .env.example .env     # 填入 API Key、三個 Bot Token、你的 Discord 使用者 ID
docker-compose up -d --build
```

完整圖文步驟：**[docs/SETUP.md](docs/SETUP.md)**

## 你可以這樣說

| 對誰 | 例子 |
|---|---|
| 🤵 管家 | 「下週三下午兩點看牙醫」、「這週有什麼行程？」、「提醒我週五前繳電話費」、「現在產生週報」 |
| 💰 財務 | 「我持有〔股票〕〔股數〕股，均價〔均價〕」、「〔股票〕從高點回落 5% 時通知我」、「午餐 150」、「餐飲預算每月 6000」、「這個月花了多少？」、「下個月會領多少股息？」 |
| 💼 工作 | 「幫我把這個想法整理成任務：…」、「這週的優先順序是什麼？」 |
| 任何一位 | 在 `#助手會議室` @他們，或私訊 |

## 文件

| 文件 | 內容 |
|---|---|
| [docs/SETUP.md](docs/SETUP.md) | 建立 Discord Bot、申請 API Key、部署到免費主機 |
| [docs/CONFIGURATION.md](docs/CONFIGURATION.md) | `.env` 所有設定、改名、調整性格 |
| [docs/NOTION.md](docs/NOTION.md) | 選用：Notion 同步 |
| [docs/OFFICE_BRIDGE.md](docs/OFFICE_BRIDGE.md) | 選用：工作助手連接 AI office |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | 程式架構、資料流程、新增工具 |

## 開發

```bash
pip install -r requirements.txt pytest
python -m pytest -q      # 測試使用假的 Claude，不會呼叫 API、不花錢
python -m assistants     # 本機執行（需先把 .env 載入環境變數）
```

## 安全提醒

- 不要提交或分享 `.env`。Token 或 API Key 一旦外洩（包括截圖），**立刻重設**：Discord Developer Portal → Bot → Reset Token；Anthropic Console → API Keys。
- 在 Anthropic Console 設定每月花費上限。
- 股價來自免費的非官方介面（Yahoo Finance、證交所）。財務助手提供的是資訊整理，**不是投資建議**，也不會替你下單。

## 授權

[MIT](LICENSE)
