# AGENTS.md — gloria-prompt-archive

本文件供本地与云端（Remote Agents）所有 Agent 自动加载，作为公开仓库 `seasnakes/gloria-prompt-archive`（光彩跃然 · SEASNAKE 提示词与影像灵感库）的跨环境核心上下文与协作契约。详细运维说明与导入历史见 [docs/MAINTAINING.md](docs/MAINTAINING.md)，点赞后端部署说明见 [services/gloria-likes/README.md](services/gloria-likes/README.md)。

## 1. 架构与交付面

```text
飞书「提示词作品库」(唯一内容源)
  └─ 每 6h / push main ─▶ pages.yml (sync:api + build) ─▶ GitHub Pages + Agent/MCP 产物
                              └─ 成功后级联 ─▶ toy-publish.yml (build:toy) ─▶ Bilibili Toy
services/gloria-likes/ ──────▶ Cloud Run (https://gloria-likes.cloud.run) + Firestore
每日巡检 (无头云端) ─────────▶ health-check.yml (09:00 CST) ─▶ 异常时自动建/关告警 Issue
```

- **GitHub Pages**：`https://seasnakes.github.io/gloria-prompt-archive/`，保留完整外部来源链接与原图入口；首页流体采用 `src/blue-tears/`（Blue Tears V6）。
- **Bilibili Toy**：`https://www.bilibili.com/toy/gloria/index.html`（固定 Toy ID `42481513136128`，slug `gloria`）。使用 `npm run build:toy`（Vite `toy` 模式）打包内嵌 `./data/catalog.json`，仅从 Toy 副本剥离 `sourceUrl`，来源截图改为弹窗展示，页面导航仅限页内锚点与作者 B 站主页。
- **Agent / MCP 产物**：`scripts/build-agent-files.mjs` 生成 `llms.txt`、`agent/prompts.json`、`agent/works/<id>.md`、`agent/media/<id>.json`、`agent/facets.json`、`agent/badges/*.json`、`agent/stats*.svg`。零依赖 CLI / MCP / Skill 统一入口在 `plugin/skills/gloria-prompts/scripts/gloria.mjs`。
- **点赞后端（`services/gloria-likes/`）**：`src/main.js` 默认请求 `https://gloria-likes.cloud.run`（Google Cloud Run + Firestore `gloria-likes-db`）。默认 CORS 白名单已涵盖 `seasnakes.github.io`、`www.bilibili.com`、`m.bilibili.com`、`www.bilibilitoy.com`、`bilibilitoy.com`、`m.bilibilitoy.com`（支持 `ALLOWED_ORIGINS` 追加）。后端重新部署通过 **Antigravity Remote（云端）** 或已授权 `gcloud` 完成（使用 `--update-env-vars`，勿用 `--set-env-vars` 覆盖已有变量）；本地前端联调可用 `VITE_LIKES_URL` 覆盖，直连线上接口触发 CORS 属正常现象。

## 2. 不可破坏的红线与契约

1. **内容源单向同步，不入库**：作品内容只在飞书多维表格维护。仓库自带的 `public/data/catalog.json`（46 条）与 `public/media/` 仅供本地开发和测试。**严禁**提交 `npm run sync:api` 生成的线上目录 JSON（含 24h 签名媒体链接）。
2. **公开仓库零泄漏**：
   - `LARK_APP_ID`、`LARK_APP_SECRET`、`LARK_BASE_TOKEN`、`LARK_TABLE_ID`、`TOY_SESSION_TOKEN` 只存在于 GitHub Secrets/Environment，严禁写入源码、日志、构建产物或告警 Issue；`scripts/validate.mjs` 会拦截含 token 字段的目录。
   - **严禁**提交 `services/gloria-likes/firebase-applet-config.json` 或在源码、文档、PR 说明中硬编码个人 Google Cloud 项目 ID；项目 ID 一律走 `GCP_PROJECT_ID` / `GOOGLE_CLOUD_PROJECT` / Cloud Run 运行时 ADC 自动发现。
3. **不改源数据绕 Toy 规则**：所有 B 站 Toy 差异化限制（剥离 `sourceUrl`、外链限制、50 MB 包体预算、媒体剩余有效期 `>= 8h`）一律在 `toy` 模式构建和 `scripts/package-toy.py` 中处理，勿修改飞书源数据或影响 GitHub Pages 体验。
4. **后端限流与安全约束**：`services/gloria-likes/server.js` 提取客户端 IP 必须从 `X-Forwarded-For` 右侧按 `TRUSTED_PROXY_HOPS`（默认 `1`）取值，禁止改回取首段导致伪造绕过限流；状态页渲染报错信息使用 `textContent` 而非 `innerHTML`。
5. **公开接口与版本号契约**：
   - `agent/prompts.json` 是公开接口：只增字段，不改名、不删字段；破坏性变更必须提升文件头 `schema` 版本。
   - 修改 `plugin/skills/gloria-prompts/scripts/gloria.mjs` 或对应 `SKILL.md` 时，必须同步提升 `plugin/.claude-plugin/plugin.json` 与脚本内 `VERSION`。
6. **中英文 i18n 一致性**：所有界面文案集中在 `src/i18n.js`，中英文键名必须完全对称；飞书新增模型、来源或风格标签时，同步补充 `ENGLISH_NAMES`。

## 3. 本地开发与验证命令

环境要求：Node.js 22、Python 3.12。

```sh
npm ci
npm run dev          # http://127.0.0.1:5182/
npm run preview      # http://127.0.0.1:5183/

# 提交前必跑（前端 JS + Python 脚本 + 点赞后端全量单测）
npm test
python3 -m unittest discover -s tests -p 'test_*.py'
(cd services/gloria-likes && npm ci && npm test)

# 涉及前端构建 / Agent 产物 / Toy 打包改动时加跑
npm run build
npm run build:toy
```

## 4. 发布、加速与防误触

- **`paths-ignore` 保护**：`.github/workflows/pages.yml` 已忽略 `AGENTS.md`、`.agents/**`、`README.md`、`README.zh-CN.md`、`docs/**`、`reports/**`、`services/**`，仅修改这些文件推到 `main` 不会触发 20+ 分钟的飞书全库重刷。若修改工作流文件本身且不想触发同步，commit message 带 `[skip ci]`。
- **只改前端快速发布**：常规 push `main` 会跑完整飞书同步；若只想快速更新界面，可带 `[skip ci]` 推送后手动运行 **Rebuild gallery presentation**（`.github/workflows/rebuild-presentation.yml`，复用线上剩余有效期 `>= 2h` 的目录）。
- **云端每日健康巡检**：`.github/workflows/health-check.yml`（`scripts/health-check.py`）每天 09:00 CST 无头巡检 `pages.yml`、`toy-publish.yml`、`toy mylist --json`、B 站正式页渲染及 `catalog.json` 剩余有效期（`>= 10h`），异常时自动维护告警 Issue。
- **回退方式**：使用 `git revert <sha>` 推送 `main`，不要手动改 URL 版本号。

## 5. 本地与云端跨环境交接规范

- 本地会话（This Computer）与云端会话（Remote Agents）的聊天记录彼此隔离，**GitHub 仓库（分支/PR/`main`）与本文件是唯一跨环境交接面**。每次跨环境切换前先拉取最新远端分支，改动完成后及时提交推送。
- 凡涉及架构、接口、工作流、Toy 审核规则、后端配置或运维方式变更，收尾前同步更新本文件（控在精简体积）与 [docs/MAINTAINING.md](docs/MAINTAINING.md)。
