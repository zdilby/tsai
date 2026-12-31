# 生产环境部署注意事项

> 每次往生产环境推送前，对照本清单。Claude 在被要求"推送生产环境"时应主动把本文件相关项再念一遍。

## 1. 作图模块 —— 长耗时出图请求（重要）

作图走第三方中转（`CODEX_BASE_URL`），`gpt-image-1` 出图常见 **1–3 分钟，偶尔更久**。相关配置：

- **`.env`**：`CODEX_IMAGE_TIMEOUT`（秒，默认 `300`）—— `backend/image_gen.py` 里 httpx 的 read 超时。
- **gunicorn worker 超时**：默认 `--timeout 30` 会在出图完成前把 worker 杀掉。启动命令必须显式加大，且要 **大于 `CODEX_IMAGE_TIMEOUT`**：

  ```bash
  gunicorn main:app -w 4 -k uvicorn.workers.UvicornWorker \
    --bind 0.0.0.0:8000 --timeout 360 --graceful-timeout 30
  ```

  > 端口号（此处 `8000`）只是示例，按部署环境实际使用的端口填写即可（本机测试常见 `8080`/`8000` 都在用），和功能无关，不需要和文档强绑定。

- **反向代理（Nginx 等）**：`proxy_read_timeout` / `proxy_send_timeout` 也要 ≥ `CODEX_IMAGE_TIMEOUT`（建议 `360s`），否则 502 依旧来自代理层：

  ```nginx
  location / {
      proxy_pass http://127.0.0.1:8000;  # 端口需与 gunicorn --bind 保持一致，按实际部署端口调整
      proxy_read_timeout 360s;
      proxy_send_timeout 360s;
  }
  ```

  > 注：出图已改成"提交即返回 + 前端轮询"（见下），`POST /drawing/styles/{id}/generate` 本身很快返回。真正长耗时的是 FastAPI `BackgroundTasks` 里的出图调用，它不占 HTTP 连接，但仍受 `CODEX_IMAGE_TIMEOUT` 约束。代理/worker 超时主要影响写作模块的 Codex 排版（那个仍是同步长请求）。

## 2. 作图出图是后台任务，进程重启会丢

`_run_generation_job` 用 FastAPI `BackgroundTasks` 在同一进程内跑。若在出图过程中重启/部署，该条 `drawing_generations` 会永远停在 `status='processing'`，前端轮询 12 分钟后放弃并提示刷新。

- 部署尽量避开有 `processing` 记录的时段；或部署后手动把残留 `processing` 置为 `failed`：
  ```sql
  UPDATE drawing_generations
     SET status='failed', error_msg='服务重启导致本次出图中断，请重试'
   WHERE status IN ('processing','pending') AND created_at < NOW() - INTERVAL '15 minutes';
  ```
- 后续可考虑接入 Celery（`backend/celery_app.py` 已有骨架）把出图做成真正的持久化任务队列。

## 3. 第三方中转（`gpt.hinature.cn`）健康检查

作图 + 写作排版都依赖这个中转。它挂过一次（images 和 chat 全线 404 `Upstream request failed`）。随时自检：

```bash
# 从项目根跑，自动读 .env 里的 key
KEY=$(grep '^CODEX_API_KEY=' .env | cut -d= -f2-)

# 出图端点（成功 = HTTP 200 且响应里有 data[0].b64_json；耗时可能 1-3 分钟）
curl -sS --max-time 240 -w '\nHTTP %{http_code}  time=%{time_total}s\n' \
  -X POST "$(grep '^CODEX_BASE_URL=' .env | cut -d= -f2-)/images/generations" \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"model":"gpt-image-1","prompt":"a red apple on a table","n":1,"size":"1024x1024"}' | tail -c 400

# chat 端点（写作排版用）
curl -sS -w '\nHTTP %{http_code}\n' \
  -X POST "$(grep '^CODEX_BASE_URL=' .env | cut -d= -f2-)/chat/completions" \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"model":"gpt-5.5","messages":[{"role":"user","content":"hi"}],"max_tokens":5}'
```

- 全线 4xx/5xx 且 body 是 `Upstream ...` → 中转的上游挂了，联系中转服务提供商，不是本站代码问题。
- 前端此时会给出明确提示（"第三方图像服务暂时不可用…这不是本站的问题"），并把该条生成记为 `failed`。

