# WoW 自动化任务恢复记录（RECOVERY）

- **恢复时间**：2026-11-25 05:17（本地时间 / UTC+8）
- **原故障会话（只读保留，未导入/未修改）**：`ses_dfed3e748ffehzDgk9gG6HMJLO`（`客户端预研轻量恢复_2026-11-06 (fork #1)`，`magpie/gemini-4-neon`）
- **原会话故障原因**：累计在上下文中读入大量原始 PNG（约 58 张，最终 HTTP 请求约 186 MB；DB 中该会话含 546 个大/图片 part），在 2026-11-24 17:09 与 2026-11-25 00:38 连续读取 3.1–3.5 MB 原始截图后触发 Magpie 路由前解析 504 / 连接关闭；另有客户端取消 499，须分开归因。
- **所有历史资料均原样保留**：旧会话 DB、原始截图、`.cache/desktop-check/` 运行目录、`results/` 未删除或覆盖。

---

## 一、恢复后的任务目标

1. **核心长期目标**（见 `AGENTS.md` 与 `docs/客户端已验证操作复用索引.md`）：
   - 15 级之前以持续安全练级为第一要务，穿插推进找怪/寻路/拾取/效率优化，减少无收益停顿；单场验证不自动停机，但每次实验需有界、可回溯并尊重手动 `/stop` 与唯一输入 owner 纪律。
2. **近期阶段目标**（承接 `ses_dfed3e748ffehzDgk9gG6HMJLO` 2026-11-24 04:34 / 12:32 指令及 2026-11-25 最新实测）：
   - 验证东谷草坡短批闭环（`eastvale_grass_shortbatch_1123.py --grass-short-batch`）：同进程稳定完成接战 → 拾取 → 休整 → 自动续巡 → 连续多笔经验，0 新增死亡、0 采集失败。
   - **定位并压缩两场战斗之间约 220–243 秒的搜怪空窗**（`grass_leg` ~148–161 秒 + `grass_flank_scan` ~71–82 秒，占主体耗时 75–80%），向 30 秒寻怪目标靠拢。
   - 完善拾取自动判定（将背包总堆叠数变化与客户端 `You receive loot` 回执纳入自动分类，不再因堆叠进原格而误判）并继续观察自然触发的加怪（add）场景。
3. **本次恢复前置安全目标（模型请求上传量防护）**：
   - 针对 `http://100.123.47.48:3425/v1/messages` 的 `magpie/gemini-4-neon` 实施可回滚的发送前硬防护（正常目标 ≤ 8 MiB、硬上限 ≤ 16 MiB 本地拦截、历史工具截图默认保留最近 2 张、图片 Base64 合计目标 ≤ 4 MiB、模型查看副本最长边 ≤ 1600 px 且目标 ≤ 512 KiB、工具文本输出 ≤ 32 KiB、绝不静默丢弃用户本轮主动附件、安全无敏日志）。

---

## 二、已完成步骤

1. **旧会话 `ses_dfed3e748ffehzDgk9gG6HMJLO` 完成部分（2026-11-24）**：
   - 修复战后 `command` 作用域与寻向门禁后，完成东谷草坡短批 `fourway_continuous_1795470355117875500`：同进程 2 场 `+156 XP`（`1144 → 1300 / 9800`），0 新增死亡；随后空闲退回角色选择页并完成观测恢复（PID `40744`）。
   - 后续 2 小时效率审阅阶段因连续读取多张 3.1–3.5 MB 原始截图导致请求体膨胀至 ~186 MB，在 17:09 与 00:38 触发 504 / socket closed 中断。
