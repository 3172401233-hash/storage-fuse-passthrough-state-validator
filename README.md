# storage-fuse-passthrough-state-validator

FUSE passthrough 缓存一致性**状态机与验证器**（Python 3.8.2，纯标准库）。

> 本仓库是一个**确定性的进程内仿真/验证模型**：它不挂载真实 FUSE 文件系统、
> 不打开 `/dev/fuse`、不加载内核模块，也不需要 root 或 fuse 设备。所有
> “底层文件 / 页缓存 / passthrough 映射 / daemon”都是 Python 对象。
> 因此可以在任何机器上安全地复现“passthrough 直写底层文件 → 用户态缓存
> 未失效 → 另一个进程经普通 FUSE 路径读到旧内容”的全过程。

## 背景：要验证的缺陷

FUSE 开启 passthrough 后，内核可以通过 daemon 下发的底层文件描述符直接
读写后端文件，这类 I/O **不经过 FUSE daemon**：

1. passthrough 写（或直连 `ftruncate`）直接修改底层文件，后端版本号前进；
2. daemon 的页缓存仍保留旧页，且没有收到 `FUSE_NOTIFY_INVAL_INODE` 之类的
   失效事件；
3. 另一个进程通过**普通 FUSE 缓存路径**读同一 inode，命中旧缓存，得到陈旧
   内容（同长度改写表现为 `content_drift`，截断后越界读表现为
   `truncated_beyond_eof`）；
4. `O_DIRECT` / `FOPEN_DIRECT_IO` 的读绕过缓存，因此同一时刻能读到新内容；
5. daemon 重启会清空缓存与句柄表，旧 passthrough 映射变成 dangling，旧句柄
   访问应返回 `ESTALE`/`EIO` 并要求重开、重映射。

本工具把上述过程建模为状态机，对每次读取计算“实际可见字节”，并对照后端
真值输出三类结果：**陈旧读（stale reads）**、**错误映射（wrong mappings）**、
**恢复动作（recovery actions）**。

## 环境与运行测试

- 目标语言版本：**Python 3.8.2**（代码仅用标准库，语法限定在 3.8；
  仓库内 `tests/test_state_machine.py` 还会用 `ast.parse(..., feature_version=(3, 8))`
  校验所有包文件的语法兼容性）。
- 在装有 Python 3.8.2 的环境中直接运行：

```bash
python -m unittest -v
```

等价的默认发现命令（任务要求的命令）：

```bash
python -m unittest
```

预期：`Ran 29 tests ... OK`（测试数量随版本可能增加）。测试覆盖：

- 混合 I/O：共享缓存读者 + direct-I/O 读者 + passthrough 写者；
- 共享打开：多个句柄共享同一 inode 页缓存；普通 FUSE 写的缓存一致性；
- 文件截断：passthrough 截断导致 EOF 越界陈旧读，FUSE 路径截断则一致；
- 缓存失效：全量/按范围 invalidate 后恢复；
- daemon 重启：代际（generation）失效、dangling passthrough 映射、
  缓存清空、重开与重映射；
- 声明式场景 JSON、CLI（文本/JSON/`--check`）、README 约定与 3.8 语法兼容。

## 命令行演示

```bash
# 内置混合 I/O 场景（默认），输出人类可读报告
python -m passthrough_fsm

# 三个主题演示：mixed | truncate | restart
python -m passthrough_fsm --demo mixed
python -m passthrough_fsm --demo truncate
python -m passthrough_fsm --demo restart

# 机器可读 JSON
python -m passthrough_fsm --demo restart --json

# 运行自己的场景文件；--check 在发现陈旧读/错误映射时以退出码 1 结束
python -m passthrough_fsm examples/mixed_io.json
python -m passthrough_fsm examples/coherent.json --check   # 干净场景，退出码 0
```

示例场景位于 `examples/`：`mixed_io.json`（1 次陈旧读）、
`truncate.json`（2 次截断陈旧读）、`restart.json`（2 次陈旧读 + 1 次重启）、
`coherent.json`（全程一致，0 陈旧读）。

## 状态机输入与状态

每次 open / read / write / truncate / invalidate / restart 的输入参数对应
任务描述的要素：

| 输入 | 取值 | 含义 |
| --- | --- | --- |
| `inode` | int | 后端文件标识；缓存与映射按 inode 组织 |
| `mode` | `"r"`/`"w"`/`"r+"`/`"w+"`/`"a"`/`"a+"` 或 `os.O_*` 标志 | 读/写权限、`O_TRUNC`、`O_APPEND` |
| `direct_io` | bool | `O_DIRECT`/`FOPEN_DIRECT_IO`：I/O 绕过 daemon 页缓存 |
| `cache` | `"cached"`/`"writeback"`/`"direct"`（或 bool） | 句柄缓存策略；`direct_io=True` 会强制为 `direct` |
| 底层文件版本 | `BackendFile.version` | 每次 seed/write/truncate 单调递增，页缓存带版本标签 |
| `invalidate` 事件 | `{inode, offset?, length?, reason?}` | 丢弃覆盖范围的缓存页，并记录内核页缓存失效通知 |

其余事件：`seed`、`open`、`read`、`write`、`truncate`（`source` 为
`fuse` 或 `passthrough`）、`backend_write`（外部直写后端）、`restart`、
`close`、`recover`。