## 4. 地图模块（`/map/`）

- 地图模块的第三方（EOX 卫星 / Mapterhorn DEM / OpenFreeMap 矢量+字体）全部由**用户浏览器直连**，服务器不代理、无 key、无 `.env` 项。用户网络需能直连这些域名；个别用户不通时前端已有友好兜底提示，不需要运维处理。
- **`static/js/maplibre/maplibre-gl.js` 是 MapStage 的 patched 5.6.0 构建**（`__ANTIQUE_TERRAIN_CLIP_PATCH`，拆出功能依赖它）。`/map/` 整页锁死用这一份。**升级 MapLibre 时必须连带重新应用 / 评估这个地形裁剪补丁**，否则「拆出」会坏。来源见 `static/js/maplibre/mapstage/NOTICE.md`。
- 新表 `map_documents` / `map_preset_versions` + `users.can_map` 列由 `init_map_tables()` 幂等创建（startup 自动跑）；老库无需手动迁移。
- `static/maps/`（地图侧栏缩略图）已在 `.gitignore`，生产上是运行期生成目录。

## 5. 常规检查

- `.env` 的 `DATABASE_URL` 指向生产库（当前本机开发用 `localhost:5434`）。
- `SECRET_KEY` 生产用独立值（≥32 字符）。
- Cookie 已是 `secure=True`，生产必须走 HTTPS，否则登录 Cookie 不下发。
- 静态资源改动（`static/js/*`、`static/css/*`）上线后提醒用户强刷；或给静态资源加版本号/指纹。
- 数据库新表：`backend/db.py` 的 `init_phase3_tables` / `init_writing_tables` / `init_drawing_tables` 幂等，启动自动跑；老库补字段跑 `python -m scripts.migrate`。

## 6. 写作 AI 对话（2026-11-27）

- 全文、段落、配图 Prompt 对话首选 `CODEX_*` 中转，`CODEX_MODEL=gpt-6.1-sol`，固定 `reasoning_effort=high`；回退读取 `GEMINI_TEXT_MODEL`（本地为 `gemini-3-flash-preview`）。部署需同步服务器环境配置，本地 `.env` 不提交 Git。
- 首选超时预算 180 秒，回退 120 秒；两个阶段串行，代理建议保留现有 360 秒读超时，确认 gunicorn worker 超时足以覆盖长请求。部署/重启前仍需检查上传、出图后台任务。
- `CODEX_MODEL` 是共享配置，写作排版及本地 CodingAgent 也会读取；高推理强度只用于 AI 对话。Embedding 模型、向量维度与 RAG 用户隔离不变，无需数据库迁移或重建向量。
- 中转须支持 Chat Completions 的 `reasoning_effort`、`max_completion_tokens` 和 function tools；不兼容时自动回退 Gemini。首选联网通过现有 Google Custom Search 配置，Gemini 回退保留 grounding。

## 7. 段落标题与风格同步

- 保存风格要求会同步尝试重新蒸馏，最长 90 秒；保持既有 360 秒请求超时配置。失败时新风格仍保存，旧手册失效，生成与对话使用最新原始要求，界面提供提示。
- 无新增依赖、表或列，无需迁移、重建向量或调整环境变量。拉取后重启 Web 应用并强刷页面；历史标题不一致可通过再次确认或“只调整本段大纲”修复。更新不会批量重写历史正文。
- 回归测试：`python -m unittest discover -s tests -v`；本地数据库临时表验证：`TSAI_TEST_DATABASE=1 python -m unittest discover -s tests -v`（强制回滚专用连接，不写用户数据）。

## 8. 大纲检查基线与误触发修复

- 新增 `writing_sections.outline_review_baseline TEXT`。Web startup 的 `init_writing_tables()` 会幂等补列；也可在相同虚拟环境执行 `python -m scripts.migrate`。部署须重启 Web 应用，让补列完成后使用新版代码；无需重新生成正文或向量。
- 老段落首次确认建立基线，不作追溯性重写；后续小改动或取消确认再确认不调用 AI。需要检查的实际变更使用完整正文，自动建议限定本段。
- 强刷网页以加载新的弹窗文案和过期建议校验。数据库回归用强制回滚连接和临时表，不使用用户数据；`docs/old_edit.md`、`docs/new_edit.md` 是用户本地样本，不随代码提交。

