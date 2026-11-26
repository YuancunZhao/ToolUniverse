# 2026-11-26 修改计划：BP1 按 ACGS 语境、多 MCR 按论文放开，并处理遗留项

Worktree：`/Users/zhaoyuancun/Documents/ToolUniverse-acmg-svi-cspec-lightweight`
分支：`codex/acmg-svi-cspec-lightweight`；起点 HEAD `780e36d0`（工作区干净，
本地领先远端 2 个提交：`6518bac8` feat、`780e36d0` docs）。
v2 部署停在 `9964567c`。本轮末尾推送并部署。

## 0. 背景与决定

Kimi 的独立复核（回执归档见第 7 节）指出两处实现与来源不符，用户于
2026-11-26 定夺，并要求连同原任务书守卫 6 一起改、把改动记录下来、同时
处理上一轮的遗留项：

1. **BP1 按 ACGS 定义**：只对"截短变异致病的基因里发现的错义变异"成立
   （ACGS 2026 补充材料 Table S4, BP1: "Missense variant in a gene for
   which primarily truncating variants are known to cause disease"）。原守卫 6
   "非错义机制基因一律不硬判"与之冲突，改为**各证据码按各自定义决定机制
   语境**（用户所选方案，也是复核方的建议）。
2. **多 MCR 按论文**：v3 Figure 4b 的校准为 "MCR missense OE calculated
   across all transcripts"；2024 版只有 BP4 的良性校准 "specifically in
   transcripts with multiple MCRs"。因此只有 2024 BP4 限定在多 MCR 转录本，
   v3 PP2/BP1 与 legacy PM1 覆盖全部转录本。此前"多 MCR 项目限制"废止。
3. **输入表达**：`missense_mechanism` 新增 `truncating`，明确表示"疾病主要
   由截短变异引起"；`absent` 保留原义（已确立错义不是机制）。

本文件即本次改动的记录：守卫 6 的旧表述与多 MCR 项目限制自本提交起废止。

## 1. 行为真值表

| `missense_mechanism` | v3 PP2（OE ≤ 0.59） | v3 BP1（OE > 0.97） | legacy PM1（OE ≤ 0.37） | legacy BP4（OE ≥ 0.97） |
|---|---|---|---|---|
| `common` | met¹ | needs_review `bp1_mechanism_unconfirmed` | met² | met |
| `truncating` | needs_review `pp2_mechanism_unconfirmed` | met | met² | met |
| `absent`、`unknown` | needs_review `pp2_mechanism_unconfirmed` | needs_review `bp1_mechanism_unconfirmed` | met² | met |

¹ 需 `depletion_evidence`。² 需 depletion 加独立的 hotspot/结构域证据。

- legacy BP4 另需 `region_count > 1`，否则 `needs_review
  single_region_transcript`；其余三个码接受单 MCR。
- `cspec.calibration_allowed=false` 和 CSpec override 仍先于以上所有判断。
- reason id `missense_mechanism_absent` 不再出现。
- 检查顺序：策略 → 未达阈值 `not_met` → BP4 单 MCR → 按码的机制要求 →
  致病码的 depletion → PM1 的独立证据。

## 2. 分工（tmux-dispatch，不派 Codex）

- **协调者（ZCode 桌面会话）**：计划文档、两份 brief、验收、提交、推送、
  部署、记录。
- **实现 worker**：受管理的 ZCode pane，GLM-5.4、effort high、guarded；
  实现与测试、文档一个批次。
- **复核**：Kimi K3.1 Pro，只读。
- 不派 Codex（额度用尽）。

## 3. 任务

### 3.1 实现一批（ZCode worker，测试先行）

文件归属：`src/tooluniverse/acmg_regional_missense_constraint.py`、
`src/tooluniverse/data/clinical_calculators_tools.json`、
`src/tooluniverse/tools/ACMG_assess_regional_missense_constraint.py`、
`src/tooluniverse/tools/.tool_metadata.json`、
`tests/unit/test_acmg_regional_constraint.py`、
`tests/integration/test_acmg_mcp_stdio.py`、
`skills/tooluniverse-acmg-variant-classification/{SKILL,SVI_REFERENCE}.md`
及 `plugin/`、`plugins/` 两处副本。共 12 个文件，`tools/__init__.py`
与 `clinical_calculators_tool.py` 应无差异。

**测试（先跑出 RED）**

- `_arguments` 增加 `mechanism="common"`、`region_count=2` 两个参数。
- 改：`test_exact_boundaries` 的两行 BP1 用 `truncating`；
  `test_invalid_or_inapplicable_mcr_source` 删掉 `region_count: 1` 一行；
  `test_pathogenic_evidence_stays_unscored_when_eligibility_is_unconfirmed`
  的 `absent` 行扩成 `absent`、`truncating`、`unknown` 三行，期望
  `pp2_mechanism_unconfirmed`；
  `test_benign_threshold_has_no_depletion_prerequisite` 的 BP1 用 `truncating`。
