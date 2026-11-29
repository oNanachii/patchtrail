# Python 提案的审批前反馈

`propose_patch` 和 `propose_patch_bundle` 首先经过现有的路径、文件大小和内容摘要校验。运行器收集其中的 Python 替换文本，在任务固定镜像的 Python 解释器里检查语法。单个文件出错时，整份提案留在诊断阶段。下一次模型调用可看到出错路径、异常类别、行号和简短原因，并在原有步数、调用次数及时间预算内提交修改。

编译在断网、非 root、只读且有 CPU、内存、进程数和时限约束的容器里进行。控制器通过私有标准输入传递替换文本，编译容器没有仓库挂载。固定启动器以 UTF-8 还原提案字节，调用 `compile(source, "<proposal>", "exec", dont_inherit=True)`，丢弃返回的对象。每份回执都带有实际编译内容的 SHA-256。返回模型的错误说明来自固定词表。镜像不可用、超时、回执缺失或内容哈希不一致时，运行以 `proposal_syntax_unconfirmed` 停止。

已有待批提案沿用原有的摘要和版本审批规则。新的提案通过语法检查之后仍要经过相同的审批和独立工作区测试，运行成功取决于验证器。非 Python 内容不送入 Python 编译器。当前操作者导入契约依然只允许编辑指定的 Python 源码。

## 本地复核

`scripts/verify_proposal_syntax.py` 通过实际 Podman 和本地脚本 provider 验证两条路径。标准库 unittest 任务先收到单文件错误提案，再在准确审批后通过 4 个测试。pytest 任务的一份双文件提案中只有第二个文件语法出错，模型收到该文件第 2 行的位置，改正后通过 2 个测试。两条路径都拒绝了错误摘要。包含顶层异常的 Python 文件可以通过独立语法编译，确认编译阶段不会执行它。两次验收共调用外部模型 0 次。[容器与反馈记录](../artifacts/proposal-syntax-validation.json)

```sh
python -m scripts.verify_proposal_syntax \
  --container-bin podman \
  --unittest-image <本机已准备的标准库镜像ID> \
  --pytest-image <本机已准备的pytest镜像ID> \
  --tmp-parent <已与虚拟机共享的临时目录> \
  --output <验收记录.json>
```

原有真实缺陷基准保留当时冻结的运行时版本和成绩。要测量反馈对模型修复率、请求次数与费用的影响，需要另行登记并运行对照实验。

在访客集成分支上也重跑了上述两种容器路径，并用浏览器确认语法错误的文件与行号可见。既有 43 题的模型对照仍属于原冻结版本。[集成版验收](../artifacts/public-demo-release-validation.json)
