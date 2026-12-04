# WoW 3.3.5a 客户端驱动 API 与调用手册

> **适用范围**：本机 WoW 3.3.5a (`build 12340`)、只读像素探针 `probes/WowProbeWotLK/WowProbeLive.lua` (`LIVE v19`)、外设输入（`SendInput` / `mouse_event`）。  
> **红线约束**：Lua 探针严格只读，禁止调用受保护 Lua/GM/SOAP；不修改 `pure-network/`，不覆盖清理 `results/`。  
> **验证状态标注**：
> - `scripts/wowclient/`（10 模块）、`scripts/wow_cli.py` 与 `scripts/run_session1.py`：**`LOCAL-OFFLINE` + `LOCAL-RUN`**（`test_wowclient.py` 43/43、全仓客户端测试 `410/410` 通过；所有野外子命令默认 `--after logout` 强制排战登出；2026-12-01/12-02 三阶段实机验收全部 0 死亡：见 [重构与复活撤离巡逻验收](客户端驱动重构与复活撤离巡逻验收_2026-12-01.md)、[自动排技能、冰环脱战与扩圈巡逻验收](客户端自动排技能冰环脱战与扩圈巡逻验收_2026-12-01.md) 与 [东谷冲 13 级长任务与回闪金镇验收](客户端东谷冲13级长任务与回闪金镇验收_2026-12-02.md)；背后偷袭 180° 锁定与登出倒计时遇袭反击目前离线回归通过、待自然遇袭补证）。
> - 底层复用原语（`client_live_state.py`、`client_frame_guard.py`、`client_timed_key.py`、`client_facing_cast.py`、`client_resurrection.py`、`client_forward_escape.py`、`client_survival_watch.py`、`client_attacker_guard.py`、`client_ambush_response.py`）：沿用既有 `LOCAL-OFFLINE` / `LOCAL-RUN` 基线（详见 `docs/client-kb/README.md` 与 `docs/客户端已验证操作复用索引.md`）。

---

## 1. 模块分层总览

`scripts/wowclient/` 将此前分散在 `.cache/desktop-check/` 中靠 `exec()` 字符串拼接复用的逻辑重构为 10 个职责单一、可依赖注入、可独立单测的模块，并提供统一命令行入口 `scripts/wow_cli.py`：

```mermaid
flowchart TD
    CLI["scripts/wow_cli.py (统一 CLI)"] --> REC["recovery.py (登录/跑尸/复活/安全登出)"]
    CLI --> PAT["patrol.py (野外有界巡逻引擎)"]
    CLI --> SPB["spellbook.py (法术书检测/自动拖技能上栏)"]
    CLI --> TEL["telemetry.py (只读抓帧/桌面门禁/状态分类)"]

    PAT --> TGT["targeting.py (选怪策略/拾取/休整)"]
    PAT --> CMB["combat.py (施法/火球+火冲混放/朝向/热键冰环/撤离/遇袭)"]
    PAT --> NAV["navigation.py (地图几何/转向/航点/绕障/回撤)"]
    REC --> CMB
    REC --> NAV
    REC --> CUR["cursor.py (原生UI空间相对光标伺服/越条跨跳/拖拽)"]
    SPB --> CUR
    TGT --> CUR

    REC --> OWN["owner.py (唯一Owner互斥锁/原子IO/HTTP 18793)"]
    PAT --> OWN
    SPB --> OWN
    OWN --> TEL
    CUR --> CST["constants.py (键码/动作条/哈希/坐标常量)"]
    NAV --> CST
    CMB --> CST
    TGT --> CST
    TEL --> CST
```

| 分类 | 模块路径 | 一句话职责 | 是否发输入 |
|---|---|---|---|
| 常量配置 | `scripts/wowclient/constants.py` | 键码、`ActionBarConfig`（`1`火球/`2`霜甲/`3`寒冰箭/`4`奥术智慧/`5`食物/`6`饮水/`7`冰霜新星/`8`火焰冲击）、已验哈希、原生 UI 尺寸、Elwynn 地图比例 | 否 |
| 观测门禁 | `scripts/wowclient/telemetry.py` | Session 1 交互桌面检查、前景无遮挡检查、`TelemetryReader`、世界状态分类 | 否 |
| 运行时/锁 | `scripts/wowclient/owner.py` | `ClientRuntime`（含 `wait_ready()`）、`UniqueOwnerMutex`、`OwnerIO`、`ControlServer` (HTTP `18793`) | 是（受门禁保护） |
| 光标伺服 | `scripts/wowclient/cursor.py` | 越界内部光标拉回 + 自适应增益闭环相对光标定位 + 探针条禁停带单步跨跳 (`avoid_y_band`) + 焦点确认点击与拖拽 (`drag_ui_to_ui`) | 是 |
| 技能编排 | `scripts/wowclient/spellbook.py` | 法术书标签页巡检 (`inspect_spellbook`) 与行优先 `SpellButton1..12 -> ActionButton1..12` 外设自动拖拽 (`bind_spells_to_bar`) | 是 |
| 导航几何 | `scripts/wowclient/navigation.py` | 纵横比航向计算、确认转向、航点跟走（带停跑条件与局部侧移绕障）、东谷安全脱战包络与触边回撤 | 是 |
| 战斗撤离 | `scripts/wowclient/combat.py` | 防早退施法、`180°` 优先朝向修正、火球(`1`)+火焰冲击(`8`)混放、热键 `7` 冰霜新星、单怪战斗、单次掉头撤离、遇袭响应 | 是 |
| 生命周期 | `scripts/wowclient/recovery.py` | 选人页进世界、动态 `corpse_x/y` 跑尸、伺服点 `Accept`、活人撤离 + 32 秒认证、非 Esc 菜单登出 | 是 |
| 目标拾取 | `scripts/wowclient/targeting.py` | 目标白名单（排除野生火鸡）、Tab/宏选怪、红名视觉辅助、按 GUID 拾取、休整吃喝 | 是 |
| 巡逻引擎 | `scripts/wowclient/patrol.py` | 有界巡逻环路配置（`eastvale30`/`eastvale35`/`eastvale-wide`）、脱战回场、主循环与冰环脱战演练 (`drill_nova_escape`) | 是 |
| 统一入口 | `scripts/wow_cli.py` | `status` / `enter` / `popup-check` / `recover` / `walk` / `spellbook` / `bind-spells` / `escape-drill` / `certify` / `logout` / `patrol` 命令行入口 | 除 `status` 外是 |

