# 称重采集诊断 API（scale-diag）

复现并定位：旧采集程序转到后台、stdout 改接管道后，开秤就绪行（`READY`）再也收不到的问题。

## 根因

样例程序（`sample/scale_sample.c`，与旧采集程序行为一致）**从不调用 `fflush()`**：
glibc 的 stdout 在**管道上是全缓冲**、在**终端上是行缓冲**。改接管道后，`READY\n`
一直留在进程内部的缓冲区里，而程序随即阻塞在等待开秤确认的 `fgets()` 上 ——
双方互相等待，形成静默死锁。挂到伪终端（pty）上时 stdout 恢复行缓冲，换行即刷新，
握手顺利完成。

## 样例协议（同一个 Linux ELF，两种模式共用）

1. 打印 `READY`（不带换行）
2. 至少间隔 100 ms（实现为 150 ms）
3. 补打印 `\n`，就绪行才算完整
4. 等待开秤确认行（默认 `OPEN`，可用 `CONFIRMATION` 环境变量改）
5. 发送 5 字节二进制回执：`02 0A 0D 00 03`

## 启动

```bash
docker compose up --build
```

服务监听 `8080` 端口。无 Docker 时也可直接运行（需先编译样例）：

```bash
gcc -O2 -static -o build/scale_sample sample/scale_sample.c
gcc -O2 -static -o build/scale_helper_sample sample/scale_helper_sample.c
SAMPLE_PATH=$PWD/build/scale_sample PORT=8080 python3 -I service/app.py
```

## API

GET 与 POST 均可。

| 端点 | 说明 |
|---|---|
| `GET /health` | 存活探针 |
| `POST /diagnose` | 依次跑两种模式，返回并排对比与根因结论 |
| `POST /diagnose/pipe` | **原样管道**：样例 stdin/stdout 接普通管道，预期 `timeout`；带 `mutual_wait_detect=1` 时可提前判定互等（`mutual_wait`） |
| `POST /diagnose/pty` | **兼容试跑**：样例挂到 raw 伪终端，预期 `handshake_complete` |

可选查询参数：`line_timeout_ms`（就绪行超时，默认 2000）、`receipt_timeout_ms`
（回执超时，默认 2000），取值被钳制在 50–30000；以及 `mutual_wait_detect=1`
（别名 `deadlock_detect=1`，仅对 pipe 模式生效，默认关闭）。

## 提前判定互等（`mutual_wait_detect=1`）

检修员把 `/diagnose/pipe` 的就绪时限设到 30 秒后，原样管道的死锁也要干等 30 秒
才报超时。打开该选项后，服务在**主程序自检阶段仍沿用原就绪时限**的前提下，通过
`/proc` 轮询提前判定互等。判定依赖被测程序的约束：主程序至多 fork 一个助手、
两者都是单线程、确认读用阻塞 `read(2)` 且无超时、不安装会打断它的信号处理，
且只有主程序与助手持有就绪管道的写端。

连续满足下列条件满 1 秒即结束本轮，返回 `outcome="mutual_wait"`（不再是
`timeout`）：

1. 主程序正阻塞在确认管道的 `read(2)`（核对 `/proc/<pid>/syscall` 与
   `wchan=pipe_read`，并校验 fd 指向确认管道 inode）；
2. 实收字节还凑不齐就绪行（未遇到 `\n`）；
3. 没有任何**仍有能力写**的进程持有就绪管道写端——助手（若存在）已不持有该
   inode 的 fd；主程序自己若仍持有，也因单线程且阻塞在读上而不可能再写/刷新。

响应里的 `mutual_wait` 字段给出证据：主进程 PID（`main_pid`）、助手 PID
（`helper_pid`，无助手为 `null`）、双方是否仍持有就绪管道写端、实收前缀十六进制
（`received_prefix_hex`）、两条管道的 inode、条件持续时长与 1 秒宽限。判定后
整组进程（含助手）都会被 `SIGKILL` 回收并 waitpid，不留僵尸。

### 本地主程序+助手样例

`sample/scale_helper_sample.c` 是与原采集程序同构的主/助手 ELF（仅标准库、
静态编译）：

* 主程序先 `write(2)` 出 `READY` 前缀（立即可见于管道），fork 至多一个助手后
  阻塞在 `fgets()` 等开秤确认；无信号处理、读无超时。
