# ACMG DSH3 验收

本批以 `c6de09b2` 为基线。评估数字和限流均用固定输入。正式计算沿用既有 Tavtigian 2020 点值与阈值，发布版未启用实验室草案。

在候选 wheel 的 Python 环境中运行以下命令。`TU_TEST_PYTHON` 可指定含 pytest 的开发环境，供 E、F、G、I 调用仓库测试。其余固定场景及入口一致性检查由启动脚本的解释器执行。

```sh
"$WHEEL_PYTHON" scripts/verify_acmg_evidence_chain.py --offline --all --sensitivity --require-dsh3
"$WHEEL_PYTHON" scripts/verify_acmg_evidence_chain.py --entrypoints --require-dsh3
"$WHEEL_PYTHON" scripts/verify_acmg_evidence_chain.py --timed-429
```

| 场景 | 最小运行参数 | 预期结果 |
|---|---|---|
| A | `--offline --case A` | FLNA 9/LP、ARID1B 2/VUS、ATP1A3 9/LP。共用缓存和独立进程导入均通过。 |
| B、C | `--offline --case B,C` | 返回 `invalid_assay_criterion` 和 `duplicate_scoring_facts`。 |
| D | `--offline --case D` | 缺回执时返回 `cspec_resolution_missing`。模拟 SSL 故障时暂停分类。 |
| E | `--offline --case E`、`--timed-429` | 阳性自检失败时暂停报告缺失。模拟 HTTP 429 的实际等待达到 30 秒。 |
| F、G | `--offline --case F,G` | 查询过约束提示、剂量敏感性状态、缓存权限和回执测试通过。 |
| H、I | `--offline --case H,I --require-dsh3` | 28 项模板、预检字段路径、观测复用、ClinVar 当前／历史／未知、CSpec 覆盖与正式回执重验通过。 |
| S | `--offline --case S --require-dsh3` | RELA 严格 AD 草案 5/VUS、例外草案 6/LP、人工通用路径 6/LP。正式计算拒绝草案回执。 |

单独运行 `--live` 可检查公开数据源。线上结果随数据源版本与限流变化，合成验收数值只来自固定输入。

| 入口 | 核验方式 |
|---|---|
| Python SDK | `ACMG_get_workflow_info` 报告 wheel 版本与契约 3。 |
| `tu` | `tu tools --json` 报告已载入工具及契约摘要。 |
| DSH、ZCode | 新会话经各自 MCP 调用 `ACMG_get_workflow_info`，再核对 `ACMG_validate_evidence` 的工具契约。 |
