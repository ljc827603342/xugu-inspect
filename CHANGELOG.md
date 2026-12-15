# 变更记录

本文件记录每个版本的变更。**每次发布都必须在此追加一节**，格式：

```
## 版本号 (YYYY-MM-DD)

### 新增 / 变更 / 修复
- 一句话说明改了什么、为什么
```

版本号规则：MAJOR（不兼容：删检查项、改参数、改报告结构）· MINOR（新增功能）· PATCH（修 bug）。

---

## 2.18.8 (2026-12-10)

### 修复（远端节点被误判「无法核验的文件元数据」）

现场报告 3.17：

```
节点 203.0.113.151、203.0.113.152 存在无法读取的目录或无法核验的文件元数据；
节点 203.0.113.150 未找到最近 3 天内的备份文件。
```

三台机器的备份目录其实都读得到（`find -printf`、`ls --time-style` 都正常），
真正的差异在**第二个备份子目录 `XHOME/BACKUP`**：

```python
BACKUP_SUBDIRS = ("BACKUP", "XHOME/BACKUP")
```

| 分支 | 目录不存在时的处理 |
|---|---|
| 本机 | `if not folder.is_dir(): continue` —— 直接跳过 |
| 远端 | 直接 `remote_files()`，`ls .../*` 通配符展不开、退出码 2 → `None` → `uncertain` |

所以 **150（本机）正常，151/152（远端）被判「无法核验」**——尽管它们
`Server/BACKUP` 里的文件都已经读到了。

**改法**：`_remote_files_via_ls()` 在 `ls` 失败时先确认目录是否存在：

```python
if text is None:
    if not _remote_dir_exists(host, directory, timeout):
        return []          # 目录不存在 = 没有文件
    return None            # 目录存在却读不到 = 真失败
```

`_remote_dir_exists()` 用 `test -d` 判断。这样：

- `XHOME/BACKUP` 不存在 → `[]` → 3.17 正常报「未找到近期备份」
- 目录存在但无权限 → 仍返回 `None` → 3.13 的 `.trc` 检查照旧走 `remote_count` 兜底

### 测试

- 新增 `RemoteFilesEmptyDirTest` 3 项：目录不存在返回 `[]`、
  存在但读不到返回 `None`、空目录返回 `[]`
- 全量 **544 项**通过

---

## 2.18.7 (2026-12-10)

### 修复
- 3.8/3.10 等检查不再把空响应、仅回显或只有非零行数而无数据的响应当作成功零行。连接预检要求 `select 1` 返回标量 1，预检异常保留原始原因。
- 3.17 本机与远端按同一非空候选、文件名和时间标准筛选；多实例无法定位时不猜测。任一节点命中即可，但不声称已验证恢复。
- 主机阈值从当前配置读取；可用内存为零仍计算使用率；磁盘只取本机数据库安装目录所在文件系统，无法采集则标注人工确认。
- 明细 CSV 按批次与子项编号创建，不覆写；Word/HTML 使用实际附件名。报告列明纳入范围，局部与无结果报告不作整库健康结论。
- 丢包重发基线按主机、端口、SYSTEM 库隔离，校验实例和数值后才比较，文件原子替换。旧基线保留但不作迁移，升级首轮会重新建立。
- 调试诊断不再回显原始输入输出；Linux 命令行入口收紧新文件权限。覆盖 SQL 混有无效值时拒绝加载，未知编号逐项提示。

### 文档与验证
- 更新 README、SQL 清单与原始报告模板；3.17 在报告说明中列出实际备份路径，并区分候选文件与恢复验证。SQL 为 62 条常规查询 + 7 条日志查询，未更换内置客户端。
- 修正 README 中与默认配置相反的口令传递示例；删除未经本版实测的采集耗时估计。
- 已从原始模板重建 `assets/report_skeleton.docx`。构建时按模板的真实目录样式清除旧条目，仅保留仍被引用的图片；运行时按本次检查范围生成目录并保留附录。新增全量、单项、嵌套目录域及图片引用回归。
- 离线自测与解包验收分开：源码自测不再单独宣称“可以发布”。Linux 伪终端测试使用本地模拟程序，不启动真实数据库客户端。
- 本版离线验证不涵盖现场 TLS、SSH 客户端和恢复演练。远端路径引用加固不计入本版修复：节点、安装路径、PATH 和客户端均须由受信任管理员控制；不要在非受控环境中使用远端探测。

## 2.18.6 (2026-12-01)

### 修复（sql_override.json 格式错时静默跳过）

现场按 README 改 `sql_override.json` 加了 `3.16.1`、`3.13.1`，但启动后
没看到「已加载 2 条自定义 SQL」的提示，也不知道覆盖到底生效没有。

根因：`sqloverride.load()` 解析失败时**直接返回空字典**：

```python
try:
    raw = json.loads(path.read_text(encoding="utf-8"))
except (OSError, ValueError):
    return {}          # 文件写错了？读不到？一律当成「没有覆盖」
```

于是文件写成了 `3.4.4: 'select ...'` 这种非 JSON 形式时，程序当它不存在，
静默跑完默认 SQL。

**改法**：解析失败抛 `ValueError`，`cli` 捕获后报错退出（返回码 2）：

```
错误：sql_override.json 不是合法的 JSON（第 1 行：Extra data）。
       正确格式：{"3.13.1": "select ...", "3.16.1": "select ..."}
       可先执行 --dump-sql 导出模板，在模板上改。
```

同时补了两个提示：

| 情况 | 现在的行为 |
|---|---|
| 文件不存在（未指定 `--sql-file`） | 正常跑，用内置 SQL |
| 文件不存在（显式 `--sql-file`） | 报错退出（原有行为） |
| 不是 JSON / 顶层不是对象 | **报错退出**（新增） |
| 是 JSON 但值不是 SQL 字符串 | **报错退出**（新增） |
| 文件有效但编号全都没匹配上 | **提示未匹配的编号**（新增） |
| 正常生效 | 打印「已加载 N 条（完整路径）：编号…」 |

打印完整路径而不是文件名——现场经常放错目录，只给文件名看不出读的是哪份。

### 测试

- 新增 2 项：非 JSON 报错、顶层非对象报错
- 更新 3 项原有的「静默返回空」断言
- 全量 **521 项**通过

---

## 2.18.5 (2026-12-01)

### 变更（3.4.1 / 3.4.2 强制转置）

现场截图：3.4.1 的 11 列表头被挤成两行（`CURR_TI` / `D`），3.4.2 的 20 列更严重——
列名直接竖排成单字（`N` `O` `D` `E` `I` `D`）。

自动转置规则是「列 ≥ 7、行 ≤ 4」，这两张表行数到 10，一直不触发。
现在给 `Part` 加 `transpose` 标志，显式指定时不受行数限制：

```python
Part("内存占用较高的线程", MEM_THREAD_SQL, transpose=True),
Part("内存占用较高的连接", MEM_SESSION_SQL, transpose=True),
```

转置后 3.4.1 是 11 列（属性 + 10 个线程），首列 0.73 英寸放字段名、
其余 0.49 英寸放数值——表头是节点号（`1`/`2`），不再竖排。

### 变更（3.9 碎片率排序）

按「碎片率 desc、表存储 desc」排序，优先处理碎片率高且占空间大的表：

```sql
order by to_number(case when sum(row_num)+sum(del_num) > 0
                        then sum(del_num)*100.0/(sum(row_num)+sum(del_num))
                        else 0 end) desc,
         count(distinct gsto.gsto_no) desc;
```

去掉了原来的 `db_name` 前缀——现在跨库按碎片率统一排序。

### 测试

- 新增 2 项：强制转置覆盖行数限制、1-2 列不强行转置
- 全量 **519 项**通过

---

## 2.18.4 (2026-12-01)

### 修复（HTML 报告丢失子项单位）

现场对比同一份报告的 docx 与 HTML：docx 里慢SQL时间显示「3000 毫秒」，
HTML 里只有「3000」——因为 **HTML 的渲染循环一律把子项当表格处理**，
完全没看 `part.render`。

```python
# 之前
parts.append(_table_html(part.table))     # kv / code 也当表格

# 现在
parts.append(_part_html(part))            # 按 render 分发
```

`_part_html()` 与 docx 的 `_render_part()` 对齐：`code` 输出 `<pre>`、
`kv` 输出「值 + 单位」、其余走表格。2 / 3 / 4 三个章节的循环都改了。

### 说明（3.4.1 为什么不转置）

3.4.1 是 11 列 × 10 行，**行数超过转置阈值（≤4）**，所以仍按原样横向排列。
强行转置会得到 12 列 × 11 行，表头是 10 个线程各自的 NODEID
（如 `1,1,1,2,2,3…`）——同一节点的多个线程无法区分，比不转置更难读。

3.4.2 只有 1 行，转置后表头就是节点号，符合预期。

### 测试

- 全量 **517 项**通过

---

## 2.18.3 (2026-12-01)

### 变更（3.4.1 / 3.4.2 把 NODEID 提到第一列）

这两张表都是「列多行少」（11 列 × 最多 10 行），会触发转置。转置后的表头
取的是原表第一列，NODEID 放第一列后：

```
属性              | 1        | 2        | 3
NODEID            | 1        | 2        | 3
MEM_SIZE(MB)      | 812.50   | 640.25   | 512.00
```

表头直接就是节点号，比原来的 `MEM_SIZE(MB) | 812.50 | 640.25` 可读性好得多。

### 变更（慢SQL时间带单位）

`show slow_sql_time;` 返回的是裸数字（如 3000），报告里看不出单位。
改用 kv 渲染并标注单位：

```
项目              | 结果
慢SQL日志检查      | 3000 毫秒
```

### 同步

- `SQL清单.md`：3.4.1 / 3.4.2 的列顺序
- 全量 **517 项**通过

---

## 2.18.2 (2026-12-01)

### 修复（存储合计 0.00 GB 的真正原因）

2.18.1 把问题归因于「虚谷的 `round()` 返回 0」，**这个结论是错的**——
现场报告里表格数值是好的（SYSTEM 0.62、AI_RPA 2.27、CJMALL_NEW 5.17），
只有结论里的合计是 0.00。

真正的原因在 `checks._sum_column()`：

```python
def _sum_column(table: TableData, idx: int = 1):   # 固定取第 2 列
    return sum(_num(_cell(row, idx)) or 0.0 for row in table.rows)
```

2.18.0 给 2.3 加了「库ID」列，列顺序从 `[库名, 存储(GB)]` 变成
`[库ID, 库名, 存储(GB)]`——**索引 1 从「存储(GB)」变成了「库名」**，
`_num("SYSTEM")` 返回 `None`，求和自然是 0。

**改法**：按列名取列，不再依赖位置。

```python
def _sum_column(table, name="存储(GB)"):
    idx = _column_index(table, name)
    if idx is None:
        return 0.0
    return sum(_num(_cell(row, idx)) or 0.0 for row in table.rows)
```

**SQL 层的 `round()` 全部恢复**——它没有问题，去掉它是我上一版的误判。

用现场报告的真实数据回归验证：

```
整库存储合计约 8.08 GB；其中堆表 2.46 GB、堆表索引 4.07 GB、
分区表 0.33 GB、分区表索引 0.61 GB。
```

### 检查（今天所有改动的列依赖）

把今天改过的每一项按「判定函数怎么取列」重过了一遍：

| 改动 | 取值方式 | 结果 |
|---|---|---|
| 2.2 加库ID | `_column_index` 按列名 | ✓ |
| 2.3 加库ID | `_sum_column` 固定索引 | **✗ 已修** |
| 3.1.3 改别名 | `_column_index` 按列名（含中文） | ✓ |
| 3.3 加参数 | `zip(PARAM_ORDER, tables)` 按顺序 | ✓ |
| 3.4.1 显式列 | `_column_index("MEM_SIZE(MB)")` | ✓ |
| 3.4.3 监控值 | `_column_index("监控值")` 能匹配 `监控值(MB)` | ✓ |
| 3.4.4 中文别名 | 已同步改 `_column_index` 关键词 | ✓ |
| 3.9 两位小数 | 按行数统计，不依赖列 | ✓ |

全项目再扫了一遍 `_cell(row, N)` / `row[N]` 形式的固定索引，
除转置时取首列作表头（有意为之）外没有其他。

### 测试

- 新增 `StorageSumTest` 4 项：带库ID 求和、旧 2 列求和、缺列返回 0、
  `evaluate_storage` 结论值
- 全量 **517 项**通过

---

## 2.18.1 (2026-12-01)

> **结论有误**：该版把存储 0.00 归因于虚谷的 `round()`，实际根因是 `_sum_column()` 取错列，见 2.18.2。round 已恢复。

### 修复（存储显示 0.00 GB）

2.18.0 把存储换算改成 `round(count(1)*8/1024.0, 2)`，现场跑出来整库存储是 **0.00 GB**，
堆表、索引、分区表全为 0——虚谷的 `round()` 对这个表达式返回 0。

**改为不在 SQL 里取整**：恢复 `count(1)*8/1024.0`，两位小数放到渲染层统一处理。

```python
_PLAIN_NUM = re.compile(r"^-?\d+\.\d+$")

def _fmt_number(value):
    # 只处理「1234.5678」这种纯浮点；整数、IP、时间戳、百分比原样返回
```

docx 与 HTML 共用这个函数。好处是精度不再依赖数据库函数，
坏处是 CSV 导出保留原始精度（对数据分析反而更好）。

**影响范围**：2.3 存储、3.9 碎片率与表存储、3.1.3 的四个 MB 列、3.4.1 的
`MEM_SIZE(MB)`、3.4.3 的监控值，全部去掉 SQL 层 `round`。
监控值列名由「监控值」（内容 `512MB`）改为「监控值(MB)」（内容纯数字）。

### 修复（3.13.3 被误判成认证失败）

现场：跟踪日志的 SQL 手工执行秒回，报告却写「执行未成功，客户端返回：口令或认证失败」。

根因在 `_AUTH_FAILED_HINTS` 里有 **`illegal login`**，而这条 SQL 查的正是
`trace_str like '%Illegal login%'`——**查询结果里必然出现这个词**，
于是成功的查询被当成认证失败。

**改法**：`_auth_failed()` 和 `_connect_failed()` 先看输出里有没有结果表格
（`+---+` 边框或 `(N rows)`），有就说明语句执行成功，不再往下判。

```python
def _has_result_table(text):
    return bool(_TABLE_BORDER.search(text) or _ROWS_MARK.search(text))
```

### 修复（3.13 的「未执行」仍是 0）

2.18.0 改的是 `_judge()`，但**日志分支走的是 `_build_logs()`，根本不经过 `_judge`**，
所以 3.13 的部分失败依然不计数。

现在 `_build_logs` 自己检查 `part.error`：任一子项失败即判 `skip`，
分析里保留其余子项的结论。

### 变更（3.3 描述）

「按容量规划经验给出建议值，重点校验 max_hash_mem 与 system_sga_mem 的大小关系」
改为「主要检查参数当前值是否在合理的范围内」。

### 测试

- 新增 `TraceLogFalsePositiveTest`：结果含 `Illegal login` 不判认证失败；
  真实连接失败仍能识别
- 新增 `LogPartialFailureTest`：跟踪日志失败时 3.13 判未执行
- 全量 **513 项**通过

---

## 2.18.0 (2026-12-01)

### 新增（3.3 增加三个参数）

按官方文档补充 `enable_node_degrade`、`reg_command`、`def_compatible_mode`：

| 参数 | 默认 | 说明 |
|---|---|---|
| `enable_node_degrade` | true（V12 起） | 管理节点故障时降级为只读，避免脑裂导致数据不一致；关闭则存在脑裂风险 |
| `reg_command` | false | 是否把 SQL 记入 COMMAND 日志（超 16KB 截断），便于审计 |
| `def_compatible_mode` | NONE（V12.2 起） | 异构库兼容模式，仅对新建连接生效 |

**低版本自动跳过**：`enable_node_degrade`（V12.0）、`def_compatible_mode`（V12.2）
在 11.0 上不存在，`show` 会报错。现在按 `db_version` 判断——低于引入版本时
不计入「未获取到」，结论里注明「当前版本不含：xxx」，报告里也不会出现「执行未成功」。

### 新增（宽表转置）

列 ≥ 7、行 ≤ 4、且列 > 行 + 3 时自动转置：

```
3.1 现场：16 列 × 3 行 → 每列 0.36 英寸，时间戳折成 4 行
转置后：  4 列 × 16 行 → 每列 1.57 英寸，一行放得下
```

表格上方会加一句「为便于阅读，上表已转置」。长文本列不做截断，正常换行。
**docx 与 HTML 同步**，避免同一份报告两种排版。

### 新增（单行表转文字）

1 列 1 行的表不再画表格，渲染成 `列名：值` 一行文字。

### 变更（SQL 增强）

| 检查项 | 变更 |
|---|---|
| 2.2 数据库对象统计 | 增加「库ID」列；排序改为 `db_id 升序, 对象数量 降序, 对象类型` |
| 2.3 数据库存储统计 | 8 条 SQL 全部增加「库ID」列；按 `db_id` 排序 |
| 3.1.3 集群运行状态 | 按 `sys_run_info` 文档加中文别名；`*_BYTES` 四列换算为 MB |
| 3.4.1 内存占用较高的线程 | 去掉 `select *`，改为显式列（V11 兼容）；`MEM_SIZE` 只保留 MB 列 |
| 3.4.3 各类内存监控项 | 排序改为 `targ_value desc, nodeid`；监控值两位小数 |
| 3.4.4 内存状态指标 | 改为显式列 + 文档别名；按 `peak_sga_mem` 排序；V11 自动退回不含 SWAP 的版本 |
| 3.9 表碎片率 | 碎片率、表存储均保留两位小数 |

**所有计算值统一两位小数**：存储 GB、内存 MB、碎片率、SGA 峰值百分比等，
SQL 层用 `round(x, 2)`，Python 文案用 `:,.2f`。

### 变更（报告）

「执行结果：」改为「执行结果（N 行）：」，读者不用数表格就知道查回多少条。
执行失败时仍显示「执行结果：」（那是未执行，不是 0 行）。

### 修复（部分子项失败未计入「未执行」）

现场：3.13.3 跟踪日志因连接失败未执行，报告里写着「执行未成功，请人工确认」，
但等级说明表的「未执行」是 0——自相矛盾。

根因：`_judge()` 只在**全部**子项失败时才判 `skip`，部分失败就照常判定。

现在只要有一个子项失败，状态即判「未执行」，分析里保留已完成子项的结论：

```
部分子项未执行（跟踪日志检查）：客户端返回：口令或认证失败。
其余子项结论：错误日志未命中 19002……
```

`PartResult` 新增 `failed` 字段记录原始失败（`optional` 子项会清空 `error`
但仍算没执行），「一条都没成功就中止」的判断改用它，避免被 optional 影响。

### 移除

删除两处「集群脑裂时可将主 Master 节点的 cluster_fault_level 置 0 后，
再尝试加入其他节点」——防止客户照做导致集群状态被改坏，改为「联系技术支持」。

### 文档与测试

- `SQL清单.md`：同步 12 条 SQL 变更，补充 3.4.4 的 V11 兼容语句
- `README.md`：SQL 总数 66 → 69、参数 17 → 20、测试项数更新
- 新增测试：宽表转置 3 项、部分失败判 skip、参数版本排除
- 全量 **510 项**通过

---

## 2.17.3 (2026-11-30)

### 修复（HTML 报告宽表格撑破页面）

现场：3.1 集群节点表 15 列，HTML 报告里表格右侧直接溢出白色卡片，
后面的列被裁掉看不到。

原因是三件事叠加：

```css
table { width: 100%; }          /* 内容超宽时被撑开，没有上限 */
th    { white-space: nowrap; }  /* 表头不换行，最小宽度很大 */
td    { word-break: break-all; }/* 内容被强行在任意字符处断开 */
```

`table` 撑开后没有容器接住，直接突破 `.wrap` 的 1180px；`break-all` 还把
IP 切成「203.0.113.150 / 14320」两行。

**改法**：

1. 每张表套 `<div class="table-scroll">`，`overflow-x: auto`——表格该多宽
   就多宽，溢出交给容器横向滚动，不再撑破页面
2. `td` 的 `break-all` 换成 `overflow-wrap: break-word`
3. `@media print` 里 `.table-scroll` 改为 `overflow: visible`——打印时滚动容器
   会把超出部分直接裁掉，宁可溢出也不能丢数据；同时表格字号降到 11px

**为什么用 `break-word` 而不是 `anywhere`**：`anywhere` 的断点会参与最小宽度
计算，列被压窄后 IP 照样断行。`break-word` 只在确实放不下时才断，列宽按最长
单词撑开，IP、版本号、时间戳这类值能保持完整。这一点用无头浏览器截图验证过。

### 覆盖范围

`_table_html()` 生成的所有明细表，加上两处手写表格（结论等级说明、分项检查
结论）都套了容器。测试断言 `<table>` 数量必须等于被包裹的数量——漏一张就
还会撑破页面。

### 测试

- 新增 `HtmlTableLayoutTest` 4 项：宽表包裹、CSS 横向滚动、禁止强制断行、
  未解析输出不套容器
- 全量 **507 项**通过

---

## 2.17.2 (2026-11-09)

### 新增（3.9 表碎片率附带「表存储(GB)」）

碎片率高的表未必值得优先处理——一张 100MB 的表碎片率 90%，重整收益远不如
一张 24GB 的表碎片率 60%。3.9 的查询里加一列存储大小，便于按收益排序。

只改了 `FRAGMENT_SQL` 的一行，`from` / `group by` / `having` / `order by` 未动：

