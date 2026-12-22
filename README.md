 ros-cn-sync

一个轻量、零断档的 **MikroTik RouterOS 中国大陆 IPv4 地址列表（`CN`）自动增量同步工具**。

从上游权威数据源拉取最新中国 IPv4 CIDR 列表，自动聚合网段、合并局域网私网白名单，并与 RouterOS 现网 `CN` 地址列表做集合 Diff，通过 **SFTP + `/import`** 实现毫秒级零空窗增量同步。

## 核心特性

- **零断档增量更新**：先添加新增网段、再按 RouterOS 内部主键 `.id` 分批（每 50 条）删除过期网段，全程无空窗期，极大减少路由器 NAND 闪存擦写损耗。
- **自动保护手动白名单**：仅管理 `dynamic=no` 且不含自定义 `comment=` 的纯 IPv4 CIDR 条目，自动保留手动添加的动态解析域名和带备注白名单，绝不误删。
- **多重安全兜底**：
  - 上游条目数异常阈值校验（`3,000 ~ 20,000`），防止上游异常清空现网列表；
  - 强制合并 RFC1918 等局域网/保留私网白名单（`192.168.0.0/16`、`10.0.0.0/8`、`172.16.0.0/12`、`127.0.0.0/8`、`100.64.0.0/10`、`224.0.0.0/4`）并执行 `collapse_addresses` 聚合瘦身；
  - 推荐使用**最小权限 ROS 专用账号 + 专用无口令 SSH Key**，无需明文密码；
  - `/import` 执行后无论成功或异常，`finally` 块自动通过 SFTP 清理路由器上的临时 `.rsc` 文件。
- **结构化轮转日志**：集成 `loguru`，自动写入 `~/logs/ros-cn-sync.log`（10 MB 切割，保留 30 天），支持完整异常现场记录。

## 工作原理

```text
GitHub 上游 CN IPv4 源 (Loyalsoldier/geoip)
        │  1. 拉取并校验合法 IPv4 CIDR
        ▼
  2. 条数防呆校验 + 合并私网白名单 + CIDR 聚合瘦身
        │  3. SSH 读取 ROS 当前静态 CN 列表 (网段 -> *ID)，自动跳过手动备注与域名
        ▼
  4. Python 内存集合 Diff（无变化则直接优雅退出）
        │  5. 生成增量 .rsc（先 :do { add ... } on-error={}，再按 *ID 分批 remove）
        ▼
  6. SFTP 写入 ROS → /import 执行校验 → SFTP 自动清理临时文件
```

## 环境要求

- Python `>= 3.12`（推荐使用 [`uv`](https://docs.astral.sh/uv/) 管理环境）
- RouterOS v7（已开启 SSH/SFTP 服务）
- 运行宿主机可稳定访问 GitHub Raw（`raw.githubusercontent.com`）

## 快速开始

### 1. 克隆项目并安装依赖

```bash
git clone git@github.com:limingyan320/ros-cn-sync.git
cd ros-cn-sync
uv sync
```

### 2. 配置专用 SSH 密钥与 RouterOS 最小权限账号

在运行脚本的宿主机上生成一对专用密钥：

```bash
ssh-keygen -t ed25519 -f ~/.ssh/ros_cn_sync -N "" -C "ros-cn-sync"
scp ~/.ssh/ros_cn_sync.pub admin@192.168.88.1:ros_cn_sync.pub
```

在 RouterOS 终端创建最小权限用户组与专用账号，并导入公钥（建议加上 `address=` 限制仅允许宿主机 IP 登录）：

```routeros
/user/group/add name=cn-sync-group policy=ssh,ftp,read,write,test
/user/add name=cn-sync group=cn-sync-group address=<宿主机内网IP>/32 password="<随机超长密码>"
/user/ssh-keys/import public-key-file=ros_cn_sync.pub user=cn-sync
```

在宿主机验证免密登录（**必做**，同时会将 ROS 主机指纹写入 `~/.ssh/known_hosts` 供 Paramiko 校验）：

```bash
ssh -i ~/.ssh/ros_cn_sync -o IdentitiesOnly=yes cn-sync@192.168.88.1 \
  '/ip/firewall/address-list/print count-only where list=CN dynamic=no'
```

### 3. 配置环境变量并运行

项目通过以下环境变量注入配置：

| 变量名 | 是否必填 | 说明 | 示例 |
|---|---|---|---|
| `ROS_ADDRESS` | 是 | RouterOS 地址（IP 或域名） | `192.168.88.1` |
| `ROS_USER` | 是 | RouterOS 专用同步用户名 | `cn-sync` |
| `PRIVATE_KEY_FILE_NAME` | 是 | 专用 SSH 私钥的**绝对路径** | `/Users/yourname/.ssh/ros_cn_sync` |

在本地创建 `.env`（已被 `.gitignore` 忽略）后可直接运行测试：

```bash
uv run --env-file .env sync_cn.py
```

首次运行会对齐最新数据源，紧接着再跑一次应输出“已是最新，无需变更”。

## 定时任务部署

### macOS（`LaunchDaemon`，开机免登录后台自动运行）

推荐使用系统级 `LaunchDaemon` 配合 `UserName` 降权运行（参考项目中的 `.plist` 示例模板）：

1. 将模板中的路径、用户名及环境变量替换为本机实际值，安装到 `/Library/LaunchDaemons/` 并设置正确属主权限：
   ```bash
   sudo install -o root -g wheel -m 644 com.lumynous.ros-cn-sync.plist \
     /Library/LaunchDaemons/com.lumynous.ros-cn-sync.plist
   plutil -lint /Library/LaunchDaemons/com.lumynous.ros-cn-sync.plist
   ```
2. 注册到 `system` 域并立刻触发一次验收：
   ```bash
   sudo launchctl bootstrap system /Library/LaunchDaemons/com.lumynous.ros-cn-sync.plist
   sudo launchctl kickstart -k system/com.lumynous.ros-cn-sync
   ```
3. 查看运行状态与日志：
   ```bash
   sudo launchctl print system/com.lumynous.ros-cn-sync | grep -E "state =|last exit code"
   tail -n 20 ~/logs/ros-cn-sync.log
   ```

> **提示**：在 `LaunchDaemon` 的 `EnvironmentVariables` 中请显式设置 `HOME=/Users/<你的用户名>` 并配置 `UserName`，确保 `Path.home()` 与 `~/.ssh/known_hosts` 正确指向目标用户目录。

### Linux（`cron` 示例）

```cron
0 4 * * 0 cd /path/to/ros-cn-sync && /path/to/ros-cn-sync/.venv/bin/python sync_cn.py
```

*(请在 crontab 或 wrapper 中注入上述 3 个环境变量。)*

## 数据源与自定义

默认数据源定义在 [sync_cn.py](./sync_cn.py) 顶部：

- **`TARGET_URL`**：`https://raw.githubusercontent.com/Loyalsoldier/geoip/release/text/cn.txt`
- **`PRIVATE_NETS`**：内置 6 个保留/私网段，可按需追加固定直连网段。
- 如需在 RouterOS 侧添加个别**不被自动同步脚本触碰**的例外 IP 或域名，在 ROS `IP → Firewall → Address Lists` 添加 `list=CN` 条目时**填写任意 `Comment` 备注**即可自动受保护。

## 日志位置

- 应用日志（自动轮转）：`~/logs/ros-cn-sync.log`
- `launchd` 启动兜底日志：`~/logs/ros-cn-sync.launchd.err.log`