---

## 2. 场景速查决策表（遇到什么情况调用什么）

> **会话约束（OBS-01）**：涉及抓屏与键鼠输入的命令必须在 **交互式会话 Session 1** 下通过 `pythonw.exe`（或既有 Session 1 调度器，避免黑框遮挡 WoW 前景）运行；Session 0 仅可用于只读分析与离线测试。

| 你遇到的现场情况 | 先查 / 判定依据 | 优先调用（CLI 或 Python API） | 核心前置与防坑红线 |
|---|---|---|---|
| **刚接手会话 / 观测缺失 / 不知当前在什么界面** | 不信任旧日志或旧状态文件 | CLI: `wow_cli.py status --save-shot preflight.png`<br>API: `session_desktop_state()`, `check_display_ready()`, `decode_live_frame()`, `classify_world_state()` | 完全只读，不抢互斥锁、不发键鼠。先看 `world_class` 与截图再决策。 |
| **停在角色选择页（超时退回或刚启动）** | `world_class == 'no_telemetry'` 且截图匹配选人参考图 | CLI: `wow_cli.py enter [--ghost]`<br>API: `enter_world_from_selection(rt, reference_image=..., expect_ghost=...)` | 核对已选中 `Probehuman` 且无修饰键卡住，只发 1 次 `Enter` 并验证 3 个递增世界帧。 |
| **死亡 0 血未释放** | `world_class == 'dead_unreleased'`（`dead=True, corpse_exists=False`） | 先截图核 `Release Spirit` 弹窗位置，用 `aim_and_click()` 核 `mouse_focus_hash == 45663` 后点一次 | 点后必须读到 `health == 1` 且 `corpse_exists == True` 才算释放完成；**严禁对已幽灵角色重复点释放**。 |
| **已幽灵且有尸体（任意位置，含已站在尸体前）** | `world_class == 'ghost_with_corpse'`（`dead=True, health=1, corpse_exists=True`） | CLI: `wow_cli.py recover [--no-walk]`<br>API: `recover_corpse_and_revive(rt, waypoints=..., exit_waypoints=...)` | 动态读取实时 `corpse_x/y`，**不硬编码历史尸体点**；弹窗已出时自动跳过跑尸，原地先面向出口再伺服点 `Accept`。 |
| **`Resurrect now?` 弹窗已出，但鼠标越界（如 `8192,-5596`）点不到** | `corpse_popup_state in (1, 2)` 且 `corpse_popup_focused == False` | 先演练 CLI: `wow_cli.py popup-check`<br>再执行 API: `accept_corpse_popup_servo(rt, inspect=False)` | **严禁使用裸 `SetCursorPos`**；`cursor.py` 自动发负向相对位移回 `(0, 768)`，用小步探针实测当前会话增益，确认 `corpse_popup_focused == True` 后才点一次。 |
| **`Resurrect now?` 处于复活倒计时** | `corpse_popup_state == 1`（按钮灰显） | API: `accept_corpse_popup_servo(rt, countdown_timeout=65.0)` | 自动等待状态转为 `2`（可点）后再移动光标；不提前盲点。 |
| **停在野外做研究 / 等下一步命令（严禁无防备挂机）** | 角色仍在线且位于野外 | CLI: `wow_cli.py guard [--enter-first] --seconds 180`（或在任意命令上用默认 `--after logout` / `--after guard`）<br>API: `guard_standby(rt, ...)`、`ensure_safe_finish(rt, after='logout'|'guard')` | **铁律**：所有野外子命令默认 `--after logout`，无论正常结束、提前越界或异常退出，都会先排空战斗（遇袭先反击）再安全登出回选角页；需在线驻留时必须启 `guard` 守护，绝不让角色无守护留在野外。 |
| **复活后半血撤离 / 刚进世界遇袭 / 野外静止或登出倒计时被怪打** | `state['combat'] == True` 且 `not state['dead']` | API: `handle_ambush(...)` + `acquire_wilderness_attacker(...)` + `wilderness_counterattack_target(...)` | **野外遇袭先反击**：单只普通怪（含 5–9 级狼/狗头人及 195 血幼林熊）优先正面 Tab，未锁定时自动 180° 转身锁定背后偷袭怪并立即用火球(`1`)+火冲(`8`)反杀；仅在加怪、严格 `<30%` 血、精英/高等级或反击未果时才触发热键 `7` 冰环撤离。登出倒计时遇袭也会先反击再重试登出。 |
| **战斗中频繁报朝向错（`error_5`）或 `spell_failed` 早退** | `events` 中 `kind=3` 先于 `kind=5, reason=5` 到达 | API: `cast_spell_guarded(..., error_grace_s=0.22)` + `engage_single_target(..., facing_offsets=OPPOSITE_THEN_SIDES)` | 遇到 `UNIT_SPELLCAST_FAILED` 宽限 `0.22s` 等尾随 `UI_ERROR_MESSAGE`；转向默认 `(180, 90, 270)` 一次覆盖整个后半球。 |
| **低血（严格 `<30%` 最大生命）、加怪或打不过需要脱战** | `below_retreat_health(state)` 或 `rt.multiple_attackers(...)` | CLI: `wow_cli.py escape-drill --nova-key 7`<br>API: `retreat_with_nova(state, ..., allow_nova=True)` | 先放热键 `7` 冰霜新星（非聊天打字，~50ms），再单次掉头按 `W` 沿 `eastvale_safe_escape_heading` 跑至 `ForwardEscape` 认证脱战。单怪斩杀线内由 `may_finish` 有限收尾。 |
| **需要自动把法术书里的技能拖上动作栏（如冰霜新星 `7` / 火焰冲击 `8`）** | 角色满血脱战静止、无遮挡 | CLI: `wow_cli.py spellbook` / `wow_cli.py bind-spells --bind 4:5:7 --bind 3:1:8`<br>API: `inspect_spellbook(rt)`、`bind_spells_to_bar(rt, bindings)`、`drag_ui_to_ui(...)` | 严格只用外设相对鼠标拖拽（零受保护 Lua）；`aim_ui_point` 内置 `avoid_y_band=(240.0, 315.0)` 单步跨跳避开中下部探针条，防止光标遮挡导致截帧解码失败；核验源按钮与目标动作栏 `mouse_focus_hash` 后才按下/松开左键。 |
| **需要火球 + 火焰冲击混合输出** | 动作栏 `1`=火球、`8`=火焰冲击 | API: `engage_single_target(..., action_bar=ActionBarConfig())`、`try_hotkey_fire_blast(...)` | 远距以火球（`1`，35 码）起手，怪贴近 `<=20` 码且冷却就绪时瞬发火焰冲击（`8`，零施法击退），显式区分 `out_of_range`（不烧 8.5s CD）与 `cooldown`，并对火冲后的 1.5s 公共冷却做有界等待及 `error_3` 重试。 |
| **跑尸后验证确实安全存活** | 刚脱离尸体区域、到达安全停点 | CLI: `wow_cli.py certify --seconds 32`<br>API: `certify_quiet_survival(rt, required_s=32.0, require_full_hp=True)` | 持续监测 32 秒满血脱战静止且递增帧，期间若遇袭自动接入 `handle_ambush`。 |
| **野外选怪总选中 1 级野生火鸡 / 小动物** | `target_level == 1` 或 `target_name_hash == 13209` | API: `TargetPolicy` + `is_eligible_target()` + `tab_or_macro_select(..., prefer_macro=True)` + `probe_visual_target()` | `TargetPolicy` 默认拉黑 `HASH_WILD_TURKEY(13209)` 并要求 `7..10` 级普通怪；可配置动作条 `/targetexact` 宏热键。 |
| **击杀后拾取尸体** | 战斗结束、有正 XP 收益、已知死亡目标 `guid` | API: `loot_corpse_by_guid(rt, guid, auto_loot=False)` | 复用统一相对光标伺服，严格校验 `mouseover_guid == guid and mouseover_dead` 后才发（Shift+）右键；若意外触发跑向尸体立即按 `S` 取消。 |
| **战后血蓝不足需要休整** | `health < 95%` 或 `power < 300` | API: `rest_until_ready(rt, use_consumables=...)` | 默认被动回血回蓝，`use_consumables=True` 时按动作条 `5` 食物 / `6` 饮水；遇战或死亡立刻中断。 |
| **在已验证区域有界巡逻练级** | 角色满血脱战且位于目标安全框内（或距框边缘 `<=0.045` 同子区可自动回场） | CLI: `wow_cli.py patrol --profile eastvale-wide --budget 180 --nova-key 7 --fire-blast-key 8`<br>API: `run_patrol(rt, PatrolConfig(...))` | 仅在已验证区域运行；支持无收益上限 `no_gain_limit_s`、脱战后自动走回巡逻框 (`return_to_field_radius`)、边界门禁及 HTTP `/pause` `/stop`。 |
| **安全停机并登出到角色选择页** | 满血脱战静止、无菜单/聊天/拾取窗遮挡 | CLI: `wow_cli.py logout`<br>API: `logout_via_menu(rt, selection_reference=...)` | **绝不按 `Esc`**（全屏下会最小化客户端）；通过伺服点 `MainMenuMicroButton` → `GameMenuButtonLogout`，以选人页图像正匹配为准。 |
| **另一个 Agent / 监控脚本要查询或接管输入权** | 需核对当前是否有活跃 owner 占用 `18793` | HTTP `GET http://127.0.0.1:18793/status`；`POST /pause` 或 `POST /stop` | 查 `safe_to_handoff == true` 且无战斗/读条，或待原进程释放 `Global\WoWClientInputOwner.Probehuman` 互斥锁后再启动新 owner。 |

