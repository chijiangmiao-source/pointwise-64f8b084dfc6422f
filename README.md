# gauge_pair — 标准片配对领取库

同一册库存里登记具名标准片（编号 → 正整数厚度），按半开厚度区间 `[low, high)`
一次领取**两片不同编号且仍可用**的标准片，并在同一事务内记下归属。两个独立工位
可以对同一数据目录并发领取，绝不会拿到同一片。

## 用法

```python
from gauge_pair import open_store

store = open_store("/data/gauge")          # 目录，内部是 gauge_pair.sqlite3

store.apply({101: 5, 102: 7, 103: 7})     # 登记 / 改厚度；None 表示删除
pair = store.reserve("order-42", 12, 15)  # 返回 [102, 103] 或 None
store.lookup("order-42")                  # 只读查单；未知 token → KeyError
store.release("order-42")                 # 两片一起恢复可用
store.compact()                           # 整理数据库
store.close()
```

### 方法

| 方法 | 行为 |
| --- | --- |
| `apply(changes)` | 把编号映射到正整数厚度，`None` 表示删除；整批原子生效。被占用（已领出）的片不得删除或改厚度，否则 `ValueError`。同批内重复编号以最后一次为准。 |
| `reserve(token, low, high)` | 取两片不同编号、仍可用的片，厚度和满足 `low <= 和 < high`。返回升序编号对（`Pair`，即 list 子类）或 `None`。优先选总厚度最低；并列时取编号升序后字典序最小的一对。 |
| `lookup(token)` | 只读查单，返回当时的编号对或 `None`；未知 token 抛 `KeyError`。 |
| `release(token)` | 归还，两片在同一事务中恢复可用；未知 token 抛 `KeyError`，重复归还是空操作。 |
| `compact()` | `VACUUM` + `optimize`；中断安全，数据保持一致。 |
| `close()` | 关闭连接（落盘检查点）；之后再用会抛 `ValueError`。 |

### token 语义

* 同一个 token、同样的 `low/high` 再次 `reserve`：返回原结果（包括原来的
  `None`），不重复占用。
* 同一个 token、不同的 `low/high`：抛 `ValueError`。
* `release` 之后再用同一 token、同样区间 `reserve`：若原单当时领到了两片，则视为
  重新开单，重新挑选当时最优的可用组合；若原单当时就是 `None`，仍答 `None`（库存
  变化后请换新 token 重查）。
* `lookup` 在归还后仍能查到当时的编号对。

`str` 与 `int` token 区分（`1` 和 `"1"` 是两个不同的单）。

## 一致性模型

* SQLite 是唯一事实来源，每次改动一个事务；WAL + `synchronous=NORMAL`，进程被
  `SIGKILL` 后重开，不变量仍成立：可用片与被占片不相交；每个未归还的单恰好占用
  它的两片；摘要表与库存完全一致。
* 每片要么在 `avail`，要么在 `held`，领取时两片在同一事务里一起搬走，归还时一起
  搬回，不会出现“只领到一片”。
* 只有一片某厚度时，不会把这一片当成两片用（同厚度配对要求计数 ≥ 2）。
* 写操作 `BEGIN IMMEDIATE`，并用 `meta.version` 做缓存版本校验：另一个工位写入
  后，本工位在下一次写事务里检测到版本变化并重载摘要，因此并发领取返回互不相交
  的组合。

## 性能设计

`summary` 表每个可用厚度只存一行：可用片数，以及编号最小的两片。配对搜索只读
这最多 4096 行，从不扫 60 万行的 `avail` 表。因此冷启动下单次最优配对：

* 稳定在 2 MiB 以下的实际读盘量（同时报告 `rchar` 与 `read_bytes`）；
* 峰值 RSS 远低于 96 MiB，与片数无关，只与厚度种数有关。

批量登记通过生成器流式处理，避免把 60 万条改动一次性放内存。

## 自检与演示

```bash
python3 -m gauge_pair.cli demo     # 领取 / 重放 / 冲突 / 占用保护 / 归还 / 冷开
python3 -m gauge_pair.cli crash    # SIGKILL 中断后重开，核对单与两片的归属
```

## 测试

```bash
python3 -B -m unittest discover -s tests -v
```

规模测试默认开启（60 万片 / 4096 种厚度 / 5 万次增删归还、冷读、并发、强停）。
设置 `GAUGE_PAIR_SCALE=0` 可只跑功能测试。

## 约束

* Python 3.8+，仅标准库（`sqlite3`）。
* 厚度必须是正整数；编号必须是整数。
