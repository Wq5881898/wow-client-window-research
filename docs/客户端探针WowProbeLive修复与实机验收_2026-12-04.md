# 客户端只读探针 WowProbeLive.lua P1-1 修复、部署与实机验收（2026-12-04）

本文记录 P1-1 对只读像素探针 `probes/WowProbeWotLK/WowProbeLive.lua` 三个确定性缺陷的离线修复与静态检查加固（`[LOCAL-OFFLINE]`），以及部署至本机 WoW 3.3.5a（build 12340）客户端 AddOns 目录后的实机遥测验证（`[LOCAL-RUN]`）。

---

## 1. 修复内容与离线验证（`[LOCAL-OFFLINE]`）

1. **修复霜甲 2 级恒报 `frost_armor=False`**：
   - 原 `UnitBuff("player", GetSpellInfo(168))` 因 Lua 多返回值把 `"Rank 1"` 作为第 3 参数传给 `UnitBuff`，导致 10 级学到霜甲 2 级（`7300`）后恒返回 `nil`。
   - 改为 `has_frost_armor()`：显式单值接收 `local fa = GetSpellInfo(168)` 后调用 `UnitBuff("player", fa)`（并兼容更高等级冰甲 `7302`），并在 `scripts/client_live_layout.py` 注册 `'has_frost_armor()': 'frost_armor'`，保持 `LIVE v19`、`DATA_BYTES=194` 字节布局与校验和完全不变。
2. **修正 `KNOWN_SPELLS` 映射错乱并实现 `spell_bits` 幂等置位**：
   - 原 `KNOWN_SPELLS` 含不存在 ID（`123/212/213`）、注释与 ID 错配，且遍历法术书时用 `spell_bits = spell_bits + 2 ^ bit` 非幂等累加，导致 3 阶火球与 2 阶霜甲进位污染高位（此前实机误报 `spell_bits=124 -> [120, 122, 133, 168, 213]`）。
   - 统一修正为 8 个规范 3.3.5a 法师法术位（同步 `scripts/client_live_state.py` `SPELL_BIT_ORDER` / `SPELL_BITS`）：
     `bit0=116(Frostbolt)`、`bit1=120(Cone of Cold)`、`bit2=122(Frost Nova)`、`bit3=133(Fireball)`、`bit4=168(Frost Armor)`、`bit5=2136(Fire Blast)`、`bit6=1459(Arcane Intellect)`、`bit7=6143(Frost Ward)`；改用 `seen_bits` 布尔去重表幂等计算 `spell_bits`。
3. **补全 `spell_id()` 并清理死代码**：
   - `spell_id(name)` 补录 `Fire Blast (2136)`、`Arcane Intellect (1459)`、`Cone of Cold (120)`、`Frost Ward (6143)` 并删除无效 ID `123/213`；
   - 删除重复声明的死代码 `local last = ...` 及重复定义的 `zone_hash/subzone_hash/map_id` 块；
   - `scripts/wowclient/combat.py` 与 `patrol.py` 增补 Fire Blast 成功事件 `event_spell` 记录字段 `fire_blast_event_spells`。
4. **静态检查与单测全绿**：
   - 升级 `scripts/probe_wotlk_static_check.py` 显式覆盖 `WowProbeLive.lua`：扩展受保护/动作 API 禁表、加入 `frost_armor_multi_return_bug` 与重复 `local last` 反模式拦截、`seen_bits`/`bit.bor` 幂等检查、`spell_id()` 必含 `2136/1459` 及 Lua↔Python `KNOWN_SPELLS`/`SPELL_BIT_ORDER` 一致性核验。
   - `scripts/test_client_live_state.py` 新增 v19 `spell_bits`/火冲 `2136` 解码测试与 `probe_wotlk_static_check` 反例测试；全仓 **433/433** 单测、`probe_wotlk_static_check.py`（`forbidden_hits=0, live_issues=0`）与 `client_kb_check.py` 全绿（离线提交 `01acce8`）。

---

## 2. 部署与实机遥测验收（`[LOCAL-RUN]`）

### 2.1 插件部署记录
- 依据 `docs/12_本地实验环境对接_2026-10-19.md`（仓库为源、单向拷贝至客户端 AddOns），在角色停于选角页且无活跃 owner 时同步：
  - `probes/WowProbeWotLK/WowProbeLive.lua` → `C:\Azerothcore\wowclient\WOW_3.3.5a\Interface\AddOns\WowProbeWotLK\WowProbeLive.lua`（SHA-256 前缀 `d5508c8a65dc47ab`，源/目标完全一致）
  - `probes/WowProbeWotLK/WowProbeWotLK.toc`（版本号升至 `0.2.0-research`）→ 同目录（SHA-256 前缀 `7eefb7070cce2872`，源/目标完全一致）

### 2.2 实机遥测证据（修复前 vs 修复后）

| 观测项 | 修复前实机（12-04 `p05_westfall_plains_180_20261204.json`） | 修复后实机（`p11_walk_to_plains.json` + `p11_verify_fireblast3.json`） | 结论 |
| --- | --- | --- | --- |
| 霜甲 2 级状态 (`frost_armor`) | 恒为 **`False`**（每次进场被迫重施霜甲） | **`True`**，`ensure_frost_armor` 返回 `already_active`（`submitted=False`） | **PASS** |
| `spell_bits` | `124`（多阶累加溢出） | **`125`**（`0b01111101`，精确 6 位幂等无溢出） | **PASS** |
| `known_spells` | `[120, 122, 133, 168, 213]`（含错配 `120` 与无效 `213`） | **`[116, 122, 133, 168, 1459, 2136]`**（与 13 级法师实际法术书完全一致） | **PASS** |
| 火冲施放事件 (`event_spell`) | 未映射（报告 `0`） | `p11_verify_fireblast3.json` fight 1 实测 **`fire_blast_event_spells=[2136]`** | **PASS** |
| `LIVE v19` 兼容与校验 | `DATA_BYTES=194` | `DATA_BYTES=194`，全程 0 校验错误 | **PASS** |

- 实机验证路径：由哨兵岭 `(0.5772, 0.5380)` 沿原路安全返回西部荒野平原 `(0.5539, 0.4284)`（`p11_walk_to_plains.json`，8/8 航点完成、0 遇袭、0 死亡），再跑 90 秒受控巡逻（`p11_verify_fireblast.json` 3 杀 `+265 XP` + `p11_verify_fireblast3.json` 2 杀 `+165 XP`）实测命中 `event_spell=2136`；全程 0 死亡，每次均以 `safe_finish=character_selection_confirmed` + 实时截图确认活人选角页。
- **最新终态**：13 级 `3744/11000 XP`（距 14 级剩 `7256`）、`208/232 HP`、`284 MP`、西部荒野 `(0.5626, 0.3741)`、`bag_items=27`、`money=97335`（9g 73s 35c）、`frost_armor=True`、`spell_bits=125`，停于活人选角页、无活跃 owner。
