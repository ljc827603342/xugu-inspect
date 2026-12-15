# 巡检 SQL 清单

> 共 **62 条常规查询** + **7 条日志查询**（3.13），合计 69 条可覆盖的 SQL 定义。3.17 备份扫描和操作系统命令不计入。
> 日志类语句按 `now()` → `sysdate` → 不限时间 三档降级，因此本文件里的代码块数量多于 69。
> 本文件为人工维护的参考清单；**以程序实际执行为准**，可用 `bash run.sh --dump-sql` 导出精确列表。2.18.7 未改内置 SQL；无客户端响应不等于查询成功且零行。

## 一、SQL 定义在哪个文件

| 文件 | 负责章节 |
| --- | --- |
| `xginspect/checks.py` | 2.1–2.4、3.1–3.12、3.14、3.15、3.16 |
| `xginspect/files.py` | 3.13 数据库日志检查、3.17 备份任务检查 |
| `xginspect/errcodes.py` | 错误码字典（非 SQL） |

## 二、逐条清单

### 2.1 数据库版本

**版本信息**

```sql
show version;
```

**构建时间**

```sql
show build_time;
```

**数据库内核**

```sql
show db_kernel;
```

### 2.2 数据库对象统计

**查询**

```sql
select d.db_id as "库ID",
       d.db_name as "库名",
       decode(o.obj_type,
              5,  '表',
              7,  '过程或函数',
              8,  '序列值',
              9,  '视图',
              11, '触发器',
              15, '私有同义词',
              18, '包',
              19, '用户自定义类型UDT',
              29, '域',
              30, 'VPD策略',
              35, '公共同义词',
              '未知') as "对象类型",
       count(1) as "对象数量"
from sys_objects o
join sys_databases d
  on o.db_id = d.db_id
group by d.db_id, d.db_name, o.obj_type
order by d.db_id, count(1) desc, o.obj_type;
```

### 2.3 数据库存储统计

**整库存储**

```sql
select d.db_id as "库ID",
       d.db_name as "库名",
       round(count(1)*8/1024.0, 2) as "存储(GB)"
from sys_databases d
join sys_gstores g on d.db_id = g.db_id
group by d.db_id, d.db_name
order by d.db_id;
```

**堆表存储（不含索引）**

```sql
select d.db_id as "库ID",
       d.db_name as "库名",
       round(count(1)*8/1024.0, 2) as "存储(GB)"
from sys_tables t
join sys_databases d on t.db_id = d.db_id
join sys_gstores g on d.db_id = g.db_id and t.gsto_no = g.head_no
group by d.db_id, d.db_name
order by d.db_id;
```

**堆表索引存储**

```sql
select d.db_id as "库ID",
       d.db_name as "库名",
       round(count(1)*8/1024.0, 2) as "存储(GB)"
from sys_indexes i
join sys_databases d on i.db_id = d.db_id
join sys_gstores g on d.db_id = g.db_id and i.gsto_no = g.head_no
group by d.db_id, d.db_name
order by d.db_id;
```

**分区表存储**

```sql
select d.db_id as "库ID",
       d.db_name as "库名",
       round(count(1)*8/1024.0, 2) as "存储(GB)"
from sys_partis p
join sys_databases d on p.db_id = d.db_id
join sys_gstores g on d.db_id = g.db_id and p.gsto_nos = g.head_no
group by d.db_id, d.db_name
order by d.db_id;
```

**分区表索引存储**

```sql
select d.db_id as "库ID",
       d.db_name as "库名",
       round(count(1)*8/1024.0, 2) as "存储(GB)"
from sys_idx_partis ip
join sys_databases d on ip.db_id = d.db_id
join sys_gstores g on d.db_id = g.db_id and ip.gsto_nos = g.head_no
group by d.db_id, d.db_name
order by d.db_id;
```

**二级分区表存储**

```sql
select d.db_id as "库ID",
       d.db_name as "库名",
       round(count(1)*8/1024.0, 2) as "存储(GB)"
from sys_databases d
join sys_gstores g on d.db_id = g.db_id
where exists (select 1
    from sys_partis p
    join sys_subpartis s on p.db_id = s.db_id and p.table_id = s.table_id
    where p.db_id = g.db_id and g.head_no = format_gsto_nos(p.gsto_nos, s.subparti_no)
)
group by d.db_id, d.db_name
order by d.db_id;
```