```sql
count(distinct gsto.gsto_no)*8/1024.0 as "表存储(GB)",
```

**为什么用 `count(distinct ...)` 而不是 `count(1)`**：这条语句为取
`row_num`/`del_num` 多 join 了 `sys_all_stores`，若该 join 非严格 1:1，
`count(1)` 会把片数放大、存储虚高。`distinct` 保证每片只计一次。

（顺带说明：即使 `sys_all_stores` 确实放大，碎片率也不受影响——分子分母同乘
一个倍数，比值不变，所以这个隐患一直没暴露。）

换算 `×8/1024.0` 与 2.3 存储统计口径一致（每个 gstore = 8MB）。

### 同步

- `SQL清单.md`：同步语句，并补写 `distinct` 的理由
- `README.md`：3.9 描述加「表存储大小」
- `fixtures/demo_outputs.json`：样例输出补上新列，示例报告可见
- 报告表格列宽由 `_auto_widths` 自动分配，无需手工调整

### 未改

- `FRAGMENT_PLSQL`（兜底 PL/SQL 块）没有这一列：它用 `send_msg` 输出纯文本，
  没有表格结构。主语句失败时才会走它，概率低。

### 测试

- 新增 `test_fragmentation_reports_table_size`：断言含「表存储(GB)」、
  用 `count(distinct gsto.gsto_no)`、换算系数 `*8/1024.0`、且不含 `count(*)`
- 全量 **503 项**通过

---

## 2.17.1 (2026-11-06)

### 修复（3.9 碎片率仍判警告）

2.17.0 调整判定口径时漏了这一项：现场报告里「共 1 张表碎片率超过 50%」仍显示**警告**。

按约定，碎片率偏高属于**建议**——不影响可用性，只是需要择机 `rebuild heap`，
和「慢SQL 条数偏多」是同一类。

```python
# 之前
return STATUS_WARN, f"共 {count} 张表碎片率超过 {FRAGMENT_RATE_WARN:.0f}%，..."
# 现在
return STATUS_INFO, ...
```

### 复核（全部 16 个判定逐项对照）

改完后用 AST 把每个 `evaluate_*` 的状态分支提取出来逐条核对，其余 15 项与约定一致：

| 检查项 | 约定 | 代码 |
|---|---|---|
| 2.4 授权 <30 天 / 3.1 NODE_STATE≠2 / 3.4 内存>1GB / SGA≥90% / SWAP / 3.5 连接>900 / 长事务>600s / 3.6 等锁>10 / 3.7 丢包>1000 / 3.8 失效对象 / 3.12 临时表空间>10GB / 3.13 事件异常、非法登录 / 3.14 禁止 IP / 3.16 BINLOG 落后 / 3.17 备份过期 | 警告 | WARN ✓ |
| 3.1 集群降级 / 3.2 副本异常 / 3.10 介质错误 / 3.13 19002 与核心转储 | 异常 | FAIL ✓ |
| 3.3 参数偏离 / 3.5 连接集中 / 3.9 碎片率 / 3.13 慢SQL / 3.15 DBA 授权 | 建议 | INFO ✓ |

### 测试

- 更新碎片率测试 2 项、流水线状态测试 1 项
- 全量 **502 项**通过

---

## 2.17.0 (2026-11-06)

### 变更（config.json 重构为两大块）

原来 26 个键平铺在一起，工具参数和判定阈值混在中间，不容易找。现在分两块：

```json
{
  "工具参数": { "ssh_user": "", "backup_days": 3, "concurrency": 4, ... },
  "判定阈值": {
    "数据库":     { "TRANS_GAP_WARN": 50, "SESSION_COUNT_WARN": 900, ... },
    "日志与备份": { "LICENSE_WARN_DAYS": 30, "SLOW_SQL_COUNT_ADVICE": 10, ... },
    "主机":       { "HOST_MEM_WARN": 90, "HOST_DISK_WARN": 90 }
  }
}
```

`_load_config()` 统一拍平成内部字典，**旧版扁平 config.json 继续可用**，升级不会失效。

### 变更（阈值调整）

| 阈值 | 原值 | 新值 | 说明 |
|---|---|---|---|
| `TRANS_GAP_WARN` | 100 | **50** | 100 偏松、10 太敏感；50 约等于 50 个事务的同步延迟 |
| `SLOW_SQL_COUNT_ADVICE` | 100 | **10** | 业务高峰几十条属常态，但 100 太宽，漏掉了需要调优的场景 |
| `SESSION_CONCENTRATE` | 0.8 | **0.5** | 单节点连接占一半即视为分布不均 |

### 新增（5 项判定，之前只陈述不判定）

| 阈值 | 默认 | 判定 |
|---|---|---|
| `MEM_ITEM_WARN_MB` | 1024 | `sys_all_monitors` 里任一内存监控项 >1GB → 警告 |
| `TEMP_FILE_WARN_GB` | 10 | 单个临时表空间文件 >10GB → 警告 |
| `LOCK_WAIT_COUNT_WARN` | 10 | 同时等锁的线程 >10 → 警告（原来 >0 只是文字提示） |
| `HOST_MEM_WARN` | 90 | 主机内存使用率 >90% → 警告（进总体结论） |
| `HOST_DISK_WARN` | 90 | 安装目录所在磁盘 >90% → 警告（进总体结论） |

主机项不属于 21 个检查项，超阈值时通过 `HostItem.alert` 进入总体结论，与 OOM 的处理一致。

### 变更（报告「结论等级说明」表精简）

- 典型场景按实际判定条件重写，每格控制在 3~5 行
- **删掉**「未执行」不是风险等级」那段独立文字，含义并入表格该行
- docx 与 HTML 同步

### 文档同步

- `README.md`：判定依据表重写、阈值表按三组展开（10 → 15 项）
- `config.json`：按新结构重新生成
- `SQL清单.md`：**未改**（本次不动 SQL）
- 报告附录 A：**未改**（同上）

### 测试

- 更新配置结构相关测试 3 项、慢SQL 阈值测试 2 项、流水线状态 1 项
- 全量 **502 项**通过

---

## 2.16.0 (2026-11-06)

### 新增（报告 1.1 之后加「结论等级说明」表）

读者拿到报告往往先看结论，但「警告」和「异常」差多少、什么情况算「建议」，
原文里没有解释。现在在 **1.1 检查范围** 之后、**1.2 总体结论** 之前加一张表：

| 等级 | 含义 | 典型场景 | 处理要求 | 本次 |
|---|---|---|---|---|
| 异常 | 已发生故障，或存在直接影响业务可用性的风险 | 集群降级为只读、表空间介质错误、存储副本异常、19002 或核心转储 | 立即处理 | N |
| 警告 | 指标已偏离正常范围，存在潜在风险 | 超阈值、备份过期、跟踪日志有非法登录、BINLOG 落后 | 尽快排查 | N |
| 建议 | 有优化空间，但不构成风险 | 缓冲池偏低、连接集中、DBA 授权、慢SQL 超阈值 | 择机优化 | N |
| 正常 | 指标在合理范围内 | 采集成功且未触发上述条件 | 无需处理 | N |
| 未执行 | 因权限、超时或语句错误未能采集 | 口令问题、无权限、语句超时 | 人工确认 | N |

不新增 1.x 编号（避免目录顺延），「本次」列取各状态的项数。
**HTML 报告同步**加了同一张表；自测新增「含结论等级说明」一项，防止以后重构时丢失。

### 变更（判定调整）

| 检查项 | 原来 | 现在 | 理由 |
|---|---|---|---|
| 2.2 对象统计 | 表数 > 20000 → **警告** | **不判定**，只陈述 | 业务规模差异极大，20 万张表也可能正常，固定阈值只会制造噪音 |
| 3.15 用户权限 | 存在 DBA/DBO 授权 → **警告** | **建议** | 需要复核，但不是故障 |
| 3.13 日志（慢SQL） | 有记录（>0）→ **警告** | >100 条 → **建议** | 业务高峰几十条属常态，天天告警没意义；需要的是调优不是处理故障 |
| 3.17 备份 | 一律「所有节点均未找到有效备份」 | 区分「**未找到任何备份文件**」和「**均已过期，最近一次是 X（N 天前）**」 | 现场反馈：备份停了 9 天，报告却像目录是空的 |

慢SQL 阈值 `SLOW_SQL_COUNT_ADVICE = 100`，可在 `config.json` 调整。

### 修复（阈值配置对 files 模块不生效）

`apply_thresholds()` 改的是 `checks` 模块的全局变量，但 `BACKUP_KEEP_DAYS`
是从 `checks` **import 时绑定**到 `files` 的，改 `checks.BACKUP_KEEP_DAYS` 后
`files.BACKUP_KEEP_DAYS` 仍是旧值——**config 里配了不生效**。

现在 `cli.main()` 在应用阈值后同步 `files` 模块里同名的常量。

同时修正：值与默认值相同时不再算「自定义」，避免把默认值抄进 `config.json`
就每次启动都提示「已应用自定义阈值」。

### 变更（config.json 的 thresholds 展开）

原来只有一个空的 `{}`，用户不知道能填什么。现在按默认值列出全部 10 项，
并在 `_thresholds` 说明里逐项标注含义。顺带补上一直漏掉的 `BINLOG_LAG_WARN`。

### 测试

- 更新 7 项判定相关测试，新增 5 项：慢SQL 阈值上下界、过期备份文案、
  阈值同值不提示、慢SQL 阈值可配
- 全量 **502 项**通过

---

## 2.15.0 (2026-11-06)

> 2.14.4 – 2.14.19 连续打了 16 个补丁追查「输错一次口令记多条 `Illegal login`」，
> 这里汇总成 2.15.0。逐条细节见下面各补丁条目，本节只列对外可见的变化。

### 新增

- **入口异常兜底**：未预期异常不再直接甩 traceback，改为打印
  `未预期的错误：<类型>: <消息>` 并返回 3；`XGI_DEBUG=1` 才打印完整调用栈。
- **执行日志权限 0600**：`inspect-*.log` 含 SQL 与原始输出，可能带业务数据，
  不再让同机其他账号可读。
- **`config 模板` 自测项**：逐键对比根目录 `config.json` 与 `CONFIG_TEMPLATE`，
  防止「改了默认值但发布包里还是旧值」（现场踩过）。

### 修复（认证与连接失败）

- **认证/连接失败立即抛出**：`AuthError` + `_auth_failed()` + `_connect_failed()`，
  不再沿降级链换参数重试。现场控制台的原文案是
  `Connection information error, connection failed.`——不含 `invalid user`，
  之前几版靠猜关键字，一直没命中。
- **单次 `run()` 最多 2 次登录**：`attempts >= 2` 硬上限，不依赖文案匹配。
- **PTY 回显误判**：`_password_executed` 把口令回显当成「口令被当 SQL 执行」，
  导致 4 项误报「无法从标准输入读取口令」。登录成功（`Connect ok`）时不再判坏。
- **`_stdin_pw` 并发覆盖**：失败线程不再把别的线程验证过的结果改成 `False`。
- **报错文案**：「口令已通过标准输入验证……无法从标准输入读取口令」的自相矛盾已修。

### 回退（为减少条数做的改动，均无效）

`stdin_password` 默认 `false`、`--hide-args` 参数、stdin 模式不带 `--hidden-args`、
`force_pty`（2.14.17）——四种组合实测都是 2 条，与这些改动无关。默认值恢复原状。

### 已知限制

**`xgconsole` 对错口令固定记 2 条 `Illegal login`**，这是控制台自身行为
（终端/管道、有无 `config.ini` 都是 2 条）。工具侧能做到的是「只调用一次」，
1 次调用 → 2 条记录，3 次锁定阈值下仍有 1 次余量。

如需彻底解决，需虚谷修改控制台；现场排查这类问题时建议使用专用测试账号，
避免反复锁生产账号。

### 生产级检查结论

| 项目 | 结果 |
|---|---|
| 第三方依赖 | 无，纯标准库 |
| 口令进日志 | 不会（`log.sql` 只记 SQL 与文件命令） |
| `XGI_DEBUG` 脱敏 | 已处理（stdin 模式替换为 `***`） |
| `subprocess` 超时 | 全部覆盖（`Popen` 由内部 deadline 兜底） |
| 文件句柄 | 全部用 `with`，无泄漏 |
| 并发 | `_PTY_LOCK` / `_stdin_pw` / `RunLogger._lock` 均已加锁 |
| 硬编码地址 | 仅出现在 help 示例与 demo 默认值 |
| 执行日志权限 | 已收紧为 0600 |

### 测试

- 新增 `EntryPointTest` 3 项：未预期异常、键盘中断、正常退出
- 全量 **497 项**通过；发布自测 16 项全绿

---

## 2.14.19 (2026-11-05)

### 回退（登录相关的无效改动）

结论已经清楚：**输错一次口令记 2 条 `Illegal login` 是 `xgconsole` 自身行为**，
换 `-p` / stdin、有无 `config.ini`、终端还是管道，四种组合都是 2 条。
工具侧为「减少条数」做的改动全部无效，一并回退。

**回退清单：**

| 改动 | 原意 | 为什么回退 |
|---|---|---|
| `stdin_password` 默认 `false` | 改走 `-p`，少一条 | `-p` 也是 2 条 |
| 新增 `--hide-args` 参数 | 关闭 `--hidden-args`，少一条 | 带上不带都是 2 条 |
| stdin 模式不带 `--hidden-args` | 同上 | 同上 |
| `_hidden` 只在 `-p` 模式设 True | 同上 | 同上 |
| `force_pty`（2.14.17） | 让 stdin 变成终端 | TTY 反而也是 2 条，已回退 |

默认值恢复成 2.14.12 之前：`stdin_password: true`、`--hidden-args` 默认启用、
口令不进 argv。

**保留清单（这些是真实 bug 修复，与条数无关）：**

| 保留项 | 作用 |
|---|---|
| `AuthError` / `_auth_failed()` / `_connect_failed()` | 认证/连接失败**立即抛出**，不沿降级链换参数重试 |
| `attempts >= 2` 硬上限 | 一次 `run()` 最多 2 次登录 |
| PTY 回显识别（`Connect ok`） | 修复 4 项误报「无法从标准输入读取口令」 |
| `_stdin_pw` 并发保护 | 失败线程不再把别的线程验证过的 stdin 结果改掉 |
| 报错文案 | 「口令已通过标准输入验证……无法读取口令」的自相矛盾已修 |
| `config 模板` 自测项 | 防止 `config.json` 与 `CONFIG_TEMPLATE` 再次脱节 |

**如果连这些也回退**，工具会沿降级链重试：stdin → `-p` → 去 `--hidden-args` → 老式参数，
一次口令错会记 4~6 条，直接锁号。所以必须保留。

### 当前行为（已实测确认）

```
subprocess 调用次数: 1
命令: xgconsole -s nssl -P 15198 -h 127.0.0.1 -d SYSTEM -u SYSDBA --hidden-args
stdin: b'wrongpass\nshow version;\n'
异常: AuthError | 口令或认证失败
```

1 次调用 → 控制台记 2 条。3 次锁定阈值下仍有 1 次余量。

### 测试

- 恢复 `HiddenArgsTest` / `SwitchDefaultTest` / `ConfigOverrideNoticeTest` 的默认值断言
- 全量 494 项通过

---

## 2.14.18 (2026-11-05)

### 回退（2.14.17 的 PTY 改动基于错误假设）

2.14.17 认为「stdin 不是终端」是 2 条的成因，让登录验证强制走伪终端。
现场实测推翻了它——**四种组合全部是 2 条**：

| 场景 | Illegal login |
|---|---|
| 工具执行（1 次 subprocess 调用） | 2 条 |
| 手工 `-p`，stdin 是终端 | 2 条 |
| 手工 `-p`，stdin 是管道，有 `config.ini` | 2 条 |
| 手工 `-p`，stdin 是管道，无 `config.ini` | 2 条 |

**`xgconsole` 对错口令固定记 2 条 Illegal login，这是控制台自身行为，工具侧消除不了。**
（中间有一次测到 1 条，是日志刷盘的时间差造成的误读。）

已撤销 `force_pty` 相关改动，`_verify_login` 回到普通管道调用。

### 结论

工具能保证的是「**只调用一次 `xgconsole`**」，这一点已经做到：

- `run()` 里 `attempts >= 2` 硬上限
- `_auth_failed()` / `_connect_failed()` 命中即抛
- `runner._retryable()` 不重试连接类失败

所以口令错的实际代价是：**1 次工具调用 → 控制台记 2 条 Illegal login**。
3 次锁定阈值下仍有 1 次余量，不会锁号。

### 如果一定要 1 条

只能从控制台侧入手，两个方向都未验证：

- `config.ini` 的 `ERRQUIT = on`（出错立即退出）——但实测去掉整个 `config.ini`
  仍是 2 条，所以这个方向大概率无效
- `-s nssl` 换别的连接方式

两者都需要现场用专用测试账号验证，不建议在 SYSDBA 上反复试。

### 建议

排查这类问题会反复消耗账号的锁定次数，**建议建一个专用测试账号**：

```sql
create user INSPECT_TEST identified by 'xxx';
```

用它测口令错的行为，不影响生产账号。

### 测试

- 删除 `test_force_pty_used_for_login_check`
- 全量 495 项通过

---

## 2.14.17 (2026-11-05)

### 修复（`-p` 模式仍是 2 条）——差异在 stdin 是不是终端

config 已经是 `stdin_password: false`、`--hidden-args` 也已去掉，仍是 2 条。
把工具实际下发的命令拦下来对比：

```
工具：  xgconsole -s nssl -P 15198 -h 127.0.0.1 -d SYSTEM -u SYSDBA -p wrongpass
        stdin = b'show version;\n'
手工：  xgconsole -s nssl -P 15198 -h 127.0.0.1 -d SYSTEM -u SYSDBA -p wrongpass
        stdin = 终端
```

**命令逐字一致，`subprocess` 只调用 1 次。唯一差别是 stdin 是不是终端。**

`xgconsole` 在 stdin 非终端时行为不同——之前 stdin 传口令时输出的
`Cannot get the attribution of the terminal: Inappropriate ioctl for device`
就是这个原因（出现了两次，说明它走了两遍）。

### 改法（登录验证强制走伪终端）

`run()` / `_run_once()` 新增 `force_pty`，`_verify_login()` 用
`console.run("show version;", force_pty=True)`。

单行语句本来走管道（快），但登录验证这一步最怕多记 Illegal login，
让它和手工输入保持一致。PTY 是逐行写入、每行等输出静默，与人在终端里敲一样。

### 说明

这是「2 条」的最后一个假设。如果这一版仍是 2 条，说明 `xgconsole` 对任何
`-p` 失败都固定重连一次，工具侧无法消除——那时只剩 `config.ini` 的
`ERRQUIT = on` 可试，但它会改变 SQL 报错的处理方式，需要单独评估。

### 测试

- 新增 `test_force_pty_used_for_login_check`
- 全量 496 项通过

---

## 2.14.16 (2026-11-05)

### 修复（发布包里的 `config.json` 仍是旧默认值）

2.14.13 把 `stdin_password` 的默认值改成了 `false`，但只改了 `cli.py` 里的
`CONFIG_TEMPLATE`——**打包分发的是项目根目录那个实体 `config.json`，它没跟着改**，
所以新包里仍然是 `true`，用户解压后照样走 stdin、照样 2 条。

配置有两份定义：

| 位置 | 用途 |
|---|---|
| `cli.py` 的 `CONFIG_TEMPLATE` | 首次运行时生成 `config.json` |
| 根目录 `config.json` | **打包时直接复制进发布包** |

只改一处就会出现「代码是新的、包里是旧的」。现在按模板重新生成实体文件。

### 新增自测项（config 模板）

```
通过   config 模板  一致
```

逐键对比根目录 `config.json` 与 `CONFIG_TEMPLATE`，不一致就报出具体键名：

```
失败   config 模板  与模板不一致：stdin_password
```

已验证有效：临时把 `stdin_password` 改回 `true`，自测立刻报错。

### 升级提醒

包里的 `config.json` 会覆盖同名文件（`unzip -o` / `tar --overwrite`）。
升级时如果现场改过 `node_dirs`、`thresholds` 等，先备份再解压：

```bash
cp config.json config.json.bak && unzip -o 新包.zip -d . && diff config.json.bak config.json
```

### 测试

- 自测项从 15 项增加到 16 项，全部通过
- 全量 495 项单元测试通过

---

## 2.14.15 (2026-11-05)

### 变更（config.json 覆盖默认值时的提示更明确）

现场升级到 2.14.14 后仍是 2 条，启动时其实已经提示了：

```
提示：config.json 里 stdin_password = true，已覆盖内置默认值 false；如需恢复请改回或删掉该行
```

但没引起注意——**升级不会覆盖用户已有的 `config.json`**（这是有意的，避免冲掉
现场配置），所以旧模板里的 `stdin_password: true` 被原样保留，新默认值根本没生效。

提示改成带引号的 JSON 键名 + 说明后果：

```
提示：config.json 里 "stdin_password" = true，已覆盖内置默认值 false；
后果：标准输入传口令会让控制台多连一次，输错口令时多记一条非法登录。
如需恢复，把 "stdin_password" 这一行改成 false 或整行删掉（注意不是 _ 开头的说明行）
```

两处细节：

- 键名带引号：`config.json` 里还有一行 `_stdin_password`（说明文字，程序忽略），
  改错成那一行不会有任何效果
- 说明后果：只说"已覆盖默认值"用户不知道意味着什么

### 升级提醒

