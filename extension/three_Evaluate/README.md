# three_Evaluate — 上市公司三维基本面评价扩展

## 功能说明

对 A股/港股/美股上市公司做「**赛道（波特五力）× 质地（杜邦）× 价格（估值）**」三维递进评价，
输出带数据来源、评分过程与置信度的结构化评级报告，服务个股投研、选股初筛与持仓复盘。

与纯 Prompt 方案的区别：**所有财务与估值数据由脚本实时拉取**（akshare 权威公开接口），
评分按确定性规则表计算，杜绝模型凭记忆编造数据。

## 目录结构

```
three_Evaluate/
├── SKILL.md                  # 技能主文件：六步执行流程 + 报告模板 + 使用约束
├── scripts/
│   └── fetch_data.py         # 数据采集脚本（财务/估值/盈利质量/同行四区，输出 JSON+MD）
├── references/
│   ├── scoring_rules.md      # 三维确定性评分细则（分项表 + 修正项 + 否决项 + 数据不足协议）
│   ├── industry_playbook.md  # 行业适配手册（估值指标速查 + 周期位置判断 + 特殊行业替代框架）
│   └── pitfalls.md           # 估值陷阱与财务舞弊信号库（含必检清单）
├── output/                   # 数据包与评价报告输出（git 忽略）
└── README.md
```

## 参数说明

数据脚本参数：

| 参数 | 取值 | 说明 |
| --- | --- | --- |
| `--code` | 603993 / 603993.SH / 00700 / 0700.HK / AAPL | 股票代码，自动识别市场 |
| `--years` | 默认 5 | 年度趋势年数 |
| `--outdir` | 默认 output/ | 输出目录 |

数据源（均为 akshare 公开权威接口）：

| 分区 | 接口 | 覆盖 |
| --- | --- | --- |
| 估值历史与分位 | `stock_value_em`（东财） | A股 |
| 年度财务指标 | `stock_financial_analysis_indicator`（新浪） | A股 |
| 盈利质量校验 | `stock_cash_flow/balance/profit_sheet_by_report_em`（东财三张报表） | A股 |
| 同行估值比较 | `stock_zh_valuation_comparison_em`（东财，含一致预期） | A股 |
| 港股估值 | `stock_hk_valuation_baidu` | 港股（部分） |
| 美股估值 | `stock_us_valuation_baidu` | 美股（部分） |

## 使用示例

```powershell
# 1. 采集数据（在仓库根目录执行）
conda run -n chan_py311 python extension/three_Evaluate/scripts/fetch_data.py --code 603993

# 2. 让 Claude 按 SKILL.md 流程输出三维评价报告
#    （对 Claude 说：用 three-evaluate 技能分析洛阳钼业 603993）
```

输出文件：
- `output/<代码>_data.json` / `<代码>_data.md` — 数据包（含数据缺口清单）
- `output/<代码>_三维评价报告_<日期>.md` — 评价报告

## 必须注意

- 五力维度的行业集中度（CR5）等无公开接口，需联网检索并**注明来源与年份**，检索不到按"中性分+降置信度"处理；
- 评分细则、行业手册、陷阱库是评分的唯一依据，修改规则先改文档再出报告；
- 港股/美股财务数据覆盖有限，按数据不足协议降级处理；
- 本扩展输出仅供研究参考，不构成投资建议。
