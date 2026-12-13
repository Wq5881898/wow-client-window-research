# 跨项目经验复用知识库（`WoW自动化预研` ↔ `wow pure network`）

> **设计目标**：建立低 Token、可增量扫描的双向经验复用机制。每次扫描兄弟项目 `C:\APP\opencode\project\wow pure network` 时，只读取**新增或已变更**的文件，绝不重复通读历史文档。

## 目录结构

| 文件 | 用途 |
|---|---|
| [scanned_files.json](scanned_files.json) | **已读文件增量账本**：记录每个已扫描源文件的相对路径、大小、修改时间戳、扫描日期与提炼状态。后续运行扫描器自动跳过未变更的已读文件。 |
| [pure_network_lessons.md](pure_network_lessons.md) | **入站知识库（`wow pure network` → 本项目）**：从对面 1→60 级成功实践中提炼的结构化红线、可配置清包策略、全段路线地图与 33–37 级荆棘谷迅猛龙实测蓝图。 |
| [client_to_pure_network_shared.md](client_to_pure_network_shared.md) | **出站共享库（本项目 → `wow pure network`）**：沉淀客户端项目独有且可反哺纯网络项目的工程发现（如安全停机边界、零位移闪现换向、满包急救清格等）。 |

## 增量扫描使用方法

```powershell
# 查看 wow pure network 中尚未阅读或已更新的高信号文件（只读，不修改对面项目）
python -X utf8 scripts/scan_cross_project_kb.py

# 仅列出全部新增/变更文档（含普通日志）
python -X utf8 scripts/scan_cross_project_kb.py --all
```

## 维护纪律

1. **严禁修改 `wow pure network/`** 内任何文件（严格只读引用）。
2. 每完成一批新文件阅读并把有效结论写入 [pure_network_lessons.md](pure_network_lessons.md) 后，立即更新 [scanned_files.json](scanned_files.json)，避免下次重复消费 Token。
3. 提炼条目必须注明**来源文件**与**客户端适配边界**（纯网络协议与客户端外设的差异须显式标注）。
