#!/usr/bin/env bash
# 在全新的 Debian 12 主機（例如 Google Cloud e2-micro）上執行一次：安裝 Docker、加 swap。
# 用法：bash setup-vm.sh            （repo 是公開的）
#       bash setup-vm.sh --deploy-key   （repo 是私人的：另外產生唯讀 deploy key）
# 步驟說明見 docs/SETUP.md。
set -euo pipefail

# 1GB 記憶體的小主機加 1GB swap，docker build 才不會被砍
if [ ! -f /swapfile ]; then
  sudo fallocate -l 1G /swapfile && sudo chmod 600 /swapfile
  sudo mkswap /swapfile && sudo swapon /swapfile
  echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
fi

sudo apt-get update
sudo apt-get install -y docker.io docker-compose git
sudo usermod -aG docker "$USER"

if [ "${1:-}" = "--deploy-key" ]; then
  if [ ! -f ~/.ssh/id_ed25519 ]; then
    ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_ed25519 -C "butler-agent-vm"
  fi
  ssh-keyscan github.com >> ~/.ssh/known_hosts 2>/dev/null
  echo
  echo "===== 把下面這一行貼到 GitHub repo → Settings → Deploy keys → Add deploy key（不要勾寫入權限）====="
  cat ~/.ssh/id_ed25519.pub
  echo "=================================================================================================="
fi

echo
echo "完成！請關掉 SSH 視窗再重新連線（讓 docker 權限生效），然後照 docs/SETUP.md 繼續。"