## 9. 正文模型、风格范文库与输入上限

- 本节更新第 6 节中的模型适用范围。正文生成、对话、风格描述和手册蒸馏均默认使用兼容中转。服务器确认 `CODEX_MODEL=gpt-6.1-sol`、`GEMINI_TEXT_MODEL=gemini-3-flash-preview`，以及现有中转、Gemini 和 Redis 配置。中转须支持流式 Chat Completions、`reasoning_effort=high` 及正常的 `finish_reason=stop`。Web 和 Celery 使用一致的嵌入模型及维度，沿用现有依赖与文献向量。
- 可选配置 `WRITING_GENERATION_PROVIDER`、`WRITING_CHAT_PROVIDER`、`WRITING_STYLE_PROVIDER` 默认均为 `codex`，可分别切换到 `gemini`。`WRITING_REASONING_EFFORT=high`，`WRITING_FALLBACK_PROVIDER=gemini`。排版继续使用原有回退逻辑。
- 拉取代码后，在项目虚拟环境执行 `python -m scripts.migrate`，或由 Web 启动幂等建表。新增 `writing_tasks.style_library_version`、`writing_style_sources` 和 `writing_style_chunks`。确认 pgvector 可用，不需要重建已有向量。
- 在没有进行中的上传、出图和写作任务时，通过 Supervisor 重启本项目 Web 和消费 `-Q tsai` 的 Celery worker。无需重启其他项目或 Beat。确认 worker 注册了 `index_writing_sample`，然后强刷页面。只有新增范文的索引依赖 worker。索引失败或等待超过十分钟，可在「风格要求」中重试。
- 上线检查可用一篇测试范文验证索引完成、停用、重新启用和删除。旧风格原文不会自动纳入新库，长范文需重新添加。超限提示的 HTTP 413 应保留后端 JSON，代理如需允许 10 MB 上传，须额外预留 multipart 开销。

## 10. 正文对话修改预览

- Web 启动或 `python -m scripts.migrate` 幂等创建 `writing_chat_previews`。部署后重启 Web 并刷新已打开的写作页面。若同时部署第 9 节范文库改动，仍需重启对应 Celery worker。
- 检查全文、段落对话均只生成预览，点击确认替换才写入。放弃、暂时关闭、直接回复「好的」均不保存。新预览覆盖相同目标的旧凭据，预览有效期 30 分钟。原文变化后重新请求修改。

## 11. 全文与分段独立保存

- 本项沿用既有全文版本号，无需新增数据库字段。前后端需同步部署，重启 Web 后刷新已打开的写作页面。先保留旧页面内未保存的草稿。旧页面提交全文缺少 `expected_version` 会被拒绝。
- 用测试任务检查切换视图和取消合并均不改正文。确认合并后，全文应与按目录顺序拼接的已保存段落一致，分段状态不变。另一窗口若仍持有旧版本，提交时应提示冲突。

## 12. 定稿学习、对话分区及版本校验

- 此次变更与第 9 至 11 节一起上线。先保存正在编辑的草稿，避开进行中的生成、上传与出图任务。使用项目虚拟环境执行 `python -m scripts.migrate` 或先启动 Web 完成幂等初始化。新增 `messages` 的写作范围、参考、预览和处理结果字段及索引，`writing_tasks.author_habits`，`writing_sections.style_enabled/style_index_hash` 和 `writing_confirmed_chunks`、`writing_learning` 两张表。大表建索引建议安排维护窗口。
- 通过 Supervisor 重启本项目 Web 和消费 `-Q tsai` 的 Celery worker，确认已注册 `learn_writing` 与 `index_writing_sample`。无需重启 Beat。Web 和 worker 使用相同的数据库、Redis、向量维度、嵌入及写作模型配置。刷新已打开的页面，旧版段落编辑缺少版本会被拒绝。
- 历史未分区对话在「旧版记录」中查看，不推测归属。旧定稿在下一次合格确认时进入任务索引，也可从「风格要求」补建。不会启动全站付费回填。学习失败可重试，待核对规则默认不生效。
- 用独立测试任务核对切换全文、两个段落及配图时的历史隔离，查看「本轮参考」的模型和材料。检查定稿索引、取消确认、规则勾选和版本恢复。确认另一窗口的旧稿无法覆盖已确认段落，未确认合并时全文不变。
