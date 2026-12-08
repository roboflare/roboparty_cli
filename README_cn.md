<div align="center">
<a name="readme-top"></a>

# roboparty_cli

**面向 RoboParty ROBOTO ORIGIN 机器人的 Python 控制平面。**

[English](./README.md) · [简体中文](./README_cn.md)

[![][release-shield]][release-link] [![][language-shield]][language-link] [![][license-shield]][license-link] [![][lastcommit-shield]][lastcommit-link]
<br/>
</div>

<details>
<summary><kbd>Table of contents</kbd></summary>

#### TOC

**Get started**

- [✨ 特性](#-特性)
- [🏗️ 架构](#️-架构)
- [🧩 模块](#-模块)
- [🚀 快速开始](#-快速开始)

**CLI & deploy**

- [🧰 命令行](#-命令行)
- [🔗 配对](#-配对)
- [🎮 交互模式](#-交互模式)
- [🛳 部署](#-部署)
- [🔨 开发](#-开发)

**Architecture & SDK**

- [🐋 会话运行时](#-会话运行时)
- [🌐 WebSocket 传输](#-websocket-传输)
- [🧠 遥测缓冲与历史](#-遥测缓冲与历史)
- [♻️ 所有权恢复](#️-所有权恢复)
- [🔌 roboparty.v1 兼容性](#-robopartyv1-兼容性)
- [🤝 板端 SDK 桥接](#-板端-sdk-桥接)

**SDK**

- [📦 客户端示例](#-客户端示例)

**Trust & governance**

- [🔏 信任存储安全](#-信任存储安全)
- [🛡️ 治理执行](#️-治理执行)
- [📚 文档](#-文档)
- [📝 许可证](#-许可证)
- [🤝 工程约定](#-工程约定)

</details>

## ✨ 特性

`roboparty` 为操作者提供统一的控制形状——鉴权、获取租约、发送带帧输入、读取遥测、释放——而传输层决定帧是 JSON 还是 protobuf：

- 🧩 **双传输路径** — `/ws-json` 使用兼容 `json_gateway.py` 的文本 JSON 帧；`/ws` 使用带子协议 `roboparty.v2.proto` 的 `roboparty.v1` `Envelope` 二进制帧（租约与心跳在两条路径上都是 JSON 文本帧）。
- 🔏 **Fail-closed 安全** — Bearer token 只放 header；远程主机强制 TLS SPKI pin；始终校验主机名；没有 trust-all 回退。
- 🔗 **配对与应用密钥** — `pair --uri` 用机器人签名的二维码注册本机 EC P-256 公钥，之后每条命令都用 challenge-response 换取 JWT；配对时记录的 pin 会被复用，已配对的远程机器人不再需要 `--tls-pin`。私钥保存在权限 `0600` 的文件里，token 从不落盘。
- 🎮 **共享会话** — 一次性命令与 TUI 共用 `Session`：租约所有权、后台心跳（`1s`）、输入刷新（`20Hz`）与遥测缓冲。
- 🛑 **显式停止语义** — `estop` 锁存软件停止；`estop-clear` 清除锁存（TUI 内会自动重获控制，一次性命令需再次 `lease acquire`）。`move stop` 不受租约门禁。`reset` 仅 admin 可用，且*不是*急停。
- 📦 **板端 SDK 包装** — `board motors|imu|motion|set-zero` 调用 `/opt/roboparty/sample` 下的上游 `roboparty_example` 脚本，不重复实现硬件驱动。
- 🧪 **协议测试** — 单测覆盖 JSON/proto 构造器、租约/心跳/释放顺序、错误码、CLI 分派与 TUI 按键处理。

> **兼容边界：** rp_server v2 已禁用旧 `AT+*` 文本命令和 UDP 控制。本 CLI 不会发送这些帧。

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 🏗️ 架构

这是权威 `roboparty.v1` 契约之上的薄客户端：`cli.py` 解析命令，`commands.py` 承载行为，`session.py` 管理所有权与生命周期，`transport.py` + `protocol.py` 负责分帧。

### 技术栈

![roboparty_cli architecture](./arch_cn.png)

图中展示了客户端分层：控制台、命令表面、会话所有权、传输/协议分帧以及鉴权/配置；`roboparty_rp_server` 是唯一的控制端点。

### 数据流

一条命令依次经过 pin 校验、WSS 连接、租约获取、带帧控制与遥测；`Session` 是所有权与新鲜度的唯一事实来源。

![roboparty_cli data flow](./dataflow_cn.png)

该流程是 fail-closed 的：身份 pin 校验先于 WSS 连接，每一帧控制都需要有效租约和新鲜输入。心跳与输入刷新维持所有权；`estop` 或 `lease.release` 终止它。

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 🧩 模块

| 模块 | 职责 |
|---|---|
| **`cli.py`** | 控制台入口；无参数进入交互 TUI，带子命令则一次性执行。 |
| **`commands.py`** | 共享命令表与处理器：查询、遥测、运动、安全及板端包装。 |
| **`session.py`** | 持久连接、租约状态机、心跳、点动循环与遥测缓冲。 |
| **`transport.py`** | 同步 WebSocket 客户端，兼容 `websockets` 10.x / 11+ 的 header 关键字。 |
| **`protocol.py`** | JSON 包构造器、protobuf `Envelope` 构造器、解码与错误映射。 |
| **`auth.py`** | `GET /identity` pin 校验、SSL 上下文构建、Bearer header 组装与自动换取 token。 |
| **`pairing.py`** | 配对 URI 解析、Ed25519 设备签名校验、EC P-256 应用密钥、`/pair/register` 与凭据文件。 |
| **`app_auth.py`** | `/ws-json` challenge-response 登录，用配对的应用密钥换取 JWT。 |
| **`config.py`** | CLI/环境优先级、loopback 检测与 WebSocket URL 构造。 |
| **`errors.py`** | 带退出码的错误类型及 `CONTROL_BUSY` / `CONTROL_STOPPED` 映射。 |
| **`tui.py`** | curses 界面：状态栏、命令日志、遥测面板、行编辑器与点动热键。 |

> **所有权边界：** 租约 TTL 为 `3000ms`，输入新鲜度为 `500ms`。仅发送 heartbeat 无法让过期的摇杆输入继续生效。

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 🚀 快速开始

```bash
# 1. 安装（JSON 传输无需其它依赖）
python3 -m pip install -e .

# 可选：protobuf 模式（policy/reset）需要 roboparty_proto 绑定。
# Debian 包已内置绑定；源码安装则先装 release 附带的 wheel（它不在 PyPI），
# 再装 extra：
#   python3 -m pip install ./roboparty_proto-*-py3-none-any.whl
#   python3 -m pip install -e '.[proto]'

# 2. 配置控制平面
export RP_SERVICE_TOKEN='<32 字符以上的服务 token 或配对 App JWT>'
export ROBOPARTY_TLS_PIN='<rp-server-pair 提供的 tlsSpkiSha256>'
export ROBOPARTY_HOST='127.0.0.1'

# 3. 校验身份与健康状态
roboparty health
roboparty identity

# 4. 移动（一次性命令自行获取并释放租约）
roboparty move forward --duration 1 --speed 0.6

# 5. 进入交互 TUI
roboparty
```

> 远程机器人的 TLS pin 是必需的：传 `--tls-pin` / `ROBOPARTY_TLS_PIN`，或先执行一次 `pair --uri`，之后会复用已保存的 pin。自签证书还需要 `--ca-cert /path/to/tls.crt`。
>
> 明文 `ws://` 只允许在 loopback 上通过 `--insecure-local` 使用。Token 绝不出现在 URL 中。
>
> 一次性 `lease acquire` 无法跨进程保持租约，因此不能接一条独立的 `move` 命令。需要跨命令持租约时请使用 TUI，或在 Python 中 `with Session(config).open(acquire=True)`。

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 🧰 命令行

`roboparty` 既是一次性控制器，也是交互式 shell。全局选项必须放在子命令之前。

```bash
# 查询 / 遥测
roboparty health
roboparty identity
roboparty status
roboparty sysinfo
roboparty telemetry --duration 3 --types imu,battery,motors

# 所有权 / 运动
roboparty lease acquire
roboparty lease release
roboparty lease status
roboparty move forward --duration 1 --speed 0.6
roboparty move back --duration 0.5
roboparty move left --duration 0.5
roboparty move right --duration 0.5
roboparty move stop
roboparty button x
roboparty enable  # X（使能）→ A（复位）→ B（推理）

# 安全 / 仅 protobuf
roboparty estop
roboparty estop-clear
roboparty --transport proto policy start --name walk
roboparty --transport proto policy stop --name walk
roboparty --transport proto reset

# 板端 SDK 包装
roboparty board motors
roboparty board imu
roboparty board motion --motion_file walk.npz --config_file robot.yaml --speed 0.5
roboparty board set-zero

# 配对（详见「配对」小节）
roboparty --host 192.168.1.20 pair --uri 'roboparty://pair?data=...'
roboparty --host 192.168.1.20 pair --forget
```

> `policy` 与 `reset` 只在二进制 `/ws` 上暴露，需要 `--transport proto`。`policy start` 与 `reset` 会先获取租约；`policy stop` 从不获取，因此在别的控制器持有租约时仍可停止。`reset` 还需 `admin` scope，用于清除电机错误——它不是急停。
>
> 一次性 `lease acquire` 会随进程退出而释放。要用多条命令保持租约，请用 TUI 或 `with Session(config).open(acquire=True)`。
>
> `button` 接受 17 个按键名，但 JSON 网关只映射 12 个（`a`、`b`、`x`、`y`、`lb`、`rb`、`ltb`、`rtb`、`du`、`dd`、`dl`、`dr`）。`ls`、`rs`、`start`、`select`、`mode` 只在 protobuf 路径存在；在 `--transport json` 下会直接以退出码 `7` 失败，而不是被静默丢弃。

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 🔗 配对

`roboparty` 可以向机器人注册自己，用应用密钥代替服务 token 鉴权。URI 来自机器人的二维码（或仅 localhost 可取的 `POST /pair/code`），并由机器人的 Ed25519 设备密钥签名，因此过期或被篡改的二维码会在注册之前就被拒绝。

```bash
# 1. 在机器人本机取一次性 URI（该接口仅 localhost 可用）
curl -sX POST http://127.0.0.1:9000/pair/code | jq -r .uri

# 2. 注册本机，并立刻做一次 challenge-response 自检
roboparty --host 192.168.1.20 pair --uri 'roboparty://pair?data=...'

# 3. 之后不再需要 token：CLI 用应用密钥换 JWT
roboparty --host 192.168.1.20 health
roboparty --host 192.168.1.20 --transport proto lease acquire

# 4. 用新码重新配对，或删除本机密钥
roboparty --host 192.168.1.20 pair --uri '<new URI>' --force
roboparty --host 192.168.1.20 pair --forget
```

- 应用私钥（EC P-256）保存在 `~/.config/roboparty/paired.json`，权限 `0600`，按 `host:port` 各一条；`--pair-file` / `ROBOPARTY_PAIR_FILE` 可改路径。它是 CLI 唯一写入磁盘的凭据——JWT 从不持久化。
- `pair` 会在发送 6 位配对码之前校验 URI 携带的 TLS pin，并拒绝过期、签名不符或未启用 TLS 的 URI。应用公钥为 DER SPKI 的 base64，`appKeyId` 是 `sha256(DER)[:16]`。
- 该 URI 还会记录 `tlsPin`；之后针对同一 `host:port` 的命令会回落到它，因此已配对的远程机器人不需要 `--tls-pin`，也不需要服务 token。显式 `--tls-pin` 始终优先。
- `POST /pair/code` 返回的 `expiresAt` 是浮点**秒**（`time.time() + ttl`）。CLI 同时接受秒与毫秒，并按收到的原始数值校验签名。
- token 优先级不变：`--token` > `RP_SERVICE_TOKEN` / `ROBOPARTY_TOKEN` > 配对应用密钥。需要凭据的命令会自动登录，并在本进程余下时间内复用该 JWT。
- JWT 900s 过期。服务端断开会话时，TUI 会自动重新登录并重连，并在仍可获取时重新取回租约；一次性命令则在下一次运行时重新登录。长时间无人值守的控制仍可使用服务 token。
- 配对只签发 `read`+`control` 应用密钥，从不带 `admin`（`/pair/register` 不接受 scopes），因此已配对机器人上的 `reset` 需要 admin 服务 token（`--token` / `RP_SERVICE_TOKEN`）。缺权限时服务端返回 `FORBIDDEN`，CLI 映射为退出码 `3`。
- 配对码一次性、允许 3 次尝试，`/pair/register` 本身按设计不鉴权。CLI 不重试，也从不打印配对码、私钥或 JWT。

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 🎮 交互模式

无参数运行 `roboparty` 进入 curses TUI。它保持一条 WebSocket，移动时刷新输入，退出时释放租约。服务端在最后一个控制帧之后 500ms 收回控制权，因此按暂停后继续按住移动键会重新取回租约，而不是被 `LEASE_REQUIRED` 一直拒绝。

![roboparty interactive mode demo](./interactive.gif)

演示展示 pin 校验、租约获取、`help` / Tab 补全、实时遥测、`F1` 点动模式下按住 `W`、`estop` / `estop-clear`，以及通过 `exit` 释放控制。

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 🛳 部署

CLI 是 `roboparty_rp_server` 的客户端；服务端必须已在机器人上运行（默认 `0.0.0.0:9000`）。配置通过环境变量和全局参数提供。

### 1. 配置

将需要的变量导出到 shell 或服务单元：

```bash
export RP_SERVICE_TOKEN='<token>'
export ROBOPARTY_TLS_PIN='<spki-sha256>'
```

如果机器人能给出配对 URI，这两个值都不是必需的：`roboparty --host <robot> pair --uri 'roboparty://pair?data=...'` 会保存应用密钥并自动登录（见 [🔗 配对](#-配对)）。两者同时存在时服务 token 优先。

| 变量 | 默认值 | 说明 |
|---|---|---|
| `ROBOPARTY_HOST` | `127.0.0.1` | rp_server 地址。 |
| `ROBOPARTY_PORT` | `9000` | rp_server 端口。 |
| `RP_SERVICE_TOKEN` / `ROBOPARTY_TOKEN` | *(空)* | Bearer token；CLI `--token` 优先。 |
| `ROBOPARTY_TLS_PIN` | *(空)* | 期望的 `tlsSpkiSha256`；非 loopback **必填**。 |
| `ROBOPARTY_CA_CERT` | *(空)* | 自签证书的 PEM 信任锚。 |
| `ROBOPARTY_TRANSPORT` | `json` | `json` 或 `proto`。 |
| `ROBOPARTY_DEVICE_ID` | `roboparty-cli` | protobuf header 中的 `device_id`。 |
| `ROBOPARTY_SAMPLE_DIR` | `/opt/roboparty/sample` | 上游示例脚本目录。 |
| `ROBOPARTY_PAIR_FILE` | `~/.config/roboparty/paired.json` | 配对应用密钥（按 `host:port` 一条，权限 `0600`）。 |
| `ROBOPARTY_INSECURE_LOCAL` | `0` | 启用 `ws://`；非 loopback 会被拒绝。 |

> 本 CLI 不读取 `.env` 文件；请在调用 shell 或服务 unit 中导出变量。

### 2. 构建

**方式 A — 可编辑安装：**

```bash
python3 -m pip install -e .
# 可选 protobuf 模式：先安装 roboparty_proto wheel，再执行
# python3 -m pip install -e '.[proto]'
```

**方式 B — Debian 包：**

```bash
sudo apt-get install -y debhelper dpkg-dev
dpkg-buildpackage -us -uc -b
sudo dpkg -i ../roboparty-cli_*.deb
```

> Debian 包为 `Architecture: all`，启动器安装在 `/usr/bin/roboparty`。

### 3. 运行

```bash
roboparty --version
roboparty --help
roboparty health
roboparty identity
TERM=xterm-256color roboparty  # help → lease acquire → move forward → exit
```

无硬件冒烟测试：在一个终端启动自带 mock 服务，另一个终端把 CLI 指向它。

```bash
scripts/dev_run.sh --mock --port 9000
# 另开一个终端（loopback 免 pin，明文 ws:// 需要 --insecure-local）
roboparty --insecure-local --token dev health
roboparty --insecure-local --token dev move forward --duration 1
roboparty --insecure-local --token dev telemetry --duration 3
roboparty --insecure-local --token dev --transport proto lease acquire
```

> mock 默认在连接时推送样例 `battery` / `imu` 帧，因此 telemetry 命令能看到输出；给 `dev_run.sh` 加 `--no-telemetry` 可关闭。
>
> mock 只在安装了 `roboparty_proto` 时解析二进制 `Envelope` 帧；租约与心跳在两种端点上仍是 JSON。绑定存在时 `policy` 与 `reset` 可在 mock 上跑通；若会话未持有租约，会以 `LEASE_REQUIRED` 拒绝（`policy stop` 例外）。
>
> mock 同样建模服务端的租约生命周期：输入帧必须来自租约持有者，最后一个输入帧之后 `500ms`（心跳不算）控制即过期，并主动推送 `lease/expired` 帧，因此无需硬件即可演练过期后的恢复路径。

### 4. 生产部署

```bash
export RP_SERVICE_TOKEN='<强随机服务 token，至少 32 字符>'
export ROBOPARTY_TLS_PIN='<rp-server-pair 提供的 pin>'
export ROBOPARTY_CA_CERT='/etc/rp-server/auth/tls.crt'
export ROBOPARTY_TRANSPORT='proto'
```

- 查询命令使用 `read` scope，运动命令使用 `control`；只有 `reset` 需要 `admin`，而配对从不授予它，所以已配对的机器人执行 `reset` 仍需服务 token。
- 通过 `RP_SERVICE_TOKEN` 轮换服务 token；配对撤销会立即使 App JWT 失效。
- 机器人上若已安装 `roboparty_proto`，优先使用 `--transport proto`；轻量诊断保留 `/ws-json`。
- 租约与心跳在**两条路径**上都是 JSON 文本帧；只有 `control`、`button`、`stop`、`policy_command`、`reset` 在 `/ws` 上使用二进制 `Envelope`。

> `estop` 成功只表示**软件**停止。接近机器人前请通过其它途径确认电机与物理急停状态。

### 5. 客户端状态与身份

`GET /identity` 每个 `Config` 只拉取一次并缓存，返回 `serial`、`model`、`machineId` 及 `spkiSha256` / `tlsSpkiSha256`。CLI 在 TLS 握手阶段把 pin 绑定到对端证书的 SPKI，并在打开任何 WebSocket 前额外比对 identity 字段。

```bash
roboparty --json identity
```

> pin 不匹配会在任何控制帧发出前中止；非 loopback 缺少 pin 会在 TLS 握手前被拒绝，不会有任何请求到达机器人。

### 6. TLS 信任与本地调试

#### 校验 pin

SSL 上下文保持 `check_hostname=True` 与 `CERT_REQUIRED`；`--ca-cert` 增加自签信任锚，不存在 trust-all 模式。配置了 pin 时，上下文会在握手后校验对端证书：对证书的 `subjectPublicKeyInfo` 取哈希，与 pin 不一致即以退出码 `3` 中止。`/identity` 字段比对只是附加一致性检查，不是权威依据。

#### 本地 loopback 调试

`--insecure-local` 仅在 `host` 解析为 loopback 时降级为 `ws://` / `http://`，对任何远程地址都会被拒绝。

### 7. 数据卷

| 路径 | 用途 |
|---|---|
| `/opt/roboparty/sample` | `board` 调用的上游 `roboparty_example` 脚本。 |
| `/etc/rp-server/auth/tls.crt` | 通过 `--ca-cert` 传入的典型 PEM 信任锚。 |
| `~/.cache` *(无需)* | 不写 token 或遥测缓存：本 CLI 唯一写入的文件是配对应用密钥（`~/.config/roboparty/paired.json`，权限 `0600`）。 |

### 8. 内网 / 离线部署

- 将 wheel（`dist/*.whl`）或 `.deb` 拷贝进机器人，用 `pip install` 或 `dpkg -i` 安装。
- `.deb` 包含 `roboparty_cli`、`/usr/bin/roboparty` 启动器**以及** `roboparty_proto` 绑定，因此 protobuf 模式只需 `python3-protobuf (>= 4.21)`（列为 Recommends，apt 默认会安装）。
- `.github/workflows/release.yml` 会在 `dpkg-buildpackage` 之前，从钉住的 `roboparty_rp_server` commit 用该仓库的 `scripts/build_proto_wheel.py` 构建绑定，并把同一个 wheel 挂到 Release；只有契约变更时才移动这个 pin（仓库变量 `ROBOPARTY_PROTO_REF`）。
- TLS pin 从带外配对 URI 获取；内网环境不要依赖公共 CA。
- 若发行版的 protobuf runtime 低于 4.21，绑定无法导入，请使用 `ROBOPARTY_TRANSPORT=json`；JSON 与配对仍可用。

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 🔨 开发

| 目标 | 效果 |
|---|---|
| `python3 -m pytest -q` | 运行协议、CLI、会话与 TUI 单测。 |
| `python3 -m pip install -e .` | 安装 `roboparty` 控制台入口。 |
| `python3 -m build` | 在 `dist/` 生成 wheel 与 sdist。 |
| `dpkg-buildpackage -us -uc -b` | 构建 Debian `all` 包。 |
| `roboparty --help` | 打印完整命令表面。 |

`python3 -m build` 会自行准备构建依赖；`--no-isolation` 复用解释器里的 setuptools 与 wheel，因此仅当两者为 setuptools 77 及以上时可用（更旧的版本不认 PEP 639 的 `license` 元数据）。

### 端到端测试

| 命令 | 效果 |
|---|---|
| `scripts/dev_run.sh --mock --port 9000` | 启动自带 mock rp_server 做离线检查；默认推送样例遥测，`/ws-json` 与 `/ws` 都只处理文本帧。 |
| `roboparty health && roboparty identity` | 验证 HTTP 发现与 TLS pin 解析。 |
| `TERM=xterm-256color roboparty` | 手动验证 TUI 历史、点动、急停与租约释放。 |
| `roboparty --transport proto policy start --name walk` | 装好 `python3-protobuf (>= 4.21)` 后验证 protobuf 专用命令。 |

> 报告控制失败时请附上命令、服务端响应与 `roboparty identity` 输出。不要粘贴 token。

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 🐋 会话运行时

`Session` 在一次命令或整个 TUI 生命周期内只持有一条 WebSocket。它启动接收线程、心跳线程（`1s`），点动时再启动控制线程（`20Hz`）。所有发送经过同一把锁，心跳帧与控制帧不会在帧中间交错。

| 线程 | 间隔 | 职责 |
|---|---|---|
| receiver | 阻塞 `recv(0.5s)` | 解码 JSON/Envelope，写入遥测缓冲和响应队列。 |
| heartbeat | `1s` | 续期 3000ms 租约 TTL。 |
| jog | `20Hz` | 发送按住方向的帧，松开时发送中立帧。 |

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 🌐 WebSocket 传输

支持两个端点，由 `--transport` 选择。

| 端点 | 帧 | 命令 | 说明 |
|---|---|---|---|
| `/ws-json` | 文本 JSON | `control`、`lease.*`、`heartbeat`、`stop`、遥测 | 默认路径，无 protobuf 依赖。 |
| `/ws` | 二进制 `Envelope` + 文本 JSON | `control`、`button`、`stop`、`policy_command`、`reset`（二进制）；`lease.*`、`heartbeat`（文本 JSON） | 需要 `roboparty_proto` 绑定（`.deb` 已内置）和子协议 `roboparty.v2.proto`。 |

> 租约帧在 `/ws` 上刻意保持 JSON：服务端会把其它二进制 body 交给控制租约处理器并返回 `LEASE_REQUIRED`，因此二进制 `lease_command` 在 WebSocket 上永远拿不到租约。

> 服务端回传的 `conn` / `query` 帧会被解码，但 CLI 从不发送它们。

> `websockets` 10.x 的 `extra_headers` 与 11+ 的 `additional_headers` 由 `transport.py` 中的兼容层处理。

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 🧠 遥测缓冲与历史

`Session.telemetry_snapshot()` 在线程安全的字典中保留最新的 `imu`、`battery`、`motors` 帧。TUI 以 `5–10Hz` 渲染到右侧面板；一次性 `telemetry` 命令打印新帧直到 `--duration` 结束。

命令编辑器在内存中保存历史（`Up` / `Down`），并用 `commands.py` 的 `COMMAND_TREE` 做 `Tab` 补全。不会写入磁盘。

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## ♻️ 所有权恢复

租约丢失或停止锁存绝不会被静默修复：

- `CONTROL_BUSY` → 退出码 `4`；其它控制器持有机器人。
- `CONTROL_STOPPED` → 退出码 `5`；先执行 `roboparty estop-clear`，再重新获取。
- 断连 → 线程停止；`Session.close()` 会**尝试**发送中立帧并释放租约，链路已断时打印告警。重连**不会**自动恢复控制。
- 输入空闲（`input_timeout_s`，500ms）→ 服务端收回控制并推送 `lease/expired`；客户端清除租约状态，TUI 显示 `lease=lost`，继续按住移动键会自动重新取回租约。手动 `lease acquire` 也总是真的发出帧。

> TUI 在状态栏显示租约状态（`acquired` / `lost` / `released`）与最近错误；不会抢占其它控制器的租约，也不会自动清除锁存。

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 🔌 roboparty.v1 兼容性

二进制模式构造 `Envelope`，并写入 `header.timestamp_ms`、`header.sequence` 与 `header.device_id`。

| Body | CLI 用途 |
|---|---|
| `control` / `button` | 摇杆与按钮帧。 |
| `query` | 仅解码；CLI 改用 HTTP 发现接口。 |
| `policy_command` | `policy start` / `stop`。 |
| `stop` | 锁存软件停止与清除。 |
| `reset` | 仅 admin 的电机错误清除。 |

> CLI 刻意不再构造 `lease_command`：`commands.proto` 把它保留给流式传输（serial/Bluetooth），而 `/ws` 上的二进制租约 body 会被以 `LEASE_REQUIRED` 拒绝。租约与心跳以 JSON 文本帧发送。

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 🤝 板端 SDK 桥接

`board` 包装上游示例脚本，而不是内嵌硬件代码。

| 命令 | 脚本 | 用途 |
|---|---|---|
| `board motors` | `motors_py_example.py` | CAN 电机枚举与 MIT 控制演示。 |
| `board imu` | `imu_py_example.py` | HiPNUC 串口/CAN IMU 数据流。 |
| `board motion` | `motion_player.py` | `.npz` 动作 200Hz 回放。 |
| `board set-zero` | `set_zero.py` | 交互式零位标定。 |

`board motors|imu|set-zero` 之后的参数会原样传给脚本，因此 `--rate 50` 这类上游参数无需 `--` 分隔符。

> 脚本或 SDK 缺失时给出可操作错误，绝不静默降级。

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 📦 客户端示例

本仓库提供 Python 客户端。其它语言客户端由上游维护，遵循同一协议契约。

| 语言 | 安装 | 包 / 模块 |
|---|---|---|
| Python | `python3 -m pip install -e .` | `roboparty_cli`（protobuf 模式：先装 `roboparty_proto` wheel，再用 `-e '.[proto]'`；`.deb` 已内置该 wheel） |
| Python（CLI） | `python3 -m pip install -e .` | `roboparty` 控制台脚本 |
| 板端 SDK | `sudo dpkg -i roboparty-py-example_*.deb` | `/opt/roboparty/sample` |

所有示例遵循同一流程：

1. **一次性** — `roboparty health` / `roboparty identity`
2. **取得所有权** — `with Session(config).open(acquire=True)` 或 TUI；一次性 CLI 命令每次调用各自取放租约
3. **动作与观察** — `move` / `button` / `telemetry`
4. **释放** — `lease release`、退出上下文管理器或退出 TUI

### Python

```python
from roboparty_cli.config import Config
from roboparty_cli.session import Session

config = Config(token="...", tls_pin="...", host="127.0.0.1")
with Session(config).open(acquire=True) as session:
    session.move("forward", duration=1.0, speed=0.6)
```

### 错误处理与限制

```python
from roboparty_cli.errors import CliError, LeaseError, StoppedError

try:
    session.acquire()
except LeaseError:
    ...
except StoppedError:
    ...
except CliError as exc:
    print("exit code:", exc.exit_code)
```

### 其它语言

其它语言客户端由上游维护并遵循同一协议契约，不在本仓库内。

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 🔏 信任存储安全

- **Python 客户端** — 依赖宿主机 `ca-certificates` 及可选的 `--ca-cert` 信任锚；不内置信任存储。
- **TLS pin** — 配对得到的 `tlsSpkiSha256` 在 TLS 层绑定到对端证书 SPKI；不匹配以退出码 `3` 在控制帧发出前中止。`/identity` 字段只是附加一致性检查。
- **Token** — 只放 header；绝不进入 URL、日志或 `README` 示例。
- **应用密钥** — 配对得到的 EC P-256 私钥是唯一写入磁盘的凭据（`paired.json`，文件 `0600`、目录 `0700`）；JWT 只存在内存中，900s 过期。

```bash
roboparty --json identity | jq -r '.tlsSpkiSha256 // .spkiSha256'
```

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 🛡️ 治理执行

每一帧控制都要跨越所有权边界：`Session` 必须持有租约，且输入必须新鲜。

| 变量 / 参数 | 默认值 | 含义 |
|---|---|---|
| `--transport` | `json` | `json`（`/ws-json`）或 `proto`（`/ws`）。 |
| `--insecure-local` | 关闭 | 仅允许 loopback 明文。 |
| `--tls-pin` | 环境变量 / 必填 | 远程主机 fail-closed pin。 |
| `estop` | 无 | 锁存软件停止，只能用 `estop-clear` 清除。 |

### `lease/safety enforcement`

`CONTROL_BUSY`、`CONTROL_STOPPED`、鉴权失败与 protobuf 依赖缺失分别映射到不同退出码（`4`、`5`、`3`、`7`）。CLI 从不绕过它们。

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 📚 文档

| 文档 | 用途 |
|---|---|
| [`README.md`](./README.md) | 英文主文档。 |
| [`README_cn.md`](./README_cn.md) | 简体中文镜像。 |
| [`pyproject.toml`](./pyproject.toml) | 打包与可选 protobuf extra。 |
| [`debian/`](./debian) | Debian 包元数据。 |
| [`roboparty_rp_server`](https://gitee.com/bangeek/roboparty_rp_server) | 权威协议与服务端契约。 |
| [`roboparty_example`](https://gitee.com/bangeek/roboparty_example) | 板端 SDK 脚本。 |

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 📝 许可证

MIT。详见 [LICENSE](./LICENSE)。

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 🤝 工程约定

- `src/roboparty_cli/` 是命令的唯一事实来源；不要把命令逻辑复制到 TUI。
- 协议字段必须遵循 `roboparty.v1` 与 `json_gateway.py`；不为旧 `AT+*` 增加兼容层。
- 每个新命令都需要在 `tests/` 中添加单测，并写入 `COMMAND_TREE`。
- 安全默认 fail-closed：不 trust-all、token 不进 URL、不隐式接管租约。

<div align="right">

[![][back-to-top]](#readme-top)

</div>

---

<div align="center">

Copyright © 2026 [roboflare][org]. <br/>
本项目采用 [MIT](./LICENSE) 许可证。

</div>

<!-- LINK GROUP -->

[org]: https://github.com/roboflare
[release-shield]: https://img.shields.io/github/v/release/roboflare/roboparty_cli?style=flat-square&labelColor=black&color=555
[release-link]: https://github.com/roboflare/roboparty_cli/releases
[language-shield]: https://img.shields.io/badge/language-Python-555?style=flat-square&labelColor=black
[language-link]: https://www.python.org/
[license-shield]: https://img.shields.io/github/license/roboflare/roboparty_cli?style=flat-square&labelColor=black&color=555
[license-link]: ./LICENSE
[lastcommit-shield]: https://img.shields.io/github/last-commit/roboflare/roboparty_cli?style=flat-square&labelColor=black&color=555
[lastcommit-link]: https://github.com/roboflare/roboparty_cli/commits/main
[back-to-top]: https://img.shields.io/badge/-BACK_TO_TOP-151515?style=flat-square