**从 2.14.12 及更早版本升级时，`config.json` 里的 `stdin_password: true` 会继续生效。**
需要手动改成 `false` 或删掉该行，新默认值才会起作用：

```bash
sed -i 's/"stdin_password": *true/"stdin_password": false/' config.json
grep -n stdin_password config.json
```

### 测试

- 更新 `test_both_overridden_are_reported`：断言新的引号格式与后果说明
- 全量 495 项通过

---

## 2.14.14 (2026-11-05)

### 修复（`-p` 模式仍是 2 条 Illegal login）——`--hidden-args` 是元凶

现场把 `stdin_password` 改成 `false` 后再试，仍是 2 条。和之前的手工对照实验
一比，唯一的差异就出来了：

| 命令 | Illegal login |
|---|---|
| `xgconsole ... -p wrongpass`（手工，无 `--hidden-args`） | **1 条** |
| 工具：`xgconsole ... -p wrongpass --hidden-args` | **2 条** |

**`--hidden-args` 会让控制台重写自己的参数表，从而多连一次数据库。**

它本来只是为了把口令从 `/proc/self/cmdline` 里抹掉，代价却是每次口令错都多记一条
`Illegal login`——正好把「2 次」推到 3 次锁定阈值上。

### 变更（`--hidden-args` 默认关闭，改为 `--hide-args` 显式开启）

- `XgConsole.__init__` 新增 `hide_args: bool = False`
- 默认不传 `--hidden-args`：口令出现在 `xgconsole` 的 argv 里（`ps -ef` 可见）
- 需要隐藏时加 `--hide-args`，接受多一条 Illegal login 的代价

口令可见性 vs 账号安全，这次选后者：巡检是短时任务，而账号被锁 3 分钟会直接
打断生产运维。

### 现在的三种方式

| 组合 | Illegal login（口令错） | 口令在 ps 中 |
|---|---|---|
| 默认（`-p`） | **1 条** | 可见 |
| `--hide-args` | 2 条 | 被控制台抹掉 |
| `--stdin-password` | 2 条 | 不可见（走 stdin） |

**想做到 1 条，口令就必须出现在 argv 里**——这是 `xgconsole` 的限制，
两种隐藏方式都会触发第二次连接。

### 测试

- 新增 `test_disabled_by_default`：默认命令行不含 `--hidden-args`
- `HiddenArgsTest` 改为显式 `hide_args=True` 才验证探测逻辑
- 全量 495 项通过

---

## 2.14.13 (2026-11-05)

### 修复（输错一次口令记 2 条 Illegal login）——根因确认

现场对照实验，同一条 `xgconsole` 命令、同一个错口令：

| 传口令方式 | trace_log 新增 |
|---|---|
| 标准输入（`printf 'wrongpass\nshow version;' \|`） | **2 条** |
| `-p wrongpass` | **1 条** |

stdin 方式的输出里还有两行：

```
Cannot get the attribution of the terminal: Inappropriate ioctl for device
Cannot get the attribution of the terminal: Inappropriate ioctl for device
Please input password:*masked*
```

**stdin 不是终端时，控制台两次尝试读取终端属性都失败，然后才去读口令——它连了两次。**

这不是工具发起的重试（`XGI_DEBUG` 只打出一组 payload/output），是 `xgconsole` 自身行为。

### 变更（默认改用 `-p` + `--hidden-args` 传口令）

`--stdin-password` 的默认值从 **开** 改为 **关**：

| 方式 | Illegal login（口令错） | 口令可见性 |
|---|---|---|
| `-p` + `--hidden-args`（**新默认**） | 1 条 | `--hidden-args` 抹掉运行中的 `/proc/self/cmdline` |
| stdin（`--stdin-password`） | 2 条 | 连 execve 参数都干净，但控制台多连一次 |

这是安全与可用性的权衡：`--hidden-args` 已经能挡住 `ps`，而 stdin 的额外收益
（避开 execve 瞬间的审计）换来的是每次口令错都多记一条非法登录、更容易撞上
3 次锁定阈值。默认取前者，需要更严格时用 `--stdin-password` 显式开启。

同时 `remote_stdin`（远端节点脚本走 ssh stdin）**保持默认开启**——它不涉及
`xgconsole` 的终端读取问题。

### 变更（`--hidden-args` 只在 `-p` 模式使用）

口令走 stdin 时命令行本来就没有口令，这个参数纯属多余，还会让控制台重写自己的
参数表。`_hidden` 的「已验证」标记也改为只在 `-p` 模式成功后设置。

### 测试

- 更新 `SwitchDefaultTest` / `ConfigOverrideNoticeTest`：默认值改为
  `remote_stdin=True`、`stdin_password=False`
- 全量 494 项通过

---

## 2.14.12 (2026-11-05)

### 排查（2.14.11 之后仍有 2 条 Illegal login）

现场：`XGI_DEBUG=1 ./run.sh --check`，DEBUG 只打出**一组** payload / output：

```
[DEBUG] payload='***\nshow version;\n'
[DEBUG] output='Please input password:***\n\nConnection information error, connection failed.\n'
登录失败：口令或认证失败
```

说明工具侧只发了 **1 次** 请求（`_run_once` 只进了一次），但数据库记了 **2 条**
`Illegal login`。第 2 条不是工具发的。

### 变更（口令走 stdin 时不再带 `--hidden-args`）

`--hidden-args` 的唯一作用是让控制台抹掉自己 argv 里的口令。而口令走 stdin 时，
命令行本来就不含口令，这个参数纯属多余——而且它会让控制台重写自己的参数表，
有「多连一次」的嫌疑。

```python
if with_password:
    command += ["-p", self.password]
    if self._hidden is not False:
        command.append("--hidden-args")
```

同时 `_hidden` 的「已验证」标记只在 `-p` 模式成功后才设置——stdin 模式根本没带
这个参数，不能据此认为它可用。

### 待确认

如果这一版仍是 2 条，那第 2 条就是 `xgconsole` 自身行为，需要手工验证：

```bash
printf 'wrongpass\nshow version;\n' | \
  ./vendor/xgconsole/aarch64/xgconsole -s nssl -P 15198 -h 127.0.0.1 -d SYSTEM -u SYSDBA
```

- 手工也记 2 条 → 控制台内部重连，工具侧无法消除
- 手工只记 1 条 → 仍是调用方式问题，继续查

**2 条低于 3 次的锁定阈值**，不会再锁账号；但要做到 1 条需要上面的结论。

### 测试

- 全量 494 项通过（本次改动无新增测试，行为由既有 `--hidden-args` 探测测试覆盖）

---

## 2.14.11 (2026-11-05)

### 修复（拿到现场真实文案，口令错现在只登录 1 次）

现场 `XGI_DEBUG=1` 抓到的原始输出：

```
[DEBUG] payload='***\nshow version;\n'
[DEBUG] output='Please input password:***\n\nConnection information error, connection failed.\n'
[DEBUG] payload='show version;\n'
[DEBUG] output='\nConnection information error, connection failed.\n'
登录失败：xgconsole 返回码 255: Connection information error, connection failed.
```

**虚谷控制台对连接失败只报这一句** `Connection information error, connection failed.`
——不含 `invalid user`、不含 `password`、也没有任何中文关键词，所以
`_auth_failed()` 一个都没命中，判定失效，继续沿降级链重试。

之前两版都在猜文案（`invalid user`、`口令错误`、`连接失败`…），方向从一开始就错了。

### 改法

新增 `_connect_failed()`：

```python
_CONNECT_FAILED_HINTS = (
    "connection information error", "connection failed", "connect failed",
    "无法连接", "连接失败", "连接被拒绝",
)
```

命中就当作「换参数也不会成功」，在三个位置生效：

- `_run_once` 的 PTY 分支与管道分支：与 `_auth_failed` 一起判，命中抛 `AuthError`
- `run()`：命中直接抛出，不再降级重试
- `runner._retryable()`：命中不重试（避免上层再补一刀）

**注意 `connection reset`（建立后断开）不在列表里**，那种仍会重试——它和
「连不上」是两回事。

### 结果

口令错 / 地址错 / 端口错：**登录 1 次 → 报错退出**。数据库侧最多 1 条
`Illegal login`，离 3 次锁定阈值还有余量。

### 测试

- 新增 3 项：现场文案只登录 1 次、`_connect_failed` 命中且 `_auth_failed` 确实不命中、
  runner 不重试「连不上」但仍重试 `connection reset`
- 全量 494 项通过

---

## 2.14.10 (2026-11-05)

### 修复（2.14.9 之后仍会触发 3 次登录）

现场反馈：2.14.9 之后输错一次口令，数据库侧仍记到 3 条 `Illegal login`。

2.14.9 靠 `_auth_failed()` **文案匹配**来判断「这是认证失败」。但现场控制台的
措辞一旦不在关键字列表里（比如只报「连接失败」而不含「口令/密码」），判断就失效，
于是继续沿降级链重试——stdin 一次、去 `--hidden-args` 一次、老式参数一次，正好 3 次。

**这次加的是不依赖文案的硬上限**：

```python
if attempts >= 2 and "connect" in detail.lower():
    raise
```

一次 `run()` 里，**只要已经连到数据库（输出含 `connect`）又反复失败，最多登录 2 次**。

只对「连上了」的失败计数，是因为两类失败性质完全不同：

| 失败类型 | 是否产生 Illegal login | 上限 |
|---|---|---|
| 参数解析失败（`URL format error`） | 否，没走到认证 | 不计数，仍允许试 3 套参数 |
| 连上了但认证失败（`Connect error`） | 是 | 第 2 次直接放弃 |

这样老版本控制台的参数兼容（需要依次试 `--hidden-args` → 去掉 → 老式参数）
不受影响，而口令错最多 2 次登录，低于 3 次的锁定阈值。

### 测试

- 新增 `test_stdin_fallback_caps_at_two`：文案识别不出来时也最多 2 次登录
- 保留 `test_param_rejection_still_falls_back`：参数不兼容仍能降级到底
- 全量 491 项通过

### 说明

这次之后，口令错的最坏情况是 **2 次登录**（不是 1 次，因为要保留 stdin 退回 `-p`
的兼容路径）。3 次锁定阈值下不会锁号。如果现场能提供控制台认证失败的原始文案，
可以补进 `_AUTH_FAILED_HINTS`，那样就能做到 1 次。

---

## 2.14.9 (2026-11-04)

### 修复（口令正确却被判「无法从标准输入读取口令」，并再次触发账号锁定）

现场一次巡检：21 项里 4 项「未执行」，全部报 `无法从标准输入读取口令`
（3.6、3.7、3.13、3.15），同一时间数据库记到 **3 条 Illegal login**。

根因是一串误判：

**① PTY 会回显口令行，被当成「口令被当 SQL 执行」**

`_stdin_password_broken()` 用 `_password_executed()` 判断「控制台把口令当 SQL
执行了」，它只看有没有一行等于口令。但 PTY 逐行写入时，口令行**本来就会
被回显**——登录成功时那只是回显，不是被当成 SQL。

于是判成 `StdinPasswordError` → 退回 `-p` 重试 → 又登录一次。

**② 认证失败没有优先识别，误判直接进入降级链**

`_run_once` 里先判「stdin 是否坏」，再判认证失败。口令错时先被判成
「stdin 坏了」，于是沿降级链换参数重试，每次都是一次真实登录。

**③ 并发下 `_stdin_pw` 被失败线程覆盖**

线程 A 验证 stdin 可用（`_stdin_pw = True`），线程 B 失败后无条件改成
`False`，后续所有语句都退回 `-p`——口令出现在命令行，且多登录一次。

### 改法

- `_stdin_password_broken()`：`_password_executed` 命中但输出里有 `Connect ok`
  时返回 `False`（登录成功说明口令读到了，那是回显）
- 新增 `AuthError(ConsoleError)`：`_run_once` 的 PTY / 管道两条分支都在
  「stdin 是否坏」**之前**判认证失败，命中直接抛 `AuthError`
- `run()` 里 `isinstance(exc, AuthError)` 立即抛出，不依赖文案匹配
- `_stdin_pw` 改为「只在 `None` 时置 `False`」，不覆盖别的线程的验证结果

### 修复（自相矛盾的报错文案）

```
口令已通过标准输入验证，本语句执行失败：无法从标准输入读取口令，改用 -p
```

前半句说验证过了，后半句说读不到。原因是 `detail` 为空时退回了
`str(exc)`（固定话术）。现在退回「控制台返回内容异常」。

### 测试

- 新增 4 项：`AuthError` 立即停止、认证失败优先于 stdin 判定、
  PTY 回显 + `Connect ok` 不判坏、无登录迹象时仍判坏
- 全量 490 项通过

### 说明

这轮之后，口令错的表现是：**登录 1 次 → 报「口令或认证失败」→ 退出**，
不会再沿降级链重试。数据库侧最多 1 条 Illegal login。

---

## 2.14.8 (2026-11-04)

### 修复（`--check-nodes` 遇到无权限目录直接崩）

现场：

```
安装目录：/opt/dmt-service/xugudb/Server-arm
Traceback (most recent call last):
  File "cli.py", line 367, in _local_clients
    for path in sorted(base.glob(pattern)):
PermissionError: [Errno 13] Permission denied:
    '/opt/dmt-service/xugudb/Server-arm'
```

`/opt/dmt-service/...` 属于别的服务账号，当前用户读不了，`Path.glob()`
把 `PermissionError` 抛出来，整个检查流程中断并打了一屏 traceback。

现在逐段捕获：某个模式 glob 不了就跳过，换下一个；`is_file()` 也一并包住。
检查节点连通性不该因为一个目录读不了就整个崩掉。

### 修复（多实例时 `--check-nodes` 不问进程号，拿错了库）

现场 `ps -ef | grep xugu` 有 7 个实例，全部以 `-service` / `--service` 结尾、
名字都含 xugu，分属不同安装目录：

```
/opt/dmt-service/xugudb/Server-arm/BIN/xugu_... -service
/PersonalDS/ljc/XuguDB/Server/BIN/xugu_... --service
/PersonalDS/zsh/XuguDB-12.11/XuguDB/Server/BIN/xugu_... -service
...
```

但 `--check-nodes` 排在 `_resolve_install_dir()` **之前**并直接返回，跳过了
多实例检测，于是本机那行显示的是**第一个**实例的目录（`/opt/dmt-service/...`），
根本不是用户要巡检的库。

现在 `--check-nodes` 也会先解析安装目录，多实例时让用户选。

### 变更（多实例候选列表）

原来只有一句「请自行输入需要巡检的数据库进程号」，7 个实例根本分不清谁是谁。
现在把候选列出来：

```
检测到 7 个数据库实例，请指定需要巡检的进程号：
     3841  /opt/dmt-service/xugudb/Server-arm
   254303  /PersonalDS/ljc/XuguDB
   255817  /PersonalDS/ljc/XuguDB
   258080  /PersonalDS/zsh/XuguDB-12.11/XuguDB
   369840  /PersonalDS/zsh/XuguDB
   953604  /PersonalDS/go/QV11_XGDBMS
   969963  /PersonalDS/hefei/XuguDB
数据库进程号:
```

解析不出目录的实例也会列出（标注「未能识别安装目录」），至少 pid 还能填。

### 变更（本机 xgconsole 显示工具自带的那个）

原来只查 `PATH` 和安装目录，但巡检实际是用**工具自带**的
`vendor/xgconsole/<arch>/xgconsole` 连的库——于是本机那行常显示「未找到」，
与实际不符。现在顺序是：工具自带 → PATH → 安装目录，并标明来源。

### 测试

- 新增 6 项 `NodeCheckRobustnessTest`：无权限目录不崩、自带客户端排第一、
  来源标注、`--check-nodes` 先解析安装目录、多实例列候选、解析失败仍列出
- 全量 486 项通过

---

## 2.14.7 (2026-11-03)

### 复查（静态检查 + 逻辑回归 + 端到端）

对 2.14.1–2.14.6 的全部改动做了一轮完整复查，结论：**14 项历史修复全部在位**，
未发现功能回归。顺带清掉静态检查出的残留。

### 清理（未使用的 import）

| 文件 | 未使用的名字 |
|---|---|
| `progress.py` | `time`（计时用的是 `Event.wait`，不需要） |
| `htmlgen.py` | `Optional` |
| `runner.py` | `Tuple` |
| `sqloverride.py` | `Optional` |

`files.evaluate_backup(tables, env)` 的 `tables` 也从没读过——它是
`FileCheck.evaluate` 的接口约定（文件类检查没有 SQL 结果表），改名为 `_tables`
表明「这个位置需要参数，但本函数用不到」。

### 新增（审计工具，不进发布包）

- `tools/audit_args.py`：AST 扫「参数定义 → 读取 → 下游传递」，
  列出「定义了从未读取」的参数
- `tools/audit_code.py`：扫未使用的 import 与「声明了但函数体从没读过」的参数

这两个工具是针对本项目的高频问题写的——「参数收了不用」已经犯过四次
（`--timeout`、`log`、`progress`、`ssh_ready(timeout)`），靠人工看容易漏。

### 复查结论

- 全部 30 个命令行参数：无「定义未读取」；数值边界、路径写错、开关组合
  在 2.14.6 已处理
- `plan_items()` 与 `select_plan()` 在全部 21 个 section 上项数一致
- `_auth_failed()` 对正常登录输出、`Please input password:`、中文口令提示、
  SQL 语法错误、列不存在均不误判；对中英文认证失败正确命中
- `_sum_column()` 空表返回 0.0、缺列返回 `None`、多行正确累加
- demo 生成的三份报告（docx / html / json）检查项一致，均为 21 项，
  无 `<Server>` 占位符残留

### 已知限制（未改，记录备查）

`_run_pty_locked` 在等完成信号时，如果某个控制台版本 TTY 下既不打印
`Use time:`、也不打印 `(N rows)`、也不回到 `SQL>`，会等到单条超时才收尾
（而不是原来的固定 5 秒）。现场 11.0.0 已确认会回到 `SQL>`，风险很低；
但换新版本控制台时需留意多行语句是否变慢。

---

## 2.14.6 (2026-11-03)

### 审计（全部 30 个命令行参数，按生产环境要求逐项验证）

用 AST 扫了一遍「定义 → 读取 → 传给下游」，确认没有「定义了从未读取」的参数。
但逐个跑边界后发现 **9 个静默失效或静默降级**的地方——这类问题不报错、不警告，
只在现场排查时暴露，是最危险的一种。

### 修复（数值参数接受非法值）

| 参数 | 原来的行为 | 现在 |
|---|---|---|
| `--timeout -5` | `subprocess.run(timeout=-5)` 立刻超时，**21 项全变成「未执行」** | 解析阶段拒绝 |
| `--timeout 0` | falsy，静默退回自动分级（用户以为设了 0） | 拒绝 |
| `--concurrency 0` / `-3` | 静默 clamp 到 1 或退回默认 4 | 拒绝 |
| `--max-runtime -1` | 语义等于「不限制」，但和用户想表达的相反 | 拒绝 |
| `--backup-days -2` | 语义等于「不限时间」 | 拒绝 |

`--max-runtime 0` 和 `--backup-days 0` 在 help 里有明确含义（不限制 / 不限时间），
仍然允许。

### 修复（`--only` / `--skip` 在 demo 模式下完全无效）

`collect_demo()` 遍历的是全量 `_plan()`，压根没接这两个参数：

```python
runner.collect_demo(FIXTURES, ...)      # 没有 only/skip
```

于是 `--demo --only 2.1` 会跑完全部 21 项。用户想单独看某一项时会被误导成
「筛选没生效」。现在 demo 和真实巡检走同一套 `select_plan()`。

### 修复（进度板与执行计划不一致）

进度板预列用的是全量计划：

```python
board = progress.ProgressBoard(runner.plan_items())   # 永远 21 项
```

`--only 3.9` 时实际只跑 1 项，其余 20 项永远停在「排队」，看起来像卡死。
`plan_items()` 现在接受 `only`/`skip`，与 `select_plan()` 用同一套过滤。

### 修复（`--only` 与 `--skip` 写同一项会生成「合计 0 项」的假正常报告）

```bash
./run.sh --only 2.1 --skip 2.1
# 合计 0 项：正常 0，建议 0，警告 0，异常 0，未执行 0
```

报告看起来像巡检通过，实际什么都没查。现在直接拒绝：

```
错误：--only 与 --skip 组合后没有任何检查项可执行，请检查是否把要跑的项同时写进了 --skip。
```

### 修复（路径类参数写错时静默降级）

| 参数 | 原来的行为 | 现在 |
|---|---|---|
| `--sql-file` 不存在 | 静默跳过，用户以为自定义 SQL 生效了 | 报错并退出 2 |
| `--log-dir` 不存在 | 静默回退自动发现 | 提示会回退 |
| `--node-dirs` 漏写 `=` | 静默丢成空表，节点上「未能识别安装路径」 | 提示格式错误 |

### 修复（开关组合被静默忽略）

- `--demo --check` / `--demo --check-nodes`：demo 不连库，这两个开关无效，现在提示
- `--check --check-nodes` 同时给：`check_nodes` 排在前面并直接返回，`--check` 不执行，现在提示

### 清理

- 删除 `runner.plan_size()`（改为 `plan_items()` 后无人引用）
- 删除 `cli.main()` 里赋值后从未使用的 `total` 变量

### 测试

- 新增 7 项 `ArgAuditTest`：非法数值被拒、0 在允许处仍可用、
  `plan_items` 受 only/skip 约束、空计划检测、main 拒绝空计划、
  demo 尊重 `--only`
- 全量 480 项通过

---

## 2.14.5 (2026-11-03)

### 变更（`--check-nodes` 只回答「能不能巡检到」，不再列目录内容）