* 助手关闭自己的 stdout（fd 1），只保留 `dup` 出来的写端（fd 3）。
* 模式（argv[1] 或环境变量 `SCALE_HELPER_MODE`，延迟可用
  `SCALE_HELPER_DELAY_S` 覆盖）：
  * `happy`（默认）：2 秒后用保留的写端补 `\n` 再关闭退出——服务随即发
    `OPEN`，应收到回执 `02 0A 0D 00 03`；
  * `deadlock`：约 0.2 秒后关闭**最后一个**写端，然后继续自检循环——服务从
    关闭时刻起 1 秒内判 `mutual_wait`；
  * `nohelper`：不 fork，主程序自己阻塞在确认读上。

不依赖 HTTP 的本地演示：

```bash
gcc -O2 -static -o build/scale_helper_sample sample/scale_helper_sample.c
python3 -I sample/run_helper_demo.py
```

Docker Compose 下可用独立 profile 起一个指向该 ELF 的服务（默认 deadlock 模式，
宿主 8081 端口）：

```bash
docker compose --profile helper-sample up --build
curl 'localhost:8081/diagnose/pipe?mutual_wait_detect=1'
```

### 响应字段（每次运行）

| 字段 | 含义 |
|---|---|
| `outcome` | `timeout` / `mutual_wait` / `handshake_complete` / `receipt_timeout` / `receipt_truncated` / `exited_before_ready_line` / `ready_line_too_long` |
| `mutual_wait_detect` | 本轮是否开启了提前互等判定（仅 pipe 模式可为 true） |
| `mutual_wait` | 互等证据（仅 `outcome="mutual_wait"` 时非空）：主/助手 PID、双方是否仍持有就绪管道写端、实收前缀十六进制、管道 inode、条件持续毫秒与 1 秒宽限 |
| `first_byte_at_ms` | 启动后首次实收字节的时刻（毫秒）；未收到为 `null` |
| `ready_line_at_ms` | 启动后实收完整就绪行的时刻（毫秒）；未收到为 `null` |
| `ready_line` / `ready_line_hex` | 就绪行内容与十六进制 |
| `confirmation_sent` / `confirmation_sent_at_ms` | 是否发过开秤确认及发送时刻；服务**读齐就绪行才发确认** |
| `receipt_hex` | 实收回执的十六进制（如 `02 0A 0D 00 03`） |
| `receipt_matches_expected` | 回执是否等于预期的 `02 0A 0D 00 03` |
| `process_reaped` | 应答前样例进程是否已回收（kill + waitpid，不留僵尸） |
| `returncode` / `exit_detail` | 样例退出状态 |

### 典型结果

原样管道（约 2 s 后返回，应答前样例进程已被回收）：

```json
{
  "mode": "pipe",
  "outcome": "timeout",
  "timed_out": true,
  "first_byte_at_ms": null,
  "ready_line_at_ms": null,
  "confirmation_sent": false,
  "receipt_hex": null,
  "process_reaped": true,
  "returncode": -9
}
```

兼容试跑（首字节与整行均在约 150 ms 处实收，握手完成）：

```json
{
  "mode": "pty",
  "outcome": "handshake_complete",
  "first_byte_at_ms": 151.3,
  "ready_line_at_ms": 151.3,
  "ready_line": "READY",
  "confirmation_sent": true,
  "receipt_hex": "02 0A 0D 00 03",
  "receipt_matches_expected": true,
  "process_reaped": true,
  "returncode": 0
}
```

> 兼容模式把 pty 从终端设为 raw：回执里的 `0A`/`0D` 不会被 ONLCR 改写成
> `0D 0A`，也不再有回显；libc 仍认为是终端，stdout 保持行缓冲。

## 修复建议

让采集程序跑在 pty 上（即兼容试跑方式），或强制行缓冲
（`stdbuf -oL -eL <cmd>`），或在程序里补 `fflush()` / `setvbuf()`。

## 目录结构

```
sample/scale_sample.c          # 原始样例源码（Docker 构建时编译为 Linux ELF）
sample/scale_helper_sample.c   # 主程序+至多一个助手的本地样例（互等判定演示）
sample/run_helper_demo.py      # 不经 HTTP 的本地演示（happy / deadlock 两场景）
service/app.py                 # 诊断 API（仅标准库，无 pip 依赖）
Dockerfile                     # 多阶段：gcc 编译样例 → python:slim 运行服务
docker-compose.yml             # 一键启动；helper-sample profile 跑主/助手样例
```
