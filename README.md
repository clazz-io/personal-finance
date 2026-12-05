# personal-finance · 本地个人财务驾驶舱

个人财务账本与投资仓库独立运行。先把一家人的银行、钱包、信用卡对平并结清月份，再按相同日期添加券商余额快照。仓库中的输入均为虚构的 2026 年 4 至 8 月样本，仅用于验证软件行为。

微信、支付宝和人民币信用卡导入的字段、绑卡去重口径与 8 月练习见[原生账单导入](docs/原生账单导入.md)。

正式家庭账本的初始化、来源信任、备份和降级条件见[真实账单试运行手册](docs/真实账单试运行.md)。

## 第一次使用

需要 Python 3.11 或更高版本，本次验收使用 3.13。进入有本 README 的项目目录，建立项目内虚拟环境。源码安装需要下载依赖，随后的演示不访问外网。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[web,dev]'
source .venv/bin/activate
RUN_ROOT=$(mktemp -d)
wealth demo --quarter --out "$RUN_ROOT/quarter"
WDB="$RUN_ROOT/quarter/wealth.sqlite3"
wealth web --db "$WDB" --workbench
```

本机首页为 <http://127.0.0.1:8790>。启动终端给出仅当前进程有效的本地口令文件位置，用户在本机读取并填入登录页。不要把口令粘贴到聊天或日志。Ctrl+C 停止服务。若端口已使用，改用 `--port 8791`。仅支持回环监听；Web 展示和情景试算都使用只读连接。首次首页以最近一期账单的截止日展示，并标出月结状态。

### 打开首页后的五分钟

1. 首页以最近的账单或入账日为截止日。6 月净支出为 4,200 元，较 5 月增加 700 元。点击医疗或食品可查到来源行与分录；展开三个月的分类表，可以看到食品支出依次为 350、450、750 元。
2. 在“结余去了哪里”核对 3,800 元家庭结余和 2,700 元现金净增加额，点击卡款或银证划拨可查回凭证。打开资产负债页可核对 24,250 元净资产和本月 3,700 元增量。改选 4 月 7 日时，收入和支出只汇总到当天。
3. 点击下一笔付款的依据，查看 7 月 5 日应预留的 950 元卡款和最近账单。财务安全页自动使用 4–6 月必要开支均值 3,716.67 元。停薪且无其他收入时，18,050 元可用储备覆盖 4.86 个月。按计划于 7 月还卡，11 月月末首次出现缺口。输入单位为元，可并列试算额外开支、保留收入、受冲击证券市值和跌幅。

### 用浏览器独立结清下一个月

首页点 **办理下月账务**，进入预留的 7 月合成练习。可直接载入样例，也可在本机选择 CSV 或粘贴文本。依次载入银行和信用卡，逐次点击预览、确认导入；钱包无新流水。根据合成门诊收据将待审的 180 元确认为医疗费用并记录依据。核对付款凭证，确认 950 元卡款已付。载入独立对账单、核对并保存，最后结清 7 月。练习预期收入 8,000 元、支出 2,680 元、结余 5,320 元。7 月未提供券商快照，综合净值显示缺口。

工作台还支持单笔复核与重复凭证关联、费用重分类、预算调整、付款计划和划拨证据登记。所有写操作要求登录、同源请求及表单校验。预览在内存副本运行；确认时检查文件、账户、月份和复核结果，随后在事务内入账。未启用 `--workbench` 时保留只读模式。Web 单文件上限 700 KB，可选择微信、支付宝、人民币信用卡原生明细或通用 CSV。复核理由属于私有账本数据。

季度演示创建独立受限目录，4–6 月已结账、7 月留给用户操作。单月 `wealth demo --out NEW_DIR` 继续生成 4 月验收账，同时保留原有 CLI 兼容性。

## 用 CLI 亲自走一遍

以下命令从空库运行，与一键演示相互独立。夹具路径相对于项目根目录。

```bash
RUN_ROOT=$(mktemp -d)
WDB="$RUN_ROOT/april.sqlite3"
F=src/wealth/examples/synthetic/april
wealth init --db "$WDB"
wealth setup --db "$WDB" --from "$F/setup.json"
for a in bank wallet card; do
  wealth import preview --db "$WDB" --profile "$a" --file "$F/$a.csv"
  wealth import commit --db "$WDB" --profile "$a" --file "$F/$a.csv"
done
wealth review list --db "$WDB" --month 2026-04
wealth reconcile --db "$WDB" --statements "$F/statements.json"
wealth close --db "$WDB" --month 2026-04
wealth report month --db "$WDB" --month 2026-04
wealth report wealth --db "$WDB" --as-of 2026-04-30