原来每个节点会额外打印三行文件统计：

```
Server                           0 个文件
Server/BACKUP                    12 个文件，2 个子目录
Server/XHOME/BACKUP              无法访问（目录不存在或无权限）
```

`--check-nodes` 的目的是排查「为什么这个节点没被扫到」，目录里有多少文件
属于巡检阶段的事，打在这里只会把有用信息淹掉。现在只检查三项：

```
集群节点 3 个：
  127.0.0.1        本机
                   安装目录：/data/zww-xugudb/XuguDB
                   xgconsole：/usr/local/bin/xgconsole（PATH）
  203.0.113.151     SSH 可用，root@203.0.113.151 端口 22
                   安装目录：/data/zww-xugudb/XuguDB
                   xgconsole：/data/zww-xugudb/XuguDB/Server/BIN/xgconsole（安装目录）
```

- **安装目录**打印绝对路径，不再出现 `Server` 这种相对写法
- **xgconsole** 标明是从 `PATH` 找到的还是安装目录自带的——这两者出问题时
  排查方向完全不同
- **本机节点**原来只说「直接读文件系统」就跳过，现在同样检查安装目录与
  xgconsole（本机优先用 `--install-dir`，未指定则自动识别）
- 顺带删掉因此不再被引用的 `nodes.remote_subdirs()`

### 测试

- 新增 4 项：安装目录与 xgconsole 来源、PATH 标注、不含 Server 目录统计、
  xgconsole 未找到
- 全量 473 项通过

---

## 2.14.4 (2026-11-03)

### 修复（输错一次口令，数据库记到 3 次非法登录，账号被锁 3 分钟）

`run()` 的降级链是：

```
口令走 stdin → 口令走 -p → 去掉 --hidden-args → 老式参数
```

每一步都是一次**新的 xgconsole 进程、一次真实的登录尝试**。而拦下"认证失败"的条件是：

```python
if "invalid user" in message or "password" in message:
    raise
```

只认英文。现场控制台报的是中文（如「用户或口令错误」），匹配不上，于是"口令错"
被当成"参数格式不兼容"，沿着降级链又试了两套参数——数据库侧就记到 3 条非法登录，
正好撞上 3 次锁定的阈值。

改成两步判断：

- **`_auth_failed(text)`**：中英文都认。英文用完整短语而不是裸 `password`
  （`Please input password:` 是正常提示，出现在成功路径上）；中文用
  「口令/密码」+「错误/无效/不正确/失败」组合判断，单说「请输入口令」不会误判。
  命中就立即抛出，不再换参数。
- **`_param_rejected(text)`**：只有 `URL format error`、`unknown option` 这类
  真正的参数格式问题才允许降级重试。SQL 报错、连不上库都不再重试——原来
  「SQL 语法错误」也会白登录 3 次。

`runner._retryable()` 同样排除认证失败，避免上层再补一刀重试。

结果：口令错只登录 **1 次**（文案没识别出来时最多 2 次，仍在锁定阈值以下）。

### 测试

- 新增 8 项：认证失败只试 1 次、中文文案同样拦住、参数不兼容仍降级、
  SQL 报错不再重新登录、`Please input password:` 不误判、成功输出不误判、
  `_retryable` 排除认证失败
- 全量 469 项通过

---

## 2.14.3 (2026-11-03)

### 修复（慢SQL 条数印成了节点号）

报告写「慢SQL记录已开启（阈值 10,000 ms），共记录 4 条」，但明细表里的条数
加起来对不上。

```python
slow_count = _num(scalar(table_at(IDX_SLOW)))
```

`scalar()` 取的是**第一行第一列**。而慢SQL 查询是

```sql
select nodeid, db_name, user_name, count(1) as "慢SQL条数" ... group by ...
```

第一列是 `nodeid`，于是「共记录 N 条」实际印的是**节点号**，跟条数毫无关系。

改为按列名求和：

```python
slow_count = _sum_column(table_at(IDX_SLOW), "慢SQL条数", "COUNT")
```

列名对不上时返回 `None`，按「无记录」处理，不会编出一个数字。

### 变更（慢SQL 查询加排序）

```sql
group by nodeid, db_name, user_name
order by nodeid, db_name, user_name;
```

原来没有 `order by`，数据库返回顺序不固定，同一环境两次巡检的明细行序会变，
不利于对比。`SQL清单.md` 已同步。

### 变更（报告里的 `Server` 换成实际安装路径）

3.17 备份检查的描述、执行语句、检查范围原来都写死相对路径：

- `检查 Server/BACKUP 目录下是否存在最近 3 天内生成的备份文件`
- `ls -lt <Server>/BACKUP`
- `检查范围：Server/BACKUP、Server/XHOME/BACKUP。`

运维看到「Server/BACKUP」还得自己去猜装在哪。现在统一用 `<Server>` 占位符，
在报告生成时替换成 `run.sh` 识别到的实际路径：

```
检查 /data/zww-xugudb/XuguDB/Server/BACKUP 目录下是否存在最近 3 天内生成的备份文件
检查范围：/data/zww-xugudb/XuguDB/Server/BACKUP、/data/zww-xugudb/XuguDB/Server/XHOME/BACKUP。
```

识别不到安装路径时退回 `Server`，报告里不会残留 `<Server>` 占位符。

### 测试

- 新增 5 项：多行求和、列名缺失不编数字、`<Server>` 展开、
  识别不到时回退、备份检查描述已展开
- 全量 461 项通过

---

## 2.14.2 (2026-11-03)

### 修复（只有一个实例却提示输入进程号）

现场：服务器上只有一个虚谷进程，启动时却提示「当前服务器可能存在多个数据库
实例，请自行输入需要巡检的数据库进程号」。

`service_pids()` 用 `pgrep -f -- "(--?service|--?server)$"` 找主进程。`-f` 匹配的是
**完整命令行且只锚定结尾**，所以生产机上这些进程同样会命中：

```
/usr/libexec/dconf-service
/usr/libexec/goa-identity-service
/data/zww-xugudb/XuguDB/Server/BIN/xugui1_linux_aarch64_20250731 --service
```

前两个是系统服务，名字里根本没有 xugu，`ps -ef | grep xugu` 自然看不到，于是
pid 个数被算成 3，触发了多实例询问。

命中后按**命令行含 `xugu`**（不区分大小写）再过滤一次，只留真正的数据库进程：

- 读 `/proc/<pid>/cmdline`，不可读时退回 `ps -p <pid> -o args=`
- 排除本工具自身（`xugu-inspect` / `xugudb_inspect`），避免它自己带
  `--service` 时被算成实例

`_resolve_install_dir` 的判定逻辑**保持原样**（1 个直接用、多个才询问）——问题
出在数据源，不该在下游绕。

### 测试

- 新增 `ServicePidsTest`（4 项）：系统服务被过滤、大小写不敏感、
  工具自身被排除、非数字输出丢弃
- 全量 456 项通过

---

## 2.14.1 (2026-11-03)

### 修复（多行语句每条白等 5 秒，总耗时 27.7s → 133.5s）

现场日志：21 项、59 条语句，总耗时 133.5s，其中 20 条多行语句每条耗时
5.6–6.2 秒。挑 SQL 极简单的几条看，问题就露出来了——`2.3 分区表索引存储`
只返回 1 行、语句本身 5 行文本，却要 6.22 秒：

| 语句 | 结果规模 | 耗时 |
|---|---|---|
| 3.4 内存占用较高的线程 | 10 行 | 5.62s |
| 3.4 内存占用较高的连接 | 1 行 | 6.07s |
| 2.3 分区表索引存储 | 1 行 | 6.22s |
| 2.3 行外大对象存储 | 2 行 | 6.22s |

原因是收尾只认一个标记：

```python
got_result = pump(idle=5.0, stop_on="Use time:")
```

`Use time:` 是**管道模式**下的输出（`fixtures/demo_outputs.json` 抓的就是
管道）。PTY 是 TTY，控制台执行完通常只回到 `SQL>` 提示符、不打耗时行，于是
`pump` 每条都静默等满 5 秒才返回。20 条 × 5 秒 ≈ 100 秒，正好是 133.5 与
历史 27.7 的差额。

改为三种信号任一命中即收尾：

- `Use time:`（管道模式）
- `(N row)` / `(N rows)`（有结果集）
- `SQL>` 提示符**新增一次**（TTY 模式）

提示符用**计数**而不是「出现过」判断——语句回显本来就带一个 `SQL>`，只判断
出现过会立刻误判成执行完。

### 变更（逐行静默 120ms → 50ms）

`pump()` 默认 `idle=0.12` 是纯等待。每行都以 `\n` 结尾、PTY 按行缓冲，提前
发下一行不会把语句切坏（切坏是管道一次灌整段才有的问题）。现场 195 行多行
SQL，仅这一项就累计 23 秒。

### 变更（收尾等待 2s → 0.6s）

结果已经拿到，`terminate` 后没必要再等 2 秒；超时后 kill 的等待也从 2s 降到 1s。

### 说明

- 等待完成信号期间**绝不发 EOF**。原逻辑在没拿到标记时立刻写 `\x04`，执行期间
  会被丢弃，控制台执行完继续等输入、永不退出——这就是 180 秒超时的来源。
  现在循环等到达标或超时，只在确实拿不到信号时才走原路收尾。
- `_PTY_LOCK` **未改动**。改完前三项后锁内时间从约 100s 降到约 30s，锁竞争
  自然缓解；缩小锁范围涉及多线程 fork 安全性，需要现场单独验证，不放在本次。
- 新增 1 项测试 `test_done_marks_cover_tty_prompt`，并改写
  `test_pty_waits_for_result_marker`（原断言写死 `stop_on="Use time:"`，
  正是这次回归的源头）。全量 450 项通过。

### 预期

133.5s → 45–55s。剩余差距主要是 3.13 慢SQL 聚合这类真实慢查询（约 20s），
属于数据库本身，不在工具侧。

---

## 2.14.0 (2026-11-02)

### 新增（终端进度板）

原来每完成一项打印一行，用户看不到**还剩哪些、哪一项正在跑**。现在：

```
巡检中，请稍等...
  [ 1/21] 2.1    数据库版本            0.03s
  [ 2/21] 2.2    数据库对象统计        8.19s
  [ 3/21] 2.3    数据库存储统计        4.55s
  [ 4/21] 3.2    集群存储状态              /
  [ 5/21] 3.3    重点参数检查              ·
  ...
```

- 启动时先把 21 项**全部列出来**
- 执行中的项显示循环动画（`|` `/` `-` `\\`，120ms 一帧）
- 完成的项就地换成耗时
- 排队的项显示 `·`

实现要点：

- 新增 `xginspect/progress.py`，用 ANSI 光标上移 + 清行做就地刷新
- **只在 TTY 下启用**；重定向/管道时自动退回逐行输出，不写控制字符
- 中文按 2 列宽计算（`unicodedata.east_asian_width`），否则列对不齐
- 后台线程每 120ms 刷新一次动画，`close()` 时停线程并做最后一次绘制
- runner 的 `progress` 回调增加 `section` 参数，并区分「开始」（`elapsed=None`）
  与「完成」两种事件——只有知道「哪一项在跑」才能点亮动画

### 测试

- 新增 `tests/test_progress.py`（11 项）：非 TTY 退回逐行、启动时预列全部、
  完成后显示耗时、执行中显示动画、未知 section 忽略、`close()` 幂等、
  中文宽度与补齐、demo 路径必须带 section。
- 全量 449 项通过。

---

## 2.13.0 (2026-11-02)

> 今天从 2.12.7 到 2.12.42 打了 36 个补丁版本，这里汇总成一个 MINOR 版本。
> 逐条细节见下面各补丁条目；本节只列「对外可见的变化」。

### 新增

- **PTY 逐行执行**：控制台在 stdin 不是终端时会按块读取，把 SQL 切坏
  （`count(1)` → `c`、`sys_subpartis` → `subpartpartis`）。现在多行语句走伪终端、
  逐行写入、每行等输出静默，与手工在终端里敲完全一致；单行语句仍走管道。
  收尾用控制台的 `Use time:` 标记判断执行完成，拿到就结束进程，
  不再依赖 EOF（现场曾因此把 1.6 秒的查询拖成 180 秒）。
- **`XGI_DEBUG=1` 诊断开关**：打印实际下发的 payload 与原始输出，口令脱敏。
- **多网卡节点**：同一节点的多个 IP 归并为一个节点，主地址不通时自动试备用网卡。
- **网段地址过滤**：`x.x.x.0` / `0.0.0.0` 不再被当成集群节点。

### 修复（安全与稳定性）

- 系统日志流式读取：101 MB 日志的内存占用从 **498 MB** 降到 **0.1 MB**；
  支持轮转文件（`messages-*` / `syslog.1` / `.gz`）。
- 远端命令统一 `_sh_quote` 转义：口令含单引号不会再被当成命令执行。
- SSH 主机密钥校验 `no` → `accept-new`。
- 单个损坏 `.gz` 不再让整轮巡检崩溃；主机信息九项逐项隔离。
- **`run.sh` 的 CRLF 问题**：2.12.12–2.12.15 的包在 Linux 上完全无法启动。

### 修复（判定口径，避免自相矛盾）

- 3.16 BINLOG 阈值 **50 → 1**（实时同步，落后 1 个文件即警告）。
- 3.6「运行中」不再算作「等待」。
- 3.4 / 3.5 / 3.11 / 3.9 在拿不到数据时不再判「正常」，改判未执行。
- 3.3 参数采集计数不再虚报（只传 2 项却报「已采集 17 个」）。
- 3.9 表碎片率改纯 SQL（不用 PL/SQL 块）；2.3.6 / 2.3.7 用 `where exists`。
- 3.13 慢SQL 保持需求原文（必须 `join sys_databases`，日志表没有 `db_name`）。

### 修复（日志与诊断）

- **3.13、3.17 的 SQL 现在都写入运行日志**（此前只有结论、没有执行记录）。
- `--timeout` 显式指定时真正生效（此前形同虚设）。
- 超时分级：`show` 15s、普通查询 60s、PL/SQL 180s、慢SQL 60s。
- `.trc` 探测失败区分「目录不存在」与「无法读取」，全零时合并成一句。

### 移除

- 4 个从未生效的常量：`GSTORE_SIZE_MB`、`MEM_TOP_N`、`UNIQUE_ERR_WARN`、`SGA_USAGE_WARN`。
- 未使用的 `progress` / `ssh_ready(timeout)` 参数。

### 测试

- **438 项**单元测试（其中今天新增约 60 项），自测 14 项全绿。
- 关键修复做过**变异测试**：故意改坏 `_no_pty`、`--timeout`、3.13 日志、
  老式参数 stdin、`_looks_broken`，5 处全部被测试抓住。

---

## 2.12.42 (2026-11-02)

### 回滚（2.12.40 对慢SQL 的改法基于错误判断）

- **`sys_all_slowsql_log` 只有 `db_id`，没有 `db_name`**，必须关联
  `sys_databases` 才能显示库名。2.12.40 去掉 join 的主语句会直接报
  「字段 `db_name` 不存在」。

- **「全表聚合太慢」是误判**。现场手工执行同一条 SQL 只要 **1655 ms**、
  返回 36 行。180 秒超时是 PTY 等不到进程退出造成的，2.12.41 已修好那一层。

  所以加时间过滤、去 join、两级兜底全部撤销，恢复需求原文：

  ```sql
  select nodeid, db_name, user_name, count(1) as "慢SQL条数"
  from sys_all_slowsql_log s
  join sys_databases d on s.db_id = d.db_id
  group by nodeid, db_name, user_name;
  ```

  保留的只有超时 60 秒（原 180）——避免真出现慢查询时把整轮拖到三分钟。

### 这次误判的教训

看到「180 秒超时」就直接认定 SQL 慢，没有先看**同一条 SQL 手工执行多久**。
如果一开始就问这个数，就不会去改 SQL。

**判断执行慢之前，先分清是「SQL 慢」还是「工具等它慢」。**

---

## 2.12.41 (2026-11-02)

### 修复（PTY 等不到进程退出，把 1.6 秒的查询拖成 180 秒）

现场：慢SQL 手工执行 **1655 ms** 返回 36 行，工具却跑满 **180 秒**超时。

**根因不是 SQL 慢，是控制台执行完不退出。**

`_run_pty` 最后一行发出后只等 120ms 就发 `\x04`（EOF）。此时 SQL 还在执行
（1.6 秒），控制台随后会清空输入缓冲，`\x04` 被丢弃；执行完它继续等输入，
永不退出，`proc.wait()` 只能耗满整个超时。

**改法**：

```python
# 最后一行：等 `Use time:` 标记，见到就说明结果完整
got_result = pump(idle=5.0, stop_on="Use time:")
if got_result:
    proc.terminate()        # 结果已拿到，不再等它自己退出
    ...
    return 0, text
```

控制台执行完一条语句必定输出 `Use time: …`，用它作为「结果完整」的信号，
拿到就主动结束进程，不再依赖 EOF。

**顺带收益**：所有走 PTY 的语句都快了。3.8 原来 8.59 秒（47 行逐行 + 等退出），
现在应该降到 1-2 秒；整轮耗时预期从 227 秒回到 30 秒左右。

### 测试

- 新增 1 项结构断言：`stop_on="Use time:"` 与 `proc.terminate()` 必须在位，
  删掉就会退化成「等满超时」。
- 说明：PTY 只能在 Linux 上真跑，本机（Windows）无法端到端验证这一段。

---

## 2.12.40 (2026-11-02)

> **已回滚（见 2.12.42）**：本节「全表聚合太慢」的判断是**错的**。
> 现场手工执行只要 1655 ms，180 秒超时是 PTY 等不到进程退出造成的（2.12.41 已修）。
> 加时间过滤、去掉 join 的改法已全部撤销。

### 修复（慢SQL 查询拖垮整轮巡检）

现场：3.13 的慢SQL 聚合跑了 **180 秒仍未结束**被 kill，整轮耗时从 27s 涨到 **227s**。

根因是它**唯一没有过滤条件**的日志查询：

```sql
-- 其他几项都带过滤
错误日志   where ex_time >= add_months(now(), -6)
事件日志   where event_type in (...)
跟踪日志   where TRACE_STR like '%Illegal login%'
-- 慢SQL 原来是这样，全表 group by + join
select ... from sys_all_slowsql_log s
join sys_databases d on s.db_id = d.db_id
group by nodeid, db_name, user_name;
```

改成与其他日志一致的口径，并去掉多余的 join：

```sql
select nodeid, db_name, user_name, count(1) as "慢SQL条数"
from sys_all_slowsql_log
where ex_time >= add_months(now(), -6)
group by nodeid, db_name, user_name;
```

**口径变化**：慢SQL 统计从「全量」变为「近 6 个月」，与 README 里
3.13 那一行「限定最近 6 个月」的说明一致（原来只有这一项没做到）。

两级兜底：① 无过滤但去 join；② 需求原文的全表 join 版。
超时从 180 秒降回 **60 秒**——兜底语句再慢也不会把整轮拖到三分钟。

### 说明

之前 15:54 那次「共记录 1 条」是**假象**：管道把 SQL 切坏后执行了残缺语句，
快速返回 1 行。改用 PTY 执行完整 SQL 才暴露出它本身很慢。

### 测试

- 更新 1 项：慢SQL 超时断言 180 → 60。

---

## 2.12.39 (2026-11-02)

### 修复（全量审计发现）

用 AST 扫了一遍「参数收了不用」和「静默吞异常」，发现 4 处：

- **3.17 备份任务检查的执行记录也不在日志里**。`_file_result` 收了 `log`
  却没调用 `log.sql()` —— 和 2.12.37 修的 3.13 是同一个毛病。现在节点探测
  的耗时与结论都会记录。

- **`ssh_ready(host, timeout=10)` 的 timeout 从未生效**（内部只调
  `resolve_ssh_port`，超时由它自己决定）。调用方目前都没传，但留着会让人
  以为可以控制探测超时——和 `--timeout` 那次是同一类坑。已删掉该参数。

- **`_build_logs` / `_file_result` 的 `progress` 参数从未使用**（进度由
  `run_item` 统一上报）。已删掉，避免误导。

- **`_looks_broken` 会误判含「语法错误」字样的正常结果**。3.13 查错误日志表，
  `ERR_MSG` 字段本身就含「语法错误」；只看关键字会把正常结果当成语句被切坏，
  白跑一次 PTY。现在先判「有没有表格」，有表格就不判坏。

### 审计方法

```python
# 1. 声明了但函数体内从未使用的参数
# 2. except 分支只有 pass/continue/break 的静默吞异常
# 3. 模块级可变共享状态（并发风险）
# 4. 返回 Optional 的函数的调用方
```

第 3 项结论：模块级可变状态都是只读常量表；真正可变的
`_SSH_ERRORS` / `_PORT_CACHE` / `_ADDR_CACHE` / `_CLIENT_CACHE` 都是缓存，
最坏情况是重复计算，不影响正确性。

### 测试

- 新增 2 项：含错误字样的表格不判坏、纯错误文本仍判坏。
- 全量 437 项通过。

---

## 2.12.38 (2026-11-02)

### 修复

- **`--timeout` 参数完全没有生效**。`XgConsole` 收下 `timeout`，但
  `_timeout_for(sql)` 只看语句类型、从不读它——设成 300 秒，实际还是按 60 秒跑。
  help 里写「上限 120」也具有误导性。

  现在：`--timeout` 显式指定时**直接覆盖**分级；不指定（默认 None）才按类型走。