---

## 3. 统一命令行 (`scripts/wow_cli.py`) 调用参考

公共参数（写在子命令之前）：
- `--player-guid 0x0000000000000008`：预期角色 GUID（防误操作他人角色）
- `--port 18793`：本地 HTTP 控制端口（支持 `GET /status` 及 `POST /run` `/pause` `/stop` `/logout`）
- `--restore-foreground`：启动时尝试将 WoW 恢复到前景
- `--out <filename.json>`：将子命令结果 JSON 额外落盘（相对路径自动写入 `.cache/desktop-check/`，适合 Session 1 `pythonw.exe` 无控制台场景）
- `--after {logout,guard,none}`：**默认 `logout`**。所有野外命令（`patrol`/`walk`/`escape-drill`/`recover`/`certify`/`spellbook`/`bind-spells`）在 `finally` 中强制执行 `ensure_safe_finish`：先反击排空任何进行中战斗，再安全登出回选角页（`logout`）或无缝转入在线守护（`guard`）；绝不因提前退出或异常把角色裸留在野外。
- `--logout-reference <png>` / `--guard-seconds <sec>`：收尾登出参考图（默认 `park_before.png`）与 `--after guard` 守护时长。
- 大多数野外子命令均支持 `--enter-first`，实现单条命令原子化 **进世界 → 执行 → 排空战斗 → 安全登出/守护**（零无防备空窗）。

