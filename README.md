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
SAMPLE_PATH=$PWD/build/scale_sample PORT=8080 python3 -I service/app.py
```

## API

GET 与 POST 均可。

| 端点 | 说明 |
|---|---|
| `GET /health` | 存活探针 |
| `POST /diagnose` | 依次跑两种模式，返回并排对比与根因结论 |
| `POST /diagnose/pipe` | **原样管道**：样例 stdin/stdout 接普通管道，预期 `timeout` |
| `POST /diagnose/pty` | **兼容试跑**：样例挂到 raw 伪终端，预期 `handshake_complete` |

可选查询参数：`line_timeout_ms`（就绪行超时，默认 2000）、`receipt_timeout_ms`
（回执超时，默认 2000），取值被钳制在 50–30000。

### 响应字段（每次运行）

| 字段 | 含义 |
|---|---|
| `outcome` | `timeout` / `handshake_complete` / `receipt_timeout` / `receipt_truncated` / `exited_before_ready_line` |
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
sample/scale_sample.c   # 样例源码（Docker 构建时编译为 Linux ELF）
service/app.py          # 诊断 API（仅标准库，无 pip 依赖）
Dockerfile              # 多阶段：gcc 编译样例 → python:slim 运行服务
docker-compose.yml      # 一键启动
```
