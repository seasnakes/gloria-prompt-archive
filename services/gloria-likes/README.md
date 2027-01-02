# gloria-likes 匿名点赞后端

与 [`seasnakes/gloria-prompt-archive`](../../) 配套的匿名点赞 API 服务，部署在 Google Cloud Run（`us-east1`）并使用 Firestore Enterprise 原生数据库 `gloria-likes-db` 持久化。

线上访问入口：`https://gloria-likes.cloud.run`

## 目录结构

- `server.js`：HTTP 入口、CORS 白名单校验（`DEFAULT_ALLOWED_ORIGINS` + 环境变量 `ALLOWED_ORIGINS`）、内存滑窗限流与 API 路由。
- `lib/likes-store.js`：`CatalogValidator`（校验 `data/work-ids.json`）、`FirestoreLikesStore`（含内存计数缓存与访客 LRU 缓存）与测试用 `MemoryLikesStore`。
- `public/index.html`：根路径自检与连通性测试页。
- `tests/server.test.mjs`：基于 `node:test` 与 `MemoryLikesStore` 的接口与 CORS 回归测试。
- `.gcloudignore`：供 Cloud Run `--no-build` 部署使用，保留 `node_modules/` 并排除测试、文档、本地配置等无关文件。

本目录已加入仓库 [`.github/workflows/pages.yml`](../../.github/workflows/pages.yml) 的 `paths-ignore`，单独修改后端不会触发 GitHub Pages 的飞书全库同步。

## 本地测试

需要 Node.js 22：

```sh
cd services/gloria-likes
npm install
npm test
```

## 环境变量

所有环境变量均为可选（若本地存在已忽略的 `firebase-applet-config.json`，会作为环境变量缺失时的回退读取）：

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `ALLOWED_ORIGINS` | 空 | 额外放行的跨域 Origin，多个用逗号分隔；与代码内 `DEFAULT_ALLOWED_ORIGINS` 合并去重。默认已包含 `seasnakes.github.io`、`www.bilibili.com`、`m.bilibili.com`、`www.bilibilitoy.com`、`bilibilitoy.com`、`m.bilibilitoy.com`。 |
| `WORK_IDS_URL` | `https://seasnakes.github.io/gloria-prompt-archive/data/work-ids.json` | 合法作品 ID 清单地址。 |
| `GCP_PROJECT_ID` / `GOOGLE_CLOUD_PROJECT` / `GCLOUD_PROJECT` | 空（运行时自动检测） | Firestore 所在 Google Cloud 项目 ID；在 Cloud Run 上未设置时默认由运行环境凭据（ADC）自动发现。 |
| `FIRESTORE_DATABASE_ID` | `gloria-likes-db` | Firestore 数据库 ID。 |
| `TRUSTED_PROXY_HOPS` | `1` | 从 `X-Forwarded-For` 右侧倒数第 N 个地址提取客户端 IP，防止请求方伪造首段 IP 绕过限流。 |
| `PORT` | `8080` | 服务监听端口。 |

## 部署到 Cloud Run（Starter Tier）

修改代码并测试通过后，在 `services/gloria-likes/` 目录下先设置你的 `GCP_PROJECT_ID` 环境变量再部署：

```sh
export GCP_PROJECT_ID="<YOUR_GCP_PROJECT_ID>"
npm ci
npm test
CLOUDSDK_CORE_INTERACTIVE_UX_STYLE=OFF gcloud alpha run deploy gloria-likes \
  --project="$GCP_PROJECT_ID" \
  --update-env-vars="GCP_PROJECT_ID=$GCP_PROJECT_ID,FIRESTORE_DATABASE_ID=gloria-likes-db" \
  --source . --no-build --base-image=nodejs22 --run-upload \
  --region="us-east1" --allow-unauthenticated \
  --labels=managed-by=antigravity --max=1 --no-cpu-boost --quiet
```

部署完成后，自定义域名 `https://gloria-likes.cloud.run` 会自动指向最新修订版，前端与 B 站 Toy 无需重新打包或提交审核。