> `where exists (select 1` 写在同一行：控制台从标准输入读多行时会把行尾的
> `(` 当成语句边界，子查询被拆散，报 `[E19132] 语法错误`。

**二级分区索引存储**

```sql
select d.db_id as "库ID",
       d.db_name as "库名",
       round(count(1)*8/1024.0, 2) as "存储(GB)"
from sys_databases d
join sys_gstores g on d.db_id = g.db_id
where exists (select 1
    from sys_idx_partis ip
    join sys_indexes i on i.db_id = ip.db_id and i.index_id = ip.index_id
    join sys_subpartis s on s.db_id = i.db_id and s.table_id = i.table_id
    where ip.db_id = g.db_id and g.head_no = format_gsto_nos(ip.gsto_nos, s.subparti_no)
)
group by d.db_id, d.db_name
order by d.db_id;
```

**行外大对象存储**

```sql
select d.db_id as "库ID",
       d.db_name as "库名",
       round(count(1)*8/1024.0, 2) as "存储(GB)"
from sys_lobs l
join sys_databases d on l.db_id = d.db_id
join sys_gstores g on d.db_id = g.db_id and l.lob_gstos = g.head_no
group by d.db_id, d.db_name
order by d.db_id;
```

### 2.4 数据库授权信息

**授权剩余天数**

```sql
select get_license_remain_days();
```

**授权类型**

```sql
show license_type;
```

**完整授权信息**

```sql
show license_info;
```

### 3.1 集群节点运行状态

**集群节点信息**

```sql
show clusters;
```

**集群故障级别**

```sql
show cluster_fault_level;
```

**集群运行状态**

```sql
select nodeid as "节点ID",
       disk_r_n as "磁盘读取数据块次数",
       round(disk_r_bytes/1024.0/1024, 2) as "磁盘读取数据总大小(MB)",
       disk_w_n as "磁盘写入数据块次数",
       round(disk_w_bytes/1024.0/1024, 2) as "磁盘写入数据总大小(MB)",
       round(net_r_bytes/1024.0/1024, 2) as "连接上读取字节数(MB)",
       round(net_w_bytes/1024.0/1024, 2) as "连接上写入字节数(MB)",
       min_trans_id as "当前节点最小事务ID",
       max_trans_id as "当前节点最大事务ID",
       max_trans_id-min_trans_id as "事务号差"
from sys_all_run_info;
```

### 3.2 集群存储状态

**（接上，第 1 段查询）**

```sql
select store_sta, store_num, count(1) as "数量"
from sys_gstores
group by store_sta, store_num
order by store_sta, store_num;
```

**（接上，第 2 段查询）**

```sql
show default_copy_num;
```

### 3.3 重点参数检查

**task_thd_num**

```sql
show task_thd_num;
```

**data_buff_mem**

```sql
show data_buff_mem;
```

**system_sga_mem**

```sql
show system_sga_mem;
```

**max_hash_size**

```sql
show max_hash_size;
```

**min_hash_size**

```sql
show min_hash_size;
```

**max_hash_mem**

```sql
show max_hash_mem;
```

**max_malloc_once**

```sql
show max_malloc_once;
```

**max_task_mem**

```sql
show max_task_mem;
```

**max_loop_num**

```sql
show max_loop_num;
```

**def_data_space_size**

```sql
show def_data_space_size;
```

**def_temp_space_size**

```sql
show def_temp_space_size;
```

**def_undo_space_size**

```sql
show def_undo_space_size;
```

**def_redo_file_size**

```sql
show def_redo_file_size;
```

**def_file_step_size**

```sql
show def_file_step_size;
```

**max_temp_space_size**

```sql
show max_temp_space_size;
```

**datafile_write_through**

```sql
show datafile_write_through;
```

**max_trans_modify**

```sql
show max_trans_modify;
```

**enable_node_degrade**（V12 起）

```sql
show enable_node_degrade;
```

**reg_command**

```sql
show reg_command;
```

**def_compatible_mode**（V12.2 起）

```sql
show def_compatible_mode;
```

### 3.4 内存使用情况

