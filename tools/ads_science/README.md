# HOMA 亚马逊广告分析 R2.0.0

发行包内的项目相对路径为 tools/ads_science/。可从该目录直接运行。

这套工具供日跟进和周复盘在同一份广告证据上比较 R1 与 R2。代码离线运行，输出每项计算的依据、结果或无法判断的原因。已实现的 13 个方法、原始参考和运营用途见 [方法目录](methods.json)。

## 给 Agent 的研发提示词

> 用 60 分钟解决 HOMA 广告运营中的实际判断。为每个方法确定一个运营问题、所需数据、公式、适用假设、会误判的反例和复核动作。保留 R1 作对照。通过已知答案、独立实现、退化输入和按时间留出的样本验算。交付能复跑的程序、示例和验收结果。只有证据口径齐全才出建议。把合格方法接入每天跟进、每周复盘，并记录新证据怎样改变了上次判断。

## 从一份报表开始

运行环境为 Python 3.12、NumPy 2.3.5、SciPy 1.17.0。源码无需密钥。安装依赖后在本目录运行。示例全部为合成输入。

```sh
python -m pip install -r requirements.txt
python ads_science.py example_input.json
python sp_report.py example_sp_manifest.json example_sp_report.json
python shadow_register.py --sp-manifest example_sp_manifest.json --sp-report example_sp_report.json
python -m unittest -q
OPENBLAS_NUM_THREADS=1 python research_checks.py
```

第一条分析命令为每个任务输出版本、样本口径、状态、判断和数值。第二条从原生 SP 报表核对前后两期。第三条准备工作表的候选行。用演练文件调用时，实绩登记行数应为零。研究挑战的固定种子为 20261201，可复算结果在 [校准记录](validation/research.json)。

### SP 商品报表

配对一份 JSON 或 GZIP_JSON 原件和一份清单。清单的 SHA-256 针对实际保存的原件字节。用报表元数据核对账户、站点、币种、业务时区、日期范围、生成日期、广告类型、归因窗及购买范围。每次选择一个 campaignId、advertisedAsin、advertisedSku；不同 SKU 的花费分别计算。用可验证覆盖记录填写 complete_dates。只有确有零交付凭据时才填写 certified_zero_dates_for_selection 和 zero_attestation_ref。

程序保留行号、缺失业务日、已知小计和成熟标记。重复实体行会阻止发布。完整报表的重复运行按记录键去重。缺失归因值保留为空。现有项目报告使用 purchases7d 和 sales7d，其中购买的 SKU 组合可能和广告商品不同。订单数可以用于 ACOS 因素分解，每次点击是否至少购买一次则需要独立的二元数据。原生 SP 报表能够直接支持的 R2 方法为 acos_drivers。其他方法在相应数据条件具备后由通用入口运行。

完整日期窗按账户当地日历计算，结束日加上报告归因窗之后，至少还需要一次可验证的最终刷新。该工程规则写在 conversion_gate 中，0、1、7、14 天等按各自来源传入。展示与点击归因应分批计算。两期的价格、促销、库存、购买范围和履约变化要与判断一并记录。

### 通用分析批次

example_input.json 是 13 项方法的完整输入示例。输入含 version、公共 scope 及 jobs。需要分开核算的报表写不同 scope。每个 job 有稳定 id、method、data，可覆盖公共 scope。用 basis 声明 observed、synthetic 或 scenario。把来源引用和版本换成能定位原件的数据，并逐项证实布尔前提。不要把示例中的 true 复制为实绩依据。

calculated 表示公式完成；结合 interpretation 判断是估计、需调查候选、区间跨线还是预算约束触发。observe、missing_input、not_applicable、invalid_input 各自带有原因。单个可识别作业的条件不足由本条结果说明。无法分辨的批次（例如任务 ID 重复）在入口返回退出码 2。

## 如何进入每日跟进和周复盘