2. **项目侧最新进展（由并行同项目会话 `ses_e5311af2effeZdQ6wb85TuUahP` 于 2026-11-25 完成并落盘）**：
   - 详见 `docs/客户端草坡两场拾取实证_2026-11-25.md` 与 `docs/客户端已验证操作复用索引.md`。
   - 连续完成 3 轮同进程 2 杀短批，全部 0 新增死亡、0 采集失败：
     - `fourway_continuous_1795550636005057600`：2 场 `+182 XP`（`1300 → 1482`），2/2 拾取实证（Rabbit's Foot、Fractured Canine），总物品数 `52 → 54`。
     - `fourway_continuous_1795551686340253200`：2 场 `+182 XP`（`1482 → 1664`），1/2 拾取实证（Stringy Wolf Meat，首场 `corpse_not_found`），总物品数 `54 → 55`。
     - `fourway_continuous_1795553681653556500`（当前实机 owner PID `6268`）：2 场 `+141 XP`（`1664 → 1805`），尸体定位改进后两场分别耗时 `5.28s` / `2.25s`（首场确认入包狼肉+断裂犬齿，总物品数 `55 → 57`；次场无回执）。

---

## 三、当前实时状态（2026-11-25 05:17 核验）

- **WoW 客户端**：`Wow.exe` PID `40980`（Session 1）正常运行。
- **唯一输入 Owner（`http://127.0.0.1:18793/status`）**：
  - `run`: `fourway_continuous_1795553681653556500`
  - `pid`: `6268`（Session 1），`process=running`，`phase=prepared_paused`，`command=pause`，`safe_to_handoff=true`
  - 新鲜遥测：`sequence=51933`，`observation_age=0.113s`，`deaths=0`，`capture_failures=0`
  - 角色 `Probehuman`：12 级 Mage，`1805 / 9800 XP`（距 13 级剩 `7995 XP`），`217/217 HP`，`495 MP`，`98,319` 铜，占包 `14` 格，存活脱战，东谷坐标 `(0.74694, 0.68937)`，朝向 `1.389`。
- **关键协作约束（重要）**：
  - 同仓库另有并行会话 `ses_e5311af2effeZdQ6wb85TuUahP`（`openai/gpt-6.2-sol`）在 05:15–05:16 仍在活跃分析"两场之间搜怪空窗过长"问题。
  - 按项目唯一输入 owner 纪律，**禁止在并行会话活跃占用期间抢占 `127.0.0.1:18793` 或并发修改同一运行入口**；实机接管前必须再次核验 `safe_to_handoff=true` 且无并发会话操作 WoW。

---

## 四、本次已落地的 Magpie 请求上传量硬防护（已验证）

- **改动文件**：
  - 备份：`C:\app\opencode\config\opencode.before-magpie-guard-20261125.json`（SHA-256 与原 `opencode.json` 逐字节一致：`ac7c66bcdb13751ab1176aa6ead1c152968e1ce5c550fc8b950bfb378b1a310c`）
  - 新增：`C:\app\opencode\config\magpie-payload-guard.mjs`、`C:\app\opencode\config\magpie-payload-guard-core.mjs`、`C:\app\opencode\config\magpie-image-view.py`
  - 配置更新：`C:\app\opencode\config\opencode.json` 仅新增 `"plugin": ["file:///C:/app/opencode/config/magpie-payload-guard.mjs"]`；保留原有 gateway key、默认模型 `minimax/MiniMax-M3`、所有其他 provider 及 `C:\Users\qrz\.config\opencode\tui.json`（Herdr observer）。
  - 项目内新增：`scripts/client_image_view.py` 与 `scripts/test_client_image_view.py`（只读生成 `<= 1600px / <= 512 KiB` 查看副本或高清区域裁剪，拒绝覆盖原图）。
- **生效与回滚**：
  - **已打开的交互式 OpenCode 会话必须退出并重启**才能加载新插件；新启动的 `opencode run` / 新会话已立即生效。
  - **一键回滚**：将 `opencode.before-magpie-guard-20261125.json` 覆盖回 `C:\app\opencode\config\opencode.json`（或临时设置 `MAGPIE_GUARD_DISABLE=1`）并重启 OpenCode。