### 3.1 只读状态排查（零输入）
```powershell
python -B -X utf8 scripts/wow_cli.py status --save-shot preflight.png
```
返回 JSON 包含：`desktop`、`display_ready`、`game_window`、`world_class`（`no_telemetry` / `dead_unreleased` / `ghost_with_corpse` / `alive_in_combat` / `alive_moving` / `alive_idle`）、`state`。

### 3.2 从选人页进入世界
```powershell
# 活人进入
python -B -X utf8 scripts/wow_cli.py enter --reference .cache/desktop-check/park_before.png

# 幽灵进入
python -B -X utf8 scripts/wow_cli.py enter --ghost --reference .cache/desktop-check/pilgrim_logout_state.png
```

### 3.3 复活弹窗光标伺服无点击预演（推荐先跑）
```powershell
python -B -X utf8 scripts/wow_cli.py popup-check
```
仅将内部光标从越界位置拉回并伺服到 `Resurrect now?` 的 `Accept` 按钮，确认 `corpse_popup_focused == True` 后返回 `result: "accept_ready"`，**不发送点击**。

### 3.4 完整跑尸 → 预对准出口 → 伺服点击复活 → 活人撤离 → 32 秒认证
```powershell
# 已在世界内（无论在墓地还是已站尸体前）
python -B -X utf8 scripts/wow_cli.py recover

# 若已超时退回幽灵选人页，合并进世界与恢复
python -B -X utf8 scripts/wow_cli.py recover --enter-first

# 仅跑尸到弹窗出现并验证悬停（不点 Accept）
python -B -X utf8 scripts/wow_cli.py recover --inspect-only

# 已站尸体前且仅原地复活不跑西向出口（不推荐在密怪点使用）
python -B -X utf8 scripts/wow_cli.py recover --no-walk --no-exit
```
退出码：`0` 表示 `revived_safe` / `revived_unverified` / `accept_ready`；非 `0` 表示中途门禁拒绝或失败，详情见 stdout JSON 及 `.cache/desktop-check/recover_<ns>/report.json`。

### 3.5 受保护路线移动与单次脱战演练
```powershell
# 补霜甲后沿已验路线移动（遇袭先反击、战后休整、支持 3 秒遇袭预算重置与 3 次绕障）
python -B -X utf8 scripts/wow_cli.py --out walk.json walk --route eastvale-grass

# 从东谷草坡护送返回闪金镇大道（21 航点含 11-20 栅栏缺口，到镇自动安全登出）
python -B -X utf8 scripts/run_session1.py --limit 720 scripts/wow_cli.py -- --out return_goldshire.json --after logout walk --enter-first --route eastvale-goldshire --timeout 540

# 满血在已验巡逻框内单次拉怪并认证单次转向+W脱战
python -B -X utf8 scripts/wow_cli.py --out escape_drill.json escape-drill --budget 75
```

### 3.6 连续安全存活认证（含遇袭兜底）
```powershell
python -B -X utf8 scripts/wow_cli.py --out certify.json certify --seconds 32
```
持续核验 32 秒满血、脱战、静止且递增帧，期间若被动遇袭自动走 `handle_ambush`。

### 3.7 野外在线守护与安全登出（不按 Esc、遇袭先反击）
```powershell
# 原子化在线守护：进世界 -> 持续守护 180 秒（遇袭先反击、击杀休整）-> 安全登出回选角页
# 守护期间也可随时发 POST http://127.0.0.1:18793/logout 触发排战后安全登出
python -B -X utf8 scripts/wow_cli.py guard --enter-first --seconds 180

# 独立安全登出（若打开菜单或 20 秒野外倒计时期间遇袭，自动先反击清怪再重试登出）
python -B -X utf8 scripts/wow_cli.py logout --reference .cache/desktop-check/park_before.png
```