- 增：
  - `test_mechanism_context_is_required_per_code`：逐格覆盖真值表里 PP2、
    BP1 的 8 格。
  - `test_legacy_codes_do_not_depend_on_the_mechanism`：四种机制下 legacy
    PM1（OE 0.18）met Moderate，legacy BP4（OE 1.75）met Moderate、
    points −2。
  - `test_single_mcr_transcript_is_rejected_only_for_legacy_bp4`：
    `region_count=1` 时 v3 PP2、v3 BP1、legacy PM1 均 met，legacy BP4 为
    `needs_review single_region_transcript` 且
    `candidate_strength == "Moderate"`、`evidence_record is None`。
  - `test_invalid_missense_mechanism_is_a_structured_error`：`"lof"` →
    `error invalid_missense_mechanism`。
- 集成测试 `test_regional_mcr_evidence_handoff_and_dedup_over_stdio`：
  `_regional_arguments` 加 `oe`、`mechanism`；新增 v3、OE 1.24、`truncating`、
  不带 depletion → `("met","BP1","Moderate")`，单独送入计算器 →
  `("computed", -2, "Likely Benign")`；`common` → `needs_review`。
  跨版本去重断言保留。只格式化新增范围。

**模块**

- 枚举校验加入 `truncating`，提示语改为 "Choose common, truncating,
  absent, or unknown for the disease mechanism."
- 删除单 MCR 一律拒绝和全局 `absent` 拒绝两段。
- 新增模块级常量 `_REQUIRED_MECHANISM = {"PP2": "common", "BP1": "truncating"}`。
- 在 `criterion is None → not_met` 之后依次：BP4 且 `region_count == 1` →
  `single_region_transcript`，rationale "Only the 2024 BP4 calibration was
  established for transcripts with multiple MCRs."；
  `_REQUIRED_MECHANISM.get(criterion)` 不等于 `mechanism` → `needs_review`，
  reason `f"{criterion.lower()}_mechanism_unconfirmed"`，rationale：PP2 沿用
  原文，BP1 为 "ACGS BP1 applies to a missense variant in a gene for which
  primarily truncating variants are known to cause disease; confirm that
  context for BP1."
- 删除 PP2 的旧检查。BP1 met 的 rationale 追加 " The gene is one in which
  primarily truncating variants are known to cause disease (ACGS BP1)."

**schema 与生成物**

- `missense_mechanism.enum` → `common, truncating, absent, unknown`；
  description → "Disease mechanism of the gene: common means missense
  variants are a common mechanism (ACGS PP2 context); truncating means
  disease is caused primarily by truncating variants (ACGS BP1 context);
  absent means missense is established not to be the mechanism; unknown
  means the mechanism is not established."
- `oe_source.region_count.description` → "Number of MCR rows published for
  the transcript. Only the 2024 BP4 calibration is restricted to transcripts
  with multiple MCRs."
- 工具 `description` 把 "disease-mechanism and independent PM1 eligibility"
  换成 "the ACGS disease-mechanism context of each code (PP2 needs common
  missense, BP1 needs a primarily truncating mechanism), and independent PM1
  eligibility"，并加 "Only legacy BP4 is restricted to transcripts with
  multiple MCRs."
- **只定向重新生成**：禁止 `scripts/build_tools.py` 和 `get_changed_tools`
  （这台机器上前者会重写整棵生成树，后者会写回元数据）。做法：取目录 JSON
  里该工具的原始条目；`ToolUniverse().load_tools()` 后调用
  `generate_tool_file(NAME, tu.all_tool_dict[NAME], Path("src/tooluniverse/tools"))`；
  用 `.venv/bin/ruff format` 和 `ruff check --fix` 处理该 wrapper（此前
  提交的 wrapper 未格式化，而 `src/tooluniverse/tools` 不在 ruff 排除
  列表内）；元数据用 `load_metadata` →
  `meta[NAME] = calculate_tool_hash(原始条目)` → `save_metadata`。
- 预期差异：wrapper 为重新生成的 docstring 加纯格式化改动；
  `.tool_metadata.json` 只变一行。

**文档**（canonical，再同步两处副本：`plugin/skills` 直接拷贝；
`plugins/tooluniverse/skills` 用 `scripts/sync-codex-plugin-skills.sh`
输出到临时目录后只取本技能两个文件）

- `SVI_REFERENCE.md` 校准小节：删去"项目限制"一段，改为 "Only the 2024 BP4
  calibration is restricted to transcripts with multiple MCRs; the 2024 PM1
  and 2026 v3 PP2/BP1 calibrations were calculated across all transcripts,
  single-MCR transcripts included. A single-MCR transcript therefore returns
  `needs_review` for legacy BP4 only."
- `SVI_REFERENCE.md` BP1 段改为：ACGS 把 BP1 定义为截短变异致病基因里的
  错义变异、且未发布区域 OE 阈值；数值校准出自 v3 预印本；工具只在
  `missense_mechanism` 为 `truncating` 时 met BP1，否则返回 `needs_review`
  （`bp1_mechanism_unconfirmed`）。另加一段说明机制语境随各码定义：PP2 需
  `common`，BP1 需 `truncating`，legacy PM1 与 BP4 不设机制要求。