- **实测验收结果（2026-11-25 05:25–05:30，真实 `magpie/gemini-4-neon`）**：
  1. 纯文本：`37,566` B（title `2,665` B），0 图，HTTP 200，`GUARD_PLAIN_OK`。
  2. 最新 2.92 MB 原图（`after.png`，1920×1080）：`tool.execute.after` 自动缩放查看副本 `2,927,203 → 330,560` B，原图 SHA-256 零变动；最终请求 `489,557` B，1 图（Base64 `440,748` B），HTTP 200，准确识别角色与场景。
  3. 带历史工具结果（同一会话累计读取 4 张截图 + `RECOVERY.md`）：3 张 2.92 MB 原图均缩放至 ~326–330 KiB，391 KiB 聊天裁图无损保留；第 3、4 张时自动裁剪过期工具图，最终请求稳定在 `1,009,384`–`1,011,477` B，始终保留最新 **2 张**（Base64 `957,204` B ≤ 4 MiB），HTTP 200，协议完整、准确读出聊天裁图内容，4 张原图 SHA-256 全部未变。
  4. 合成 > 16 MiB 本地拦截（4 张合成随机 PNG，最终序列化 UTF-8 请求体 `19,306,615` B = `18.41 MiB`）：在本地 `9–26 ms` 内以 HTTP 400 阻止发送、0 重试、未静默丢弃用户本轮附件；本地计数服务器实证 `total_hits=0 / main_hits=0 / small_hits=0`（零字节发往网关）。

---

## 五、原 WoW 任务续推进展与实时边界（2026-11-25 05:32）

1. **已定位 220–243 秒搜怪空窗的直接根因（4 轮原始 `report.json` 实证）**：
   - 4 轮短批（`1795470355117875500`、`1795550636005057600`、`1795551686340253200`、`1795553681653556500`）全部 8 场战斗都发生在几乎同一坐标 `(0.7476, 0.6896)`，两场间隔稳定在 `232.45s / 257.13s / 240.50s / 255.45s`（约 4 分钟单刷点刷新周期）。
   - `grass_short_batch.chain` 仅含 3 个共线点，覆盖跨度仅 `dx ≈ 0.0025, dy ≈ 0.0008`（约 8–9 码），每步位移 `~0.00052`（约 1.8 码）即停跑做 `flank_scan`；全场 `seen_targets` 共 7 个目标中 5 个为 1 级 3 血小动物（`eligible=False`），仅覆盖 **1 个灰森林狼刷新点**，导致 50–62 步往返实质是在原地等同一刷新点重生。
   - 后续优化方向明确：在已验证东谷安全草坡/围栏范围内扩大有效移动巡航半径以覆盖至少 2–3 个独立狼/熊刷新点，减少 1.8 码微步停顿（贴合 2026-11-19 "区域内持续跑动 + 途中 Tab 遇合格目标即停跑接战" 原则），并用只读堆叠数 + 聊天回执完善拾取自动分类。
2. **当前实机接管边界（已核实，未制造双 owner 冲突）**：
   - `127.0.0.1:18793` 上原 owner `PID 6268` 于 05:30 左右满空闲超时进入 `phase=observation_lost_released`（`observation_age=89.7s`、`safe_to_handoff=false`、`capture_failures=1`）。
   - 同时核实并行会话 `ses_e5311af2effeZdQ6wb85TuUahP` 截至 05:30:48 仍在同一仓库活跃运行。为严守唯一输入 owner 纪律，本次未强行向 `Wow.exe` Session 1 发键或改动 `.cache/desktop-check/eastvale_grass_shortbatch_1123.py`。
   - **重启 OpenCode 激活本地发送前防护，并确认无并行会话占用 WoW 后**：先按 `docs/客户端观测丢失自主恢复流程_2026-11-13.md` 对 `PID 6268` 做单次只读截图 + `enter_passive_1121.py` 恢复新鲜遥测，随后扩大已验证东谷安全草坡覆盖多刷新点并执行单次有界 10 分钟实机短批复验。
