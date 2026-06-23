# Windows asyncio 卡死排查记录（web 服务无法启动）

> 本文档记录一次**未成功修复**的系统级问题排查。代码本身无问题，根因在 Windows 系统层。保留供下次排查参考，避免重复走弯路。

## 现象

`python scripts/start_local.py` 无法启动 web 服务：5 个 uvicorn 服务只打印 reloader 日志（`Uvicorn running on`），worker 进程**永远不出现** `Started server process` / `Application startup complete`，端口虽显示监听但服务实际不可用。

环境：Windows 11 + Python 3.12.10（装在 `C:\Users\王珣\AppData\Local\Programs\Python\Python312`）。

## 卡点定位（fauilthandler dump 铁证）

```cmd
python -c "import faulthandler; faulthandler.dump_traceback_later(3, exit=True); import asyncio; asyncio.run(asyncio.sleep(0.3)); print('OK')"
```

dump 显示卡在：

```
socket.py:295  in accept                       ← 永久阻塞
socket.py:627  in _fallback_socketpair
asyncio\proactor_events.py:787 in _make_self_pipe
asyncio\windows_events.py:316 in __init__     (ProactorEventLoop)
asyncio\runners.py run
```

**asyncio 创建 event loop 时必须 `socket.socketpair()` 建自管道**。Windows 无 AF_UNIX，走 `_fallback_socketpair`（bind loopback + connect + accept），`accept()` 永久阻塞 —— **说明 loopback 的 TCP 连接被内核网络层 hook 了**。

`time.sleep(0.3)` 完全正常（不碰网络），只有 `asyncio.run` 卡死（self-pipe 是 asyncio 硬依赖）。

## 已排除的假设（全部验证过，不要再试）

| 假设 | 验证方式 | 结果 |
|---|---|---|
| 代码问题（v1.3 vs HEAD） | `git diff v1.3..HEAD -- scripts/start_local.py` 空；4 服务 import 链全通 | ✗ 无关 |
| 依赖版本（uvicorn/fastapi/aiosqlite） | 版本与 v1.3 一致；写 aiosqlite→sqlite3+to_thread shim 替换也无效 | ✗ 无关 |
| venv 损坏 | 全局 base Python 同样卡 | ✗ 无关 |
| 中文用户路径 | 装到 `C:\py312`（纯英文）embeddable Python 也卡 | ✗ 无关 |
| ProactorEventLoop vs SelectorEventLoop | 两种 loop 都卡 | ✗ 无关 |
| 终端类型（git bash pipe stdout） | cmd 里单进程也卡 | ✗ 无关 |
| aiosqlite 线程 queue | 写 shim 替换，无效（卡在 aiosqlite 之前） | ✗ 无关 |
| uvicorn --reload worker spawn | 单进程不带 --reload 也卡 | ✗ 无关 |
| xxyun（新装 VPN） | wintun 驱动 STOPPED 没加载；xxyun 目录无 .sys；杀进程、关 VPN 都无效 | ✗ 无关 |
| 腾讯电脑管家 / ACE 反作弊 | 用户确认一直在，之前程序能跑 | ✗ 无关 |
| Winsock LSP | `netsh winsock reset` 清了 LSP（PrxerDrv=0），asyncio 还卡 | ✗ 不是 LSP |
| Wintun 驱动 | `sc query wintun` → STOPPED，没加载 | ✗ 没加载 |
| AF_UNIX 绕过 | Python on Windows 无 AF_UNIX（`hasattr(socket,'AF_UNIX')=False`） | ✗ 不可用 |

## 最终根因（已确认 —— Windows Insider 预览版网络栈回归 bug）

**关键铁证**：`ping 127.0.0.1` **100% 丢包**，`ping ::1` 也失败，TCP 连自己的任何 IP（127.0.0.1 / LAN IP）都永远超时 —— **内核 loopback 短路径完全不通**。这比 asyncio 卡死更底层：连最基础的 ICMP/TCP loopback 都死了，asyncio 的 `socketpair` 只是第一个受害者。

| 测试 | 结果 |
|---|---|
| ping 127.0.0.1 | 100% 丢包 |
| ping ::1（IPv6 loopback） | 失败 |
| TCP 连 127.0.0.1 → 自己 | 永远超时 |
| TCP 连 LAN IP → 自己 | 永远超时 |
| 禁用 WLAN 网卡后 ping 127.0.0.1 | 仍失败 |
| 路由表 127.0.0.0/8 | ✅ 正确指向 Loopback |
| Hyper-V / Defender 防火墙 | ✅ 未阻止 |
| minifilter 列表 | ✅ 全是微软自带 |
| 活动中的 VPN/TUN | ✅ 无劫持 |

故障在 **tcpip.sys / afd.sys / WFP callout 注册层**。所有用户态可改的配置都验证过且正常，但内核回环短路径就是不通。

**根因**：系统是 **Windows 11 build 26200.8655**，这是 **Dev / 25H2 Insider 预览版**渠道（稳定版只到 26100 / 24H2）。Insider 预览版这类「内核网络路径静默失效」有历史记录，用户态工具修不了，只能等微软下个版本修复，或退出 Insider 回到稳定版。

