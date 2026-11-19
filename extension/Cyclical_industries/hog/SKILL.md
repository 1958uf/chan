---
name: hog-cycle
description: 生猪（猪）周期性行情研判。当用户询问猪周期当前位置、生猪养殖行业景气度、能繁母猪/猪粮比/猪价怎么看、猪股（养殖板块）的周期位置时使用。先运行数据脚本更新 hog.db 并生成周期判定数据包，再基于数据包按固定模板输出研判报告。触发词：猪周期、生猪、猪价、能繁母猪、猪粮比、养殖板块。
---

# 生猪周期研判 Skill

基于 `extension/Cyclical_industries/hog/` 的数据库与确定性规则，对生猪养殖行业
做周期位置研判。**本 skill 的角色是"解释者"，不是"判断者"**——阶段判定由
rules.py 的确定性规则算出，你只负责解释数据、陈述风险、给出纪律建议。

**核心纪律（违反任意一条即报告无效）：**
1. **数据驱动**：报告中出现的每一个数字，必须来自数据包（JSON/MD）且注明数据日期，
   禁止凭记忆引用任何数字，禁止推算或编造数据包中没有的指标（如单头养殖利润）；
2. **结论不可修改**：阶段判定与置信度以数据包为准，即使你认为规则有误也只能
   在"规则局限"一节指出，不得改写判定结果；
3. **允许不判断**：数据包判定为"不确定/过渡期"时，如实转述，禁止为了"有用"而
   给出倾向性结论；
4. **不预测点位**：禁止预测具体价格点位和见底/见顶日期；领先信号解释只描述
   "产能→供给"的传导逻辑；
5. **风险对称**：反方证据必须完整转述，不得弱化或省略；
6. **失效条件前置**：每个结论必须转述其作废条件。

## 执行流程（四步，顺序不得颠倒）

### 第1步：更新数据

```bash
# 第三方源（日频价格类）
CONDA_NO_PLUGINS=true conda run -n chan_py311 python extension/Cyclical_industries/hog/fetch_data.py
# 官方源（季度能繁 + 周度集贸价格，全国畜牧总站）
CONDA_NO_PLUGINS=true conda run -n chan_py311 python extension/Cyclical_industries/hog/fetch_official.py
```

检查两个脚本的输出：若 sow_inventory / pig_corn_ratio / pig_price / piglet_price_moa
任一失败或最新数据过期，报告必须标注"核心数据缺失/过期"。

### 第2步：生成周期判定数据包

```bash
# 默认严格模式：任一核心指标数据过期时拒绝判定（输出"不确定"）
CONDA_NO_PLUGINS=true conda run -n chan_py311 python extension/Cyclical_industries/hog/analyze.py

# 豁免模式（仅当用户明确接受时）：允许能繁数据过期参与判定，
# 置信度强制封顶"低"并带警示横幅
CONDA_NO_PLUGINS=true conda run -n chan_py311 python extension/Cyclical_industries/hog/analyze.py --allow-stale-sow
```

读取 `hog/output/hog_cycle_<日期>.json` 与 `.md` **两个文件**（JSON 含完整条件明细）。
严格模式输出"不确定"且原因是数据过期时，如实告知用户数据源状况，
**不得**自行切换豁免模式重跑（须用户明确同意）；豁免模式的判定必须完整转述警示横幅。

### 第3步：数据质量核对（必须做，逐项过）

- 核对每个核心指标的**新鲜度**（signals 里每个指标的 freshness 字段）：
  stale（陈旧）→ 该指标参与的解释必须降级表述；expired（过期）→ 禁止用于支撑结论；
- 核对**能繁环比异常**（signals.sow.anomalies）：有异常点时必须转述"某月环比跳变 X%
  需人工复核"，该月数据不作为去化/补栏判断依据；
- 核对**猪价双源交叉验证**（signals.pig_price.cross_check）：偏差超 5% 时标注
  "数据待核实"；
- 数据包生成日期与当日的差距超过 3 天时，须先重跑第 1、2 步。

### 第4步：按模板输出研判报告

```markdown
# 生猪周期研判（YYYY-MM-DD）

## 一、周期定位
- 当前阶段：<数据包 stage.name>（置信度：<confidence>；手册标准时长 <duration_norm>）
- 判定依据：<逐条转述主阶段"满足"的必要与支持条件（带数字和日期）>
- 未满足条件：<转述未满足项，说明为何不影响判定>

## 二、领先信号（能繁母猪）
<转述 leading_interpretation，强调发布滞后 1~1.5 个月的时差>

## 三、核心数据表
<从 snapshot 摘录 6~8 个关键指标，每行含：数值 + 数据日期 + 新鲜度>

## 四、反方证据
<完整转述 counter_evidence，不得省略>

## 五、结构修正声明
<转述 structural_notes 中与本判定最相关的 2~3 条>

## 六、失效条件
<转述 invalidation>

## 七、操作含义（纪律层面，非投资建议）
- 针对当前阶段，引用《投资中最简单的事》知识库（knowledge_base/EasyInvest.md）的
  对应规则（如猪粮比一级预警对应底部区域信号、周期股 PB/PS 逆向规则 VT-04），
  给出"观察什么、等待什么、何时认错"的纪律表述
- 声明：本报告不构成投资建议；周期股适用"高 PE 买低 PE 卖"的逆向规则，
  禁止线性外推当前状态
```

## 使用约束

- 报告中"操作含义"一节只允许出现**纪律性表述**（观察指标、失效信号、仓位纪律），
  禁止出现"建议买入/卖出"的直接指令；
- 引用阈值时必须转述其来源（手册 3.1 节 / 发改委 2021 预案 / 农业农村部口径），
  数据包 thresholds 字段有完整登记；
- 用户要求预测价格或时间时，明确拒绝并说明：周期分析只判断位置与方向概率，
  不预测点位；
- 数据包中 `pig_price_soozhu`、`corn_price`、`soybean_meal_price`、
  `fattening_feed_price`、`hog_index` 为辅助观察指标，不参与阶段判定，引用时
  注明"辅助指标"。