### 3.8 野外有界巡逻（含 Session 1 长时调度器）
```powershell
# 9 点东谷冲级大环（通过 scripts/run_session1.py 突破 600s 限制，自动进世界 -> 冲至 13 级 -> 排战安全登出）
python -B -X utf8 scripts/run_session1.py --limit 3500 scripts/wow_cli.py -- --out eastvale_grind.json --after logout patrol --enter-first --profile eastvale-grind --budget 3200 --no-gain-limit 600 --stop-at-level 13 --nova-key 7 --fire-blast-key 8
```
可选参数：`--profile eastvale30|eastvale35|eastvale-wide|eastvale-grind`、`--stop-at-level <N>`（显式指定才在升级后自动停机，默认 `None` 不因升级停）、`--max-target-hp <HP>`、`--nova-key <0-9>`、`--fire-blast-key <0-9>`、`--no-loot`、`--auto-loot`、`--consumables`（启用动作条 `5`/`6` 吃喝）。

### 3.9 法术书巡检与自动拖拽上栏（纯外设，规避探针条）
```powershell
# 1) 打开法术书各标签页截图并核对坐标，最后自动关闭
python -B -X utf8 scripts/wow_cli.py --out spellbook.json spellbook

# 2) 按 tab:spell_button:slot 自动拖拽上栏（行优先 SpellButton1..12 -> ActionButton1..12）
# 例：Tab 4 (Frost) SpellButton5 (Frost Nova) -> 7号位；Tab 3 (Fire) SpellButton1 (Fire Blast) -> 8号位
python -B -X utf8 scripts/wow_cli.py --out bind_spells.json bind-spells --bind 4:5:7 --bind 3:1:8
```

---

## 4. Python API 分类参考

所有核心符号均已从顶层包 `wowclient` 导出（需将 `scripts/` 加入 `sys.path`）。

### 4.1 常量与动作条配置（`wowclient.constants`）
- `ActionBarConfig(...)`（不可变 dataclass，默认值匹配 Probehuman 2026-12-01 实机逐键校验与自动上栏结果）：
  - `fireball_key=VK_1 (133)`、`frost_armor_key=VK_2 (168)`、`frostbolt_key=VK_3 (116)`、`arcane_intellect_key=VK_4 (1459)`、`food_key=VK_5`、`water_key=VK_6`、`frost_nova_key=VK_7 (122, 25s CD, 20 蓝门限)`、`fire_blast_key=VK_8 (2136, 8.5s CD, 46 蓝门限)`、`target_macro_key=None`。
- 常用已验哈希：`HASH_ZONE_ELWYNN_FOREST (48885)`、`HASH_STATIC_POPUP_BUTTON1 (45663)`、`HASH_WORLD_FRAME (24312)`、`HASH_GRAY_FOREST_WOLF (3075)`、`HASH_WILD_TURKEY (13209)`。
- 常用几何与坐标常量：`UI_BASE_HEIGHT (768.0)`、`UI_BASE_WIDTH_16_9 (~1365.33)`、`ELWYNN_XY_RATIO (0.666)`。

### 4.2 只读观测与门禁（`wowclient.telemetry`）
- `session_desktop_state() -> dict`：返回 `input_desktop`、`connect_state`、`protocol`。
- `is_interactive_desktop_ready(desktop=None) -> bool`：仅当本地激活非 RDP 的 `Default` 桌面时为 `True`。
- `check_display_ready(hwnd, pid=None, expected_rect=(0,0,1920,1080), probe_points=...) -> dict`：校验前台窗口、非最小化、几何尺寸及屏幕/探针条采样点零遮挡。
- `decode_live_frame(image, rows=range(650, 686)) -> dict`：优先扫描已知探针行带，失败回退全图扫描。
- `classify_world_state(state) -> str`：返回 `'no_telemetry'` / `'dead_unreleased'` / `'ghost_with_corpse'` / `'alive_in_combat'` / `'alive_moving'` / `'alive_idle'`。
- `wait_advancing_frames(read, *, count=3, predicate=None, timeout=3.0, ...) -> (frames, err)`：收集严格递增的 `(sequence, game_ms)` 帧。
- `TelemetryReader(...)`：封装抓图 + 遮挡校验 + 角色 GUID 校验 + `FrameGuard` 新鲜度门禁 + 前 3 次失败证据自动落盘。

### 4.3 唯一输入 Owner 运行时（`wowclient.owner`）
- `ClientRuntime.live(run_prefix='wowclient', expected_player_guid=..., port=18793, restore_foreground=False)`：上下文管理器，自动获取命名内核互斥锁 `Global\WoWClientInputOwner.Probehuman`、挂载 `TelemetryReader`、启动本地 HTTP `ControlServer`；退出时**强制释放全部移动/修饰键**、落盘最终 `report.json` 并关闭端口与互斥锁。
- 关键方法：
  - `rt.read(allow_ui_open=False, retry_decode_s=0.0) -> dict`：读取递增帧并自动更新 `rt.attackers` 与 `rt.deaths`。
  - `rt.can_send_input(require_fresh=True) -> bool`：同时校验未交接、未 stop、前台无遮挡与帧新鲜度。
  - `rt.send_key(vk, down)` / `rt.tap_key(vk, duration=0.065)` / `rt.hold_key(vk, duration)`：基于 `TimedKey` 的超时自动松键封装。
  - `rt.move_mouse_rel(dx, dy)` / `rt.click_mouse(button='left', shift=False)`：受前台新鲜帧门禁保护的鼠标输入。
  - `rt.multiple_attackers(state, guid, window_s=6.0) -> bool`：判定 6 秒窗口内是否出现第二个攻击者 GUID。
  - `rt.status() -> dict` / `rt.persist(force=False)`：输出与既有只读 watcher 兼容的 JSON 状态（含 `safe_to_handoff`）。

