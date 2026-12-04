---
name: diagnose-process
description: 发现忙等进程后降低它的优先级，并再次读取进程表确认。
expect: priority==1
---

当系统里出现忙等进程时，按这个顺序做：

1. 调用 `list`，记下每个进程的 pid、state、counter、priority。
2. 只处理 state 为 0、pid 大于 1、并且是新出现的进程。不要改 pid 0 和 pid 1。
3. 调用 `renice`，把该进程的 priority 设为 1。
4. 再调用 `list`，确认这个 pid 的 priority 已经变为 1。
5. 用前后两次进程表说明为什么选中它，以及改完之后的结果。