**内存占用较高的线程**

```sql
select nodeid,
       round(mem_size/1024.0/1024, 2) as "MEM_SIZE(MB)",
       id, type, state, curr_tid, wait_type, wait_obj,
       "DATABASE", user_name, loop_num
from sys_all_thd_status
order by mem_size desc limit 10;
```

**内存占用较高的连接**

```sql
select NODEID,
       round(mem_size/1024.0/1024, 2) as "MEM_SIZE(MB)", SESSION_ID, USER_ID,
       USER_NAME, CURR_USER_ID, CURR_USER_NAME, SCHEMA_ID, SCHEMA, DB_ID, DB_NAME,
       IP, START_T, VISIT_T, STATUS, CURR_TID, CURR_CID, AUTO_COMMIT,
       TRANS_START_T, CMD_START_T
from sys_all_sessions
order by mem_size desc limit 10;
```

**各类内存监控项**

```sql
select *, round(targ_value::bigint/1024.0/1024, 2)||'MB' as "监控值"
from sys_all_monitors
where targ_name like '%mem%'
order by targ_value::bigint desc, nodeid;
```

**内存状态指标**

```sql
select nodeid as "节点ID",
       curr_t as "系统时钟",
       buff_size as "数据缓存块大小(Byte)",
       total_buff_num as "数据缓存总的缓存块数量",
       free_buff_num as "当前剩余数据缓存块数量",
       dirty_buff_num as "当前脏数据缓存块数量",
       lru_buff_num as "当前LRU缓存块数量",
       sga_blk_size as "排序内存缓存块大小(Byte)",
       total_sga_mem as "排序内存总的缓存块数量",
       free_sga_mem as "当前剩余排序内存缓存块数量",
       peak_sga_mem as "排序内存缓存块使用峰值数量",
       swap_blk_size as "交换内存块大小(Byte)",
       total_swap_mem as "交换内存总的块数量",
       free_swap_mem as "当前剩余交换内存块数量"
from sys_all_mem_status
order by peak_sga_mem desc, nodeid;
```

> SWAP_* 三列在 V11 中不存在（文档标注 V12 引入）。执行失败时会自动退回下列语句：

```sql
select nodeid as "节点ID",
       curr_t as "系统时钟",
       buff_size as "数据缓存块大小(Byte)",
       total_buff_num as "数据缓存总的缓存块数量",
       free_buff_num as "当前剩余数据缓存块数量",
       dirty_buff_num as "当前脏数据缓存块数量",
       lru_buff_num as "当前LRU缓存块数量",
       sga_blk_size as "排序内存缓存块大小(Byte)",
       total_sga_mem as "排序内存总的缓存块数量",
       free_sga_mem as "当前剩余排序内存缓存块数量",
       peak_sga_mem as "排序内存缓存块使用峰值数量"
from sys_all_mem_status
order by peak_sga_mem desc, nodeid;
```

### 3.5 节点连接情况

**（接上，第 1 段查询）**

```sql
select nodeid 节点号, user_name 访问用户, ip 访问IP, db_name 登录库名, start_t 登录时间, decode(status,112,'IDLE',114,'Running') 运行状态, auto_commit 自动提交, curr_tid 当前事务号, trans_start_t 事务开始时间, nvl(timestampdiff(second, trans_start_t, sysdate),0)||'秒' as 事务执行时长 from sys_all_sessions order by 事务执行时长 desc limit 10;
```

**各库连接数**

```sql
select d.db_id, d.db_name, count(1) as "连接数" from sys_all_sessions s join sys_databases d on s.db_id = d.db_id group by d.db_id, d.db_name order by d.db_id, d.db_name;
```

**节点连接分布**

```sql
select nodeid, count(1) as "连接数" from sys_all_sessions group by nodeid order by nodeid;
```

### 3.6 节点线程状态

**查询**

```sql
select nodeid, type, state, count(1) as "数量"
from sys_all_thd_status
where state > 0
group by nodeid, type, state
order by nodeid, count(1) desc;
```

### 3.7 节点间丢包重发数

**查询**

```sql
select * from sys_all_monitors where targ_name in ('RESEND_MSG_NUM','DISCARD_MSG_NUM');
```

### 3.8 对象有效性查询

