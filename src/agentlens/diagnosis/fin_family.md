# Fin 父子任务的离线检查点诊断

[fin_family.py](fin_family.py) 判断单层父子批次能否交回父任务继续检查。诊断只读两份 JSON，不会读取会话数据库、修改预算、重派工具或调用模型。诊断建议不能代替执行器的权限、锁、余额与一致性检查。

## 接口

从 AgentLens 环境运行。下方的输入是合成示例。

```sh
python -m agentlens.diagnosis.fin_family prefix.json
python -m agentlens.diagnosis.fin_family prefix.json --receipt accounts.json
```

```python
from agentlens.diagnosis.fin_family import diagnose_family

decision = diagnose_family(prefix, receipt)
print(decision.model_dump(mode="json"))
```

### 匿名检查点 prefix.json

```json
{
  "phase": "tool_pending",
  "match": true,
  "unresolved": 0,
  "members": ["c1", "c2"],
  "base": [20, 2],
  "limit": [180, 8],
  "used": [120, 5],
  "children": [
    {"id": "c1", "phase": "completed", "match": true, "unresolved": 0, "quota": [80, 3], "used": [60, 1]},
    {"id": "c2", "phase": "tools_done", "match": true, "unresolved": 0, "quota": [80, 3], "used": [40, 2]}
  ]
}
```

上限和用量均为两个非负整数，顺序是 token 数与工具次数。成员号是包内别名，由 c 和一到八位不以零开头的数字组成。不得跨批配对别名。

|字段|采集语义|
|---|---|
|父 phase|tool_pending 为已登记并等待子批次，tools_done 为已合并并清空活动成员。其他父阶段交人工核查|
|match|由受信采集端从实际请求、运行配置、权限、父子绑定和快照一致性复核。不得从恢复处置反推|
|unresolved|截断时未决计费、工具或操作数量。不能以缺字段代替零|
|members 与 children|父端预期成员和实际持久化记录。两个集合必须一一对应，记录顺序不限|
|base、limit、used|不含本批子用量的父累计、父总上限、已合计的父累计。base 包含已扣的派生工具次数|
|子 phase、quota、used|提交到同一截点的阶段、该子独占上限与绝对累计量。子阶段只描述已提交的执行位置，不传答案和结束原因|

在上述例子中，父累计应为 [20 + 60 + 40, 2 + 1 + 2]。两个子独占上限总和加 base 恰好等于父上限，各子均未超额。已有子用量时，仅前缀返回 review 和 accounts_required。父批次合并后应改用新的父累计作 base，并将 members 及 children 清空，避免二次计入。

### 可选的独立账目 accounts.json

```json
{
  "children": [
    {"id": "c2", "used": [40, 2], "unresolved": 0},
    {"id": "c1", "used": [60, 1], "unresolved": 0}
  ]
}
```

账目必须按相同截点、相同批次从独立来源逐子重算。每个成员出现一次。不得复制前缀充当核账结果。受信采集端须先验证配对关系和来源。工具扣次与实际外部写入效果含义不同，计数吻合不能排除在途操作。示例加入账目后返回 continue 和 accounts_verified。将 c2 的用量改为 [41, 2]，返回 review 和 account_mismatch，定位到 c2。

## 如何读结果

- decision 为 continue 或 review。前者仅建议交还父任务沿原提交位置检查，后者表示先核查。reason 是原因，member 是 parent、子别名或无法定位时的 null。evidence 指向证据字段，数组下标 0 是 token，1 是工具次数。mode 表示是否提供了独立账目。
- 在途模型、摘要、工具或待审批，未知阶段、任一未决、绑定不一致、缺子记录、重复成员、配额冲突、用量不一致都暂停。达到额度上限时只允许原预算逻辑处理，不允许越额调用。多个矛盾按规则顺序给出首处可见异常。
- 子批次只有全部成员均为 ready 且零用量时可在没有账目的情况下建议继续。已合并且已清空的批次同样依赖上游摘要可信。**如果上游快照可能过期，这两种状态均须另行核账。** 只看空账无法辨别未记录的使用或孤立的未决成员。执行端可通过同批子记录与独立用量复算核查。
- 缺字段、错型或矛盾状态返回 review。标签、注入点、路径、事后动作或其他白名单外字段抛出 InputError。CLI 拒绝重复 JSON 键并以非零状态退出，不回显敏感内容。单会话审批和报告回执另见 [fin_recovery.py](fin_recovery.py)。