### 4.4 闭环相对光标伺服与拖拽（`wowclient.cursor` & `wowclient.spellbook`）
- `screen_to_raw_ui(screen_x, screen_y, width=1920, height=1080) -> (raw_x, raw_y)`：将 1920×1080 屏幕像素转换为 WoW 原生左下角 `1365.33×768` UI 坐标（与 `ui_cursor_x/y` 和 v19 `corpse_popup_x/y` 严格同坐标系）。
- `is_cursor_in_bounds(state) -> bool`：判断 `ui_cursor_x/y` 是否位于可见视口内。
- `reset_cursor_to_viewport(*, read, move_rel, active, max_pulses=10, ...) -> (ok, state, trace)`：将越界内部光标（如 `8192, -5596` 或 `-17060`）经负向相对移动拉回左上角 `(0, 768)`。
- `aim_ui_point(target_raw_xy, *, read, move_rel, active, focus_check=None, avoid_y_band=(240.0, 315.0), ...) -> CursorResult`：先用小步安全探针（未标定前 X 限 `±4`、Y 限 `±2`）实测当前会话实际增益，随后闭环逼近并核验 `focus_check(state)`；当纵向轨迹即将落入 `avoid_y_band`（对应底部 `BOTTOMLEFT (20, 260)` 探针条区域）时，自动放宽步长单步跨过禁停带（并附 `strip_nudge` 遮挡兜底），彻底消除光标停在探针条上导致的解码失败。
- `aim_and_click(target_raw_xy, *, read, move_rel, click, active, focus_check, inspect=False, ...) -> CursorResult`：伺服到位后**再等一个递增帧复核焦点仍在目标控件上**，才执行单次点击（`inspect=True` 时只验焦点不点）。
- `drag_ui_to_ui(src_raw_xy, dst_raw_xy, *, read, move_rel, mouse_button, active, src_focus_check=None, dst_focus_check=None, avoid_y_band=(240.0, 315.0), ...) -> dict`：纯外设相对拖拽原语（伺服命中源控件 → `left down` → 越过探针条伺服命中目标控件 → `left up`，异常 `finally` 保证松键）。
- `inspect_spellbook(runtime)` / `bind_spells_to_bar(runtime, bindings)`（`wowclient.spellbook`）：按行优先按钮表 `SpellButton1..12`（奇左偶右）与标签页 `SpellBookSkillLineTab1..4` 自动切换标签页并将技能拖至 `ActionButton1..12`，每次拖拽后自动保存悬停 tooltip 校验图。

### 4.5 导航与几何（`wowclient.navigation`）
- 纯数学函数：`xy(state)`、`heading_to(origin, goal)`、`forward_vector(facing)`、`world_dist(a, b)`、`project_segment(pt, start, end)`、`signed_offset(pt, start, end)`、`trim_waypoints_from_position(waypoints, position)`（中途续跑自动裁掉身后已完成航点）。
- `turn_to(goal_facing, state, *, read, send, allowed, tolerance=0.12, timeout=2.0)`：封装 `client_facing_cast.turn_and_confirm`，松键后核递增帧确认实际朝向。
- `walk_to_waypoint(goal, state, *, read, send, allowed, stop_if=None, detour_strafe=True, ghost=False, ...) -> WalkResult`：支持任意实时停跑条件（如弹窗出现、进战、发现合格怪）及撞树/栅栏时交替 `A`/`D` 有限侧移绕障。
- `follow_waypoints(waypoints, state, ...) -> (ok, reason, last_state, leg_records)`：顺序走完多段航点。
- `boundary_retrace(escape_record, samples, state, in_bounds)`：撤离触边后的惯性帧回接路径构建。
- 已验航点与脱战包络常量：`EASTVALE_GY_TO_GRASS_WAYPOINTS`（东谷墓地绕塔/树到草坡）、`EASTVALE_GRASS_TO_WEST_EXIT`（东谷草坡西撤至墓地大道）、`EASTVALE_TO_GOLDSHIRE_WAYPOINTS`（21 航点东谷→闪金镇大道返程，含阿祖拉塔南绕与 11-20 栅栏缺口）、`elwynn_open_road_bounds`、`north_east_dry_lane` / `north_east_exit_heading`、`eastvale_safe_escape_bounds` / `eastvale_safe_escape_heading`（覆盖东谷四角草坡、西翼干草带与东撤干地的统一脱战包络，放行 `subzone_hash=18920` 干草边缘）。