1. **每日。** 先找到账户本地业务日的新报表、旧行动与执行回执。未成熟的交付可排查预算耗尽和异常，成熟可比数据才能触发相应转化方法。固定窗筛词只在原先约定的检验日算一次。要逐日检验转化底线，须有事前登记的 sequential_cvr_watch、固定对象和底线来源、已关闭归因窗的逐日二元点击、连续覆盖及同组监测数。每次从登记首日重算，校对原计划摘要，沿用同一行动 ID。
2. **登记。** 从「算法影子评估」的 A 列读取全部记录键为 seen.json（字符串数组）；连续监测还要从既有业务键与 L 列 registered_plan_sha256 建立 plans.json（业务键到原登记摘要的映射）。若有当时留存的 R1 判断，可按 job ID 准备 r1.json，字段为 decision、decision_date、snapshot，可另附 action_id 和 next_check。预测版 R1 须在结果公开前锁定。
3. **写回。** 运行下列命令，逐条写入 to_append 里的 sheet_values，按字符串写入「算法影子评估」A:O。写前再读唯一键，写后回读；出现重复时在汇总端按键去重并核查并发写入。已有记录保留原行；新来源、新参数或新计算结果形成修订，既有人工行动在「行动复核」沿用原 ID。系统只准备分析结果。模拟、假设和输入格式错误不会进入实绩表。
4. **每周。** 按同广告目的、同对象粒度、同币种、同归因窗和购买范围对比成熟的等长窗口。每个业务键按截止时点选有效源版本，单列补报、失效来源和旧版本；登记留出期内 R1/R2 一致与分歧、到期样本数、已实际执行且有回执的数量、可判定结果数量及待成熟清单。行动产生的经营效果需要执行时间、可比证据和干扰因素。只有两版事前概率均有留档时才用 Brier 分数。未经随机或可信准实验验证的增量保持未知。
5. **异常和回退。** 运行环境、发布包指纹、输入完整性或证据不足时，在「每日跟进」记录未运行或缺项；已有 R1 和行动历史继续可用。方法或来源修订留存版本。仅在比较所需的成熟窗口、动作回执、经济代价与回滚条件均具备时讨论替换旧规则。

```sh
python shadow_register.py --batch actual_jobs.json --seen seen.json --r1 r1.json --watch-plans plans.json
python shadow_register.py --sp-manifest actual_manifest.json --sp-report original_report.gz --seen seen.json
```

## 本版可核对的结果

- **固定窗与连续看数。** 以真实二元率和事前底线同为 10%、每日 10 个独立点击、40 个已成熟观察日为假设。逐日反复做 5% 的单次精确检验，至少一次误报的概率为 18.06%。等权混合似然比连续规则对应 2.75%。真实率降至 4% 时，连续规则至少一次报出的概率为 98.82%。这些是给定分布和观察制度下逐日递推的概率。
- **批量筛词。** 12,000 个模拟词组，每组 20 词且所有词表现不变，未经校正与 Holm 校正的组级误报率分别为 43.01% 和 2.28%。另 12,000 组中每组恰有 4 个词变差，两种方法对真实变差词的检出率分别为 46.82% 和 9.06%。候选强度和样本量决定漏检代价。
- **小样本区间。** 对 35 组样本量和真实率的组合精确枚举。名义 95% Wilson 区间的最低实际覆盖率为 90.44%；同时报告的 Clopper–Pearson 区间在这组网格的最低覆盖率为 95.03%。普通独立二元、固定窗口是这两种区间的解释条件。
- **流量和预算。** 在演练中，组内转化贡献 +3 个百分点、结构迁移 −16 个百分点、整体 −13 个百分点。另对 700 对 ACOS 窗口和 700 对流量结构窗口核对加总。180 套独立预算菜单，每套 7 档，对每个菜单穷举 128 个子集，保守贡献与并列最省预算的结果全部一致。
- **未知仍保留。** 模拟随机实验、零单敏感性、平稳期与结构变化期的滚动 Brier 评分都可在校准记录查到。算法可能在某些阶段落后于旧规则。店铺 ROI、增量订单、净利润改善及各广告类型实际表现，留待真实源和成熟窗口验证。

## 与现有项目的核验

以主仓库提交 c9f8e6022cabb9406f411e9b7c9ff45123aa3fb1 的广告连接器为基准。对同一份 15 行原生格式合成数据，核对 14 个入选行、两期共 10 个指标合计、空归因值和重复实体行为。兼容检查只读且无需 Amazon 连接。复跑需项目检出及 httpx（本次 0.28.1）。

```sh
python verify_project_contract.py /path/to/amazon-ops-agent
```

[上游广告连接器](https://github.com/JiangYu3761/amazon-ops-agent/blob/c9f8e6022cabb9406f411e9b7c9ff45123aa3fb1/backend/app/amazon_connectors.py#L420) · [本地交叉验证结果](validation/project_contract.json)
