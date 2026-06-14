# 微信公众号归档：WeWe RSS → SQLite

这个方案不直接爬 `mp.weixin.qq.com`，而是先用 **WeWe RSS**（Docker 自托管）把公众号更新转成 JSON/RSS feed，再由 Sona 的 `run_wechat_archive.py` 拉取并写入 SQLite。

---

## 前置条件

- Docker Desktop 已启动（菜单栏有 Docker 图标且状态为 Running）
- 项目根目录：`/Users/biaowenhuang/Documents/sona-master`
- 已有微信读书账号（用于扫码登录 WeWe RSS）

---

## 第一步：启动 WeWe RSS 容器

在终端里切换到项目根目录，执行：

```bash
cd /Users/biaowenhuang/Documents/sona-master

# 创建数据目录
mkdir -p data/wewe-rss

# 拉取镜像并启动（首次运行会自动下载镜像，约 200MB）
docker run -d \
  --name wewe-rss \
  --restart unless-stopped \
  -p 4000:4000 \
  -e DATABASE_TYPE=sqlite \
  -e AUTH_CODE=sona2024 \
  -e FEED_MODE=fulltext \
  -v "$(pwd)/data/wewe-rss:/app/data" \
  cooderl/wewe-rss-sqlite:latest
```

> `AUTH_CODE` 是访问 Web UI 的密码，可自行修改。  
> `--restart unless-stopped` 让容器在 Docker 重启后自动恢复。

验证容器已启动：

```bash
docker ps | grep wewe-rss
```

应看到 `Up` 状态，端口映射 `0.0.0.0:4000->4000/tcp`。

---

## 第二步：登录并订阅公众号（需手动操作浏览器）

1. 打开 `http://localhost:4000`，输入 `AUTH_CODE`（如 `sona2024`）登录
2. 进入「账号管理」→「扫码登录微信读书账号」（用手机微信扫）
3. 进入「公众号源」→「添加」，搜索并添加以下公众号：
   - 腾讯研究院
   - 人民日报
4. 等待 WeWe RSS 抓取（通常 1-3 分钟后出现文章列表）
5. 在每个公众号的 feed 列表里，右键复制 `.json` 格式的 feed 地址，类似：
   ```
   http://localhost:4000/feeds/MP_WXS_xxxxxxxxxx.json
   ```

---

## 第三步：创建 feed 配置文件

把上一步复制的真实 feed URL 填入 `data/wechat_feeds.json`：

```bash
cat > /Users/biaowenhuang/Documents/sona-master/data/wechat_feeds.json << 'EOF'
[
  {
    "account_name": "腾讯研究院",
    "feed_url": "http://localhost:4000/feeds/MP_WXS_填入真实ID.json",
    "source_type": "wewe-rss"
  },
  {
    "account_name": "人民日报",
    "feed_url": "http://localhost:4000/feeds/MP_WXS_填入真实ID.json",
    "source_type": "wewe-rss"
  }
]
EOF
```

> 把 `MP_WXS_填入真实ID` 替换成从 WeWe RSS 界面复制的真实 ID。

---

## 第四步：运行归档脚本

```bash
cd /Users/biaowenhuang/Documents/sona-master

# 先用 --dry-run 测试连通性（不写数据库）
.venv/bin/python scripts/run_wechat_archive.py \
  --feeds data/wechat_feeds.json \
  --dry-run

# 确认输出正常后，正式写入
.venv/bin/python scripts/run_wechat_archive.py \
  --feeds data/wechat_feeds.json
```

正常输出示例：
```json
{
  "sources": 2,
  "seen": 40,
  "inserted": 38,
  "updated": 2,
  "failed": 0
}
```

数据库位置：`data/wechat_archive.db`

---

## 第五步：验证数据

```bash
# 查看各公众号文章数量
sqlite3 data/wechat_archive.db \
  "SELECT account_name, COUNT(*) as cnt FROM wechat_articles GROUP BY account_name;"

# 搜索关键词（示例：交通事故）
sqlite3 data/wechat_archive.db "
SELECT published_at, account_name, title, url
FROM wechat_articles
WHERE account_name = '人民日报'
  AND (title LIKE '%交通事故%' OR content LIKE '%交通事故%')
ORDER BY published_at DESC
LIMIT 20;
"
```

---

## 第六步：设置每日自动归档（crontab）

```bash
# 打开 crontab 编辑
crontab -e
```

添加以下两行（每天 08:15 和 20:15 各跑一次）：

```cron
15 8,20 * * * cd /Users/biaowenhuang/Documents/sona-master && .venv/bin/python scripts/run_wechat_archive.py --feeds data/wechat_feeds.json >> data/wechat_archive.log 2>&1
```

> 关键：用 `.venv/bin/python` 的绝对相对路径，不要用 `python` 或 `/usr/bin/env python`，否则找不到项目依赖。

---

## 常用管理命令

```bash
# 查看容器日志
docker logs wewe-rss

# 暂停 / 恢复容器
docker stop wewe-rss
docker start wewe-rss

# 删除容器（数据保留在 data/wewe-rss/）
docker rm -f wewe-rss

# 更新镜像
docker pull cooderl/wewe-rss-sqlite:latest
docker rm -f wewe-rss
# 再重新执行第一步的 docker run
```

---

## 注意事项

- WeWe RSS 的公众号订阅依赖微信读书账号，添加过快可能触发风控；建议先测试 1-2 个号。
- 归档库用 `url` 字段去重，重复拉取会更新正文和元数据，不会插入重复记录。
- 如需归档"重大交通事故新闻"，建议账号列表：人民日报、新华社、央视新闻、公安部交通管理局。
- 路径 B（WeRss 付费 API/webhook）：若不想自托管，WeRss 提供现成的 RSS/JSON feed 地址，直接填入 `wechat_feeds.json` 即可，不需要 Docker 这步。
