# Xi Runtime 领域语言

Xi 将 Coding Agent 建模为可持久化的会话，使执行历史在保持因果关系的前提下可被
观察、续接、故障恢复、分叉和评测。

## 会话模型

**Session（会话）**:
一条连续的对话谱系，可以包含一轮或多轮由用户触发的执行。会话身份保持稳定，
其中每轮 Run 的身份各自独立。
_避免使用_: run、task 表示会话

**Run（运行轮次）**:
由一次用户任务触发的一轮执行。即使它延续已有会话的上下文，也拥有独立的身份和结果。
_避免使用_: session、step 表示运行轮次

**Event（事件）**:
Run 中已经发生的一条追加式事实，并通过因果关系连接到促成它的事件。Event 是观察和
重建 Session 的持久记录。
_避免使用_: 日志行、消息

**Trace（轨迹）**:
属于同一个 Session 的有序 Event 记录。一个 Trace 可以包含多个 Run，并保留事件之间
的因果关系。
_避免使用_: 对话文本、最终输出

**Resume（续接）**:
从正常完成的 Run 末端延续同一个 Session。新的 Run 继承已有对话语境与因果谱系。
_避免使用_: recovery、replay、rerun

**Recovery（故障恢复）**:
从失败或中断 Run 的安全历史点延续同一个 Session。它保留已完成的历史，但不把已经
发生的行动视为需要重做的指令。
_避免使用_: resume、replay、rerun

**Fork（分叉）**:
从历史成功 Run 的终点继承截至该点的对话语境，并创建独立的 Session 谱系。新谱系
保留来源关系，但身份与因果链不属于来源 Trace。
_避免使用_: resume、replay、rerun

**Compaction（上下文压缩）**:
在保留 Session 历史事实的前提下，把较旧的模型对话投影为更小、仍可解释的语境，
以便同一 Session 继续运行。Compaction 改变的是后续模型看到的语境表示，不删除
Event，也不重新发生任何历史行动。
_避免使用_: delete、replay、rerun

**Compaction Checkpoint（压缩检查点）**:
一次 Compaction 产生并持久化的完整模型语境快照。它是后续续接、故障恢复或分叉
可以继承的历史点，同时保留其对应的原始 Event 谱系。
_避免使用_: summary、terminal event、tool result

**Verification（验证）**:
对任务结果是否满足预先声明的可观察质量条件的判断。验证可以是命令、测试或其他
明确类型的检查；它不是“模型说已经检查过”，而是带有结果和退出状态的证据。
_避免使用_: completion、patch、assertion 表示验证本身

**Verification Evidence（验证证据）**:
一次实际验证尝试及其类型、范围、命令、结果和观察内容。失败的验证也是事实，必须
进入后续决策和反馈，而不能被当作没有发生。
_避免使用_: success 只表示任务完成

**Patch Review（补丁审查）**:
完成候选提交前，对有效文件改动、未跟踪文件、删除和明显临时产物进行的可观察审查。
Patch Review 不自动删除文件；它可以拒绝完成并要求模型清理或解释改动。
_避免使用_: cleanup 默认为删除行为

**Completion Contract（完成契约）**:
把任务要求、验证证据和补丁审查转换为完成决定的规则。普通任务可以允许未验证完成；
严格任务要求在最后一次成功文件修改之后获得相关验证证据。
_避免使用_: model final text 作为完成契约

**Completion State（完成状态）**:
完成契约产生的领域状态：`verified_complete` 表示要求的验证和审查通过，
`unverified_complete` 表示诚实结束但没有足够验证，`rejected_continue` 表示回到同一
Agent Loop，`blocked` 表示拒绝或重复失败预算耗尽。
_避免使用_: success 单独表达所有完成语义