- **慢 SQL 日志的超时单独放宽到 180 秒**。这条是 `group by` 全表聚合，
  表大时明显慢于普通查询。现场就是 60 秒不够、被 `kill` 掉，
  报告里显示成「xgconsole 返回码 None」。

### 现在的超时分级

| 语句类型 | 超时 |
|---|---|
| `show xxx` | 15 秒 |
| 普通查询 | 60 秒 |
| PL/SQL 块（`declare` / `begin`） | 180 秒 |
| 慢SQL 日志聚合（`sys_all_slowsql_log`） | 180 秒 |
| `--timeout N` 显式指定 | N 秒（覆盖以上全部） |

### 测试

- 新增 5 项：show 15s、普通 60s、PL/SQL 180s、慢SQL 180s、`--timeout` 覆盖生效。

---

## 2.12.37 (2026-11-02)

### 修复

- **3.13 的 7 条 SQL 完全没有写进运行日志**。`_build_logs` 收了 `log` 参数，
  但调用 `_collect_part` 时没传下去，全部落到 `NullLogger`，日志里只剩一条
  `[JUDGE] 3.13 …`。

  现场排查「慢 SQL 检查为什么没执行」时就是这样：只有结论，没有任何
  `[SQL]` 记录，看不出是没执行、执行失败还是超时。

  现在每条都记录：

  ```
  [SQL] 3.13.慢SQL日志 select nodeid, db_name, user_name, count(1) ... | 1.2s | 812B | 解析 3行4列/exact
  ```

  失败时也会记 `失败：<原因>`，和 2.x/3.x 其他检查项一致。

### 测试

- 新增 1 项：`_build_logs` 必须把每条 SQL 记录到日志，且 section 正确。

---

## 2.12.36 (2026-11-02)

### 修复

- **3.13.4 慢 SQL 日志检查报「xgconsole 返回码 None」**。PTY 里等进程退出
  写的是 `proc.wait(timeout=5)` —— 慢 SQL 执行十几秒很常见，5 秒一到就
  `kill()`，`returncode` 停在 `None`，报告里就成了「返回码 None，执行未成功」。

  改成用**剩余超时预算**等待，并且 `kill()` 之后补一次 `wait()` 回收：

  ```python
  remaining = max(1.0, deadline - time.monotonic())
  try:
      proc.wait(timeout=remaining)
  except subprocess.TimeoutExpired:
      proc.kill()
      proc.wait(timeout=5)
  ```

- **3.11.2 远程 `show dir` 报「3 套参数均不通过」**。第三套是**老式位置参数**，
  口令写在命令行里（`xgconsole nssl ip port db user pwd`），但 feeder 仍然按
  新式写法发「口令 + SQL」两行到 stdin。

  结果：控制台把**口令当成 SQL 执行**，真正的 SQL 被顶成第二条语句，
  于是三套参数全部失败，最后只返回一段 banner。现场 192.0.2.2 就是这样。

  现在每套参数配各自的 stdin 内容：

  | 参数写法 | 口令位置 | stdin 内容 |
  |---|---|---|
  | 新式 `-s nssl -P ... -u ...` | stdin | 口令 + SQL |
  | 老式 `nssl ip port db user pwd` | 命令行 | **只有 SQL** |

### 测试

- 新增 2 项：老式参数的 stdin 不得含口令、新式写法的 stdin 必须含口令。

---

## 2.12.35 (2026-11-02)

### 优化（数据库错误日志不再被刷屏）

- **多行语句直接用 PTY，不再先走管道**。管道下发多行 SQL 几乎必然被切坏，
  每一条都会在客户数据库的 `sys_error_log` 里留下一条
  `[E19132] 语法错误` 或 `字段变量或函数"C"不存在`，然后 PTY 重试才成功。

  报告本身是对的（现场 2.12.34 已经 21 项全部正常），但运维打开数据库
  错误日志会看到几十条报错，以为巡检失败。

  现在：多行语句 → 直接 PTY；单行语句（`show xxx` 等）→ 管道，快且稳定。
  代价是总耗时略增（多行语句本来也要走 PTY 重试，省掉的是那次失败往返）。

### 现场验证（2.12.34 完整巡检）

```
3.9 表碎片率       解析 48行5列/exact → warn，48 张表
3.8 对象有效性     解析 0行7列/exact  → ok，无失效对象
2.3 数据库存储     8 项全部解析       → ok，128.63 GB
合计 21 项，59 条语句，总耗时 27.7s
```

### 测试

- 新增 2 项：多行语句必须直走 PTY（不调管道）、单行语句仍走管道。

---

## 2.12.34 (2026-11-02)

### 修复（单跑成功、完整巡检失败）

- **一条语句 PTY 超时，把后续所有语句的 PTY 重试全关了**。
  `_run_once` 原来写成：

  ```python
  except (OSError, subprocess.TimeoutExpired):
      self._no_pty = True
  ```

  `self` 是 4 个采集线程共享的 console 实例，所以只要前面某条语句 PTY 超时，
  `_no_pty` 就永久为 True，后面 3.8 / 2.3 全部退回被切坏的管道输出，
  又报 `[E19132]` / `字段变量或函数"C"不存在`。

  这解释了现场最诡异的现象：**`--only 3.8` 能成功，完整巡检却失败**——
  单跑时没有前面的语句，`_no_pty` 一直是 False。

  现在区分两种失败：
  - `OSError`（无 `/dev/ptmx`、fd 耗尽）→ 全局禁用，后续不再尝试
  - `TimeoutExpired`（只是这条慢）→ 不影响后续

- **PTY 重试改为串行**。并发 4 个线程同时开伪终端时，多个会话的输出会互相
  干扰。加 `_PTY_LOCK` 后一次只跑一个 PTY；只在失败时触发，正常语句零开销。

### 现场已验证

`--only 3.8` 在 2.12.32 上成功：47 行 UNION ALL 完整下发，控制台返回
`(0 rows)`，无 E19132。逐行写入 + 每行等输出静默 120ms 是正确解法。

顺带确认：**现场数据库是 XuguDB 11.0.0**，不是 12.x。

### 测试

- 新增 2 项：PTY 超时不得全局禁用、PTY 不可用（OSError）才全局禁用。

---

## 2.12.33 (2026-11-02)

### 修复

- **交互式提示写到 stdout，被管道接走后看不见，用户会以为程序卡死**。
  `./run.sh --only 3.8 2>&1 | head -40` 时只输出一行版本号就停住——
  实际是在等「数据库 IP 地址」输入，但提示走 stdout、被缓冲吞掉了。

  现在提示统一写 stderr 并立即 flush，管道下也能看到：

  ```
  虚谷数据库巡检工具 v2.12.33
  数据库 IP 地址 [127.0.0.1]:
  ```

  非交互场景（重定向、CI）本来就走「必须提供 --host/--password」分支，
  不受影响。

---

## 2.12.32 (2026-11-02)

### 新增（诊断开关）

- **`XGI_DEBUG=1` 打印实际下发的 payload 和原始输出**。排查「同一条 SQL
  手工能执行、工具报错」这类问题时，只有看到真实字节才能定位——之前连续
  六次靠猜 SQL 写法，全都没改到点上。

  ```bash
  XGI_DEBUG=1 ./run.sh --only 3.8 2>&1 | head -40
  ```

  输出形如：

  ```
  [DEBUG] payload='select d.db_id, ... union all ...;\n'
  [DEBUG] output='XuguDB Linux Console GA V2.2.15\n...SQL> select ...'
  ```

  口令走 stdin 时 payload 里的口令会被替换成 `***`。

### 说明

- 2.12.31 的 PTY 逐行写入一并包含在本版，尚未在真机验证。

---

## 2.12.31 (2026-11-02)

### 修复（2.12.30 的 PTY 让问题更严重）

- **PTY 一次性写入整段，反而放大了字符重叠**。现场日志对比：

  | 版本 | 日志里的语句 |
  |---|---|
  | 2.12.29（纯管道） | `c*8/1024.0` |
  | 2.12.30（PTY 整段写入） | `c*8/1024.8/1024.0`、`subpartpartis`、`g.heo` |

  字符重叠是控制台按块读取时切错边界的典型表现，一次灌入越多越明显。

  **改法**：PTY 里**逐行写入**，每行后等输出静默（120ms）再写下一行，
  与人在终端里「敲一行 → 看结果 → 再敲一行」完全一致。

  ```python
  for line in payload.splitlines():
      os.write(master, (line + "\n").encode("utf-8"))
      pump()          # 读到输出静默为止
  os.write(master, b"\x04")     # EOT
  ```

  触发条件不变：只有管道输出带 `[E19132]` / `[E10049]` / `语法错误` /
  `字段变量或函数` / `字符不完整` 时才换 PTY 重试，正常语句零额外开销。

### 说明

现场三类现象（`count(1)` 变 `c`、多行语句语法错误、派生表语法错误）
都指向同一件事：**控制台在非交互式 stdin 下按块读取，会把语句切坏**。
SQL 本身没有问题——测试环境手工执行全部正常，这一点已确认。

### 测试

- 全量 423 项通过，PTY 相关 3 项覆盖：坏输出触发重试、好输出不触发、
  PTY 也失败时保留原输出。

---

## 2.12.30 (2026-11-02)

> **注意（见 2.12.31）**：本版的 PTY 是**一次性写入整段**的，
> 现场实测反而让字符重叠更严重（`sys_subpartis` → `subpartpartis`、
> `g.head_no` → `g.heo`）。2.12.31 已改为逐行写入。

### 更正

- **2.12.29 说「虚谷不支持派生表」是错的**。现场测试环境确认派生表
  （`from (select ...) t`、`join (select ...) x`）都能正常执行，所有 SQL
  手工跑都不报错。那条结论是我根据「派生表版报错、exists 版手工成功」
  推断出来的，推断错了。

  2.12.29 对 SQL 的改写（3.9 用 `having`、2.3.6/2.3.7 用 `exists`）本身
  都是合法写法，保留。

### 修复（E19132 的真实原因：非终端 stdin）

- **控制台在 stdin 不是终端时，解析路径和交互式不同**。现场表现：

  | 现象 | 手工（终端） | 工具（管道） |
  |---|---|---|
  | `count(*)` | 正常 | 变成 `c`，报 `字段变量或函数"C"不存在` |
  | 多行语句 | 正常 | 报 `[E19132] 语法错误` |
  | 派生表 | 正常 | 报 `[E19132] 语法错误` |

  同一条 SQL、同一个库、同一个控制台，只差 stdin 是不是 TTY。

  **改法**：管道执行后，如果输出带「语句被解析坏」的特征
  （`[E19132]` / `[E10049]` / `语法错误` / `字段变量或函数` / `字符不完整`），
  换**伪终端**（PTY）重试一次。PTY 让控制台以为自己连的是终端，
  走和手工一致的读取路径。

  - 只对「看起来是坏的」输出重试，正常结果完全不受影响（不多花时间）
  - PTY 不可用（如 Windows、受限环境）时自动回退，不影响原有行为
  - PTY 也失败时保留管道输出，错误信息不会被吞掉
  - PTY 输出里的 `\r\n` 统一成 `\n`，输入回显仍由 `strip_echo` /
    `_strip_password_prompt` 处理

### 测试

- 新增 3 项：管道输出被解析坏时走 PTY 重试、正常输出不触发 PTY、
  PTY 也失败时保留原输出。

---

## 2.12.29 (2026-11-02)

> **更正（见 2.12.30）**：本节「虚谷不支持派生表」的结论是**错的**。
> 现场测试环境验证过派生表可以正常执行，E19132 的真实原因是控制台在
> 非终端 stdin 下解析异常。本节对 SQL 的改写（exists / having）本身
> 都是合法写法，予以保留。

### 修复（判断：E19132 的原因）

- **虚谷不支持派生表（inline view）**，`from (select ...) t` 和
  `join (select ...) x on ...` 都会报 `[E19132] 语法错误`。

  2.12.26 把 3.9 改成纯 SQL 时用了 `from (select ...) t`，2.12.27 又把
  2.3.6 / 2.3.7 改成 `join (select ...) x` —— 两处都踩了同一个坑，
  所以改完仍然报错。这次全部改掉：

  - **3.9 表碎片率**：改用「直接聚合 + `having` 过滤」，不用派生表：

    ```sql
    select db.db_name as "库名", ...,
           to_number(case when sum(row_num)+sum(del_num) > 0
                          then sum(del_num)*100.0/(sum(row_num)+sum(del_num))
                          else 0 end) as "碎片率",
           'alter table '||CHR(34)||... as "重整SQL"
    from sys_databases db
    join sys_schemas scm on db.db_id = scm.db_id
    join sys_tables tb on tb.schema_id = scm.schema_id and tb.db_id = scm.db_id
    join sys_gstores gsto on tb.gsto_no = gsto.head_no
    join sys_all_stores sto on gsto.gsto_no = sto.gsto_no and gsto.node_id1 = sto.nodeid
    group by db.db_name, scm.schema_name, tb.table_name
    having to_number(case when ... end) > 50
    order by db.db_name, ...
    ```

    统计口径完全不变（`sum(del_num) / (sum(row_num)+sum(del_num))`）。
    兜底的 PL/SQL 块同样去掉派生表。

  - **2.3.6 / 2.3.7**：改回需求原文的 `where exists` 写法（现场手工执行
    验证过能返回结果），并删掉派生表兜底——它注定失败，留着只会多试一次。
    `where exists (select 1` 写在同一行，避免行尾 `(` 被控制台当成语句边界。

- **网段地址被当成集群节点**。`192.0.2.0` 这类网络地址不是主机，拿去 ssh
  必然失败，却会作为一个节点出现在报告里，报「远程执行失败 / 3 套参数均不通过」。
  现在过滤 `x.x.x.0` 与 `0.0.0.0`；如果全部被过滤掉则保留原样，避免节点凭空消失。

### 修复（`.trc` 描述）

- **不猜「权限不足」，也不逐个节点写「0 个」**。`remote_files()` 依赖
  `find -printf`（GNU 扩展），BusyBox / 精简系统上不支持就会失败，
  看起来像没权限——实际只是命令不可用。

  现在失败时改用最基础的 `find | wc -l` 再数一次：

  - 所有节点都没有 → 一句「各节点均未发现 .trc 文件」
  - 有节点命中 → 逐个列出「N 个 .trc」
  - 连计数都失败 → 「.trc 数量未能探测（目录不可达或 find 不可用）」，
    不再臆测权限

### 测试

- 新增 4 项：所有 SQL 不得使用派生表（结构性断言）、3.9 必须用 having、
  `.trc` 全零合并成一句、`find -printf` 失败时回退计数、探测不到时如实说明。
- 更新 `.trc` 原有两个用例（不再区分权限）。

---

## 2.12.28 (2026-11-02)

### 修复（现场五个问题）

- **`count(*)` 被控制台改成了 `c`**。数据库错误日志里记录到
  `select d.db_name as "库名", c*8/1024.0 as "存储(GB)" from ...` 并报
  `字段变量或函数"C"不存在`，而同一条语句在控制台里手工执行正常。
  传输链路已逐字节验证（`printf '%s\n' '<SQL>'` 前后 1700 字节完全一致），
  所以是控制台侧对 `(*)` 的处理问题。

  全部 28 处 `count(*)` 改为 **`count(1)`**：语义完全相同（都数行数），
  但源码里不再有 `*`，不会再被控制台或通配符处理碰到。

- **老版本控制台连不上：参数错位**。现场报错
  `URL format set error: ip->nssl, port->0, db_name->5138, user_name->-h`
  —— `-s nssl -P ... -h ...` 被当成位置参数逐个解析，第一个参数 `nssl`
  被当成 IP，于是必然连不上。而 `xgconsole nssl 127.0.0.1 5138 SYSTEM SYSDBA pwd`
  能正常登录。

  原因是口令走标准输入时只保留了两套新式参数，把位置参数写法排除了。
  现在补上第三套位置参数作兜底（口令会进远端 argv，只在前面都失败时使用）。

- **`.trc` 探测失败一律说「无法访问」**。现场：`192.0.2.2：免密可用，
  但 /data/hlx-xugudb/*.trc 无法访问`，而同份报告里另一节点显示「0 个 .trc」。
  没有 `.trc` 文件本身是正常情况；`find` 失败可能是目录不存在，也可能是
  权限不足，混成一句会让运维查错方向。现在分开：

  ```
  192.0.2.2：目录 /data/hlx-xugudb 不存在
  192.0.2.2：/data/hlx-xugudb 无法读取（免密可用，可能是权限不足）
  ```

### 说明

现场日志里的 3.8 语句是 `s.valid = 'F'` 且按对象类型拆成多条，
而当前版本已改成 `p.valid` + 单条 UNION ALL —— 说明那份报告不是最新版跑的。
3.8 / 3.9 在最新版里失败时都会判「未执行」，不会再出现
「执行结果报错、分析和建议却给出结论」的自相矛盾。

### 测试

- 新增 6 项：所有 SQL 不得含 `count(*)`（含反例，确认改成了 `count(1)`
  而不是把统计删掉）、口令走 stdin 时仍保留位置参数兜底、新式参数优先、
  `.trc` 目录不存在与权限不足的文案区分。

---

## 2.12.27 (2026-11-02)

### 修复

- **2.3.6 二级分区表存储 / 2.3.7 二级分区索引存储报 `[E19132] 语法错误`，
  但同一条语句在控制台里手工执行正常**（现场截图：手工返回 `(0 rows)`）。

  根因是**行尾的 `(`**。这两条是需求原文的 `where exists (子查询)` 写法：

  ```sql
  where exists (        ← 行尾是 (
      select 1
      from sys_partis p
      ...
  ```

  控制台从标准输入读多行语句时，会把行尾的 `(` 当成语句边界，后面的子查询
  被拆散成独立语句，于是报语法错误。手工交互执行时是逐行回车、控制台按 `;`
  收语句，所以不会出问题。

  证据：全工具 66 条语句里**只有这两处行尾是 `(`**，而报错的正好就是这两条。

  修法两层：

  1. **改写这两条**，主语句不再用 `where exists`，改成「先算出子分区对应的
     存储号，再与 gstore 关联」的派生表写法，语义等价、不用相关子查询，
     派生表只算一次也比逐行 exists 快。需求原文的 exists 写法保留为兜底
     （`where exists (select 1` 合并到一行）。
  2. **新增 `_join_dangling_paren()`**：任何语句的行尾 `(` 都会与下一行合并，
     兜底语句同样处理。这是通用防护，以后新增 SQL 再出现悬空括号也不会踩坑。

- **`count(distinct ...)` 换成 `count(*)`**。一个 gstore 的 `head_no` 由
  `(分区存储号, 子分区号)` 唯一确定，不会重复匹配，用 `count(*)` 兼容性更好。

### 测试

- 新增 5 项：所有语句（含兜底）不得有行尾 `(`、悬空括号合并、无悬空时原样返回、
  行尾带空格也能合并、二级分区两条的首选语句必须无悬空括号。
- 「所有语句不得行尾 `(`」是结构性断言，以后写 SQL 时会被它拦住。

---

## 2.12.26 (2026-11-02)

### 修复

- **3.9 表碎片率始终报 `[E19119 L41 C10] 字符不完整`**。2.12.22 把 SQL 里的
  `'"'` / `';'` 换成 `CHR(34)` / `CHR(59)` 之后 3.8 恢复了，3.9 仍然失败，
  说明根因不是引号嵌套。

  排查过程：
  1. 用 `sh -c` 跑一遍下发的 `printf '%s\n' '<SQL>'`，收到的字节与原文
     **完全一致**（1700 = 1700），排除 shell 引号与编码问题；
  2. `_ssh_text` 明确 `encode("utf-8")`，排除 GBK 转换；
  3. 算 512/1024/2048/4096 字节边界，落在 L25，不是 L41，排除缓冲区截断；
  4. 对比失败的项：3.8 是纯 SQL、失败后能压行重试；3.9 是 PL/SQL 块，
     `end;` 与 `/` 必须分行，**压行兜底用不上** —— 只有它一直失败。

  结论：控制台从标准输入读多行 PL/SQL 时行边界处理有误。PL/SQL 这条路
  依赖控制台行为，改 SQL 措辞解决不了。

  **改法**：3.9 主语句改为**纯 SQL**，直接输出表格（库名/模式名/表名/碎片率/重整SQL），
  不再需要 PL/SQL 与 `send_msg`。纯 SQL 可以压行重试，走的是已被验证的路径。
  原 PL/SQL 块保留为 `alternatives` 兜底，主语句失败时自动重试。

  顺带的好处：结果从 `send_msg` 文本变成真正的表格，报告里直接显示碎片率数值，
  不再只有「在 X 库执行:alter table …」这一行文本。

- **候选语句顺序调整**：压行版原来排在 `alternatives` 之后，导致纯 SQL 失败后
  先去试代价更高的另一套写法。现在顺序为「原语句 → 压行 → alternatives」。

- **3.9 没取到结果时改判未执行**。原来返回 `warn` +「未获取到…请人工确认」，
  与「正常」并列时同样自相矛盾。同时修正文案里的「3.8」笔误（应为本项）。

### 测试

- 新增 4 项：表格结果按行数计张数、解析成功但 0 行判正常、解析失败且无汇总值判未执行、
  3.9 主语句必须是纯 SQL 且压行版排在 PL/SQL 兜底之前。
- 修正 2 项：3.9 的「没输出」断言改为「未执行」；引号断言收窄为只禁止 `'"'`
  拼接（原来连正常的列名双引号也拦，属于断言过宽）。
- demo 样例同步改为表格格式，覆盖主路径。

---

## 2.12.25 (2026-11-02)

### 修复