- 通用 BP1 小节的指引句补上"同此截短机制语境"。
- `SKILL.md` 区域约束段：删去"多 MCR 项目限制"，改写机制取值与各码要求、
  仅 legacy BP4 限多 MCR；报告段补一句 BP1 只在截短致病基因里成立。

### 3.2 验收（协调者）

- 核对改动集恰为 12 个文件；`clinical_calculators_tool.py` 相对
  `780e36d0` 无差异。
- 测试、ruff、`git diff --check`、真实变异冒烟。

### 3.3 独立复核（Kimi，只读）

对照 ACGS 的 BP1、PP2 原文和两篇论文的覆盖范围核对真值表、测试覆盖与
三处文档一致性；发现问题回到 3.1 修。

### 3.4 提交

- `feat(acmg): apply the ACGS mechanism context of each regional OE code`
  （模块、目录 JSON、wrapper、元数据、两个测试文件）
- `docs(acmg): document per-code mechanism context and paper MCR scope`
  （六个技能文档）

## 4. 遗留项

### 4.1 推送

`git push origin codex/acmg-svi-cspec-lightweight`，快进 `9964567c..HEAD`。

### 4.2 v2 部署与技能副本（协调者，按 INSTALL.md 的守则）

- 预检：`~/Library/Application Support/ToolUniverse-ACMG-v2/repo` 干净且在
  `9964567c`；三处技能副本先备份到归档目录。
- 从工作树 `git fetch` 后 `checkout --detach` 到新 HEAD。
- 两个 venv 各跑一次 `uv sync --frozen --no-editable --python 3.12
  --reinstall-package tooluniverse`（部署 venv 另加 `--no-dev`，测试 venv 加
  `UV_PROJECT_ENVIRONMENT=.venv-test`）。
- 校验两个 venv 里安装的 `acmg_regional_missense_constraint.py` 与源码逐字节
  一致，无 `__editable__` 残留。
- 在 `.venv-test` 跑 CSpec、ACMG、计算器、stdio、文档守卫、Codex 插件各套件。
- 经配置入口（`tooluniverse-smcp-stdio --compact-mode`，指向部署 venv 和
  v2 缓存目录）跑检查脚本：网关 5 个元工具可列、`get_tool_info` 能查到新
  工具、TNNC1 全链路、BP1 的 `truncating` 与 `common` 两例、MYOC 的 CSpec
  回归。在部署 venv 下重跑 `real_mcr_mcp_smoke.py`。
- 更新 `INSTALL.md`：pin、回滚 SHA `9964567c`、新增回执小节。
- 同步技能副本并逐字节核对：VarsUnderReview 取 Codex 可加载版；
  `~/.zcode/skills` 与 `~/.agents/skills` 取 canonical。
- 用户操作：完全退出并重开 Codex，重启使用 VarsUnderReview 的宿主，在新
  会话里复跑查询。
- 回滚：detach 回 `9964567c`，两次重装，恢复副本备份。

### 4.3 归档与记忆

- 把 `/tmp/acmg-mcr-zcode-closeout-20261126/`、
  `/tmp/acmg-mcr-docs.DmvBbT/` 和本轮目录一起复制到
  `~/Library/Application Support/ToolUniverse-ACMG-archive/regional-mcr-20261126/`，
  含冒烟与检查脚本。
- Hindsight 更正文档：旧守卫 6 和多 MCR 项目限制已被用户废止。

## 5. 验证

在工作树 venv：

```
.venv/bin/python -m pytest --no-cov -p no:cacheprovider -ra \
  tests/unit/test_acmg_regional_constraint.py \
  tests/unit/test_acmg_calculate_classification.py \
  tests/unit/test_clinical_calculators_tool.py \
  tests/integration/test_acmg_mcp_stdio.py \
  tests/unit/test_acmg_skill_evals.py \
  tests/unit/test_variant_interpretation_code_patterns.py \
  tests/unit/test_codex_plugin.py \
  tests/unit/test_clingen_cspec_tool.py
```

全部通过，数量比上一轮的 721 多出新增用例。每个新增或改动的测试先在实现
前跑出失败。`.venv/bin/ruff format --check` 与 `ruff check`：模块、单测、
集成测试新增范围。`git diff --check`；
`git diff 780e36d0 -- src/tooluniverse/clinical_calculators_tool.py` 为空。
`python /tmp/acmg-mcr-docs.DmvBbT/real_mcr_mcp_smoke.py` → TNNC1 仍为 PP2
Moderate 2 分、VUS、total_score 2。

## 6. 不做的事

- 不改 `ACMG_calculate_classification`。
- 不修 `tests/test_claude_code_plugin.py` 的 7 个基线既有失败（与 ACMG 无关）。
- 不改 VarsUnderReview/AGENTS.md 里过时的提交号（不在遗留清单内，报告里提示）。
- 不派 Codex。
