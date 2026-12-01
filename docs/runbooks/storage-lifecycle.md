# 存储配置与逐项整理

类型：操作手册。适用范围：主WT、正式观衡及已批准的开发研究整理；旧Preview保持独立原配置。合同见[SPC](../specs/storage-path-configuration.md)，清理范围见[目录整理方案](../migration/data-storage-consolidation-plan.md)。

## 配置和原接口

受控环境的 `storage-layout.json`由 `--storage-config` 或 `GUANHENG_STORAGE_CONFIG`选择。[字段示例](../../config/storage-layout.example.json)使用虚构位置；实际配置和精确路径保存在环境审计记录。

[共享解析器](../../integrations/guanheng_market_client/storage_layout.py)验证完整字段、路径类型、正式与工作分区分离、已采用角色存在及组件例外。它只创建调用者明确请求的新工作目录；正式库缺失时停止，原位置和内容保持。

[操作员工具](../../scripts/storage.py)通过已采用环境的原解释器调用原控制器，不覆盖旧Python发行、安装证明或冻结配置。独立工具安装保留源码相对结构及SHA。

```powershell
python -B scripts/storage.py --storage-config '<实际配置绝对路径>' inspect
python -B scripts/storage.py --storage-config '<实际配置绝对路径>' check --target wt
python -B scripts/storage.py --storage-config '<实际配置绝对路径>' check --target web
python -B scripts/storage.py --storage-config '<实际配置绝对路径>' check --target observation
python -B scripts/storage.py --storage-config '<实际配置绝对路径>' path --area tests --task '<任务ID>' --create
```

WT核查复用ServiceController的CURRENT/generation优先规则及runtime SHA；整组通过后才调用第一个start。Web核原profile及reading环境SHA，观察调度核原PREPARED/live。路径核对与原业务健康分别验收。

## 控制与回测

`run --target wt|web|observation --action start|stop|status`委托原入口，保持其顺序、实例、控制代和错误收口。WT可传原 `--group-config`，登录四角色组保持四角色。新配置只在start前做实际存储存在性和接线准入。

配置损坏时沿原恢复入口正常stop，或显式使用 `run --target <原目标> --action stop --entrypoint <原DEPLOYMENT绝对路径>`；该动作无需新存储配置。`--entrypoint`不能用于start。

普通研究使用 `backtest --python <原受管解释器> --topic <主题> --experiment <实验ID> -- <原WT参数>`，按工作分区向原CLI注入 `--work-root`。用户指定正式报告时显式使用 `--formal`和原 `--archive-label`，位置取formal_reports_root；资格仍由原WT父完成证明授予。重复传work-root直接拒绝。研究默认用WT官方查看器。

现有研究脚本可通过 `research --python <原解释器> --script <研究入口> --topic <主题> --experiment <实验ID> -- <其它参数>` 运行；工具从配置生成输出目录，原脚本负责创建新实验。原脚本参数名为root时显式传 `--output-option=--root`。额外输出路径覆盖会被拒绝。

人工池旧研究的当前入口读取同一配置与冻结输入索引，以原路径和SHA查找批准现址/快照；原inputs、源快照及报告保持原字节。只登记目录别名不能替代文件SHA验证。缺失的历史源码版本明确失败，当前源码不能替代旧版本。所需原runtime包和解释器仍按环境依赖登记使用；副本venv不自动取得运行资格。

股票历史准备从`market.stock_catalog`读取正式来源索引，从`market.history_reader`读取既有合格原生库。索引引用的store、DSB、sidecar及`qmt-import.json`作为同一正式来源链保持原址和原摘要；归档研究输出不会退役它们。恢复误分类文件时，只恢复原快照确认的缺失成员，已有原址文件逐一比对且保持不覆盖；验证全索引引用及代表股票原生读取后，才处理迁移副本。

查看器启动使用 `pythonw -X utf8 -B <安装>/scripts/storage_viewer.py --storage-config <配置> --log-file <原日志>`。原程序继续拥有工作区状态。路径重绑定须先核报告SHA，保存登记before/after候选，确认原进程身份并停到离线状态，再CAS更新路径；保留原ID，禁止删除后重注册。原入口无正常关闭通道时明确记录受控停止，维护范围只包含该查看器。维护中断沿本批明确的 `--recover-original` 入口保留最新有效登记、恢复原解释器与程序并核HTTP就绪。

## 固定清单执行

[执行器](../../scripts/data_lifecycle.py)接受批准清单SHA、刷新后的逐项引用预检、原根快照和工作根内收据目录。prepare仅生成压缩整树快照及动作记录；apply显式指定该记录，原件操作逐项留收据，不按年龄推断新删项。

每项绑定清单SHA、配置SHA、源文件ID/修改时刻、完整相对成员与元数据摘要、压缩快照SHA、固定动作和目标。迁移成员另有逐文件SHA，副本证明从该快照重算。prepare核原计数/大小（已测项）、创建/修改时间、当前引用准入、进程使用、重解析点和保护例外；apply再次核对。新增内容、身份或引用变化停止该项。

