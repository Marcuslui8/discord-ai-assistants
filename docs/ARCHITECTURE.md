# 架構與開發

## 程式結構

```
assistants/
├── __main__.py     進入點：讀設定、檢查必填、啟動 App
├── app.py          三個 Discord Bot、助手互相溝通、定時匯報、週報
├── brain.py        Claude 工具呼叫迴圈（每位助手一個 Brain）
├── personas.py     三位助手的性格與職責（系統提示詞）
├── config.py       從環境變數讀設定
├── db.py           SQLite 資料表與存取
├── scheduler.py    每日／每週／每月工作、間隔工作、行程提醒
├── quotes.py       股價與匯率（Yahoo Finance，台股另有證交所備援）
├── notion.py       單向同步到 Notion
└── tools/
    ├── base.py     Tool 與 ToolContext 定義
    ├── common.py   共用：長期記憶、詢問其他助手
    ├── butler.py   管家：行程、待辦、手動觸發定時工作
    ├── finance.py  財務：報價、持倉、交易、警報、記帳、預算
    └── work.py     工作：AI office 狀態、事件、下指令（選用）
office_bridge/      選用：在 Windows 電腦上執行的 AI office 橋接程式（只用標準函式庫）
deploy/             主機安裝與更新腳本
tests/              測試（使用假的 Claude client，不呼叫 API）
```

## 一則訊息的流程

1. 你在 `#管家` 說「明天下午三點開會」。
2. `Assistant.on_message` 確認是你（`OWNER_ID`）、而且是管家的頻道。
3. `Brain.think` 組出請求：
   - `system`：該助手的固定系統提示詞（可快取）。
   - `messages`：這個頻道最近 20 則對話（只有文字）＋這次的訊息。這次訊息前面會加上 `[現在時間]` 與 `[記憶]` 背景區塊。
   - `tools`：該助手可以用的工具。
4. Claude 回傳 `tool_use`（例如 `add_event`）→ 執行工具 → 把結果傳回 → 直到 Claude 不再呼叫工具（最多 8 輪）。
5. 最後的文字回覆到 Discord，對話存進 SQLite。

## 助手互相溝通

每位助手都有 `ask_agent` 工具（只列出另外兩位）。呼叫時：

1. 問題以發問者的身分發到 `#助手會議室`。
2. 被問的助手用自己的 Brain 回答。**它不能再轉問別人**，避免無限迴圈。
3. 回答以被問者的身分發到 `#助手會議室`，同時回傳給發問者。

## 定時工作

`scheduler.py` 每 30 秒檢查一次：

- **行程提醒**：開始前 N 分鐘內、還沒提醒過的行程。用固定格式發送，不呼叫 AI。
- **DailyJob**：指定時間，可限定星期幾（`weekdays`）或每月幾號（`monthday`）。執行前先記錄「今天已執行」，失敗也不會一直重試；錯過 60 分鐘內的會補發。
- **IntervalJob**：固定間隔，例如價格警報、Notion 同步。

匯報都是「程式收集資料 → 請助手依資料寫成匯報」。這時不開放工具，回覆比較便宜也比較可預測。

## 成本設計

- 系統提示詞與工具清單固定不變，並使用 `cache_control` 讓提示詞快取命中。
- 會變動的內容（時間、記憶）放在使用者訊息裡，不放在系統提示詞。
- 日常用 Haiku；只有週報總結與月報用 Sonnet。
- 提醒、價格警報觸發、AI office 事件通知都不經過 AI。

## 新增一個工具

以「幫管家加一個查天氣的工具」為例：

```python
# assistants/tools/butler.py
async def get_weather(ctx: ToolContext, city: str) -> str:
    ...  # 呼叫天氣 API
    return "台北 23°C 多雲"

BUTLER_TOOLS.append(
    Tool("get_weather", "查詢城市的天氣。", {"city": {"type": "string"}}, ["city"], get_weather)
)
```

- 處理函式第一個參數固定是 `ctx`（可以用 `ctx.db`、`ctx.now()`、`ctx.settings`）。
- 可以是一般函式或 `async` 函式；回傳字串，或可轉成 JSON 的物件。
- 函式丟出的例外會以錯誤回報給 Claude，讓它自己修正或告訴你。
- 記得在 `tests/` 加測試。

## 資料

SQLite 資料表：`events`、`todos`、`memories`、`messages`、`holdings`、`trades`、`alerts`、`ledger`、`budgets`、`office_events`、`notion_map`、`kv`。

- 時間一律存成含時區的 ISO 8601 字串（設定的時區）。
- 資料庫在主機的 `~/butler-agent/data/assistants.db`，備份這個檔案即可。

## 測試

```bash
pip install -r requirements.txt pytest
python -m pytest -q
```

GitHub Actions 會在每次 push 時自動跑測試（`.github/workflows/test.yml`）。
