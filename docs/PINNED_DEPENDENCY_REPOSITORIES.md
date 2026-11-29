# 带第三方依赖的开源仓库修复

2026-11-28，DeepSeek Flash 在三个带依赖的 Python 仓库上各运行一次，munch 和 python-frontmatter 的修复通过指定测试，python-slugify 的回归仍然存在。16 次请求均返回确认用量，共 80,258 token，按费率合计 ¥0.05029612。每库固定一个必须从失败转为通过的节点，以及一个必须持续通过的节点。这次结果仅覆盖这六个测试节点。[逐题结果、用量和原始文件摘要](../artifacts/dependency-repos-deepseek-20261128.json) · [题目、来源、依赖与测试清单](../deploy/dependency-repos/cases.json)

| 上游缺陷 | 运行依赖 | 修复后回归 / 对照 | 请求 | 估算费用 |
|---|---|---|---:|---:|
| [munch 元组中列表和字典的转换](https://github.com/Infinidat/munch/commit/ac45751320a5f5db17d5b3372b21b9e4c5dd6c60) | six 1.17.0 | 转换通过 / 基本属性访问通过 | 6 | ¥0.02350428 |
| [python-frontmatter 导出 YAML 中的中文](https://github.com/eyeseast/python-frontmatter/commit/93244ff24728216e17f96a19481b43ef6a2da18d) | six 1.17.0、PyYAML 6.0.3 | 中文保留通过 / 普通文本读取通过 | 4 | ¥0.01693164 |
| [python-slugify 大写字符映射](https://github.com/un33k/python-slugify/commit/243354893ee8cc270aaae82eff5fe3ae37481439) | text-unidecode 1.3 | 映射回归仍失败 / 指定文字音译通过 | 6 | ¥0.00986020 |

## 来源与执行

下载器只接受清单中位于 codeload.github.com 的固定提交归档。先核对整个归档的 SHA-256，再逐一检查成员。路径穿越、链接、特殊文件、重复路径和超出上限的输入都会在导入前被拒绝。整个归档最多 200 个普通文件，单文件最多 128 KiB，普通文件内容合计最多 2 MiB。父提交提供实现，修复提交为工作区提供原始测试、所需数据和许可。参考实现不进入 Agent 的工作区。python-slugify 的上游提交还改变了版本号，参考补丁取其中真正修正循环的源码改动。

Podman 的联网构建上下文仅含受控 Containerfile 和本题的 wheel 锁，基础镜像使用本机固定 pytest 镜像 ID。构建阶段从 PyPI 安装精确版本，启用 --no-deps、--require-hashes、--only-binary=:all: 并执行 pip check。待测仓库不会进入构建上下文。缓存键绑定基础镜像、锁文件、配方内容三个哈希。测试使用不可变的派生镜像 ID。PyYAML 锁含 CPython 3.12 的 Linux x86-64 和 AArch64 wheel，本轮在本机 Podman 的 Linux 虚拟机中验证。

测试阶段沿用断网、只读根文件系统、非 root 用户和资源限制。pytest 通过固定配置 pythonpath=/workspace 导入只读源码，无需安装被测项目。启动器和 pytest 文本报告分别给出每个节点的状态，节点清单、状态和测试数必须吻合。模型读取长文件时可指定 1 起始的 start 与 end，或直接使用 next_read 继续读取。超长单行可用 column_offset 接续。

## 免费控制与真实计费

三个普通 pytest 基础镜像对照都因缺少第三方模块而无法收集。使用锁定依赖后，各题父提交准确复现一项失败且保留一项通过。脚本采用上游补丁，经过语法检查、精确摘要与版本审批，在新工作区分别得到 2/2 通过。独立检查器重算了九份容器测试回执，免费阶段外部模型调用为 0。[冻结计划](../artifacts/dependency-repos-plan-20261128.json)

真实批次为每题保留一次 Agent 机会，每题最多 8 次请求。事前按每题 4 次、平均输入为首轮两倍、每次输出 512 token 和高峰费率估算，三题合计约 ¥0.1194。每次实际派发前按完整输入字节数加 4096 和最高输出量预留费用，三题合用 ¥2 硬上限。未知调用保留预留并停止整批。本轮全部请求均有确认用量。三个补丁均由实验驱动按精确摘要和版本自动批准，最终结论来自独立容器中的原测试。费用是根据 API 用量计算的费率估值。

## 本地重现

从仓库根目录运行，先按 requirements.lock.txt 安装项目依赖，并准备[固定 pytest 镜像](../deploy/pytest/README.md)。每次实验使用新运行目录，原始源码、请求、回复及回执保存在本机私有目录。

~~~sh
PD_ROOT="${XDG_CACHE_HOME:-$HOME/.cache}/patchtrail-dependency-repos"
python -m scripts.dependency_repos dry-run \
  --data-dir "$PD_ROOT/control" --cache-dir "$PD_ROOT/cache" \
  --pytest-image localhost/patchtrail-pytest:prepared --plan "$PD_ROOT/plan.json"
python -m scripts.dependency_repos verify \
  --data-dir "$PD_ROOT/control" --plan "$PD_ROOT/plan.json"
~~~

真实评测由操作者通过私有进程环境注入 DEEPSEEK_API_KEY，启动时提供获准计划的 SHA-256 与费用上限。一次性登记跨运行目录阻止重复派发。机器、基础镜像或代码改变时应先重新生成免费计划。下面是获准运行和独立审计的入口。

~~~sh
python -m scripts.dependency_repos run \
  --data-dir "$PD_ROOT/paid" --cache-dir "$PD_ROOT/cache" \
  --pytest-image localhost/patchtrail-pytest:prepared --plan "$PD_ROOT/plan.json" \
  --approve-plan-sha256 "$APPROVED_PLAN_SHA256" --cap-yuan 2
python -m scripts.check_dependency_run \
  --plan "$PD_ROOT/plan.json" --data-dir "$PD_ROOT/paid"
~~~