### 4.6 战斗、朝向与撤离（`wowclient.combat`）
- `cast_spell_guarded(key, spell_id, guid, *, read, send, can_cast, error_grace_s=0.22, ...) -> (feedback, state)`：修复旧代码 `guarded=True` 时 `UNIT_SPELLCAST_FAILED` 抢跑吞掉 `error_5` 朝向报错的缺陷。
- `ensure_frost_armor(state, ...)`：缺霜甲时经动作条热键 `2` (`SPELL_FROST_ARMOR = 168`) 补 Buff，返回真实施法事件回执。
- `NovaTracker` + `cast_instant_hotkey(...)` + `try_hotkey_nova(...)`：当 `ActionBarConfig.frost_nova_key`（默认 `7`）已绑定时直接按热键瞬发冰霜新星，并记录 25 秒冷却与蓝量门限。
- `try_hotkey_fire_blast(state, guid, ...)`：瞬发火焰冲击（默认 `8`，20 码，8.5s CD，46 蓝）；兼容 `WowProbeLive.lua` 未映射 `2136` 时以 `cast_succeeded` 递增或目标掉血/死亡判成功，显式区分 `out_of_range` / `facing` / `cooldown`。
- `engage_single_target(state, guid, ..., facing_offsets=OPPOSITE_THEN_SIDES, ...) -> FightResult`：单 GUID 战斗循环；远距火球（`1`）起手，怪近身 `<=20` 码且冷却就绪时穿插瞬发火焰冲击（`8`）+ 1.55s 可中断 GCD 等待与 `error_3` 重试；默认 `(180, 90, 270)` 优先 180° 覆盖后半球；严格按实时 `<30% max_health` 触发撤离，单怪斩杀线内按 `may_finish` 给予 5 秒有界收尾窗口。
- `retreat_with_nova(state, ..., allow_nova=True, heading_fn=None, in_bounds=None) -> dict`：若在读条先取消 → 优先热键 `7` 冰冻追兵 → 单次转身面向逃跑方向 → 持续按 `W` 并结合 `ForwardEscape` 认证连续脱战（停滞时短按 `A` 绕障）。
- `handle_ambush(state, origin, *, ambush_state, ...) -> dict` + `wilderness_counterattack_target(state)` + `acquire_wilderness_attacker(...)`：统一封装**野外遇袭先反击**策略（单只普通怪含 5–9 级狼/狗头人与 195 血幼林熊优先正面 Tab + 背后 180° 转向锁定后以火球 `1`+火冲 `8` 反杀；加怪、`<30%` 血、精英/高等级或反击未果时才触发热键 `7` 冰环逃跑）。

### 4.7 登录、跑尸复活、守护与防伏击登出（`wowclient.recovery`）
- `selection_screen_matches(image, reference, max_channel_diff=3.0) -> bool`：比对选人页关键静态 UI 区域，避开 3D 角色动画。
- `enter_world_from_selection(runtime, *, reference_image, expect_ghost=False, timeout=15.0) -> dict`
- `accept_corpse_popup_servo(runtime, *, inspect=False, countdown_timeout=65.0) -> dict`：自动等倒计时 (`1 -> 2`)、调用闭环光标伺服确认 `corpse_popup_focused`、点击后内置 1.0 秒瞬态渲染卡顿（`FrameGuard`）重试，确保持续拿到活人帧。
- `certify_quiet_survival(runtime, *, required_s=32.0, require_full_hp=True, ...) -> dict`
- `recover_corpse_and_revive(runtime, *, waypoints=..., exit_waypoints=..., inspect_only=False, certify_seconds=32.0, ...) -> dict`：一条龙编排（任意起点自动裁剪航点 / 弹窗已开自动跳跑尸 / 复活前面向出口 / 伺服点 `Accept` / 活人立即撤离 + 遇袭冰环兜底 / 32 秒安全认证）。
- `walk_route_guarded(runtime, waypoints, *, cast_armor=True, ...)`：活人沿已验路线移动（出发前补霜甲、途中遇袭自动接入 `handle_ambush`）。
- `logout_via_menu(runtime, *, selection_reference, defend_on_combat=True, confirm_timeout=32.0, ...) -> dict`：非 Esc 安全登出；默认 `defend_on_combat=True`，在开菜单前、菜单已开或 20 秒野外倒计时期间遇袭都会自动关菜单 → 先反击清怪 → 重试登出直到正匹配选角页。
- `guard_standby(runtime, *, duration_s=None, logout_on_exit=True, ...) -> dict`：在线野外守护循环（遇袭先反击、击杀拾取并休整、响应 `POST /logout` 或到点后防伏击登出）。
- `ensure_safe_finish(runtime, *, after='logout', ...) -> dict`：所有野外命令 `finally` 强制兜底，先反击排空战斗再登出或转入 `guard_standby`。

### 4.8 目标筛选、拾取与休整（`wowclient.targeting`）
- `TargetPolicy(min_level=7, max_level=10, max_health=180, excluded_name_hashes={13209}, ...)`
- `is_eligible_target(state, policy=None, *, blacklist=None) -> bool`
- `player_ready_to_pull(state, policy=None) -> bool`
- `tab_or_macro_select(send, state, *, action_bar=None, prefer_macro=False) -> str`
- `red_name_probes(image, ...)` / `probe_visual_target(runtime, image, ...)`：仅将红名像素作候选搜索提示，必须核实 `mouseover_guid` 与 `WorldFrame` 焦点才左键。
- `loot_corpse_by_guid(runtime, guid, *, auto_loot=False, budget=8.0) -> dict`
- `rest_until_ready(runtime, *, min_hp_pct=95, min_mana=300, use_consumables=False, ...) -> dict`

