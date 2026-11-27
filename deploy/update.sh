#!/usr/bin/env bash
# 更新到 GitHub 上的最新版並重新啟動
set -euo pipefail
cd ~/butler-agent
git pull --ff-only
docker-compose up -d --build
docker-compose logs --tail 20