wealth investment ingest --db "$WDB" --file "$F/broker-start.json"
wealth investment ingest --db "$WDB" --file "$F/broker-end.json"
wealth report wealth --db "$WDB" --as-of 2026-04-30
wealth report bridge --db "$WDB" --month 2026-04
wealth scenario run --db "$WDB" --as-of 2026-04-30 --monthly 345000 --extra 55000 --shock 20 --exposure 300000
wealth web --db "$WDB" --host 127.0.0.1 --port 8790
```

投资输入缺失时，财务月结照常进行。此时本地财务域小计 12,250 元，综合净资产留空。补充两份可信快照后，综合净资产 15,950 元，财富变动桥差额为零。上述演示仅接受合成来源。家庭账本通过本机公钥绑定上游签名快照，基线为 `clazz-io/investment-system@977a5cf`，未连接其数据库、账户、HTTP 服务或交易接口。

## 每周怎么导入与复核

通用模板 CSV 使用 UTF-8。必需表头为 `external_id,booked_on,amount,currency,description`，无稳定编号可留空。经济类型、经济事项引用号、对侧账户、类别、必要性和成员分别使用 `kind,ref,peer,category,essential,member`。金额是人民币元的十进制文本，借正贷负；信用卡刷卡填负、还款填正。未知类型进入待审。原生表格由独立适配器转换后进入同一复核流程。CLI 结构化金额参数和所有 JSON 金额为分。

- 预览在内存副本中运行。完全相同的文件重复提交返回原批次；同一来源号内容变化或无编号相似交易会提示复核。对照行号、账户与理由后用 `wealth review resolve --id ID --decision post|duplicate|reject --reason 理由 --changes FILE --db DB`。duplicate 的 JSON 如 `{"target":12}`，指向已入账凭证；post 可覆盖经济类型、配对号或拆分。原始来源行保留。
- 同户互转、卡还款两侧共用唯一 ref、相反金额、互指 peer；期末在途需有对应日期和金额的确认。钱包绑定卡直付使用 `channel_payment`、原单 ref 和实际扣款账户 peer，主凭证须已记账，否则进入待审。贷款还款通过 `interest_minor` 区分利息，垫付及回款共享应收账户和 ref。
- 退款使用原消费的 ref，跨月按实际退款日记入原类。分摊可在复核 JSON 中填写 `splits`，每项含 `category,amount_minor,essential`，可选 `member`。已入账费用可用 `review reclassify` 对指定费用分录行作有依据的分类调整。分类命中、人工处理、预算调整与关账均留审计记录。
- 对账单正欠款适用于信用卡；逐户检查起止日、期初与期末。月报包括待审或缺口。已结月份只能显式 `wealth close reopen --db DB --month YYYY-MM --reason 理由` 后更正；会同步重开受影响的后续已结月份。修订后重新对账并依次关账。`report month --version 1` 可读旧版。
- 非流动资产使用 `valuation add` 写入带依据、估值日和有效期的估值，替代该账户账面价值。预算使用 `budget set`；`obligation add` 录入一次性预留、持续付款或已计入生活费的义务。情景代表用户给定的现金消耗假设。金额超出当前单币种协议、来源缺失或无法核实的条目应复核。
- 只读导出 `wealth export month --db DB --month YYYY-MM --to NEW.csv` 按类输出预算与支出；JSON 查询用 `--json`。备份和导出都指定新路径。请将运行目录置于受限本地磁盘，SQLite 和备份本身为明文。本机账务工作台可写入当前财务库，投资域保持只读；本版本未提供跨设备同步。

## 版本和恢复

```bash
wealth backup --db "$WDB" --to "$RUN_ROOT/backup.sqlite3"
wealth restore --db "$RUN_ROOT/backup.sqlite3" --to-new "$RUN_ROOT/restored.sqlite3"
wealth report month --db "$RUN_ROOT/restored.sqlite3" --month 2026-04 --version 1
wealth migrate --db "$WDB" --backup-to "$RUN_ROOT/pre-upgrade.sqlite3"
```

v1 为月结账本，v2 增加投资快照表，v3 增加付款计划的生效与结清日期。已有 v1/v2 库先用 SQLite backup API 备份，再事务迁移至 v3。不覆盖现有目的文件。恢复后检查完整性、外键与冻结月报。

## 验证与代码入口

```bash
.venv/bin/python -m unittest discover -s tests -v
```

`src/wealth/db.py` 管理存储与事务，`imports.py` 处理凭证、复核和分录，`reports.py` 处理家庭月报及结账，`wealth.py` 处理投资快照和综合财富，`web.py` 与 CLI 共用查询服务。测试通过公开 CLI、HTTP、数据库事务和固定合成账本验证结果。快照 v1 输入示例见 `src/wealth/examples/synthetic/april/broker-end.json`。仅净值模式将 mode 设为 nav_only 并保留三个拆分字段为 null。报告日没有同日合格快照时保留上次参考值与原因，综合净值留空。`--cutoff` 限制投资快照的可知及接收时间；家庭历史月报以冻结版本查询。

当前验收范围为单家庭、人民币、微信、支付宝、信用卡及两种储蓄流水列布局、通用 CSV、文件快照和本机复盘及浏览器账务工作台。线上投资接口、真实账单兼容性、跨币种和长期家庭运行尚未验证。

可选浏览器验收使用已安装 Playwright 的 Python 和本机 Chrome，运行 `python scripts/verify_browser.py --cli "$PWD/.venv/bin/wealth"`。脚本创建独立合成副本，实际选择文件、确认导入、复核、对账和结清 7 月，退出时关闭临时服务。