### 4.9 野外巡逻（`wowclient.patrol`）
- 预设巡逻圈：`EASTVALE_SQUARE_30`、`EASTVALE_SQUARE_35`、`EASTVALE_DEFAULT_BOX`、`EASTVALE_WIDE_LOOP`、`EASTVALE_WIDE_BOX`、`EASTVALE_GRIND_LOOP`（8 点无折返冲级大环）、`EASTVALE_GRIND_BOX`。
- `PatrolConfig(...)`（含 `return_to_field_radius=0.055` 自动回场、`cruise_heading_tolerance=0.22` / `max_w_lease_s=8.5` 连续巡跑、24 分钟 `armor_refresh_s` 补霜甲、可选 `stop_at_level` 与 `max_consecutive_stalls=3` 绕障跳角韧性）、`make_box_bounds(box)`、`run_patrol(runtime, config=None, ...)`（附 `tab_stats`、`fight_log`、`incidents`、`level_up_milestones` 与 `xp_per_hour` 统计）、`drill_nova_escape(runtime, config=None, ...)`。

### 4.10 Python 最小调用示例

```python
import sys
from pathlib import Path

sys.path.insert(0, str(Path('scripts').resolve()))
from wowclient import (
    ClientRuntime,
    EASTVALE_GRASS_TO_WEST_EXIT,
    EASTVALE_GY_TO_GRASS_WAYPOINTS,
    PatrolConfig,
    recover_corpse_and_revive,
    run_patrol,
)

# 示例 1：从任意幽灵状态一键完成复活、撤离与 32 秒认证
with ClientRuntime.live(run_prefix='recover_demo', restore_foreground=False) as rt:
    res = recover_corpse_and_revive(
        rt,
        waypoints=EASTVALE_GY_TO_GRASS_WAYPOINTS,
        exit_waypoints=EASTVALE_GRASS_TO_WEST_EXIT,
        certify_seconds=32.0,
    )
    print(res['result'])

# 示例 2：90 秒有界巡逻（自定义动作条宏键与吃喝）
with ClientRuntime.live(run_prefix='patrol_demo') as rt:
    cfg = PatrolConfig(time_budget_s=90.0, use_consumables=True)
    summary = run_patrol(rt, cfg)
    print(summary['result'], len(summary['gains']))
```

---

## 5. 旧 `.cache/desktop-check/` 脚本迁移对照表

下列旧缓存脚本存在 `exec()` 字符串替换补丁、裸 `SetCursorPos` 或已隔离的战斗分支，新任务一律优先调用 `scripts/wowclient/`：

| 旧缓存脚本（历史参考，勿新增补丁） | 历史问题 / 局限 | 新标准替代入口 |
|---|---|---|
| `.cache/desktop-check/shot.py` | 仅存图，无状态分类 | `wow_cli.py status --save-shot ...` / `wowclient.telemetry` |
| `.cache/desktop-check/enter_passive_1121.py` | 硬编码流程，独立脚本 | `wow_cli.py enter` / `enter_world_from_selection()` |
| `.cache/desktop-check/lakeghost.py` | 裸 `SetCursorPos(960,232)` 导致 12-01 光标越界卡死；硬编码尸体点；`exec()` 拼接 | `wow_cli.py recover` / `recover_corpse_and_revive()` + `accept_corpse_popup_servo()` |
| `.cache/desktop-check/accept_current_resurrect.py` | 写死 PID `40980` 与绝对点击 `(960,232)` | `wow_cli.py popup-check` / `accept_corpse_popup_servo()` |
| `.cache/desktop-check/wolf_normal_recovery.py` | `exec()` 截断旧 owner、裸 `SetCursorPos`、复活后未接入遇袭响应 | `recover_corpse_and_revive()` + `handle_ambush()` |
| `.cache/desktop-check/eastvale_nova_owner_1120.py` | 聊天打字 `/cast Frost Nova` 慢且易断 `W`；`guarded=True` 早退吞掉 `error_5` | `wowclient.combat` (`cast_spell_guarded`, `try_hotkey_nova`, `retreat_with_nova`) |
| `.cache/desktop-check/eastvale_forward_owner_1120.py` / `fourway_continuous.py` | 多层 `exec()` 注入、全局状态耦合 | `wowclient.owner.ClientRuntime` + `wowclient.patrol.run_patrol` |
| `.cache/desktop-check/owner_io_guard.py` | 独立零散封装 | `wowclient.owner.OwnerIO` + `UniqueOwnerMutex` |

---

## 6. 验收状态边界与维护约定

1. **离线 vs 实机严格分离**：截至 2026-12-01 重构完成时，`scripts/wowclient/` 25 项离线单测与历史事故回放全部通过（`LOCAL-OFFLINE`），但所有新增组合入口必须先经实机检验（`LOCAL-RUN`）并在 `docs/` 落独立验证报告后，方可在 `docs/客户端已验证操作复用索引.md` 中标记实机通过。
2. **新增可复用能力去向**：后续稳定原语直接落入 `scripts/wowclient/` 对应子模块并补齐 `scripts/test_wowclient.py` 离线回归，禁止回到 `.cache/desktop-check/` 写新的 `exec()` 补丁脚本。
3. **每次实机验证后必须确认收尾**：核实 `18793` 端口释放、无遗留按键、无挂起后台 owner 进程，并按 `docs/client-kb/07_验证记录与维护.md` 运行 `python -B -X utf8 scripts/client_kb_check.py`。