关键转移规则（即状态机语义）：

- **passthrough 写/截断**：直接操作 `BackendFile`，版本前进，**不**触碰
  `PageCache`、**不**产生失效动作 —— 复现缺陷。
- **普通 FUSE 写/截断**：请求经过 daemon，写后端后主动失效重叠/全部缓存页，
  共享读者随后读到新内容。
- **direct 读**：始终直接读后端，不受陈旧缓存影响。
- **缓存读**：页齐全则返回缓存字节（`via=daemon_cache`）；缺页则从后端
  回填并打上当前版本标签（`via=backend_fetch`）。
- **invalidate 事件**：按范围或全量删页；下一次读重新回填，恢复一致。
- **daemon 重启**：`generation` 加一；旧句柄标记死亡（访问返回 `ESTALE`），
  旧 passthrough 映射标记 `dangling`（直接 I/O 访问返回 `EIO`），清空全部
  缓存，并产出 `drop_cache_on_restart`、`resync_backend_version`、
  `invalidate_kernel_pages`、`mark_mappings_dangling`、
  `reestablish_passthrough_mapping` 等恢复动作；客户端需重新 open 并重新
  建立映射。

## 输出结构

`ValidationReport`（可 `to_dict()` / JSON 序列化）包含：

- `reads[]`：每次读取的 `visible`（实际可见字节，含 hex/text）、`expected`
  （后端真值）、`source`（`daemon_cache`/`backend_fetch`/`direct_backend`/
  `passthrough_backend`/`error`）、`stale`、`stale_kind`、缓存页版本等。
- `stale_reads[]`：所有陈旧读及其类型 `content_drift` /
  `truncated_beyond_eof`。
- `wrong_mappings[]`：`stale_cache_mapping`（导致陈旧读的缓存→后端映射）、
  `cache_version_tag_lag`（尚未被读命中的滞后页标签，warning）、
  `dangling_passthrough_mapping`、`handle_generation_mismatch`。
- `recovery_actions[]`：状态机已执行的动作（`status=executed`）与验证器
  针对每个异常推荐的补救动作（`status=recommended`，如
  `invalidate_cache_range`、`reopen_handle`、
  `reestablish_passthrough_mapping`）。
- `summary`：计数与 `healthy` 判定（无陈旧读且无 error 级映射问题）。

## 作为库使用

```python
from passthrough_fsm import PassthroughFSM, run_scenario, format_report

fsm = PassthroughFSM(page_size=8)          # 小页便于演示部分失效
fsm.seed(1, b"OLD-VERSION-CONTENT")
fsm.open("reader", 1, mode="r", cache="cached")
fsm.open("writer", 1, mode="r+", passthrough=True)
fsm.read("reader", 0, 19)                   # 首次回填 OLD
fsm.write("writer", 0, b"NEW-VERSION-CONTENT")  # 直写后端，缓存不失效
obs = fsm.read("reader", 0, 19)             # 命中旧缓存 -> stale=True
assert obs.visible == b"OLD-VERSION-CONTENT" and obs.stale
fsm.invalidate(1)                           # 失效恢复
assert fsm.read("reader", 0, 19).visible == b"NEW-VERSION-CONTENT"

report = fsm.analyze()
print(format_report(report))                # 或 report.to_dict()

# 也可以直接跑声明式事件流：
result = run_scenario([
    {"type": "seed", "inode": 1, "data": "abc"},
    {"type": "open", "id": "r", "inode": 1, "mode": "r"},
    {"type": "read", "handle": "r", "offset": 0, "length": 4},
], page_size=4096)
```

## 目录布局

```
passthrough_fsm/
  model.py      # 常量、枚举、dataclass（ReadObservation/MappingIssue/RecoveryAction...）
  backend.py    # BackendFile：后端字节内容 + 单调版本 + 变更记录
  cache.py      # PageCache：定长页缓存、版本标签、范围失效
  fsm.py        # PassthroughFSM：open/read/write/truncate/invalidate/restart
  report.py     # build_report / format_report / report_to_json
  scenario.py   # 声明式事件流运行器与 JSON 加载
  demo.py       # 内置 mixed/truncate/restart 场景
  __main__.py   # python -m passthrough_fsm CLI
tests/
  test_state_machine.py
examples/
  mixed_io.json / truncate.json / restart.json / coherent.json
```

## 与真实 FUSE 的对应关系（仿真边界）

- `BackendFile` ≈ daemon 打开的底层常规文件（passthrough 时其 fd 被交给
  内核）；`version` ≈ mtime/ctime/变更版本饼干。
- `PageCache` ≈ daemon 侧缓存 + 内核页缓存一致性模型；`invalidate` 事件 ≈
  `fuse_lowlevel_notify_inval_inode` / `FUSE_NOTIFY_INVAL_INODE`。
- `PassthroughMapping` ≈ 内核持有的直透传映射；重启后在本模型中判定为
  dangling，需要重新 open/协商。
- 本项目**不**验证内核补丁、不触发真实 FUSE 请求、不模拟调度/并发锁/内存
  布局；它是对一致性状态与可观测输出的可执行规格，用于回归测试和复现分析。
