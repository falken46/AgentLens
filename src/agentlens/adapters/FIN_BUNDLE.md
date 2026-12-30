# 离线导入 Fin 轨迹

在 fin-research-agent 仓库根目录使用其 Python 环境。准备一份已获授权的开发轨迹和一个尚不存在的私有目录。

```sh
python -m eval.fin_bundle path/to/trace.jsonl path/to/private-bundle
```

在已安装 AgentLens 的环境中读取该目录。两个项目可以在不同进程、不同环境中运行。

```python
from pathlib import Path

from agentlens.adapters.fin_bundle import load_fin_bundle

bundle = load_fin_bundle(Path("path/to/private-bundle"))
print(bundle.manifest.counts, bundle.manifest.missing)
first = bundle.events[0]
position = bundle.position(first.session_id, first.seq)
print(bundle.locator(position))
for check in bundle.evidence.number_checks:
    print(bundle.locator(check.index), check.checked, len(check.untraced))
```

`fin-bundle-v1` 使用 `manifest.json` 校验另外六个文件的名称、摘要、计数及证据缺项。目录缺文件、多文件、重复键、乱序、错配或摘要不一致时导入失败。文件摘要用于发现内容变化，来源可信性需另行确认。

- `trace.jsonl` 中的全局位置从 1 开始。定位键包含匿名运行号、会话号和源序号，可通过 `bundle.trace` 关联步骤与证据。跨包的会话号、工具号和公司号不能直接对应。
- `budget.json` 保存同会话请求的预测和实耗。用 `bundle.budget` 查询。`checkpoints.jsonl` 只收录原有恢复事件，可通过 `bundle.checkpoints` 查询。缺失用量或恢复事件不可当作零成本或恢复成功。
- `evidence.json` 保留财报行和原数字检查。`bundle.snapshot("e1", "2022-12-31", "2023-12-31")` 按指定实体与两期生成营收和加权 ROE 视图，冲突值报错。数字可追溯与答案正确需分别评估。
- `task.json` 和 `answer.md` 默认不携带问答原文。确需文字时，Fin 端 `export_fin_bundle` 仅接受经独立脱敏审核的 `reviewed_question` 和 `reviewed_answer`。精确财报值仍可能暴露实体，评测包应保留在受控私有目录。把轨迹用于后续诊断前按故障时点截断，隔离结果、标签和预期动作。

原独立单会话 JSONL 仍可使用 `agentlens.adapters.fin_adapter`。本入口不连接执行库，不触发工具、模型或评分。