- **多网卡节点被当成两台机器**。一个节点的 NODE_IP 可能是
  `192.0.2.11:51001,192.0.2.12:51002`——两块网卡、两个数据库端口，
  属于同一台机器。上一版把每个 IP 都算成一个节点，节点数翻倍。

  现在按「一个单元格 = 一个节点」处理：**按顺序取第一个地址作主地址**，
  其余留作备用。新增 `cluster_host_aliases()` 返回主地址到备用地址的映射。

- **主地址不通时自动改用备用网卡**。业务网卡不一定可达，管理网卡往往才通。
  `resolve_ssh_port()` 现在会依次尝试 `[主地址] + 备用地址`，连上后记住实际地址，
  后续 `ssh` 都用它；报告里的失败原因也会带上具体是哪个地址失败。

  显式指定 `--ssh-port` 时仍然只认那一个端口，不会偷偷换端口。

### 测试

- 新增 5 项：多网卡只算一个节点且第二个地址进备用列表、主地址可达时用主地址、
  主地址不通时回退到备用地址、两个都不通返回不可用。

---

## 2.12.24 (2026-11-02)

### 修复

- **把节点地址整串当主机名去 ssh，导致「SSH 免密不可用」**。现场 `show clusters`
  的 NODE_IP 单元格里塞了同一节点的多个数据库端口：

  ```
  192.0.2.2:51001,192.0.2.2:51002,192.0.2.2:51003,192.0.2.2:51004
  ```

  `strip_port()` 只处理「单个 ip:port」，遇到逗号分隔的整串（`count(":") == 4`）
  原样返回，于是这串被当成一个主机名交给 ssh，必然连不上，报告写
  「192.0.2.2:51001,...,:51004：SSH 免密不可用」。

  `cluster_hosts()` 现在先按 `,`/`，`/`;`/空白 拆开，再逐个剥端口去重，
  4 个端口正确归并成 1 个节点。

  说明：工具**没有**把这些端口当 SSH 端口去探——SSH 端口仍只试
  22 / 2222 / 22222 与 `~/.ssh/config`。问题是把它们当成了主机名的一部分。

### 测试

- 新增 2 项：一个单元格多端口只算一个节点、带空格的逗号分隔同样能拆。
  原有的 `ClusterHostTest` 只覆盖了单地址带端口，漏的正是这一格。

---

## 2.12.23 (2026-11-02)

### 修复

- **「SSH 免密不可用」不给原因，没法排查**。现场手工 `ssh` 明明是通的，报告只写
  「192.0.2.2:51001：SSH 免密不可用」，看不出是密钥没配、主机密钥变了、
  端口不对还是网络不通。

  `_probe()` 原来把 stderr 丢进 DEVNULL。现在保留最后一行并缓存，报告写成：

  ```
  192.0.2.2：SSH 免密不可用（Permission denied (publickey).）
  ```

  常见的三种原因一眼可分：`Permission denied (publickey)` 是账号或密钥不对；
  `Host key verification failed` 是主机密钥变更（2.12.12 起用 accept-new，
  密钥变了会拒绝）；连接超时则是端口或网络问题。

### 文档

- 故障排查表补一行，说明三种 ssh 报错分别对应什么、用哪个参数修
  （`--ssh-user` / `--ssh-port` / `--node-ssh-ports`）。

### 测试

- 新增 4 项：探测失败要记录 stderr、失败文案带原因、探测成功清空原因、
  无原因时保持简短文案。

---

## 2.12.22 (2026-11-02)

### 修复

- **3.8 / 3.9 的 SQL 用「引号套引号」拼字符串，控制台报 `[E19119] 字符不完整`**。
  两处都用 `'"'` 拼双引号、用 `';'` 拼分号：

  ```sql
  to_char('alter procedure '||'"'||s.schema_name||'"'|| ... ||';')
  send_msg('alter table '||'"'||schema_name||'"'|| ... ||';');
  ```

  控制台解析这类字面量时会断在引号里。改用 `CHR(34)`（双引号）和
  `CHR(59)`（分号），拼出来的字符串完全一样，但不再有嵌套引号：

  ```sql
  to_char('alter procedure '||CHR(34)||s.schema_name||CHR(34)|| ... ||CHR(59))
  ```

  3.8 的四段（存储过程 / 索引 / 视图 / 触发器）全部改过。

- **数据库报的错误码被误判成「口令读不到」**。`_stdin_password_broken()` 只要
  输出里出现「错误代码 / 语法错误」就当口令没读进去。3.9 报
  `[E19119] 字符不完整` 时被这条规则命中，报告写成
  「未执行：无法从标准输入读取口令，改用 -p」，把排查方向完全带偏。
  现在只要输出里有数据库错误码（`[E数字]`），就判定语句确实执行了、口令没问题。

### 测试

- 新增 6 项：3.8/3.9 不得出现 `'"'` 与 `';'` 字面量、必须使用 `CHR(34)/CHR(59)`；
  数据库错误码不算口令问题、真口令问题仍能识别、出表格时不算口令问题。

---

## 2.12.21 (2026-11-02)

### 修复

- **多行 SQL 在部分控制台版本上执行报语法错误**。现场现象：同一条语句
  （2.3 整库存储）在控制台里手工执行返回 16 行，工具执行却报
  `[E10049 L2 C1] 字段变量或函数"c"不存在`——错误位置正好落在第 2 行开头，
  即 `count(...)` 的 `c`，说明控制台从标准输入读多行语句时把行边界处理错了。

  现在 `_candidates()` 会为多行语句额外准备一个「压成一行」的版本：先用原语句，
  失败后自动换压行版重试，日志里会记一条
  「语句执行失败，换下一种写法重试」。SQL 对空白不敏感，压行不影响语义。

  **PL/SQL 块不压行**——3.9 依赖 `end;` 与 `/` 分行，压掉会失效；这类语句
  仍走原样。

### 说明

压行是兜底，不是根因修复：控制台为什么读多行 stdin 会错位，还需要现场确认
（见随附的验证命令）。若确认是控制台版本行为，可考虑整体改为单行下发。

### 测试

- 新增 3 项：多行语句必须有压行兜底、PL/SQL 不压行、单行语句不受影响。

---

## 2.12.20 (2026-11-02)

### 修复（现场：控制台只打横幅，报告却给出 0 值或 SQL 片段）

现场一条语句执行后，控制台只输出横幅和 `SQL>` 回显就退出了，没有结果表。
由此引发三个问题：

- **「未执行」的原因里混进了 SQL 片段**。`_run_part` 失败时把整段原始输出
  `output[:300]` 直接当错误原因，于是报告结论变成
  「未执行：XuguDB Linux Console GA V2.2.15 … SQL> select d.db_name …」。
  新增 `parser.error_summary()`：先去掉横幅与回显，再挑出带错误字样的那一行，
  结论里只剩「错误代码: E19132, 语法错误」这种有效信息。

- **「查询没执行」被当成「查询成功但 0 行」**。`parse()` 把「清掉横幅和回显后
  什么都不剩」当作合法空结果，于是 2.3 输出「整库存储合计约 0.00 GB」并判正常——
  比报错更危险。现在 `TableData` 增加 `no_result` 标记：只有控制台明确报了
  「0 行」（`Total 0 records.` / `(0 rows)` / `影响行数: 0` 等）才算空结果，
  否则判失败。同时补齐 `_ROW_COUNT` 对 `Total N records.` 的识别——
  原来这条正则漏了，真正的空结果反而被判成解析失败。

- **2.3 会同时给出「整库 0.00 GB」和「堆表 170.25 GB」**。没取到的子项被当成 0
  参与展示。现在缺失的子项不参与明细，合计缺失时写「整库存储未获取到」并判警告。

- **口令明明验证可用，错误信息却说读不到口令**。`_stdin_pw is True` 时抛出的仍是
  `StdinPasswordError`，报告写「未执行：无法从标准输入读取口令，改用 -p」，
  把排查方向带偏。改为「口令已通过标准输入验证，本语句执行失败：<detail>」。

### 测试

- 新增 6 项：横幅-only 判 no_result、真实空结果仍正常、非表格输出不算错误、
  错误摘要剔除横幅与回显、端到端确认结论里不含 SQL/横幅/0.00 GB。

---

## 2.12.19 (2026-11-02)

### 修复（没数据却判「正常」）

- **3.5 节点连接情况**：取不到会话明细时返回 `ok`，文案却写「请人工执行会话查询确认」——
  报告里「正常」和「需人工确认」并存。改为 `skip`（未执行），文案改为「无法判断…」。

- **3.11 数据文件检查**：解析失败时同样返回 `ok`。改为 `skip`。

- **3.4 内存使用情况**：其余指标正常、只有 SWAP 解析不到时返回 `ok` +「请人工确认」。
  SWAP 是本项的判断维度之一，没取到就不能整体判正常，改为 `warn`。

### 修复（数字虚报）

- **3.3 重点参数检查的采集计数会虚报**。`zip(PARAM_ORDER, tables)` 按短的截断，
  子项没传全时多出来的参数根本不进 `values`，于是只拿到 2 个也报「已采集 17 个」。
  现在补齐空值再计数，正确输出「已采集 2/17 个重点参数」并判警告。

### 清理（定义了却从未生效的常量）

- 删除 `GSTORE_SIZE_MB`、`MEM_TOP_N`、`UNIQUE_ERR_WARN`、`SGA_USAGE_WARN`。
  这 4 个常量在代码里从未被引用：`GSTORE_SIZE_MB` 看着能改 gstore 大小，
  实际 SQL 里写死 `count(*)*8/1024`；`UNIQUE_ERR_WARN` 与 `files.ERR_REPEAT_WARN`
  重复（后者才是生效的那个）。留着只会误导后来改代码的人。

- `BINLOG_LAG_WARN` 加入 `config.json` 可配置项——这类阈值依环境而定。

### 文档

- README 阈值表改为从代码生成，避免手改漂移；并给 6 个**没有厂商规范或需求依据**的
  阈值标注「经验值」（`TABLE_COUNT_WARN`、`SESSION_COUNT_WARN`、`SESSION_CONCENTRATE`、
  `SESSION_MEM_WARN_MB`、`LICENSE_WARN_DAYS`、`BACKUP_KEEP_DAYS`），
  说明这些是按常见规模估的，接入新环境应按实际调整。

### 测试

- 新增 4 项：3.5 无数据判未执行、3.11 解析失败判未执行、3.4 缺 SWAP 判警告、
  3.3 只传部分参数时计数正确。

---

## 2.12.18 (2026-11-02)

### 修复（判定口径与措辞）

- **3.16 BINLOG 同步的阈值定错了**。原来 `BINLOG_LAG_WARN = 50`，
  是按「批量同步」的直觉设的；而 BINLOG 是**实时同步**，正常应追平到 0。
  现场 8 个分区各落后 1 个变更日志文件，报告却写「未超过阈值 50，同步无明显积压」——
  与运维判断正好相反。阈值改为 **1**，且条件由 `>` 改为 `>=`：
  落后 ≥1 个文件即判警告。

  措辞也改了，不再出现「无明显积压」这种和前面「8 个分区存在落后」自相矛盾的话：

  ```
  8 个分区均落后 1 个变更日志文件。最大差值 1，已达到阈值 1。
  BINLOG 为实时同步，正常情况下应追平到 0；存在文件级落后说明同步任务没跟上，
  建议检查下游同步链路与任务运行状态。
  ```

  另外：所有分区落后量一致时不再逐条罗列（原来 8 个一样的分区要列 6 行）。

- **3.6 把「运行中」当成「等待」**。SQL 过滤 `state > 0`（非空闲），
  其中 `state = 1` 是**运行中**，不是等待。原文写「共有 51 个线程处于等待状态
  （运行中 49、RPC读取等候数据 2），以 IO / 消息等待为主」——49/51 是运行中，
  却被说成「以等待为主」。现在分开表述：

  ```
  共 51 个非空闲线程（运行中 49、等待中 2：RPC读取等候数据 2），
  等待集中在 IO / 消息收发，属正常现象。
  ```

  检查项描述也从「统计处于等待中的线程」改为「统计非空闲线程（运行中与各类等待）」。

### 测试

- 新增 1 项：落后 1 个文件必须判警告（原阈值 50 下会判正常）。
- 更新 2 项：3.16 警告文案断言、3.6 措辞断言。

---

## 2.12.17 (2026-11-02)

### 修复（现场报告暴露的问题）

- **日志文件读不了时静默退到 journalctl，报告看不出统计不完整**。
  现场 `/var/log/messages` 是 `root:root 640`，巡检账号 `xugu` 读不到：
  `_syslog_files()` 能列出文件（`isfile`/`getmtime` 不需要读权限），但打开全部失败，
  于是回落到 `journalctl -n 200`。报告只写「日志来源：journalctl」，
  读者完全不知道只统计了最后 200 行，也看不出本应有 37 个轮转文件。

  现在两种情况都会说明原因：

  ```
  日志来源：journalctl（1 个日志文件无法读取，可能权限不足，仅统计 journalctl 最近 200 行）
  ```

  连 journalctl 也不可用时直接标需人工补充并点明「可能权限不足，建议用有权限的账号重跑」。
  部分文件读失败时也会注明「另有 N 个日志文件无法读取，未纳入统计」。

- **3.17 把「没备份」和「没连上」合并成一句**。原文「其余 2 个节点未发现有效备份或未检查」，
  与 3.11 显示远程执行成功相矛盾，运维无法判断该去查备份还是查 SSH。
  现在按原因分开：`其余节点：1 个未找到备份文件、1 个因 SSH 不可达未检查`。

### 现场验证（2.12.16 实测）

`run.sh` 启动正常、口令走标准输入、多节点 `sh -s` 正常、3 台节点远程执行成功、
21 项 59 条语句 4.1 秒完成。CRLF 问题已确认修复。

### 测试

- 新增 2 项：日志读不了时回落要说明原因、连 journalctl 都没有时标需人工补充。
- 更新 1 项：3.17 的「其余节点」断言改为校验分原因表述。

---

## 2.12.16 (2026-11-02)

### 修复（严重：2.12.12–2.12.15 的包在 Linux 上无法启动）

- **`run.sh` 被打包成 CRLF，Linux 上直接启动失败**：

  ```
  $ ./run.sh
  /usr/bin/env: "bash\r": 权限不够
  ```

  shebang 变成 `#!/usr/bin/env bash\r`，内核找不到名为 `bash\r` 的解释器。
  权限位是对的（`-rwxr-xr-x`），是行尾的问题。

  **根因**：在 Windows 上用 `Path.write_text()` 改文件，默认 `newline=None`
  会把 `\n` 翻译成 `os.linesep`（`\r\n`）。2.12.12 那次把 run.sh 的
  「Python 3.8+」改成 3.7+ 时，整个文件就被转成了 CRLF。
  实际受影响的不止 run.sh——**29 个文本文件全部变成 CRLF**（.py 带 CRLF 仍能跑，
  所以一直没暴露），已全部转回 LF。

  **影响版本**：2.12.12、2.12.13、2.12.14、2.12.15 的发布包在 Linux 上都不能启动。

### 自测

- 新增「换行符」项：打包清单里的文本文件不得含 `\r\n`，`.sh` 的 shebang
  必须是 `#!` 开头且不带 `\r`。二进制文件（docx、xgconsole）排除在外。
  自测 13 → **14 项**。
- 新增 2 项单元测试：源码层与**归档层**（真实打包后从 tar/zip 里读回字节）都检查 LF。
- 回归验证：把 run.sh 改回 CRLF，自测立刻报
  「CRLF：run.sh；shebang 异常：run.sh」。

---

## 2.12.15 (2026-11-02)

### 修复

- **`--output` 路径不可用时直接抛堆栈**。指向一个已存在的文件时，
  跑完 21 项才在写报告阶段抛 `FileExistsError`，用户看到的是一段 traceback，
  既浪费几分钟也看不出哪一步出错。现在启动时预检：不可用则打印
  「错误：输出目录不可用（路径）：原因」并以退出码 2 结束。

### 测试体系（这次的重点）

问题不在某一个 bug，而在**检查方式是被动的**：之前的修复都来自「用户问到哪查到哪」，
`host.py` 在出问题前一个测试都没有，bug 就堆在零覆盖的地方。

新增 `tests/test_resilience.py`（**44 项故障注入**），把「外部输入 × 失败模式」
列成矩阵自动跑，不再依赖临时想起来：

| 边界 | 覆盖的失败模式 |
|---|---|
| 文件读取 | 不存在、无权限、二进制垃圾、空文件、NUL 字节、2MB 单行 |
| 外部命令 | 命令缺失、超时、OSError、非零退出 |
| 系统日志 | 空目录、不可读、损坏 `.gz`、轮转命名、6 个月截断、字节预算 |
| 安装目录 | 目录不存在、无 SETUP、ini 损坏 |
| 输出解析 | 空、乱码、截断表格、200 列超宽行 |
| SQL 覆盖 | 文件缺失、非 JSON、结构不符 |
| SSH | ssh 缺失、超时、异常主机名 |
| 命令行 | 非法编号、输出目录不可用、config.json 损坏（含正常配置的反例） |
| 报告 | 0 结果、5000 行大表导出 CSV、emoji 与 `<&>` 特殊字符 |
| 端到端 | 半数语句失败、全量乱码、全部失败、空报告渲染 |

另有静态扫描脚本核对「触碰外部资源却没被 try 保护」的调用点，
逐个确认是安全的（`is_file()` 不抛异常等）。

### 说明

写这批用例时又抓到 2 个**我自己写的空转测试**：`_load_config` 收的是目录，
我却传了文件路径，函数直接返回 `{}` 也算通过。已改为真实调用，并补一条
「配置正常时必须真读到」的反例——**没有反例的正向断言不可信**。

---

## 2.12.14 (2026-11-02)

### 修复

- **损坏的 `.gz` 会让整轮巡检崩溃**。`gzip` 读到被截断的压缩流会抛 `EOFError`，
  而 `_syslog()` 只捕获了 `OSError`。主机信息又是在单项隔离之外调用的
  （`Report(host_info=hostinfo.collect())`），所以 `/var/log` 里一个轮转中的
  半成品 `.gz` 就能让整份报告生不出来。现在单个文件异常只跳过该文件。

- **主机信息九项没有隔离**。`collect()` 直接串起九个探测函数，任一抛异常即中断。
  改为逐项 try/except，失败项标「采集异常：类型: 消息」并置为需人工补充，
  其余照常出结果。

- **漏掉 Debian 系轮转命名**。上一版只认 `messages-*` / `syslog-*`（CentOS 的
  dateext 风格），而 Debian/Ubuntu 用 `syslog.1`、`syslog.2.gz`。补上
  `messages.*` / `syslog.*`，两种命名都覆盖；同一文件被多个模式命中时按路径去重。

- 修一个自己引入的顺序错误：`_syslog_files()` 返回 `(path, mtime)` 而调用方按
  `(mtime, path)` 解包，异常被 `except Exception` 吞掉后表现为「日志来源：需人工补充」。
  已统一为 `(mtime, path)`。

### 测试

- 新增 3 项：损坏 `.gz` 不影响其它文件、Debian 风格 `syslog.1` 可读、
  `collect()` 单项失败被隔离且其余八项正常。
- 版本 2.12.14，323 项测试。

---

## 2.12.13 (2026-11-02)

### 修复

- **只读 `/var/log/messages`，完全不看轮转文件**。现场按天轮转（`messages-20260925`
  ~ `messages-20261030`，37 个文件），当前 `messages` 只有当天——报告声称「近 6 个月」，
  实际只统计了一天。需求里的 `grep -i err /var/log/messages` 本身只覆盖当前文件，
  与「近 6 个月」的目标在启用轮转的机器上是矛盾的。

  现在按文件逐个扫描，从新到旧：`messages`、`messages-*`、`syslog`、`syslog-*`，
  含 `.gz` 轮转文件；只取修改时间在 6 个月内的（`SYSLOG_MONTHS`），
  最多 400 个文件（`SYSLOG_MAX_FILES`）。报告第一行写明来源：

  ```
  日志来源：29 个文件（2026-09-26 ~ 2026-11-02）
  ```

  32 MB 预算改为**跨文件累计**；单个文件超过剩余预算时只读尾部，并同样标记为
  「仅统计最近的部分」——之前只在跨文件耗尽时才提示，单文件被截断是静默的。

### 说明

没有采用「按时间段切分查询」：日志文件本身已经按时间轮转，文件名就是时间段，
逐个文件从新到旧扫描即可，不需要再切。对文本文件也不存在真正的「按时间段查询」，
只有顺序扫描。

### 测试

- 新增 3 项：轮转文件一起统计、`.gz` 轮转文件可读、超过 6 个月的旧文件跳过。
- 修复过程中误删了 `_excerpt()`（替换区间把它包进去了），由测试立即暴露。

---

## 2.12.12 (2026-11-02)

### 修复（上生产前的安全与稳定性审查）

- **系统日志整份读入内存，可能把巡检进程自己 OOM 掉**。`_syslog()` 原来
  `handle.read()` 读完整份 `/var/log/messages` 再 `splitlines()`，内存约为文件
  大小的 5 倍——实测 101 MB 日志占用 **498 MB**、耗时 10.5 秒。生产机保留
  「近 6 个月」时文件常达数百 MB。
  改为流式逐行统计：内存只与「每类保留的展示条数」有关。同一份 101 MB 日志
  现在峰值 **0.1 MB**。超过 **32 MB** 时只读尾部（日志按时间追加，旧记录不如
  新记录重要），并在报告里注明「仅统计最近的部分」。
  附带修正：默认参数 `limit=MAX_LOG_CHARS` 在函数定义时求值，改成运行时读取，
  否则调整上限不生效。

