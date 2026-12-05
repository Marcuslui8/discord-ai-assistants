"""AI office 橋接程式：在你的 Windows 電腦上背景執行，連接 AI office 和 Discord 的老王。

- 讀各專案的 .agentco/events.jsonl，把重要事件發到 Discord 的中繼頻道（EVT）。
- 讀中繼頻道裡老王發的指令（CMD），在電腦上執行 agentco，再回報結果（ACK）。
- 每 2 分鐘發一次心跳（HB），老王據此判斷辦公室是否在線。

只用 Python 標準函式庫，不需要另外安裝套件。只往外連到 discord.com，不用開任何連接埠。
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "bridge_config.json"
STATE_PATH = HERE / "bridge_state.json"
LOG_PATH = HERE / "bridge.log"
API = "https://discord.com/api/v10"
USER_AGENT = "DiscordBot (https://github.com/discord/discord-api-docs, 1.0) butler-agent-bridge"

# 轉發到 Discord 的事件（其他如每個 session 的細節只留在 AI office 介面）
FORWARD_KINDS = {"office_start", "office_tier", "office_status", "office_end", "office_answer", "office_approved",
                 "job_end"}
TEXT_LIMIT = 1200
OUTPUT_LIMIT = 1500
HEARTBEAT_SECONDS = 120
POLL_SECONDS = 3
CAPTURE_ACTIONS = {"task_list", "task_show", "task_cancel", "usage"}
MESSAGE_LIMIT = 2000  # Discord 單則訊息上限


def fit_message(kind: str, obj: dict, field: str, limit: int = MESSAGE_LIMIT) -> str:
    """序列化成「kind JSON」並縮短 obj[field] 直到放得下；不能直接截斷訊息，否則 JSON 會壞掉。"""
    obj = dict(obj)
    text = str(obj.get(field) or "")
    while True:
        msg = f"{kind} " + json.dumps(obj, ensure_ascii=False)
        if len(msg) <= limit:
            return msg
        if not text:
            if obj.get("data"):  # 保底：其他欄位本身就太長時，丟掉附加資料
                obj["data"] = {}
                continue
            log.warning("%s 訊息仍超過 %s 字，略過不送", kind, limit)
            return f"{kind} " + json.dumps({"id": obj.get("id"), "ok": False, "output": "回報過長"}
                                           if kind == "ACK" else {"kind": "oversized"}, ensure_ascii=False)
        # 跳脫字元（\n、\"）會讓 JSON 比原文長，所以多砍一點再重試
        text = text[:max(len(text) - (len(msg) - limit) - 20, 0)]
        obj[field] = text + "…（已截斷）"
DETACHED_ACTIONS = {"task_new", "task_approve", "task_resume"}
DETACH_GRACE_SECONDS = 8
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

log = logging.getLogger("bridge")


# ---------------- Discord REST ----------------


class Discord:
    def __init__(self, token: str, channel_id: str):
        self.token, self.channel_id = token, channel_id
        self.me: str | None = None

    def call(self, method: str, path: str, body: dict | None = None) -> dict | list | None:
        data = json.dumps(body).encode() if body is not None else None
        for _ in range(5):
            req = urllib.request.Request(API + path, data=data, method=method, headers={
                "Authorization": f"Bot {self.token}", "User-Agent": USER_AGENT,
                "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=20) as r:
                    raw = r.read()
                    return json.loads(raw) if raw else None
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    wait = float(json.loads(e.read() or b"{}").get("retry_after", 2))
                    time.sleep(wait + 0.2)
                    continue
                if e.code == 404 and method == "DELETE":
                    return None
                raise
        raise RuntimeError("Discord 持續限流")

    def whoami(self) -> str:
        self.me = self.call("GET", "/users/@me")["id"]
        return self.me

    def send(self, content: str) -> str:
        return self.call("POST", f"/channels/{self.channel_id}/messages",
                         {"content": content[:2000], "allowed_mentions": {"parse": []}})["id"]

    def delete(self, message_id: str) -> None:
        self.call("DELETE", f"/channels/{self.channel_id}/messages/{message_id}")

    def messages_after(self, after: str | None) -> list[dict]:
        q = f"?limit=50&after={after}" if after else "?limit=1"
        msgs = self.call("GET", f"/channels/{self.channel_id}/messages{q}") or []
        return sorted(msgs, key=lambda m: int(m["id"]))


# ---------------- 狀態 ----------------


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def save_json(path: Path, data) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


# ---------------- 事件 ----------------


def compact_event(rec: dict, project: str) -> dict:
    data = rec.get("data") or {}
    keep = {k: data[k] for k in ("tier", "max_sessions", "ask", "dry_run", "returncode") if k in data}
    if rec.get("kind") == "office_end":
        usage = data.get("usage") or {}
        keep["sessions"] = usage.get("sessions") if isinstance(usage, dict) else None
        rw = data.get("remaining_work") or []
        if rw:
            keep["remaining_work"] = [str(x)[:120] for x in rw[:5]]
    return {"project": project, "ts": rec.get("ts"), "kind": rec.get("kind"), "state": rec.get("state"),
            "task_id": rec.get("task_id"), "dept": rec.get("dept"),
            "text": str(rec.get("text") or "")[:TEXT_LIMIT], "data": keep}


def read_new_events(path: Path, offset: int) -> tuple[list[dict], int]:
    """從 offset 讀到最後一個完整的行。檔案變小（被清掉）時從頭讀。"""
    if not path.exists():
        return [], 0
    size = path.stat().st_size
    if offset > size:
        offset = 0
    if offset == size:
        return [], offset
    with path.open("rb") as f:
        f.seek(offset)
        chunk = f.read()
    end = chunk.rfind(b"\n")
    if end < 0:
        return [], offset
    out = []
    for line in chunk[: end + 1].splitlines():
        try:
            out.append(json.loads(line.decode("utf-8")))
        except ValueError:
            continue
    return out, offset + end + 1


# ---------------- 指令 ----------------


def build_command(cfg: dict, cmd: dict) -> list[str]:
    """把老王的指令轉成 agentco 參數列表（不經過 shell，避免指令注入）。"""
    projects = {p["name"]: p["path"] for p in cfg["projects"]}
    name = cmd.get("project") or cfg["projects"][0]["name"]
    if name not in projects:
        raise ValueError(f"沒有這個專案：{name}（可用：{', '.join(projects)}）")
    base = [cfg.get("agentco", "agentco"), "--repo", projects[name]]
    action = cmd.get("action")
    task_id = str(cmd.get("task_id") or "").strip()
    if action in ("task_approve", "task_resume", "task_cancel", "task_show") and not task_id:
        raise ValueError("需要任務 ID")
    if action == "task_new":
        text = str(cmd.get("text") or "").strip()
        if not text:
            raise ValueError("任務內容是空的")
        tier = cmd.get("tier") or "auto"
        if tier not in ("auto", "simple", "normal", "complex"):
            raise ValueError("tier 不正確")
        args = base + ["task", "new", text, "--tier", tier]
        if cmd.get("ask") in ("research", "design"):
            args += ["--ask", cmd["ask"]]
        return args
    if action == "task_approve":
        return base + ["task", "approve", task_id]
    if action == "task_resume":
        n = int(cmd.get("add_sessions") or 0)
        return base + ["task", "resume", task_id] + (["--add-sessions", str(n)] if n > 0 else [])
    if action == "task_cancel":
        return base + ["task", "cancel", task_id]
    if action == "task_show":
        return base + ["task", "show", task_id]
    if action == "task_list":
        return base + ["task", "list"]
    if action == "usage":
        return base + ["usage"]
    raise ValueError(f"不支援的動作：{action}")


def run_command(cfg: dict, cmd: dict) -> tuple[bool, str]:
    action = cmd.get("action")
    if action == "ping":
        return True, "辦公室在線。專案：" + "、".join(p["name"] for p in cfg["projects"])
    try:
        args = build_command(cfg, cmd)
    except ValueError as e:
        return False, str(e)
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    if action in DETACHED_ACTIONS:
        run_log = HERE / "agentco_runs.log"
        with run_log.open("ab") as logf:
            logf.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} {args}\n".encode("utf-8"))
            start = logf.tell()
            proc = subprocess.Popen(args, stdout=logf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env,
                                    creationflags=NO_WINDOW)
        # 等幾秒：設定錯誤（不是 git repo、找不到任務…）通常會馬上結束，要回報給老王
        try:
            code = proc.wait(timeout=DETACH_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            return True, "已交給辦公室，開始與結束時會自動通知。"
        with run_log.open("rb") as f:
            f.seek(start)
            out = f.read().decode("utf-8", "replace").strip()
        if code != 0:
            return False, f"辦公室一啟動就失敗（代碼 {code}）：{out[-OUTPUT_LIMIT:] or '沒有輸出'}"
        return True, out[-OUTPUT_LIMIT:] or "已完成"
    p = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env,
                       timeout=120, creationflags=NO_WINDOW)
    out = (p.stdout + ("\n" + p.stderr if p.stderr.strip() else "")).strip() or "（沒有輸出）"
    return p.returncode == 0, out[-OUTPUT_LIMIT:]


# ---------------- 主迴圈 ----------------


def check_config(cfg: dict) -> list[str]:
    out = []
    token = str(cfg.get("discord_token") or "")
    if not token or not token.isascii() or " " in token:
        out.append("discord_token 還沒填，請貼上老王的 Bot Token（英數字，跟主機 .env 的 WORK_TOKEN 一樣）")
    if not str(cfg.get("relay_channel_id") or "").isdigit():
        out.append("relay_channel_id 必須是純數字的頻道 ID（對 office-relay 頻道按右鍵 → 複製頻道 ID）")
    agentco = str(cfg.get("agentco") or "agentco")
    if ("\\" in agentco or "/" in agentco) and not Path(agentco).exists():
        out.append(f"找不到 agentco：{agentco}")
    if not cfg.get("projects"):
        out.append("projects 至少要有一個專案")
    for p in cfg.get("projects") or []:
        path = Path(p.get("path", ""))
        if not path.is_dir():
            out.append(f"找不到專案資料夾：{p.get('path')}")
        elif not (path / ".git").exists():
            out.append(f"{p.get('path')} 不是 git repo（AI office 只能處理 git 專案；請改成你的專案資料夾，"
                       "或在該資料夾執行 git init 並 commit 一次）")
    return out


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.FileHandler(LOG_PATH, encoding="utf-8"), logging.StreamHandler()])
    cfg = load_json(CONFIG_PATH, None)
    if not cfg:
        sys.exit(f"找不到設定檔 {CONFIG_PATH}，請從 bridge_config.example.json 複製一份")
    problems = check_config(cfg)
    if problems:
        sys.exit("bridge_config.json 設定有誤：\n- " + "\n- ".join(problems))
    dc = Discord(cfg["discord_token"], str(cfg["relay_channel_id"]))
    while True:  # 開機時網路可能還沒好
        try:
            me = dc.whoami()
            break
        except Exception as e:  # noqa: BLE001
            log.warning("連不上 Discord（%s），30 秒後重試", e)
            time.sleep(30)
    state = load_json(STATE_PATH, {"offsets": {}, "last_message_id": None})

    # 第一次執行：從目前的檔案結尾與最新訊息開始，不回放舊資料
    for p in cfg["projects"]:
        path = Path(p["path"]) / ".agentco" / "events.jsonl"
        if p["name"] not in state["offsets"]:
            state["offsets"][p["name"]] = path.stat().st_size if path.exists() else 0
    if state["last_message_id"] is None:
        latest = dc.messages_after(None)
        state["last_message_id"] = latest[-1]["id"] if latest else "0"
    save_json(STATE_PATH, state)

    hb_id, last_hb = None, 0.0
    log.info("橋接程式啟動：%d 個專案", len(cfg["projects"]))
    while True:
        try:
            # 心跳：發新的、刪舊的，頻道裡只留一則
            if time.time() - last_hb >= HEARTBEAT_SECONDS:
                new_id = dc.send("HB " + json.dumps({"ts": time.time(), "projects": [p["name"] for p in cfg["projects"]]},
                                                    ensure_ascii=False))
                if hb_id:
                    dc.delete(hb_id)
                hb_id, last_hb = new_id, time.time()

            # 事件
            for p in cfg["projects"]:
                path = Path(p["path"]) / ".agentco" / "events.jsonl"
                events, new_off = read_new_events(path, state["offsets"].get(p["name"], 0))
                for rec in events:
                    if rec.get("kind") in FORWARD_KINDS:
                        dc.send(fit_message("EVT", compact_event(rec, p["name"]), "text"))
                state["offsets"][p["name"]] = new_off

            # 指令：只接受老王（同一個 Bot 帳號）發的 CMD
            for m in dc.messages_after(state["last_message_id"]):
                state["last_message_id"] = m["id"]
                if m["author"]["id"] != me or not m["content"].startswith("CMD "):
                    continue
                try:
                    cmd = json.loads(m["content"][4:])
                except ValueError:
                    continue
                log.info("指令：%s", cmd.get("action"))
                try:
                    ok, out = run_command(cfg, cmd)
                except Exception as e:  # noqa: BLE001 - 任何錯誤都要回報給老王
                    ok, out = False, f"{type(e).__name__}: {e}"
                dc.send(fit_message("ACK", {"id": cmd.get("id"), "ok": ok, "output": out}, "output"))
            save_json(STATE_PATH, state)
        except Exception:
            log.exception("迴圈錯誤，10 秒後重試")
            time.sleep(10)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