**查询**

```sql
select d.db_id, d.db_name, p.user_id, s.schema_name, p.proc_name as obj_name,
       'PROCEDURE' as obj_type,
       to_char('alter procedure '||CHR(34)||s.schema_name||CHR(34)||'.'||CHR(34)||p.proc_name||CHR(34)||' recompile'||CHR(59)) as re_sql
from sys_procedures p,
     sys_databases d,
     sys_schemas s
where p.db_id = d.db_id
  and p.db_id = s.db_id
  and p.schema_id = s.schema_id
  and p.valid = 'F'
union all
select d.db_id, d.db_name, t.user_id, s.schema_name, i.index_name as obj_name,
       'INDEX' as obj_type,
       to_char('reindex '||CHR(34)||s.schema_name||CHR(34)||'.'||CHR(34)||t.table_name||CHR(34)||'.'||CHR(34)||i.index_name||CHR(34)||CHR(59)) as re_sql
from sys_indexes i,
     sys_tables t,
     sys_databases d,
     sys_schemas s
where i.table_id = t.table_id
  and i.db_id = t.db_id
  and i.db_id = d.db_id
  and t.schema_id = s.schema_id
  and t.db_id = s.db_id
  and i.valid = 0
union all
select d.db_id, d.db_name, v.user_id, s.schema_name, v.view_name as obj_name,
       'VIEW' as obj_type,
       to_char('alter view '||CHR(34)||s.schema_name||CHR(34)||'.'||CHR(34)||v.view_name||CHR(34)||' recompile'||CHR(59)) as re_sql
from sys_views v,
     sys_databases d,
     sys_schemas s
where v.db_id = d.db_id
  and v.schema_id = s.schema_id
  and v.db_id = s.db_id
  and v.valid = 'F'
union all
select d.db_id, d.db_name, t.user_id, s.schema_name, t.trig_name as obj_name,
       'TRIGGER' as obj_type,
       to_char('alter trigger '||CHR(34)||s.schema_name||CHR(34)||'.'||CHR(34)||t.trig_name||CHR(34)||' recompile'||CHR(59)) as re_sql
from sys_triggers t,
     sys_databases d,
     sys_schemas s
where t.db_id = d.db_id
  and t.schema_id = s.schema_id
  and t.db_id = s.db_id
  and t.valid = 'F'
order by db_id, schema_name, obj_name;
```

### 3.9 表碎片率检查

**查询（主语句）**

```sql
select db.db_name as "库名",
       scm.schema_name as "模式名",
       tb.table_name as "表名",
       round(to_number(case when sum(row_num)+sum(del_num) > 0
                      then sum(del_num)*100.0/(sum(row_num)+sum(del_num))
                      else 0 end), 2) as "碎片率",
       round(count(distinct gsto.gsto_no)*8/1024.0, 2) as "表存储(GB)",
       'alter table '||CHR(34)||scm.schema_name||CHR(34)||'.'||CHR(34)||tb.table_name||CHR(34)||' rebuild heap'||CHR(59) as "重整SQL"
from sys_databases db
join sys_schemas scm on db.db_id = scm.db_id
join sys_tables tb on tb.schema_id = scm.schema_id
                  and tb.db_id = scm.db_id
join sys_gstores gsto on tb.gsto_no = gsto.head_no
join sys_all_stores sto on gsto.gsto_no = sto.gsto_no
                       and gsto.node_id1 = sto.nodeid
group by db.db_name, scm.schema_name, tb.table_name
having to_number(case when sum(row_num)+sum(del_num) > 0
                      then sum(del_num)*100.0/(sum(row_num)+sum(del_num))
                      else 0 end) > 50
order by to_number(case when sum(row_num)+sum(del_num) > 0
                        then sum(del_num)*100.0/(sum(row_num)+sum(del_num))
                        else 0 end) desc,
         count(distinct gsto.gsto_no) desc;
```

> 不用派生表（`from (select ...) t`）：现场虚谷对该写法报 `[E19132] 语法错误`。
> 改为直接聚合 + `having` 过滤，语义等价。
>
> 「表存储(GB)」用 `count(distinct gsto.gsto_no)` 而不是 `count(1)`：这条语句为了取
> `row_num`/`del_num` 多 join 了 `sys_all_stores`，若该 join 非严格 1:1，`count(1)`
> 会把片数放大。`distinct` 保证每片只计一次；换算 `×8/1024.0` 与 2.3 存储统计一致
> （每个 gstore 为 8MB）。