- **远端命令里的口令未转义，可导致远端命令执行**。`-p '{password}'` 直接插值，
  口令含单引号时远端 shell 会截断并执行后面的内容——`x'; id; echo '` 会让目标
  节点真的跑 `id`。stdin 变体做了转义，`-p` 变体漏了，两处写法不一致。
  新增 `_sh_quote()`，口令、用户名、端口统一转义；`find` / `ls` / `wc` / `test`
  里的目录路径也一并加引号（通配符 `*` 保持不加引号，否则不展开）。

- **SSH 主机密钥完全不校验**（`StrictHostKeyChecking=no`），中间人可冒充集群
  节点接收 SQL 与口令。改为 `accept-new`：首次自动记录，之后密钥变更拒绝连接，
  仍然不需要交互。

### 文档

- run.sh 提示「Python 3.8+」，与 README 的 3.7+ 不一致；代码未用 3.8 语法，
  统一为 3.7+。
- README 补充「系统日志的读取上限」与远端命令转义说明。

### 测试

- 新增 6 项：`_sh_quote` 的 POSIX 往返（含 `'`、`;`、`$()`、反引号、空格）、
  空串、远端脚本里口令必须是一个 token（`-p` 与 stdin 两条路径）；
  日志截断只统计尾部、小文件不出现截断说明。
- `test_host` 改为写真实临时文件再跑（原先把 `_read` 打桩，测不到流式逻辑）。
- 回归验证：把 `-p` 改回未转义写法，`test_password_stays_one_token` 确实失败。

---

## 2.12.11 (2026-11-02)

### 文档

- **`SQL清单.md` 与实际执行的 SQL 脱节，6 处未同步**。这份文件标称「逐条清单」，
  但实际比对（按代码块整条规范化后比对）发现：
  - 2.3 缺 **二级分区表存储**、**二级分区索引存储** 两条（需求12 新增，从未收录）；
  - 2.3 行外大对象存储写的是 `order by count(*)*8 desc`，代码实际是 `order by d.db_name`；
  - 3.3 缺 **max_task_mem**（需求16 新增）；
  - 3.13 慢SQL 仍是旧的 `select count(*) from sys_all_slowsql_log`，
    需求16 第3条已改为按 `nodeid, db_name, user_name` 聚合；
  - 3.15 的 LEFT JOIN 缺 `db_id` 关联，需求16 第4条改过（去重复）。

  已按代码实际内容逐条更正，现 66 条全覆盖。

### 自测

