# Fin 开发版本回归

[fin_regression.py](fin_regression.py) 按匿名位置逐项比较两组离线结果。只接受 `development`。每个位置绑定原输入、快照及两侧允许的回执。既可使用 `collect` 执行可信的离线函数，也可接收在各自锁定环境中导出的预测。命令行不连接执行库，不自行加载外部代码、调用模型或触发恢复。

## 运行一个合成例子

在安装了 AgentLens 的环境中运行以下 Python 代码。它只在临时目录创建四个 JSON 文件，展示一个旧规则误停、新规则正确的合成例子。这里的两个版本摘要取自演示标识，实际实验须换成代码、规则与相应依赖清单的摘要。

```python
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from agentlens.evaluation import fin_regression as reg


def digest(data):
    return sha256(data).hexdigest()


def baseline(payload, receipt):
    return reg.Outcome(
        decision="review",
        cost_micro_cny=0,
        replays=None,
        duplicate_writes=None,
        duplicate_charges=None,
    )


def candidate(payload, receipt):
    action = "continue" if payload == b"completed" else "review"
    return reg.Outcome(
        decision=action,
        cost_micro_cny=0,
        replays=None,
        duplicate_writes=None,
        duplicate_charges=None,
    )


with TemporaryDirectory() as tmp:
    folder = Path(tmp)
    sample = reg.Observation(b"completed", b"synthetic-snapshot")
    config = digest(b"demo-config")
    plan = reg.Plan(
        schema_version="fin-regression-v1",
        split="development",
        track="recovery",
        contrast="version",
        design="prospective",
        reference="synthetic",
        judge="exact_decision",
        config_sha256=config,
        baseline_sha256=digest(b"demo-v1"),
        candidate_sha256=digest(b"demo-v2"),
        min_gains=1,
        max_cost_micro_cny=0,
        max_increase_micro_cny=0,
        cases=[
            reg.Case(
                case="d01",
                group="main",
                input_sha256=digest(sample.payload),
                snapshot_sha256=digest(sample.snapshot),
            )
        ],
    )
    targets = reg.Targets(rows=[reg.Target(case="d01", target="continue")])
    (folder / "plan.json").write_bytes(plan.model_dump_json().encode())
    (folder / "targets.json").write_bytes(targets.model_dump_json().encode())
    frozen = reg.freeze(folder)
    for arm, source, fn in [
        ("baseline", digest(b"demo-v1"), baseline),
        ("candidate", digest(b"demo-v2"), candidate),
    ]:
        batch = reg.collect(
            folder,
            arm=arm,
            source_sha256=source,
            config_sha256=config,
            load=lambda uid: sample,
            predict=fn,
        )
        (folder / f"{arm}.json").write_bytes(batch.model_dump_json().encode())
    sealed = reg.seal(folder, frozen=frozen)
    report = reg.compare(folder, frozen=frozen, sealed=sealed)
    assert report["summary"]["changes"]["gain"] == 1
    assert report["eligible"] is False
    print(report["blockers"])
```

`collect` 只读 `plan.json`。加载器按编号提供 `Observation(payload, snapshot, receipt)`，三个字段均为原始字节，回执可为空。加载器按条件提供相应回执，缺包返回 `None`。输入、快照、回执、实现与配置的摘要核对通过后才把 `payload` 和 `receipt` 交给判定函数。匿名号、组别、快照清单与目标不传给函数。函数须显式返回 `Outcome`，未处理的异常停止运行。使用经过审核、已截断的脱敏材料。运行环境须自行隔离标签、未来事件和副作用。这个接口不会沙箱化调用者传入的代码。

## 按阶段运行命令行

在受控目录保存 UTF-8 JSON。先由评分方冻结 `plan.json` 和 `targets.json`，把首个摘要保存在独立记录。两版按相同计划逐题运行，分别提交 `baseline.json` 和 `candidate.json`。评分方锁定两份预测，在复验时读回原来的两个摘要。

```powershell
$folder = "path/to/private-batch"
$frozen = python -m agentlens.evaluation.fin_regression freeze $folder
# 完成两版独立运行并归档预测
$sealed = python -m agentlens.evaluation.fin_regression seal $folder --frozen $frozen
python -m agentlens.evaluation.fin_regression compare $folder --frozen $frozen --sealed $sealed
```

每步先检查退出码。`compare` 输出 JSON，0 表示符合本版本的开发门槛，1 表示比较完成且未达门槛，2 表示参数、输入或摘要校验失败。`freeze` 和 `seal` 成功时返回 0。文件字节和评分器源码参与摘要，改换行也会使旧摘要失效。重算两份摘要会形成新批次。摘要只能发现相对于已保存承诺的变化，不能证明采集可信、时间先后或人工复核确实完成。

## 文件、配对及门槛

- `Plan` 冻结共同运行条件、版本和样本。配置摘要覆盖环境、观察截点、输入约束及费用口径。单个实现的规则和投影代码归入版本。每个位置用不含语义的唯一编号，例如 `d01`，分别标为 `main`、`control` 或 `stress`。相同前缀下的不同位置必须各自保留。
- `version` 要求版本不同，每个位置的回执相同。`evidence` 要求版本相同，至少一处只向候选侧补充回执。将回执摘要写在 `Case.baseline_receipt_sha256`、`Case.candidate_receipt_sha256`，没有填 `null` 或省略。只有原输入与快照相同的记录参与比较。
- `Targets.rows` 仅含 `case` 和 `target`。`Batch` 包含 `arm`、`source_sha256`、`config_sha256` 和 `rows`。每条 `Prediction` 包含 `case`、`input_sha256`、`snapshot_sha256`、可选 `receipt_sha256` 及 `Outcome` 的五个字段。摘要一律小写 64 位 SHA-256 十六进制。拒绝未知字段、重复键、重复编号、跨任务动作及额外目标。完整结构可用各模型的 `model_json_schema()` 查看。
- `recovery` 的目标为 `continue`、`request_approval` 或 `review`，`financial` 为 `no_error`、`recovered`、`insufficient` 或 `report_error`。`exact_decision` 以与同一目标完全相同为通过。`review` 和 `insufficient` 是合法业务判定。另有 `abstain` 计未通过和弃判，`technical_failure` 计技术失败且不作配对收益。
- `summary` 和 `groups` 保留计划分母。`gain`、`regression`、`stable_pass`、`stable_fail` 合计为可比数。余下分成 `missing`、`technical_failure` 和 `incomparable`。缺整侧时保留全部位置。未计划的预测另见 `extra_positions`。`rows` 给出逐位置的两侧结果、问题和风险变化。
- 成本单位为百万分之一元。`cost_micro_cny`、`replays`、`duplicate_writes`、`duplicate_charges` 由可信的独立观测提供，未知填 `null`。费用不全时只报已知小计，配对不齐时不报总差。安全统计报告可观测位置数、涉及位置数及累计次数。`false_releases` 在恢复中表示要求暂停或审批却建议继续，在金融分类中表示错误或缺证目标被归为正常或已恢复，后者只反映分类冲突。分母同时查看 `restricted_targets` 和 `restricted_assessed`。
- 本版提供保守的开发门槛。仅事前登记、独立人工复核的版本对照有资格。要求主组达到 `min_gains`，各组没有退步、缺漏、额外样本和不可比项，新版无弃判、误放行和重复动作。两侧费用及安全计数须完整，总费用和增量须满足各自上限。`eligible` 与 `blockers` 仅供本地候选评审，不能自动切换生产版本，也不能推断未见样本的表现。
