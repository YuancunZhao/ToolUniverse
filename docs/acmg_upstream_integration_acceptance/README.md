# ACMG 上游整合验收记录

## 交付边界

- 分支：`codex/acmg-upstream-integration`
- 上游基线：`df5ee941a89c6b5698c1cdd358a6c3069d004d31`
- 专项行为基准：`9964567ce33032b7c9b22122bf8eb20bccfc0d62`
- 验收时代码 HEAD：`305f622a2ddff51d1b07c19bb9ea9247977f4e9f`
- 共同祖先：`2128ff571b9ea9fcc8488486146c4cd40dc80790`
- 未同步 fork `main`，未推送，未发版，未切换现有 MCP 部署或认证配置。

## 独立提交

| 提交 | 职责 |
|---|---|
| `d4eda9be` | 接入 `ClinGen_search_cspec`，保留上游 ERepo 精确查询，加入 CSpec 回归和 SDK 包装器。 |
| `9ef08855` | 接入 `ACMG_calculate_classification` 的 28 条证据校验、确定性组合、暂停语义和 stdio/compact MCP 回归。 |
| `2ae5c398` | 补齐 ClinVar 查询/详情/区域扫描/引文完整性和 SpliceAI 严格 delta 校验，保留上游分页与字段披露。 |
| `305f622a` | 统一 ACMG 专项和通用变异解读入口、SVI 参考、evals、路由及生成副本。 |

## 验收结果

| 项目 | 结果 |
|---|---|
| CSpec 与现有 ClinGen 离线回归 | **222 passed** |
| 计算器、现有临床计算器和 MCP | **211 passed** |
| ClinVar/SpliceAI 与包装器导入 | **439 passed** |
| 技能、生成器不变量和 Codex 插件 | **394 passed** |
| 用户指定离线套件 | **306 passed** |
| 文档导入检查 | **284 files / 1367 blocks / 0 issues** |
| 第二次完整生成 | **无差异**；evals 不进入发布副本 |
| Ruff 0.14.6 `check` | **通过** |
| Ruff `format --check` | 当前 610 个既有文件，固定上游 615 个；**集成分支新增 0 个**，未做全仓格式化 |
| wheel | `dist/tooluniverse-1.5.10-py3-none-any.whl` 构建成功 |
| 第二干净环境 SDK | 两个工具注册并导入；合成 case 3 为 `Likely Pathogenic / 9` |
| 显式 stdio MCP | 两个工具可发现并调用，计算结果为 `9` |
| compact MCP | `get_tool_info`/`execute_tool` 一致；`9`、`null` needs_review 和 `5.99` 均正确 |
| 在线 CSpec smoke（2026-11-23T17:13:48+08:00） | `MYOC → GN019 2.1`；`TSC2` 有效空结果；`MT-ND1` 保留 `GN015 1.0` 候选 |
| 真实 Codex eval 1–5 | **阻塞**：账户在模型调用前返回 `model_not_found`，详见宿主回执 |

详细计数与全量失败清单见 `full-test-summary.json`，wheel 回执见 `wheel-smoke-receipt.json`，在线回执见 `online-cspec-smoke.json`。

## 全量非网络套件对照

候选分支：**11864 passed / 13 failed / 52 skipped / 119 subtests passed**。固定上游基线：**10796 passed / 13 failed / 50 skipped / 51 subtests passed**。两者共享 7 个失败；所有失败都位于无关的远程工具路径、进程边界或上游插件构建，没有 ACMG、CSpec、ClinVar 或 SpliceAI 失败。未将这些范围外问题混入本次修复。

## 最终审查

按执行流程进行了作者自审（本环境未授权额外审查子代理），没有 Critical 或 Important 发现，详见 `final-review.json`。唯一延后的小项是 `clinvar_submitted_tool.py` 中已不再使用的旧 `_citation_ids` 辅助函数，留待独立清理。

## 真实宿主阻塞

case 3 启动了临时 Codex CLI，但账户依次拒绝 `gpt-6.2-sol`、`gpt-5.2`、`gpt-5.1-codex` 和 `gpt-5.1`，错误均为 `model_not_found`，未进入模型回合。case 1、2、4、5 与其共享同一前置条件，因此没有伪造完成记录。现有部署未改变。原始日志为 `host-case3.jsonl`，摘要为 `host-blocked-receipt.json`。

## 决策记录

- 空 SpliceAI `scores: []` 按本次明确要求保留“无预测”：`max_delta_score=null`、`interpretation=unknown`；畸形或不完整记录仍报错。
- 生成器哈希断言使用活动构建实际读取的已加载配置，包含上游注入的 `category` 和 `mcp_annotations`。
- 冲突的技能正文采用已测试的专项版本；router 仅增加胚系小变异致病性分级入口。
- 专项历史文档、旧计划文件和无关脚本备份未迁移，仍可从固定专项提交读取。
