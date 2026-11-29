# 从两仓失败 CI 到候选修复 PR

同一 GitHub Action 可接入所有者的两个公开仓库。维护者在自己的验收分支推送普通功能回归，原 CI 的 Python 单元测试失败后，PatchTrail 重现失败、提出修复并在容器中验证。工作流向失败分支开草稿 PR，在候选提交上显式派发原 CI。维护者看原 CI 结果和差异后决定是否合并。

| 支持的仓库 | 首个接入的真实函数 | 固定容器契约 |
|---|---|---|
| oNanachii/patchtrail | patchtrail/resources.py 的 ResourcePool.active_runs | 空资源池为 0；累计各服务的活跃运行数 |
| oNanachii/text-classification-workbench | textlab/comparison_analysis.py 的 _quantile | 空输入、单值及无序样本的线性插值 |

每个配置只投影登记的函数，周围代码、签名和依赖固定。失败分支相对于最新 main 只能改变该函数。小工作区中有失败版本和固定测试。DeepSeek 接收该工作区内的工具输入；默认分支的参考实现只用于明确选择的免费验收模式。容器复现和验证均使用项目锁定的 Python 镜像、禁网及只读工作区。回映到原模块时再次核对源文件摘要与函数边界。仓库完整 CI 在候选提交上另跑。

## 2026-11-28 GitHub 实际验收

两仓各创建一个注明用途的验收分支，只在一个现有函数中引入普通功能回归。两次源提交都使各自原 CI 的 Python 单元测试失败。GitHub Actions 根据真实 DeepSeek 的提案自动推送候选提交、创建草稿 PR，并针对候选提交显式派发仓库原有 ci.yml。两次 workflow_dispatch 均已成功；另两次机器人开 PR 产生的 pull_request 工作流停在 action_required。取证时两个草稿均保持打开，人工合并数为 0，PR 的目标分支均为自建验收分支。