### 早期推测已被排除（保留作反面教材）

之前猜的「KB5094135/KB5094126 更新回归 + clash WFP 残留」**不是根因**。另一个 agent 验证以下全部无效：
- `netsh int ip reset` + `netsh int ipv6 reset` + 重启
- `netsh advfirewall reset`
- 重启 BFE + Firewall 服务（清 WFP 动态 filter）
- `wsl --shutdown`
- 禁用 WLAN 网卡 / Qualcomm Wi-Fi 7 驱动
- 卸载腾讯电脑管家（服务/驱动全清）
- `sfc`（找到并修复了损坏文件，但重启后仍坏）

这排除了所有用户态可修的因素，指向内核网络栈本身（Insider 预览版 bug）。

## 修复方向（针对 Insider 预览版网络栈 bug）

用户态修复全部无效（已验证）。根因在内核网络栈，只能：

1. **退出 Windows Insider 计划**（设置 → Windows 更新 → Windows 预览体验计划 → 停止获取预览版），等当前通道结束后回到稳定版 26100/24H2。这是根治。
2. **干净重装稳定版 Windows 11**（26100/24H2）。最彻底，但耗时。
3. **等微软修复**：Insider 下个版本可能修这个网络栈 bug，继续更新预览版即可。
4. **临时绕过（不动系统，推荐）**：
   - **Docker / WSL2 跑服务**：Linux 容器/子系统用 epoll + 自己的网络栈（WSL2 的虚拟网络），不受 Windows 内核 loopback 故障影响。项目已有 `docker-compose.yml`，`docker-compose up` 即可恢复 web 服务，零代码改动。
   - 这是当前「不重装系统」情况下唯一可行的恢复方式。

## 排查方法论（下次直接用，省 5 轮弯路）

### asyncio 卡死，第一动作：fauilthandler dump

```cmd
python -c "import faulthandler; faulthandler.dump_traceback_later(3, exit=True); import asyncio; asyncio.run(asyncio.sleep(0.3)); print('OK')"
```

dump 的栈底告诉你卡在哪个 C 调用：
- `socket.accept` / `_fallback_socketpair` / `_make_self_pipe` → loopback 被劫持（网络过滤驱动 / WFP）
- `GetQueuedCompletionStatus` → IOCP 问题
- `select` → socket select 被 hook

**不要猜根因，先 dump。**

### 不要在 git bash / Claude bash 里测 async

这些环境 stdout 是 pipe，asyncio 会假死（连 `asyncio.run(sleep(0.1))` 都不返回），dump 出来也是假象。**必须让用户在 cmd / PowerShell 手动跑。**

### 用进程级硬超时，不要用 asyncio.wait_for

```python
subprocess.run([sys.executable, "-c", code], timeout=6)
```

`asyncio.wait_for` 会被死锁绕过（timeout 信号本身被卡住）。

### 一锤定音的命令清单

```cmd
:: 1. 确认 asyncio 卡死位置
python -c "import faulthandler; faulthandler.dump_traceback_later(3, exit=True); import asyncio; asyncio.run(asyncio.sleep(0.3)); print('OK')"

:: 2. 确认同步代码正常（排除 Python 本体损坏）
python -c "import time; time.sleep(0.3); print('SYNC OK')"

:: 3. 全局 Python 排除 venv
C:\Users\<user>\AppData\Local\Programs\Python\Python312\python.exe -c "import asyncio; asyncio.run(asyncio.sleep(0.3)); print('OK')"

:: 4. 英文路径排除中文路径问题（embeddable Python）
::    下载 python-3.12.10-embed-amd64.zip 解压到 C:\py312
C:\py312\python.exe -c "import asyncio; asyncio.run(asyncio.sleep(0.3)); print('OK')"

:: 5. 查非微软 Winsock LSP
netsh winsock show catalog | findstr /i ".dll" | findstr /v /i "mswsock"

:: 6. 查最近安装的驱动（按时间）
powershell -Command "Get-ChildItem 'C:\Windows\System32\drivers\*.sys' | Sort-Object CreationTime -Descending | Select-Object -First 10"
```

## 教训

1. **asyncio 卡死先用 faulthandler dump，别猜**。这次绕了 5 轮（终端→aiosqlite→reload→路径→xxyun）全是猜，dump 早就给答案了。
2. **一次只改一个变量**，否则回退痛苦（这次改过 aiosqlite shim、4 个 database.py，回退花了功夫）。
3. **不要基于 Claude bash / git bash 的 async 测试下结论**（pipe stdout 假死）。
4. **不要自作主张重建 venv / 重装 Python**（破坏性大，且这次证明 Python 安装/路径/venv 全无关）。
5. **系统级问题（Windows 更新回归 / 内核驱动 hook / WFP 残留）代码层面无解**，修复要动系统（卸载更新 / 重置网络栈），复杂度高、风险大，需要用户自己权衡是否折腾。
6. **Python on Windows 无 AF_UNIX**（`socket.AF_UNIX` 不存在），asyncio 的 self-pipe 只能走 TCP loopback，所以一旦 loopback 被 hook，整个 asyncio 就废了 —— 这是 Windows + Python 的结构性脆弱点，没有代码绕过方案。