- 新增「SQL 清单」项：把 `SQL清单.md` 里的 ```sql 代码块规范化后与代码中的
  每条 SQL 整条比对，缺一条即失败。自测从 12 项扩到 **13 项**。
- 比对方式特意没用子串包含：`show max_task_mem` 是 `show max_task_mem_OLD`
  的子串，用 `in` 判断时改坏了也照样通过（实测确认），必须按代码块精确匹配。

---

## 2.12.10 (2026-10-30)

### 修复

- **操作系统日志的异常不进巡检结论**。4 主机与系统环境 不属于 21 个检查项，
  不计入合计、不参与状态判定，`_summary()` 只看那 21 项。实测：21 项全正常、
  操作系统日志里有 `Out of memory: Killed process` 时，总体结论仍是
  「各项检查结果均正常，数据库整体运行状态良好」——OOM 杀进程这种信号
  只躺在 4.1 的正文里，很容易被漏看。

  现在 `HostItem` 增加 `alert` 字段，`_syslog()` 在命中 oom 时填上，
  `_summary()` 把它拼到总体结论末尾：

  ```
  本次巡检各项检查结果均正常。 另需注意：操作系统日志中发现 oom 记录，
  数据库进程可能因内存不足被强制终止，建议优先排查系统内存与数据库内存配置。
  ```

  有告警时不再说「数据库整体运行状态良好」，避免自相矛盾。

- **只升级 oom，不升级 err / failed**。err 类含 rasdaemon 的 `error=0` 追踪噪声
  （上一版刚处理过），failed 也可能是无关服务的启停失败；把这两类写进结论会
  让结论失去区分度。oom 语义明确且后果严重，值得点名。

### 测试

- 新增 5 项：oom 设置 alert、err/failed 不设置、结论追加告警、
  有告警时不说「整体良好」、无告警时结论保持原样。

---

## 2.12.9 (2026-10-30)

### 修复

- **系统日志三类分类会重叠，报告没有说明**。`failed` / `err` / `oom` 是三条
  独立规则跑同一份日志，一行可能同时命中多个——例如
  `oom-killer: reclaim failed after 3 tries` 会同时计入 failed 和 oom。
  4 行日志可能出现 2 + 1 + 2 = 5 条，读者相加会对不上。
  现在检测到重叠时追加一行「命中 N 行（上述分类可重叠，同一行可能计入多个类别）」，
  N 是去重后的实际行数。

### 测试

- 新增 2 项：重叠时给出唯一行数、不重叠时不出现该说明。

---

## 2.12.8 (2026-10-30)

### 修复

- **操作系统日志的展示截断，把「为什么这行算 err」截没了**。每条日志只取前
  160 字符，而 rasdaemon 的 `block_rq_complete` 追踪记录常超过 200 字符，
  命中的 `err` 落在 160 之后，报告里只剩一串和 err 无关的内容——现场就是这样
  「err：45 条，但一条 err 都看不见」。
  现在按命中位置取窗口，并在截断处加 `…`：

  ```
  …: 0.192605: block_rq_complete: ... 18446744073709551615 error=0 nr_sector=8
  ```

- **补一句筛选口径说明**。有 err 命中时追加：
  「以上按关键字筛选，err 类包含 error、errno 等字样；若命中行来自 rasdaemon
  等追踪日志，多为字段名（如 error=0），并非真实错误。」
  rasdaemon 的 block I/O 追踪记录里 `error=0` 表示无错误，被计入 err 会误导。

### 测试

- 新增 `tests/test_host.py`（11 项，此前 host.py 完全没有测试）：
  短行原样、命中在截断点之后仍可见、无命中时正常截断、计数与展示一致、
  err 规则的正反例（`kernel_err` 不该匹配、`block_rq_complete` 不该匹配）、
  oom 词边界、口径说明的出现与不出现。
- 回归验证：把展示改回 `line[:160]`，`test_counts_and_excerpt_agree` 确实失败。

---

## 2.12.7 (2026-10-30)

### 修复

逐项核对 21 个检查项的描述与实现，发现 7 处描述没跟着需求变更走：

- **3.3**：「重点校验哈希内存、**单次分配**与 SGA 之间的相互约束」——需求16 第 1 条
  明确要求去掉「max_malloc_once 介于哈希内存与 SGA 之间」的判断，实现早就删了，
  描述还留着。改为「重点校验 max_hash_mem 与 system_sga_mem 的大小关系」。
- **3.4**：写「五个维度」，实际只有 4 个子项；又写「SGA 峰值是否接近
  system_sga_mem、max_hash_mem」，实际只对 `max_hash_mem` 判定
  （`SGA_PEAK_RATIO_WARN`）。改为「四个方面」并只提 `max_hash_mem`。
- **3.5**：只写「查看各节点活动会话」，没提需求3 第6条新增的
  各库连接数与节点连接分布。已补。
- **3.7**：没写「累计计数、只比增量」这个关键口径——正是之前误报的原因。已补。
- **3.11**：没写 `show dir` 是逐节点执行的。已补。
- **3.13**：写「日志类查询限定最近 6 个月」，但慢SQL 查询按节点/库/用户聚合，
  没有时间过滤。改为「错误日志、事件日志与跟踪日志的查询限定最近 6 个月；
  慢SQL 按节点、库、用户聚合计数」。
- **3.2**：描述没提第二个子项 `show default_copy_num`。已补。

### 修复（报告结构）

- **3.2、3.12 的子项完全没有标题**，报告里是两张表直接叠在一起，
  读者不知道第二张是什么（3.2 是 `show default_copy_num`，3.12 是
  `show temp 初始尺度`）。补为「存储状态分布 / 默认副本数」、
  「TEMP 数据文件 / 默认临时表空间尺度」，与 3.1、3.5、3.11 等保持一致。
  3.13 的空标题是「延续上一小节」的分组写法（7 条查询归入 5 个小节），保持原样。

### 测试

- 新增 7 项：多子项检查必须每个子项都有标题；3.2/3.12 标题固定；
  3.3 不得再提「单次分配」；3.4 说「四个方面」且只对 max_hash_mem；
  3.5 提连接数与分布；3.7 提累计与增量；3.11 提节点。

---

## 2.12.6 (2026-10-30)

### 修复

同一类问题（文案里的数字没跟着数据变）又查出 5 处，全部修正：

- **SQL 条数写 65 / 58，实际 66 / 59**。需求16 给 3.3 加了 `max_task_mem`，
  数据库查询从 58 变 59，合计从 65 变 66；README 4 处、`SQL清单.md` 标题 1 处
  都没跟着改。程序自己的 `--dump-sql` 输出是「已导出 66 条 SQL」，以它为准。
- **单元测试项数写 190，实际 285**（本次改动后 286）。
- **`htmlgen._table_html()` 自己写死 `limit=100`**，而 docx 侧用的是
  `report.ROW_EXPORT_LIMIT`。改常量时 HTML 不会跟着变，两份报告的截断行为会不一致。
  改为引用同一常量。
- **3.17 的描述写「最近 3 天内」**，但天数可由 `--backup-days` 调整。
  补上「（天数可用 --backup-days 调整）」。
- **README「判定原则」不完整**：只写了四级，没提第五种状态「未执行」；
  「建议」清单漏了 2.11.0 新增的「`data_buff_mem` / `system_sga_mem` 明显低于参考值」。

### 自测

- 新增「README 数字」项：校验 README 里写死的检查项数、SQL 总数、
  数据库查询数、文件类命令数、单元测试项数，与实际计算值逐项比对。
  这类错误已经出现四次（25 个文件、16 个参数、65 条 SQL、190 项测试），
  只能靠机器盯。
- 新增 1 项单元测试：HTML 的截断上限必须等于 `ROW_EXPORT_LIMIT`。
- 自测从 11 项扩到 **12 项**。

---

## 2.12.5 (2026-10-30)

### 修复

- **3.3 的描述写「16 个重点参数」，实际是 17 个**。需求2 列了 16 条，
  需求16 第 2 条又新增 `max_task_mem`（`max_malloc_once` 本来就在那 16 条里，
  属重复提及），累计 17 条；描述里的数字没跟着改，与结论里的
  「已采集 17 个重点参数」自相矛盾。现在描述用 `len(PARAM_ORDER)` 生成，
  以后增减参数不会再漂。
- **「已采集 N 个」用的是常量而不是实际取到的个数**。老版本缺
  `max_task_mem` 这类参数时，同一句话会既说「已采集 17 个」又说
  「未获取到参数：max_task_mem」。现在缺项时写作「已采集 14/17 个重点参数」，
  表格对应行的「当前值」列显示「未获取」。

### 测试

- 新增 2 项：描述里的个数与 `PARAM_ORDER`/`PARAM_SPECS`/`parts` 三者一致；
  缺项时计数按实际取到的算。
- 回归验证：把描述改回「16 个」、计数改回常量后，两条测试都失败。

---

## 2.12.4 (2026-10-30)

### 修复

- **stdin 口令被误判为「控制台不支持」**。3.13 的日志查询里有
  `err_code as "错误代码"` 这个列别名，控制台会把整条语句回显成
  `SQL> select err_code as "错误代码" ...`；而 `_STDIN_PW_ERROR_HINTS`
  对**全文**匹配关键字，于是把「查询成功」判成了「口令没读到」，
  无谓地把口令退回到命令行——正是上一版花力气消除的暴露面。

  三个判据收紧：
  1. 输出里有表格边框（`+---+`）就认为语句确实执行出结果，直接不算失败；
  2. 匹配关键字前先排除控制台回显行（`SQL>` 前缀，以及属于该 SQL 的续行）；
  3. 新增 `_password_executed()`：只有「口令本身被当成一条语句执行」才是最直接的证据。

- **验证过 stdin 可用后不再退回**。原先只要后续任一语句出错都会触发退回；
  现在 `_stdin_pw is True` 时直接抛错，把问题留给该语句本身
  （失败会标成「执行异常」或「未执行」），不再牺牲口令的传递方式。

### 测试

- 新增 5 项：3.13 回显含列别名（有表格/无表格两种）、口令被当语句执行、
  验证通过后不再退回。
- 回归验证：移除回显过滤后，`test_echo_without_table_is_not_failure` 确实失败。
  注意「有表格」那条用例被边框判据短路，单靠它测不到回显过滤，所以补了无表格的用例。

---

## 2.12.3 (2026-10-30)

### 变更

- **降级提示不再插在进度行中间**。原来在 `XgConsole.run()` 里直接 `print`，
  而进度行由并发任务输出，提示会挤在 `[2/21]` 和 `[3/21]` 之间，把排版打断，
  也看不出说的是本机还是某个节点。
  现在只记录原因（`XgConsole.stdin_fallback_reason`），巡检结束后由
  `Report.notices` 统一输出：

  ```
  注意（不影响本次结果）：
    · 本机控制台（127.0.0.1）：未从标准输入读取口令（把口令当 SQL 执行了），
      触发输出：错误代码：E1002 语法错误；已退回 -p 传参，口令会出现在进程命令行
  ```

- **提示里标明来源**：本机控制台带主机地址，远程 `sh -s` 退回逐节点点名
  （`节点 203.0.113.151：不接受 ssh 标准输入（sh -s）…`），不再是一句笼统的话。
- **带上触发输出**：新增 `StdinPasswordError` 携带命中失败关键字的那一行，
  便于判断是真不支持，还是查询本身报错被误判（后者会导致口令不必要地落到 argv）。
- 非口令类错误（如超时）不再被写成「控制台不支持 stdin」，改为
  「用标准输入传口令时出错：…」，避免把排查引向错误方向。

### 测试

- 新增 6 项：退回时不打印、原因含触发输出、非口令错误单独措辞、
  本机提示含主机、远程提示点名节点、无降级时不产生提示。

---

## 2.12.2 (2026-10-30)

### 修复

- **单项异常会中断整轮巡检，导致零产物**。`run_item()` 的结果由
  `future.result()` 直接取出，没有 try/except；任何一项的判定函数抛异常
  （换版本后列数、字段名变动时最容易索引越界），整轮就会崩掉——
  前面跑完的 20 项全部作废，报告、JSON、日志一个都不生成，用户看到的只是一段栈。
  现在单项异常被降级成该项目的 `fail`，结论写「执行异常，本项未得出结论：
  IndexError: ...（checks.py:1234）」，其余项照常出结论，报告结构保持 21 项。
- **`--only` / `--skip` 写错编号会静默产出 0 项报告**。`select_plan()` 过滤后
  得到空列表，程序照常生成一份没有任何检查项的「正常」报告。现在启动前校验，
  列出不存在的编号与可用编号后以退出码 2 结束。
- **同一分钟内重复运行会互相覆盖报告**。文件名时间戳只到分钟，
  且无唯一性检查。现在 docx/json/html 任一已存在就加 `_2`、`_3` 序号。
  注意没用 `Path.with_suffix` 拼后缀——主机名自带点号（127.0.0.1），
  最后一段会被当成后缀替换掉。
- **随包 `config.json` 里两个安全开关仍是 `false`**。2.10.3 把默认值改成 true，
  但发布的 `config.json` 没同步，且说明文字还写着「填 true 开启」。
  `_load_config()` 以配置为准，等于**所有新解包用户实际都是关闭状态**。
  已改为 `true` 并更正说明。

### 测试

- 新增 10 项：单项异常隔离（串行 + 并发）、编号校验（拼错/正常/--skip）、
  报告名序号（第 2、3 次运行、含点主机名、仅 json 占用同名）。
- 三项修复都做了回归验证：把代码改回旧行为后，对应测试确实失败
  （P0 两条报 ERROR、P2 两条报 FAIL），不是空转。

---

## 2.12.1 (2026-10-30)

### 修复

- **zip 包在 Linux 上解压会丢可执行位**。`ZipInfo.from_file()` 在 Windows 上
  把 `create_system` 置 0（FAT），Linux 的 `unzip` 遇到非 Unix 宿主时不读
  `external_attr`，改用 DOS 只读位 + umask 推导，于是 `run.sh` 与两个
  `vendor/xgconsole` 解压出来是 644，用户 `./run.sh` 直接 `Permission denied`。
  现在显式置 `create_system = 3`，28 个条目全部按归档里的 755/644 还原。
  这个问题在 Windows 上验证不出来——MSYS 的 `unzip` 用 NTFS 启发式伪造权限，
  连本应为 644 的 `.py` 也显示 755，所以只能靠断言字段锁住。

### 文档

- README 目录树写「25 个文件」，实际 28 个，且漏列 `CHANGELOG.md`。已改正。

### 测试 / 自测

- 新增 `tests/test_package.py`（4 项）：zip 全部条目 `create_system == 3`、
  可执行位为 755 且普通文件为 644、中文文件名带 UTF-8 标志位、
  zip 与 tar 逐字节一致。已验证移除 `create_system = 3` 会失败。
- 自测从 10 项扩到 **11 项**，新增「README 文件数」：校验声明的文件数与
  打包清单一致，且清单里每个文件都出现在**目录树代码块**中。
  注意不能在整篇 README 里找文件名——`CHANGELOG` 等词在正文另有出现，
  那样从目录树删掉也照样通过（实测确认过），等于空转。

---

## 2.12.0 (2026-10-29)

### 新增

- **`--max-runtime`（总时长上限）**：超时后不再启动新的检查项，已跑完的照常出结果，
  未跑的标为「未执行：超过总时长上限 N 秒」。报告结构保持完整（21 项都在），
  日志里会记「因超过总时长上限，X 项未执行」。默认 0 = 不限制。
  也可写在 `config.json` 的 `max_runtime`。
- **`--help` 按用途分组**：连接 / 采集范围 / 目录定位 / 远程节点（SSH）/
  备份检查 / 口令安全 / 输出 / 其他。原来 30 个参数平铺一屏，现在能按场景找。

### 变更

- README 的参数表同步分节，新增「口令安全」小节（原来 4 个安全开关混在「输出与调试」里）。

### 测试

- 新增 4 项：超时后项目被标未执行且报告仍为 21 项、`max_runtime=0` 不限时、
  `--max-runtime` 解析与默认值。

---

## 2.11.0 (2026-10-29)

### 修复

- **`--only 3.3` / `--only 3.4` 会丢掉 12.10.13 的规则**。`PLAN_DEPENDS` 只有一层，
  3.4 → 3.3 之后不再往下找 2.1，导致 `show db_kernel` 没执行、`shared["db_version"]` 为空，
  两条版本相关规则静默不生效。现在改为传递闭包，并补上 `3.3 → 2.1`。
- **`data_buff_mem` / `system_sga_mem` 只看上限**。原来只在「超过物理内存 80%」时报警，
  内存很大而缓冲池配得极小时不吭声（现场 522 GB 内存配 256 MB 缓冲池）。
  现在低于参考值 1/4 时给「建议」。
- **`SETUP/*.ini` 里的备份路径从未被读取**。`_ini_backup_dirs()` 在 2.9.0 就写好了，
  但一直没被调用——等于需求16 第5条只做了 `--backup-dirs` 这一半。现在接入
  `evaluate_backup`，与 `--backup-dirs` 合并去重后一起扫描，检查范围里也会列出。
- **`config.json` 覆盖默认值时不提示**。2.10.3 把两个安全开关默认改成 true，
  但旧配置里存着 false，用户以为开关生效了实际没有。现在启动时会打印
  「config.json 里 remote_stdin = false，已覆盖内置默认值 true」。

### 清理

- 删除 5 个从未被调用的函数：`checks._next_section`、`files._read_text`、
  `files._trace_total`、`nodes._human_size`（`files._ini_backup_dirs` 改为接入使用）。

### 测试 / 自测

- 自测从 9 项扩到 **10 项**，新增：
  - **源码语法**：有语法错误时明确报「语法错误：report.py:355」，
    而不是抛一段 traceback 就退出（后者会让人看不出问题在哪）。
  - **死代码检测**：AST 扫「定义了但全项目没人调用」的顶层函数。
    已用注入假死函数的方式验证过确实会报错，不是空转。
- 单元测试新增 8 项：依赖传递闭包、缓冲池偏低建议、配置覆盖提示、
  ini 备份目录自动发现。

---

## 2.10.4 (2026-10-29)

### 修复

- **3.9 的日志写成「解析 0行0列/fallback」**，而报告里其实有完整的碎片率表格。
  原因是日志在 `_shape()` 整形之前打印，记到的是原始 PL/SQL 输出。
  改为整形后再写，日志里的行列数现在与报告一致。

### 测试

- 新增 1 项：3.9 的执行日志不能出现 `0行0列`。

---

## 2.10.3 (2026-10-29)

### 变更

- **`--remote-stdin` 与 `--stdin-password` 改为默认开启**。现场实测确认两者都可用：
  启动日志为「口令传递：标准输入；远程执行：标准输入 sh -s」，全程无 WARN，
  3.11 两个远程节点均显示「远程执行成功」而无「sh -s 不可用」标记。
  新增 `--no-remote-stdin` / `--no-stdin-password` 用于回退。
- `config.json` 模板里这两项默认值同步改为 `true`。

### 修复

- **stdin 口令的静默失败**：控制台若没吃下 stdin 里的口令，会把它当 SQL 执行，
  此时退出码可能仍是 0，原实现会误判为成功，后续每条查询都拿到错误结果。
  现在按输出特征（`错误代码` / `语法错误` / `error code` 等）识别并退回 `-p`。
- **3.11 本机节点的 `show dir` 仍无日志行**：上一版只给远程节点补了记录，
  本机成功路径没补，日志里少一行。
- 3.13 判异常时，非法登录记录只报条数不给建议，补上「核对来源 IP 并加强口令策略」。

### 测试

- 新增 5 项：stdin 口令语法错误识别并退回、开关默认值、`--no-*` 关闭、模板默认值。

---

## 2.10.2 (2026-10-29)

### 新增

- 远程执行若因目标节点不接受 `sh -s` 而退回「命令作为 ssh 参数」的形式，
  日志会写成「远程执行成功（sh -s 不可用，已退回参数形式）」。
  之前退回是静默的，无法确认 `--remote-stdin` 到底有没有生效。

---

## 2.10.1 (2026-10-29)

### 修复

- **3.7 丢包重发误报**。`RESEND_MSG_NUM` / `DISCARD_MSG_NUM` 是自节点启动以来的
  **累计计数**，原实现拿绝对值与 1000 比，只要集群跑得够久就必然告警。
  现场数据：节点 1 为 7,528、节点 3 为 22,197，全部被判为「超过阈值 1000」，
  而需求定义的是「**相较于上次检查增加** 1000 以上」。
  现在只比增量：首次运行只记基线并说明，后续按增量判定。
- **基线按节点存**。原来只按指标名存（`{"RESEND_MSG_NUM": 22197}`），
  多节点时后一个覆盖前一个，导致「节点 1 暴涨、节点 3 平稳」这种情况被完全掩盖。
  现在键为 `节点|指标`，读取时仍兼容旧的扁平格式。
- **执行日志漏了 3.13 与 3.17**。只有 `check` 分支写判定行，`logs` / `file` 分支没写，
  21 项里少 2 项，日志无法完整回溯。
- **`show dir` 在日志里没有任何痕迹**。多节点执行走的是 `_collect_multi_node`，
  它不写 SQL 行。现在逐节点记录耗时、字节数与结果（成功/失败/跳过原因）。

### 新增

- 启动日志记录本次的传递方式：`口令传递：标准输入/命令行参数 -p；远程执行：标准输入 sh -s/命令行参数`，
  开关是否生效一眼可见。
- 若 `--stdin-password` 已开启但控制台不支持，结束时写一条 WARN，而不是只在终端打印。

### 测试

- 新增 8 项：首次运行只记基线、绝对值不告警、增量超阈值告警、按节点分开比、
  兼容旧基线、日志覆盖 21 项、启动记录传递方式。

---

## 2.10.0 (2026-10-29)

### 新增

- **`--remote-stdin`**：远程执行改为 `ssh host sh -s`，脚本从标准输入下发。
  本机 `ssh` 与远端 `sh` 的 argv 里都不再有口令。默认关闭。
- **`--stdin-password`**：口令改为标准输入的第一行喂给 xgconsole，不再用 `-p`。
  这样连进程创建时的 execve 参数里也没有口令（`--hidden-args` 只抹运行中的
  `/proc/cmdline`，挡不住 auditd / EDR）。默认关闭。
- 两个开关都可写在 `config.json`（`remote_stdin` / `stdin_password`）。
- `_ssh_text()` 支持 `stdin_text` 参数；默认 None，其余 12 个调用点行为不变。

### 变更

- `XgConsole.run()` 降级链扩为四级：
  `口令走 stdin → -p + 隐藏参数 → -p 不隐藏 → 老版本位置参数`。
  控制台不支持 stdin 读口令时自动退回 `-p` 并打印提示，不会直接失败。
- `command_for()` 增加 `with_password` 参数；省略 `-p` 时口令作为 stdin 第一行。
- 输出会剔除 `Please input password:` 提示行**以及可能被回显的口令本身**——
  回显那条必须去掉，否则口令会跟着查询结果进报告。

### 仍存在的暴露（开关都关时）

- 远程执行：口令在本机 `ssh` 与远端 `sh -c` 的 argv 里 → 开 `--remote-stdin` 消除。
- 本机 xgconsole 的 execve 参数 → 开 `--stdin-password` 消除。
- 用 `--password` 时口令在工具自身 argv 与 shell 历史里 → 改交互输入消除。

### 未验证

- `sh -s` 是否被目标节点接受（受限 shell / ForceCommand 会拦）——已做失败回退，
  但真机行为需现场确认。
- 控制台 stdin 读口令的实际行为（顺序、是否回显）——代码按二进制里的用法说明
  （`(Enter password separately)` + `Please input password:`）实现，同样需现场确认。

---

## 2.9.7 (2026-10-29)

### 修复

- **README 对口令暴露面的描述不准确**。原文只写「口令通过 `xgconsole -p` 传入，
  会出现在进程命令行中（与多数命令行客户端一致）」，既没说清哪些进程能看到，
  也暗示这是无法规避的。实测核对后改为逐项列出：工具自身进程、本机 xgconsole、
  本机 ssh、远端 sh、远端 xgconsole 五个位置分别可见与否。

### 变更

- **本机 xgconsole 默认追加 `--hidden-args`**：该选项让控制台自己抹掉
  `ps -ef` 中的参数，口令因此不再留在本机进程列表。内置的 2.2.15
  x86_64 / aarch64 两个架构均支持（在二进制中确认存在该选项与用法说明）。
- 远程执行同样先带 `--hidden-args`，不支持再退回不带该选项的写法。
- `XgConsole.run()` 改为三级降级：`隐藏参数 → 不隐藏 → 老版本位置参数`。
  认证失败仍立即抛出，不额外重试（避免触发账号锁定）。

### 仍存在的暴露（未规避）

- 远程执行时，整条命令（含 `-p '<口令>'`）是本机 `ssh` 的一个参数，
  `ps -ef` 可见；远端 `sh -c` 同样可见。要彻底规避需改成
  `ssh host sh -s` 用标准输入下发脚本，本次未做。
- 使用 `--password` 时，口令会留在工具自身进程 argv 与 shell 历史中。

---

## 2.9.6 (2026-10-29)

### 修复

- **坏客户端被当成查询成功**：`/usr/bin/xgconsole` 常是个外壳脚本，里面指向的二进制
  被删或架构不匹配时报 `行1: /usr/local/.../xgconsole_linux_aarch64_2.1.2: 没有那个文件或目录`。
  原判定只认英文关键字，中文 locale 下这句既不命中失败关键字、又非空，
  于是被判为「成功」——错误文本会直接写进报告，也不会去试下一个客户端。
- `_FAIL_HINTS` 补齐中文与执行层错误（`没有那个文件或目录`、`未找到命令`、`无法执行`、
  `权限不够`、`连接失败`、`用户名或密码` 等），并新增 `_SHELL_ERROR`
  兜底匹配 `<程序>: 行N:` / `<程序>: line N:` 形态的 shell 报错。
- `remote_query()` 遇到「客户端本身跑不起来」时直接跳到下一个候选，
  不再对坏客户端把新老两套参数各试一遍。
- `parser._ERROR_HINTS` 同步补齐，本机执行同样能识别这类报错。

### 测试

- 新增 4 项：中文/英文外壳报错判失败、认证失败判失败、正常表格判成功、
  坏客户端被跳过后继续用下一个候选直到成功。

---

## 2.9.5 (2026-10-29)

### 修复

- **远程节点找不到 xgconsole**：原来只认 `command -v xgconsole` 和
  `<安装目录>/Client/xgconsole/xgconsole` 两个路径。现场常把客户端装成
  `xgconsole_linux_x86_64_20260521` 这类带版本号的名字，两处都命中不了，
  于是所有远程查询都失败，结论只有一句「已尝试新老两种参数，请确认账号与端口」——
  完全没有信息量，也查不出真实原因。

### 新增

- `nodes.remote_clients()`：按优先级列出候选客户端——PATH 标准名 →
  安装目录 `Client/xgconsole`、`Server/BIN`、`BIN` → PATH 中所有以 `xgconsole`
  开头的可执行文件（Python 侧去重保序，自动跳过非可执行文件与目录，不依赖 awk）。
- `remote_query()` 逐个候选 × 新老两套参数尝试，**成功后记住该客户端**，
  后续语句不再重复探测；失败时把尝试过的客户端名和最后一次返回内容写进结论。
- `--check-nodes` 每个节点多打一行 `xgconsole：<路径>（另有 N 个候选）`，
  远程执行失败时先跑这个就能定位。

### 其他

- 修正 `_report_nodes` 的 docstring 被一行赋值语句挤到下面、导致 `__doc__` 为空的问题。
- 删除已被 `remote_clients` 取代的 `remote_client()`（无引用）。

---

## 2.9.4 (2026-10-29)

### 修复

- **3.5.1 当前会话情况缺小节标题**：需求要求 3.5 细分为 3.5.1 当前会话情况、
  3.5.2 各库连接数、3.5.3 节点连接分布，但第一段的 label 是空字符串，
  渲染时不出三级标题，导致章节编号错位（3.5.1 变成「各库连接数」，
  会话表直接挂在 3.5 下没有小标题）。

### 测试

- 新增 2 项断言：3.5 三个子项必须有标题；3.3 各参数段必须有 label
  （参数表的「建议值」按 label 查表，缺 label 会静默变空）。

---

## 2.9.3 (2026-10-28)

### 变更

- **进度严格按章节顺序输出**：并发执行时，某项先完成但前面还有未完成的，先暂存，
  等前面的完成后按顺序一起输出。既保持顺序，又不丢实时性（顺序一到就立即显示）。

---

## 2.9.2 (2026-10-28)

### 修复

- **进度输出排版错乱**：2.7.0 起用「先打印半行、结束补耗时」的两阶段输出，
  并发下多个任务同时开始，半行挤在一起，末尾只剩孤立的 `3.58s`。
  改为**完成时一次性打印完整行**（`· [3/21] [2.3] 数据库存储统计  0.42s`），
  顺序按实际完成先后；需要严格章节顺序时用 `--concurrency 1`。

---

## 2.9.1 (2026-10-28)

### 修复

- **版本号取错源**：12.10.13 的规则判断原先从 `show version` 取版本，
  但该语句的首行是**客户端**版本（`XuguDB Linux Console GA V2.2.15`），
  正则第一个匹配到 `2.2.15`，导致 `(2,2,15) < (12,10,13)`，新规则永远不触发。
  改为从 `show db_kernel` 取（返回 `12.8.5-20260521-x86_64`，是纯数据库内核版本）。

---

## 2.9.0 (2026-10-28)

### 新增

- **3.3 增加 `max_task_mem`**：参数总数 16 → 17。
  12.10.13 及以上版本按新规则校验：`max_task_mem` 应为 0、`max_malloc_once` 不超过 2047，
  不符合判「建议」。低版本不触发，避免误报。版本号取自 2.1 的 `show version`。
- **`--backup-dirs`**：备份不在 `Server/BACKUP` 时指定额外目录（绝对路径，逗号分隔），
  报告里的「检查范围」会列出实际扫描的路径。

### 变更

- **3.13.4 慢 SQL** 改为按节点/库/用户聚合计数，不再只给一个总数。
- **3.15 用户权限** SQL 补上 `db_id` 关联条件：`sys_users` 按库隔离，
  原语句只按 `user_id` 关联，跨库同 id 用户会导致同一授权记录重复出现。
- 3.3 描述删掉「max_malloc_once 介于哈希内存与 SGA 之间」——该说法无官方依据，
  与代码里「按需设置、不设硬性区间」的判定也不一致。

---

## 2.8.0 (2026-10-28)

### 新增

- **阈值可配**：8 个判定阈值可写在 `config.json` 的 `thresholds` 段，启动时提示实际生效项。
  类型不符或空值自动忽略，保留默认值。
- **`--only` / `--skip`**：只跑或跳过指定检查项，复检场景不必全量。
  依赖自动补齐——`--only 3.17` 带上 3.1，`--only 3.4` 带上 3.3。
- **config.json 升级保护**：旧配置缺少新版本引入的键时，启动自动补齐并写回，
  提示「配置已补全新增项：xxx」。配合 `tar --skip-old-files` 可完全避免升级丢配置。

### 变更

- README 升级章节补充 `--skip-old-files` 用法；阈值章节改为「配置优先，代码兜底」。

---

## 2.7.0 (2026-10-28)

### 新增

- **执行日志（默认开启）**：每次运行在 `output/` 下写 `inspect-<时间>.log`，
  记录每条语句的耗时、返回字节数、解析结果（行×列/置信度）与判定依据。
  出问题时能回溯到「SQL 是否执行、返回多少、解析成什么、为什么这么判」。
- **HTML 报告**：与 docx 同源，单文件内联样式，可直接浏览器查看或打印为 PDF。
  输出 `<报告名>.html`，docx 保持不变。
- **并发采集**：默认 4 路，上限 8，`--concurrency` 或 `config.json` 可配。
  3.1 与 3.3→3.4 因数据依赖保持串行，其余并发；结果仍按章节号排序。
- **超时分级**：`show` 类 15 秒、普通查询 60 秒、PL/SQL 块 180 秒（此前统一 120 秒）。
- **失败重试**：超时/连接类失败自动重试一次（语句错误不重试）。
- **解析置信度**：`TableData.confidence`（exact / fallback / raw），
  HTML 报告对 `raw` 的结果标注「请人工核对」。
- README 新增「版本升级」章节：升级步骤、按 PATCH/MINOR/MAJOR 区分影响范围、兼容性约定、回滚方式。

### 变更

- 进度回调改为两阶段（开始/结束），并发下加锁，输出不交错。

---

## 2.6.4 (2026-10-28)

### 变更

- **3.17 结论精简**：只要有一个节点存在有效备份，就只列出这些节点，其余节点合并成
  「其余 N 个节点未发现有效备份或未检查」，不再逐个点出 IP。
  全部节点都没有备份时才逐个说明原因，便于排查。

---

## 2.6.3 (2026-10-28)

### 修复

- **分项检查结论表没有颜色**：表格「结果」列放的是中文标签（正常/建议/警告/异常/未执行），
  而 `STATUS_COLOR` 的键是英文状态码，`STATUS_COLOR.get("正常")` 恒为 `None`，着色静默失效。
  现映射表同时支持状态码与中文标签。

---

## 2.6.2 (2026-10-28)

### 变更

- **3.4 不再重复查询 `max_hash_mem`**，改为复用 3.3 已采集的值。
  实现方式：`runner._capture_param_context()` 把 3.3 的 `max_hash_mem` 存入 `shared`，
  `evaluate_memory(tables, shared=...)` 读取。少一条 SQL，也避免两处取值不一致。
- 3.4 的子项从 5 段回到 4 段；样例数据同步。

---

## 2.6.1 (2026-10-28)

### 新增

- 自测增加第 7 项：README 参数表必须覆盖 `cli.py` 里所有 `add_argument`，
  少写或多写都会让自测失败。

### 约定

- **凡涉及命令行参数、检查项、判定规则、目录结构的改动，必须同步更新 README.md**，
  并在 CHANGELOG.md 追加一节。自测的「目录树」「参数表」两项会兜住遗漏。

---

## 2.6.0 (2026-10-28)

### 新增

- **分项耗时**：巡检过程中每完成一项即在终端显示该分项耗时（如 `0.42s`），便于定位慢查询。
- **SGA 峰值告警**：3.4 新增判定——`PEAK_SGA_MEM × SGA_BLK_SIZE / 1024 / 1024`
  达到 `max_hash_mem` 的 90% 时告警「排序内存峰值接近上限，可能发生错误：分配系统全局区内存失败」。
  为此 3.4 增加第 5 段查询 `show max_hash_mem`（原先只在 3.3 采集）。
- **CHANGELOG.md**：本文件，记录每次发布。

### 修复

- **单节点集群节点重复**：`show clusters` 的 `NODE_IP` 为 `0.0.0.0:0` 时表示本节点，
  原先会被当成独立节点，导致 3.13.5 与 3.17 里同一节点出现两次。
  现归一化为 `127.0.0.1`，按本机去重。

### 变更

- 样例数据 3.4 的 `PEAK_SGA_MEM` 调整到 `max_hash_mem` 的 92%，使 `--demo` 能展示该告警。

---

## 2.5.2 (2026-10-28)

### 修复

- `SQL清单.md` 中 3.13 章节被排到 3.16 之后，已移回 3.12 之后。
- SQL 条数口径统一：**58 条数据库查询 + 7 条文件类命令 = 65 条**（此前只写“65 条”，易误解）。
- 样例数据 3.4 有 6 段、代码只有 4 段，`--demo` 会静默丢段；多余两段是历史遗留，已删除。
- 清理两处未使用导入（`cli.py` 的 `SkeletonError`、`files.py` 的 `STATUS_INFO`）。

### 新增

- 自测增加两项：README 目录树必须覆盖所有源码模块；样例数据段数必须与代码一致。

---

## 2.5.1 (2026-10-28)

### 修复

- README 目录结构混入开发仓库目录（`templates/`、`tools/`、`fixtures/`、`tests/`、`examples/`），
  用户解压后对照不上。改为只列包内实际内容，另附「开发仓库额外目录」说明。

---

## 2.5.0 (2026-10-28)

### 变更

- **恢复「建议」级别**：此前 `STATUS_INFO` 被映射为「正常」，四级结论实际只有三级。
  现「正常/建议/警告/异常」四级完整生效，建议用蓝色 `1F6FB2`。
- 按业务规则重新划分判定：
  - **异常**（仅五类）：19002 / 系统存取保护、`.trc` 核心转储、`cluster_fault_level=1`、
    表空间介质错误、集群存储状态不满足副本要求
  - **警告**：连接数 >900、失效对象、单连接内存 >1GB、表碎片率 >50%、
    丢包重发较上次增加 >1000、事务号差 >100
  - **建议**：`max_loop_num`/`max_trans_modify` 为 0、`max_temp_space_size` 为 -1、连接集中
- **授权过期从「异常」降为「警告」**：按「异常专指」规则，授权过期不在异常清单内。

---

## 2.4.2 (2026-10-28)

### 变更

- README 全面重写：修正 `python3 3.8+` → **3.7+**、目录结构列出不存在的 `logs.py`、
  2.3 缺二级分区、SQL 条数、参数表缺项等。
- `config.json` 打包进发布包（此前仅首次运行生成）。

### 修复

- 清理 `__pycache__`、`output/` 运行产物、`examples/` 里 30+ 份历史报告。

---

## 2.4.1 (2026-10-28)

### 新增

- `config.json` 首次运行自动生成，含全部可配置项与 `_` 前缀说明键（JSON 无注释，用此约定）。

---

## 2.4.0 (2026-10-28)

### 新增

- `config.json` 支持：`ssh_user`、`ssh_port`、`node_ssh_ports`、`node_dirs`、`backup_days`。
  命令行参数优先于配置文件。

### 变更

- 报告文案「未配置 SSH 免密登录」改为「无法通过 SSH 访问，可执行 `--check-nodes` 查看详情」，
  避免把端口/账号问题误报为免密问题。

---

## 2.3.3 (2026-10-27)

### 修复

- 本机被当成远程节点去连 SSH：`local_addresses()` 只靠 `getaddrinfo(hostname)`，
  多网卡环境下常只返回 `127.0.0.1`。改用 `hostname -I` 补齐网卡地址并缓存。

---

## 2.3.2 (2026-10-27)

### 新增

- `--ssh-user`：节点间 SSH 登录账号（此前固定用运行 run.sh 的账号）。

---

## 2.3.1 (2026-10-27)

### 修复

- 显式指定 `--ssh-port` 后仍会回退尝试 22/2222/22222，可能连到错误服务。改为只认指定端口。

---

## 2.3.0 (2026-10-27)

### 新增

- SSH 端口自动探测：`--ssh-port` / `--node-ssh-ports` → `ssh -G`（读 `~/.ssh/config`）
  → 常见端口（22/2222/22222）→ 不可达。

---

## 2.2.0 (2026-10-27)

### 修复

- **多节点检查未生效**：`_collect_multi_node` 定义完整但 `collect()` 里没有调用分支，
  导致 `show dir '/'` 始终只查本机。
- 合并结果时保留原表格结构，只增加「节点」列。
- 补齐 `looks_like_error` 检测，避免连接失败文本混入表格。

### 变更

- 统一 100 条明细上限：移除采集层的 10 行截断，由渲染层统一控制，超出导出 CSV。

---

## 2.1.0 (2026-10-27)

### 新增

- 3.17 判定放宽：任一节点有有效备份即通过。
- `show dir '/'` 逐节点执行并合并（`Part.multi_node`）。
- 远程 `.trc` 补充行数统计。
- 明细超过 100 行导出 CSV。

### 变更

- 事务号差阈值 50 → 100。

---

## 2.0.0 (2026-10-27)

### 变更

- 版本号规则重置。此前 1.9.x 把不兼容变更（删除 3.16 检查项）当成 PATCH 发布，
  累计到 1.9.20，与语义化版本不符。
- 「本机」在报告中显示为实际 IP，便于与其他节点对照。

### 新增

- `tools/selftest.py`：发布前自测（单元测试 + 端到端 + 报告内容校验 + 关键文件）。

---

## 1.9.x 及更早

详见 `tools/` 目录下的历史记录或项目记忆文件。主要节点：

- 1.9.6 SQL 覆盖机制（`sql_override.json`）、1.9.10 节点端口剥离、
  1.9.11 远程按节点探测安装目录、1.9.13 事务号差阈值修正、1.9.18 远程备份时间过滤