| 仓库 | 来源 CI 和模型修复流程 | 契约结果 | 草稿与原 CI | DeepSeek 确认用量计价 |
|---|---|---|---|---:|
| PatchTrail | [原始失败](https://github.com/oNanachii/patchtrail/actions/runs/46239688425) · [修复流程](https://github.com/oNanachii/patchtrail/actions/runs/46239740667) | 修复前失败 2/2，修复后通过 2/2 | [草稿 #5](https://github.com/oNanachii/patchtrail/pull/5) · [显式原 CI 成功](https://github.com/oNanachii/patchtrail/actions/runs/46239810755) | 2 次，¥0.00195396 |
| Text Model Lab | [原始失败](https://github.com/oNanachii/text-classification-workbench/actions/runs/46239689028) · [修复流程](https://github.com/oNanachii/text-classification-workbench/actions/runs/46239757527) | 修复前失败 1/2，修复后通过 2/2 | [草稿 #6](https://github.com/oNanachii/text-classification-workbench/pull/6) · [显式原 CI 成功](https://github.com/oNanachii/text-classification-workbench/actions/runs/46239828245) | 2 次，¥0.00260940 |

两份 PR 均由 github-actions[bot] 创建，各修改一行。PatchTrail 恢复跨服务的活跃运行累计，Text Model Lab 恢复延迟分位数的插值位置。逐字节比较表明，两个候选模块分别与人工引入故障前的模块一致。两份 Actions 账本工件合计 4 次已确认模型调用，按用量计价 ¥0.00456336，未知调用为 0。控制器的验证摘要、候选 Git 提交、完整 CI 的事件类型及单列的额外 PR 检查均已核对。[真实接入回执](../artifacts/github-ci-repair-live-20261128.json) · [PatchTrail 的额外 PR 检查](https://github.com/oNanachii/patchtrail/actions/runs/46239813604) · [Text Model Lab 的额外 PR 检查](https://github.com/oNanachii/text-classification-workbench/actions/runs/46239830364)

## 安装到所有者仓库

1. 将含有本工作流的 PatchTrail 提交发布到 GitHub。把 [监听器模板](../deploy/github/patchtrail-repair.yml.template) 里的两处 CONTROLLER_COMMIT 都替换为该提交的完整 40 位 SHA，保存为目标仓库 main 上的 .github/workflows/patchtrail-repair.yml。模板监听已有 CI 工作流的完成事件。
2. 设置仓库 Actions 变量 PATCHTRAIL_CI_ENABLED=true。PATCHTRAIL_CI_PROVIDER 可选 reference 或 deepseek。默认 reference 使用受信 main 上的实现演练流水线，模型费用为零。选择 deepseek 时，还须将仓库变量 PATCHTRAIL_CI_PAID_REF 设为这一次的「分支名@完整失败提交 SHA」，例如 patchtrail-ci/resource-count@ 后面跟 40 位提交号。可在本地创建验收提交并取得 SHA 后先设置变量再推送。每仓只登记这一个分支和提交，其他分支和新提交不会自动产生费用。
3. 在调用仓库建名为 patchtrail-ci-repair 的 GitHub Environment，部署分支限制为 main，即失败监听器运行所在的受信默认分支。真实模型模式需要在该 Environment 设置专用 secret PATCHTRAIL_CI_DEEPSEEK_API_KEY。监听器按名字传递这一项，调用工作流在 workflow_call.secrets 声明同名 secret，只有声明了对应 Environment 的修复 job 在模型步骤读取实际值。没有这个显式的调用方映射时，GitHub 会给出空值。[GitHub 关于复用工作流环境密钥的说明](https://docs.github.com/en/actions/how-tos/reuse-automations/reuse-workflows#using-inputs-and-secrets-in-a-reusable-workflow)。每个登记失败提交最多派发一批，单批最坏费用预留硬上限为人民币 1 元；两仓各一批至多 2 元。未经单独授权先使用 reference。
4. 仓库或组织允许 Actions 创建 pull request。调用工作流声明 contents/write、pull-requests/write、actions/write，上游三份 job 分别只获得所需权限。准备分支 job 只写内容、读 Actions；模型 job 只读；发布 job 可以写候选提交、开草稿 PR、显式派发原 CI。跨仓只读取已固定的公开控制器代码，写操作全部落在调用方仓库。
5. 所有者从最新 main 建分支 patchtrail-ci/<名称>，名称使用字母、数字、下划线或连字符。在登记函数里引入一个可见的普通回归并推送，核对原 CI 的 verify job 确实在其 Python 单元测试步骤失败。首次公开验收可让 active_runs 暂时返回常数 6，让 _quantile 暂时把 position 设为 0.0。分支和 PR 应写明这是作者自建验收场景。

两个仓库的原 CI 均支持 workflow_dispatch。GitHub 对内置令牌产生的事件有触发限制，因此本工作流显式在候选分支派发 ci.yml。具体工作流的 CI URL 出现在发布 job 的摘要中，GitHub 未返回该 URL 时可按候选提交 SHA 查看原 CI 的 workflow_dispatch 运行。[事件与权限](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#workflow_run) · [令牌触发行为](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow) · [派发 API](https://docs.github.com/en/rest/actions/workflows#create-a-workflow-dispatch-event)

## 一次尝试与恢复

工作流核对同库 push、所有者及重新触发者、CI 文件、具体失败步骤、分支名、失败提交、当前分支头和单函数差异。外部 fork 的 PR 与其他事件不进入付费路径。GitHub Actions 从已固定的控制器提交加载脚本，不签出失败分支执行其工作流、依赖或测试。固定契约先在隔离容器中失败，才允许发出模型请求。

获准后，先在失败提交上原子创建唯一的 patchtrail-proposal/<指纹> 分支，指纹由失败分支名和提交 SHA 计算。既有分支会阻止重复收费；model job 的重新执行也会拒绝第二次派发。一个补丁须绑定原文件 SHA-256 和匹配的 PatchTrail 摘要、版本，基准脚本只批准在副本中执行验证。发布前会重查失败分支，候选分支仅可快进更新。若原分支已经移动，早先结果不能发布到新版本。

失败时先查看 Actions 账本工件 patchtrail-accounting-<工作流运行 ID>。金额是确认用量按当次费率计算，未知请求单列其保守预留。成功后 patchtrail-verified-<运行 ID> 含已验证的模块替换及紧凑回执。两个工件保留 7 天。若只有发布 job 出错，可重跑该失败 job，复用同一份已验证的模型结果、候选分支和 PR。若组织禁止机器人开 PR，维护者可核对工件中的源文件／候选文件摘要与已推候选提交后，手动从该分支向失败分支开草稿并派发原 CI；记录中须标明手动开 PR。遇未知请求或失败的模型 job 时保留占位分支和账本供核对。

## 本机验收

以下命令将两仓已提交的真实模块读入临时 Git 仓库，构造带提交号的失败分支，调用正常的 PatchTrail 导入和验证入口，在实际 Podman 容器运行固定测试。GitHub REST 的分支、PR 和 CI 派发由测试适配层模拟；底层候选 Git 对象与快进更新是真实本地操作。模型使用已知参考实现。

```sh
python -m scripts.ci_repair.rehearse --patchtrail /path/to/patchtrail --textlab /path/to/textlab --container podman --output /tmp/patchtrail-ci-proof.json
python -m unittest discover -s tests -p 'test_github_ci_repair.py'
```

本机两例均先复现失败，再取得 2/2 契约测试通过。再次提交同一事件不会重发请求，重放发布使用同一草稿。两仓还分别走通了真正的计费 provider 和本地模拟 HTTP 传输，各确认 1 条模拟请求、380 个模拟 token，容器测试各通过 2 项；这些数字归入软件验收。公开端到端验收应分别记录真实失败 CI、草稿 PR、候选提交原 CI 及最终人工合并状态。[本地 Git 与 OCI 记录](../artifacts/github-ci-repair-rehearsal.json)

首次 Text Model Lab 公网接线验收中，固定契约进入 propose 前发现缺少调用方具名映射，确认请求、未知请求、费用均为 0。后续修正同时补齐声明和调用方映射，使用新的明确登记分支与失败提交。[首次零调用运行](https://github.com/oNanachii/text-classification-workbench/actions/runs/46237926753)
