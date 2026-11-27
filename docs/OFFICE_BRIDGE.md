# 工作助手 × AI office 連線教學（選用）

> 這個功能是給 **AI office**（agentco，一套在你電腦上執行的多代理開發系統）的使用者。
> 沒有使用 AI office 的話，在 `.env` 設定 `OFFICE_ENABLED=false` 即可，不需要看這份文件。
> 以下用預設名字「老王」稱呼工作助手。

```
你的 Windows 電腦                               雲端主機（老王）
AI office ── .agentco/events.jsonl ─► 橋接程式 ─► Discord #office-relay ─► 老王 ─► #工作 通知你
                agentco task ...   ◄─ 橋接程式 ◄─ Discord #office-relay ◄─ 老王 ◄─ 你下指令
```

橋接程式只往外連到 discord.com，**不用開任何連接埠**；電腦關機或睡眠時，老王會顯示「辦公室離線」，開機後自動恢復並補報。

---

## 步驟 1：建立私人中繼頻道

1. 在 Discord 伺服器建立文字頻道，名稱 **`office-relay`**，打開「**私人頻道**」。
2. 在「新增成員或身分組」只加入 **老王**（不用加阿福、錢董）。
3. 對頻道按右鍵 →「**複製頻道 ID**」，記下來。

> 這個頻道裡會出現 `EVT`、`CMD`、`HB` 開頭的機器訊息，是老王與橋接程式在溝通，不用理會，也可以把頻道設為靜音。

## 步驟 2：在主機上啟用

確認主機的 `.env` 有：

```
OFFICE_ENABLED=true
CHANNEL_RELAY=office-relay
```

然後套用：

```bash
cd ~/butler-agent && docker-compose up -d
```

## 步驟 3：在 Windows 電腦下載程式

開 PowerShell：

```powershell
cd $HOME
git clone https://github.com/<你的帳號>/discord-ai-assistants.git butler-agent
cd butler-agent\office_bridge
copy bridge_config.example.json bridge_config.json
notepad bridge_config.json
```

（第一次 clone 私人 repo 會跳出 GitHub 登入視窗，登入即可。）

## 步驟 4：填設定檔

```json
{
  "discord_token": "老王的 Bot Token（跟主機 .env 的 WORK_TOKEN 一樣）",
  "relay_channel_id": "步驟 1 複製的頻道 ID",
  "agentco": "C:\\Users\\你\\ai-agent-office\\.venv\\Scripts\\agentco.exe",
  "projects": [
    {"name": "主專案", "path": "C:\\Users\\你\\code\\我的專案"}
  ]
}
```

- **路徑裡的 `\` 要寫成兩個 `\\`**（JSON 的規定）。
- `agentco`：AI office 虛擬環境裡的 `agentco.exe`。不確定在哪，可以在啟用 venv 的 PowerShell 執行 `(Get-Command agentco).Source`。
- `projects`：你平常執行 `agentco` 的專案資料夾。**必須是 git repo**（AI office 只能處理 git 專案）。可以放多個，第一個是預設專案。
- 這個檔案有 Token，**不會**被提交到 GitHub（已在 .gitignore）。

## 步驟 5：先手動測試

```powershell
py bridge.py
```

看到「橋接程式啟動」後，到 Discord `#工作` 頻道問老王：**「辦公室在線嗎？」**
老王回答在線（或 ping 成功）就代表通了。按 `Ctrl+C` 停止。

## 步驟 6：安裝成開機自動執行

```powershell
powershell -ExecutionPolicy Bypass -File install_bridge.ps1
```

之後每次登入 Windows 都會在背景自動啟動（不跳視窗），當掉 1 分鐘內自動重啟。

| 想做什麼 | 指令（在 office_bridge 資料夾） |
|---|---|
| 看記錄 | `Get-Content bridge.log -Tail 30 -Encoding UTF8` |
| 看派工的執行輸出 | `Get-Content agentco_runs.log -Tail 50 -Encoding UTF8` |
| 更新程式 | `git pull`，然後到「工作排程器 › butler-agent」對工作按右鍵 → 結束 → 執行 |
| 移除 | `powershell -ExecutionPolicy Bypass -File uninstall_bridge.ps1` |

---

## 注意事項

- **不要同時執行兩個橋接程式**（例如背景排程一個、又手動 `py bridge.py` 一個），否則同一個指令會被執行兩次。
- 換了工作助手的 Discord Token 後，`bridge_config.json` 的 `discord_token` 也要一起換，然後重新啟動：

  ```powershell
  Stop-ScheduledTask -TaskPath "\butler-agent\" -TaskName "butler-agent office bridge"; Start-ScheduledTask -TaskPath "\butler-agent\" -TaskName "butler-agent office bridge"
  ```

- 設定檔填錯時，橋接程式會直接列出哪個欄位有問題（例如專案資料夾不是 git repo）。

## 你可以對老王說

- 「辦公室現在什麼狀況？」
- 「今天辦公室做了哪些事？」
- 「叫辦公室修正 README 的錯字」
- 「批准 20261201-1530-xxxx」、「繼續那個任務，再加 1 個 session」、「取消它」
- 「各家 CLI 今天用了多少？」

老王會**自動通知**：任務開工、等你批准、完成／受阻／失敗、問題的回答；每天 **18:30** 發工作總結（當天沒有事件就不發）。

## 安全說明

- 橋接程式只執行固定的幾種 `agentco` 指令（派工、批准、接續、取消、查看、用量），參數不經過 shell，無法被用來執行其他程式。
- 只接受老王 Bot 帳號自己發的指令；老王只聽你（`OWNER_ID`）一個人的話。
- 派出去的任務和你在電腦上親手執行 `agentco task new` 完全一樣：在獨立 worktree 與分支上工作，不會自動合併。