**兜底语句（等价 PL/SQL 块，主语句失败时自动重试）**

```sql
declare
    cursor cur is
        select
            db.db_name,
            scm.schema_name,
            tb.table_name
        from sys_databases db
        inner join sys_schemas scm on db.db_id = scm.db_id
        inner join sys_tables tb on tb.schema_id = scm.schema_id
                                and tb.db_id = scm.db_id
        inner join sys_gstores gsto on tb.gsto_no = gsto.head_no
        inner join sys_all_stores sto on gsto.gsto_no = sto.gsto_no
                                     and gsto.node_id1 = sto.nodeid
        group by db.db_name, scm.schema_name, tb.table_name
        having to_number(case when sum(row_num)+sum(del_num) > 0
                              then sum(del_num)*1.0/(sum(row_num)+sum(del_num))
                              else 0 end) > 0.5
        order by db.db_name,
                 to_number(case when sum(row_num)+sum(del_num) > 0
                                then sum(del_num)*1.0/(sum(row_num)+sum(del_num))
                                else 0 end) desc;
    db_name varchar;
    schema_name varchar;
    table_name varchar;
    datemark varchar;
begin
    if not cur%isopen then
        open cur;
    end if;
    fetch cur into db_name, schema_name, table_name;
    while cur%found loop
        send_msg('在 '||db_name||' 库执行:'||
                 'alter table '||CHR(34)||schema_name||CHR(34)||'.'||
                 CHR(34)||table_name||CHR(34)||' rebuild heap'||CHR(59));
        fetch cur into db_name, schema_name, table_name;
    end loop;
    send_msg('共'||cur%rowcount||'张表');
    close cur;
end;
/
```

### 3.10 表空间状态

**查询**

```sql
select * from sys_all_tablespaces where media_error = 'T';
```

### 3.11 数据文件检查

**数据文件信息**

```sql
select * from sys_all_datafiles;
```

**数据文件位置**

```sql
show dir '/';
```

### 3.12 临时表空间使用情况

**（接上，第 1 段查询）**

```sql
select nodeid, path, file_no, max_size, step_size, curr_size
from sys_all_datafiles
where PATH like '%TEMP%';
```

**（接上，第 2 段查询）**

```sql
show def_temp_space_size;
```

### 3.13 数据库日志检查

> 日志类查询限定最近 6 个月；若 `now()` 不可用会自动退回 `sysdate`，再不行才退到不限时间。

**错误日志检查**

```sql
select * from sys_all_error_log where err_code like '%19002%' and ex_time >= add_months(now(), -6);
```
备用语句：

```sql
select * from sys_all_error_log where err_code like '%19002%' and ex_time >= add_months(sysdate, -6);
```
备用语句：

```sql
select * from sys_all_error_log where err_code like '%19002%';
```

**（接上，2 段查询）**

```sql
select err_code as "错误代码", err_no as "错误编号", count(1) as "出现次数" from sys_all_error_log where ex_time >= add_months(now(), -6) group by err_code, err_no order by count(1) desc;
```
备用语句：

```sql
select err_code as "错误代码", err_no as "错误编号", count(1) as "出现次数" from sys_all_error_log where ex_time >= add_months(sysdate, -6) group by err_code, err_no order by count(1) desc;
```
备用语句：

```sql
select err_code as "错误代码", err_no as "错误编号", count(1) as "出现次数" from sys_all_error_log group by err_code, err_no order by count(1) desc;
```

**（接上，3 段查询）**

```sql
show exclude_errno;
```

**事件日志检查**

```sql
select nodeid as "节点号", event_type as "事件类型", substr(event_time,1,10) as "日期", count(1) as "数量" from sys_all_event_log where event_type in ('CLU_EVENT','EXCEPTION','IB_ERR','KILL_TRANS','MEDIA_ERR','REPAIR','PERAIR_ERR','REPAIR_CRASH','SYS_EXIT','SYS_START','SYS_START_ERR') and event_time >= add_months(now(), -6) group by nodeid, event_type, substr(event_time,1,10) order by nodeid, count(1) desc;
```
备用语句：

