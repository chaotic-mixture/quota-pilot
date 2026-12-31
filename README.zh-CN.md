# QuotaPilot：本地额度调度器

**0.1 是影子模式：只给出下一步决策，不运行模型，不替你暂停或恢复桌面任务。**
它不能锁定已有积分。已有的 Persistent 仍可能自行运行。

## 一分钟试用

在项目目录运行，Python 3.11 以上，无第三方依赖：

    python pilot.py demo
    python -m unittest -v

例子里有 12% 余额、5% 红线、2% 缓冲。最高优先级的任务估计要 8%，
暂时放不下，可以先做已批准的 3% 小任务。把 backfill 设为 false 则等待。
模拟余额刷新为 100% 但后端尚未确认时仍然等待。对比四种红线时，
各策略独立扣账，不能拿真实历史余额直接推断“节省了多少积分”。

## 本地精修顺序

1. 先在已登录的 Windows 机器核对只读接口。PowerShell 7 或 cmd 下运行
   python pilot.py inspect > snapshot.local.json。输出有项目和会话代号、状态、
   窗口及账号代号，不含原始对话。代号仍可关联，请勿上传。
2. 复制 demo.json 为 queue.local.json。改 config.account、windows 和 jobs。
   每项拆成有验收终点的小段，id 不重复，thread 用会话代号。priority 越高越优先；
   effort 可覆盖默认强度。只有 approved 为 true 才可入队；手动导入 Tab 建议
   还要 tab_approved 为 true。人工停止用 manual_stop。
3. 按英文说明执行 plan。核对 PROPOSE（候选）、WAIT（余量不足）、HOLD（证据不足）、
   IDLE（无可做任务）。reserve 只写本地影子预留；重复启动返回 RECONCILE，
   不能盲目重试。核实后用 settle 关闭预留，再取新快照。每个账号独立用一个数据库。
4. 先验证锁屏、重启、其他客户端并发、版本不支持等情况，再开发真实派发。
   预测只影响检查节奏。没读到明确的 ordinaryUsageAllowed=true，不能凭百分比开工。
   预算按各窗口百分点单独算。不要把买来的积分计入预算。

当前没有常驻服务、真实派发、自动读取 Tab 或控制 Persistent。适配器只用模拟服务测试过。
原始配置、快照和数据库不要提交。具体字段、接口依据及限制见 README.md。

## 按项目观察

watch.py 是前台观察器，不是后台服务。按英文说明把 projects 数组放入 config，
逐项填入 inspect 提供的项目和会话代号；删除单项优先级或强度即继承项目默认值。
用 python watch.py queue.local.json --once 观察一次，去掉 --once 每五分钟检查。
只输出变化，不接管任务。没有启用项目的演示配置会返回 IDLE。