冻结记录已知含链接的整树在扫描及散列前拒绝，由专门迁移处理；已明确排除保护链接的混合目录继续处理其余普通成员。同卷无例外目录按原子移动保持字节及硬链接。跨盘或混合目录完整复制并核逐文件SHA后才退出源；保护子项原位保留，父目录骨架保留。链接和需要专门raw裁剪的动作由专门流程处理，普通执行器拒绝整根操作。空间不足、复制失败、占用及漂移保留原件和未完成收据，不扩大删除范围。

收据state为prepared、in_progress、completed或incomplete；copied_files与removed_files区分复制和源退出。logical_bytes是逻辑字节，实际空间按卷实测。已由原每日维护移除的对象沿原收据登记，不计本轮迁移或证据保存成功。

中断后使用同组参数的 `--resume-plan <原动作记录>`续核，单位OS锁防止同时执行。复制只写由目标和unit身份确定的私有copying候选，完整成员/SHA通过后原子发布。收据不能改写源、目标、操作模式、快照或候选路径，副本字节必须与原快照一致。删除只续处理原快照仍存在且身份相符的文件；新文件和新消费者均停止该项。保护例外以外仍有文件时，结果保持incomplete。

准备阶段中断单独处理：有效动作记录已生成且执行收据尚未生成时，正常apply该记录；仅有快照半成品，或动作记录写入中断且尚无执行收据时，重新prepare前先核原批次及同收据目录的所有迁移进程已经退出、单位锁可独占、原清单/配置/准入摘要一致、源身份仍匹配，且本unit没有copying候选或已发布目标。把该unit的快照、未完成动作记录及临时收据连同原路径、文件SHA和本次核查结果，保存到显式选择的工作证据目录中的独立诊断子目录，再从原收据位置移开这些准备半成品；原件保持原位。之后沿同一来源和参数重新prepare，重新取得完整成员与SHA证明；旧半成品不能作为已完成证明。已有执行收据、目标、候选、活跃进程或身份变化时，保留现场，沿对应执行阶段恢复，不能套用准备阶段重建步骤。

一次未中断的copy在发布前核完整staging，在退出源前核完整已发布目标；同一调用内刚取得的staging证明用于紧接着的原子改名，省去中间重复读取。中断恢复不沿用内存证明：publishing阶段重新核staging，source_exit阶段重新核目标；原快照证明、逐文件SHA、复制后全源SHA及退出前全源SHA继续执行。

跨盘copy的初始检查核完整成员、文件ID、大小与修改时刻，避免在复制前重复读取整份源内容。原快照字节证明、逐文件复制SHA、复制后全源SHA、目标证明和退出前全源SHA保持；内容变化即使大小和时间相同，也会在私有copying阶段被拒绝，原件保持且目标不发布。同卷rename仍在移动前核完整SHA，delete沿原规则。

## 验证与持续维护

隔离入口：`python -B -m unittest discover -s tests/integration/storage_layout -v`。覆盖双配置落点、正式根缺失、冲突、联接越界、源变更、保护例外及复制失败。正式恢复沿[系统恢复](../migration/data-storage-consolidation-plan.md#系统恢复与回退)，原账本、Journal、请求身份及最新水位保持。

每日维护读取同一配置及owner退役证明。当前环境原Codex自动化已不存在，沿现有Windows每日04:00任务执行两项：配置化旧构建清理及工作区退役清理。活动、唯一、正式、采用安装及恢复依赖继续保护；不重建已删除的应用自动化。

```powershell
python -B <安装>/scripts/storage_retention.py --storage-config '<配置>' retire --path '<已收尾任务>' --owner '<负责人/任务ID>' --reason '<可丢弃依据>' --delete-after '<含时区ISO时间>'
python -B <安装>/scripts/storage_retention.py --storage-config '<配置>' sweep
python -B <安装>/scripts/storage_retention.py --storage-config '<配置>' sweep --apply
```

新任务以配置的分区为边界，退役记录保存在配置的retention目录。现有研究共享输入、已注册查看器工作区及维护记录本身均不能通过普通任务退役删除。旧构建维护经完整配置校验取得根与报告路径，扫描及删除前绑定同一配置SHA；配置改变时停止。

两项日常清理统一从`storage_retention.py --storage-config <配置> references`读取带配置SHA的保护路径，包含冻结输入候选、命名输入、实际研究导入/数据目录、查看器及全部登记工作区。引用读取失败或配置在读取期间变化时停止；旧构建清理不再单独解释一份查看器保护规则。

跨盘副本采用Windows原生排他复制，已有目标保留；源文件退出前继续核全部成员与SHA。已完成且独立的候选可以按大小、修改时间和SHA复用，复用过程不写其inode或属性。外部硬链接候选退出名称后重新创建。长路径在文件系统边界使用扩展路径，不改系统开关。原生行为依据：[CopyFileW](https://learn.microsoft.com/en-us/windows/win32/api/winbase/nf-winbase-copyfilew)、[文件名退役](https://learn.microsoft.com/en-us/windows-hardware/drivers/ddi/ntddk/ns-ntddk-_file_disposition_information_ex)。