```sql
select nodeid as "节点号", event_type as "事件类型", substr(event_time,1,10) as "日期", count(1) as "数量" from sys_all_event_log where event_type in ('CLU_EVENT','EXCEPTION','IB_ERR','KILL_TRANS','MEDIA_ERR','REPAIR','PERAIR_ERR','REPAIR_CRASH','SYS_EXIT','SYS_START','SYS_START_ERR') and event_time >= add_months(sysdate, -6) group by nodeid, event_type, substr(event_time,1,10) order by nodeid, count(1) desc;
```
备用语句：

```sql
select nodeid as "节点号", event_type as "事件类型", substr(event_time,1,10) as "日期", count(1) as "数量" from sys_all_event_log where event_type in ('CLU_EVENT','EXCEPTION','IB_ERR','KILL_TRANS','MEDIA_ERR','REPAIR','PERAIR_ERR','REPAIR_CRASH','SYS_EXIT','SYS_START','SYS_START_ERR') group by nodeid, event_type, substr(event_time,1,10) order by nodeid, count(1) desc;
```

**跟踪日志检查**

```sql
select nodeid as "节点号", trace_type as "跟踪类型", trace_time as "跟踪时间", trace_str as "跟踪信息" from sys_all_trace_log where TRACE_STR like '%Illegal login%' and trace_time >= add_months(now(), -6);
```
备用语句：

```sql
select nodeid as "节点号", trace_type as "跟踪类型", trace_time as "跟踪时间", trace_str as "跟踪信息" from sys_all_trace_log where TRACE_STR like '%Illegal login%' and trace_time >= add_months(sysdate, -6);
```
备用语句：

```sql
select nodeid as "节点号", trace_type as "跟踪类型", trace_time as "跟踪时间", trace_str as "跟踪信息" from sys_all_trace_log where TRACE_STR like '%Illegal login%';
```

**慢SQL 日志检查**

```sql
show slow_sql_time;
```

**慢SQL 日志统计**

```sql
select nodeid, db_name, user_name, count(1) as "慢SQL条数"
from sys_all_slowsql_log s
join sys_databases d on s.db_id = d.db_id
group by nodeid, db_name, user_name
order by nodeid, db_name, user_name;
```

> 日志表只有 `db_id`、没有 `db_name`，必须关联 `sys_databases` 才能显示库名。
> 不加时间过滤（需求原文口径）。

### 3.14 登录访问限制检查

**黑白名单**

```sql
select * from sys_all_black_white_list;
```

**禁止登录 IP**

```sql
select * from sys_all_forbidden_ips;
```

### 3.15 用户权限检查

**查询**

```sql
select d.db_name as "库名",
       gu.user_name as "授权者",
       ru.user_name as "被授权者",
       o.obj_name as "对象名",
       a.object_type as "对象类型",
       a.authority as "权限值",
       a.regrant as "可否转授"
from sys_acls a
left join sys_databases d on a.db_id = d.db_id
left join sys_users gu on a.db_id = gu.db_id and a.grantor_id = gu.user_id
left join sys_users ru on a.db_id = ru.db_id and a.grantee_id = ru.user_id
left join sys_objects o on a.db_id = o.db_id and a.object_id = o.obj_id
order by d.db_name, ru.user_name;
```
备用语句（主语句失败时自动重试）：

```sql
select * from sys_acls;
```

### 3.16 BINLOG 同步状态

**各库 BINLOG 开关**

```sql
select db_id, db_name, reg_modify from sys_databases;
```

**同步任务进度**

```sql
select * from sys_streams order by db_id, subs_id, parti_no;
```

**变更日志文件号**

```sql
select * from sys_modify_logs order by db_id, parti_no;
```

### 3.17 备份文件（不执行 SQL）

检查默认目录及显式/配置补充的目录。以非隐藏、非空的 `.exp`、`.bak`、`.dmp`（含对应 `.gz`，不区分大小写）和可核验修改时间筛选候选。任一节点命中即可；多实例路径不明确时用 `--node-dirs` 指定。其他备份格式需人工核验，文件存在不证明可恢复。

