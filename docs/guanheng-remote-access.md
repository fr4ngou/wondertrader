# 观衡公网 HTTPS 接入

适用于观衡和 QMT 部署在 Windows 服务器 B，B 没有公网 IP，但可以主动访问另一台有公网 IP 的 Linux 服务器 A。示例中的 A 使用 Debian 或 Ubuntu、Nginx 和 Certbot，B 使用 Windows OpenSSH。浏览器和原生 Android App 共用 A 提供的 HTTPS 地址。

```text
建立隧道  B 的 SSH 客户端 ────────────→ A 的 SSH 服务

外部访问  浏览器 / Android App
             │ HTTPS
             ▼
           A 的 Nginx 公网 :443
             │ HTTP，A 的 127.0.0.1:18080
             ▼
           SSH 反向隧道 ──────────────→ B 的 127.0.0.1:18121
                                         观衡公网入口

本机访问  B 的浏览器 ─────────────────→ B 的 127.0.0.1:18120
                                         观衡本机及管理入口
```

| 示例值 | 用途与替换方式 |
| --- | --- |
| `guanheng.example.com` | 换成 A 的公网域名，并将 DNS A 记录指向 A 的公网 IPv4 地址 |
| A 的 `22/TCP` | B 连接的 SSH 端口。使用自定义端口时，同时修改安全组和 B 的 SSH 配置 |
| A 的 `80/TCP` 和 `443/TCP` | `80` 供 HTTP-01 证书验证及跳转，`443` 供公网 HTTPS |
| A 的 `127.0.0.1:18080` | 反向隧道在 A 的监听入口。改端口时同步修改 A 的 `PermitListen`、Nginx `proxy_pass` 和 B 的 `RemoteForward` |
| B 的 `127.0.0.1:18120` | 本机 Web 与系统管理，使用观衡 `server_port` 的实际值 |
| B 的 `127.0.0.1:18121` | 公网代理专用入口，使用观衡 `public_proxy_port` 的实际值 |

A 的云安全组和系统防火墙放行所需公网端口。`18080` 只供 A 本机使用，B 的两个观衡端口也只监听回环。B 需要能出站访问 A 的 SSH 端口。若设置了 AAAA 记录，A 的公网 IPv6 和 Nginx IPv6 监听也需要可用。

## 1. 配置 B 的观衡入口

先按[观衡操作手册](../apps/guanheng_manager/README.md)完成部署，启动过一次并确认本机能登录。停止 Guanheng Server，在实际部署目录的 `guanheng.json` 中合入以下字段。工程默认文件在 `build/guanheng-manager/guanheng.json`。

```json
{
  "public_origin": "https://guanheng.example.com",
  "public_proxy_port": 18121
}
```

保留文件中的其他字段。`public_origin` 填浏览器和 App 实际输入的 HTTPS 地址，地址只包含主机和可选端口。`public_proxy_port` 要与 `server_port`、`wt_monitor_port` 不同。保存后重新启动 Guanheng Server。

```powershell
Get-NetTCPConnection -State Listen -LocalPort 18120,18121 |
    Select-Object LocalAddress,LocalPort
Invoke-RestMethod 'http://127.0.0.1:18120/v1/auth/setup'
```

核对两个端口都只监听 `127.0.0.1`，登录状态返回 `configured: true`。本机 HTTP 与公网 HTTPS 各自建立会话，共用观衡账号。登录后两边的观衡 Web 均可管理策略组、发起回测、查看日志，以及配置和启停受管服务。写操作均校验当前会话、同源请求和会话防伪标记。管理器内部服务接口使用独立的本机端口。

## 2. 建立 SSH 反向隧道

在 B 上检查 `ssh.exe`。如果未安装，以管理员身份打开 PowerShell 安装客户端。隧道进程随后由日常登录 B 的 Windows 用户运行。 [Windows OpenSSH 安装说明](https://learn.microsoft.com/en-us/windows-server/administration/openssh/openssh_install_firstuse)

```powershell
if (-not (Get-Command ssh.exe -ErrorAction SilentlyContinue)) {
    Add-WindowsCapability -Online -Name OpenSSH.Client~~~~0.0.1.0
}
```

在 B 上为隧道生成一把独立密钥。选择一个尚未使用的文件名，已有密钥需要保留。配置无人值守时，使用该任务用户已解锁的 SSH Agent，或使用只允许该用户读取的专用无口令密钥。把 `.pub` 文件这一行交给 A，私钥留在 B。

```powershell
$sshDir = Join-Path $env:USERPROFILE '.ssh'
$keyPath = Join-Path $sshDir 'guanheng_reverse'
$tunnelDir = Join-Path $env:LOCALAPPDATA 'Guanheng\tunnel'
New-Item -ItemType Directory -Force -Path $sshDir,$tunnelDir | Out-Null
ssh-keygen -t ed25519 -f $keyPath
$taskUser = [Security.Principal.WindowsIdentity]::GetCurrent().Name
icacls.exe $keyPath /inheritance:r /grant:r "${taskUser}:(F)"
Get-Content -LiteralPath "$keyPath.pub"
```

在 A 上为转发创建单独的 SSH 用户，将刚生成的公钥写入其 `authorized_keys`。如果已有此用户，复用现有账号并保留原有密钥记录。

```bash
sudo adduser --disabled-password --gecos '' guanheng-tunnel
sudo install -d -m 700 -o guanheng-tunnel -g guanheng-tunnel /home/guanheng-tunnel/.ssh
sudoedit /home/guanheng-tunnel/.ssh/authorized_keys
sudo chown guanheng-tunnel:guanheng-tunnel /home/guanheng-tunnel/.ssh/authorized_keys
sudo chmod 600 /home/guanheng-tunnel/.ssh/authorized_keys
```

在 A 的 `/etc/ssh/sshd_config` 末尾为该用户设置专用规则。若已有匹配该用户的规则，将以下限制合入现有规则，并用 `sshd -T` 核对生效值。`MaxSessions 0` 禁止 shell 和 SFTP 会话，允许转发继续工作。 [OpenSSH 监听限制](https://man.openbsd.org/sshd_config#PermitListen) · [OpenSSH 会话限制](https://man.openbsd.org/sshd_config#MaxSessions)

```sshconfig
Match User guanheng-tunnel
    AuthenticationMethods publickey
    AllowTcpForwarding remote
    AllowStreamLocalForwarding no
    GatewayPorts no
    PermitListen 127.0.0.1:18080
    AllowAgentForwarding no
    X11Forwarding no
    PermitTunnel no
    MaxSessions 0
```

```bash
sudo sshd -t
sudo sshd -T -C user=guanheng-tunnel,host=localhost,addr=127.0.0.1 | \
  awk '/^(authenticationmethods|allowtcpforwarding|gatewayports|permitlisten|maxsessions) /'
sudo systemctl reload ssh
sudo ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
```

在 B 的 `%LOCALAPPDATA%\Guanheng\tunnel\ssh_config` 写入以下内容。`HostName` 可换成 A 的 SSH 地址，`RemoteForward` 右侧端口要与 B 的 `public_proxy_port` 一致。首次连接时核对 A 上读取的主机指纹，确认后记录到 `known_hosts`。后续启动使用严格的主机密钥检查。 [OpenSSH 反向端口转发](https://man.openbsd.org/ssh#R)

```sshconfig
Host guanheng-a
    HostName guanheng.example.com
    Port 22
    User guanheng-tunnel
    IdentityFile ~/.ssh/guanheng_reverse
    IdentitiesOnly yes
    HostKeyAlgorithms ssh-ed25519
    StrictHostKeyChecking yes
    BatchMode yes
    ExitOnForwardFailure yes
    ConnectTimeout 10
    ServerAliveInterval 30
    ServerAliveCountMax 3
    RemoteForward 127.0.0.1:18080 127.0.0.1:18121
```

在 B 的 PowerShell 先以前台方式测试。首次核对指纹时临时允许交互，成功后保留该窗口，在 A 的另一个终端测试转发入口。

```powershell
$sshConfig = Join-Path $env:LOCALAPPDATA 'Guanheng\tunnel\ssh_config'
ssh -NT -F $sshConfig -o BatchMode=no -o StrictHostKeyChecking=ask guanheng-a
```

```bash
sudo ss -ltn 'sport = :18080'
curl -fsS -H 'Host: guanheng.example.com' http://127.0.0.1:18080/v1/auth/setup
```

预期 A 的转发端口只监听 `127.0.0.1`，请求返回 `{"configured":true}`。验收后在 B 的前台窗口按 Ctrl+C，再启动常驻任务。

### 在 B 上登录 Windows 时自动建连

将以下脚本保存为 `%LOCALAPPDATA%\Guanheng\tunnel\start-tunnel.ps1`。任务与首次测试必须使用同一个 Windows 用户，以便读取其私钥和 `known_hosts`。此任务在该用户登录 Windows 后运行。SSH 断开时，脚本间隔 10 秒重连。 [Windows 计划任务的运行身份](https://learn.microsoft.com/en-us/powershell/module/scheduledtasks/new-scheduledtaskprincipal)

```powershell
$ErrorActionPreference = 'Stop'
$ssh = (Get-Command ssh.exe -ErrorAction Stop).Source
$config = Join-Path $PSScriptRoot 'ssh_config'
while ($true) {
    & $ssh -NT -F $config guanheng-a
    Start-Sleep -Seconds 10
}
```

```powershell
$taskUser = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$taskScript = Join-Path $env:LOCALAPPDATA 'Guanheng\tunnel\start-tunnel.ps1'
$taskPowerShell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$taskArgs = '-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy RemoteSigned -File "{0}"' -f $taskScript
$action = New-ScheduledTaskAction -Execute $taskPowerShell -Argument $taskArgs
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $taskUser
$principal = New-ScheduledTaskPrincipal -UserId $taskUser -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Seconds 0) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName 'Guanheng HTTPS Tunnel' -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings
Start-ScheduledTask -TaskName 'Guanheng HTTPS Tunnel'
Get-ScheduledTask -TaskName 'Guanheng HTTPS Tunnel'
```

已有同名任务时更新该任务，避免同时运行多个隧道实例。任务显示 `Running` 后，再从 A 重跑转发入口检查。

## 3. 在 A 上配置 HTTPS 和证书续期

先安装 Nginx 和 Certbot，并创建 HTTP-01 使用的目录。[Certbot webroot 模式](https://eff-certbot.readthedocs.io/en/stable/using.html#webroot)

```bash
sudo apt update
sudo apt install nginx certbot
sudo install -d -m 755 /var/www/guanheng-acme
sudoedit /etc/nginx/sites-available/guanheng
```

首次申请证书时，在站点文件中写入下列 HTTP 配置。

```nginx
server {
    listen 80;
    server_name guanheng.example.com;

    location ^~ /.well-known/acme-challenge/ {
        root /var/www/guanheng-acme;
        try_files $uri =404;
    }

    location / {
        return 301 https://guanheng.example.com$request_uri;
    }
}
```

```bash
sudo ln -s /etc/nginx/sites-available/guanheng /etc/nginx/sites-enabled/guanheng
sudo nginx -t && sudo systemctl enable --now nginx && sudo systemctl reload nginx
sudo certbot certonly --webroot -w /var/www/guanheng-acme -d guanheng.example.com
```

签发后，在同一个站点文件追加 HTTPS 配置。若同域名已有站点，将配置合入原站点，证书路径以 `sudo certbot certificates` 显示为准。代理保留浏览器和 App 的 `Host` 与 `Origin`，以便观衡按 `public_origin` 校验请求。 [Nginx 反向代理](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_set_header)

```nginx
server {
    listen 443 ssl;
    server_name guanheng.example.com;
    ssl_certificate /etc/letsencrypt/live/guanheng.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/guanheng.example.com/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;

    location / {
        proxy_pass http://127.0.0.1:18080;
        proxy_http_version 1.1;
        proxy_set_header Host $http_host;
        proxy_set_header Origin $http_origin;
        proxy_set_header Connection "";
        proxy_set_header X-Forwarded-Proto https;
        proxy_buffering off;
    }
}
```

`certonly --webroot` 负责更新证书文件。将下列脚本保存为 `/etc/letsencrypt/renewal-hooks/deploy/reload-guanheng-nginx`，让 Nginx 在续期成功后重读证书。 [Certbot 续期钩子](https://eff-certbot.readthedocs.io/en/stable/using.html#renewing-certificates)

```sh
#!/bin/sh
set -eu
/usr/sbin/nginx -t
/usr/bin/systemctl reload nginx
```

```bash
sudo chmod 755 /etc/letsencrypt/renewal-hooks/deploy/reload-guanheng-nginx
sudo nginx -t && sudo systemctl reload nginx
sudo systemctl enable --now certbot.timer
sudo certbot renew --cert-name guanheng.example.com --dry-run
```

如果 Certbot 显示的证书名称带后缀，`--cert-name` 填实际的 `Certificate Name`。

HTTP-01 的签发和续期验证都需要 Let's Encrypt 从公网访问该域名的 `80/TCP` 验证路径。HTTPS 此刻能打开，只说明当前证书和这条访问链路可用。若 HTTP 返回云厂商的备案拦截页，先处理备案接入和验证路径可达性，再复测续期。也可采用 DNS 服务商支持的 DNS-01 验证证书控制权。业务入口的公网可达性仍需另外验收。 [Let's Encrypt 验证方式](https://letsencrypt.org/docs/challenge-types/) · [阿里云网站备案阻断说明](https://help.aliyun.com/zh/icp-filing/basic-icp-service/web-site-for-the-record-to-block-1)

## 4. 验收与排查

从 A、B 之外的设备测试下面三项。然后分别使用公网浏览器、原生 Android App 和 B 的本机浏览器登录。使用只读查询核对数据，切换客户端时以同一个观衡服务地址为准。

```bash
curl -fsS https://guanheng.example.com/v1/auth/setup
curl -sS -o /dev/null -w '%{http_code}\n' https://guanheng.example.com/v1/auth/session
curl -sS -o /dev/null -w '%{http_code}\n' https://guanheng.example.com/admin/api/status
curl -sS -o /dev/null -w '%{http_code}\n' https://guanheng.example.com/internal/server-ready
```

预期依次为 `configured: true`、`401`、`401`、`404`。分别登录公网 HTTPS 与 B 的本机 HTTP，在策略页检查组合列表，在系统管理检查运行总览、上游网关、行情采集、WT 策略服务和日志。使用模拟账户验证改参以及启停策略。重启 B 或断开一次隧道后，检查计划任务重连和公网登录状态。

| 现象 | 检查位置 |
| --- | --- |
| SSH 连接失败或远程转发失败 | 确认 B 的出站 SSH、A 的安全组与 `journalctl -u ssh`，再检查转发端口是否已被其他进程占用及 `PermitListen` 生效值 |
| HTTPS 返回 `502` | 在 A 执行带 `Host` 的回环转发测试，再检查 B 的 Server 和 `public_proxy_port` |
| 返回 `400`，提示使用观衡配置的访问地址 | 检查浏览器地址、Nginx 转发的 `Host` 与 B 的 `public_origin` 是否一致，包含非默认端口 |
| HTTP-01 失败或出现备案页 | 从外部访问 `/.well-known/acme-challenge/` 下的测试文件，检查 DNS、80 端口和云厂商备案状态 |
| Chrome 正常，App 或其他浏览器报 `Connection reset` | 先对照同一时间的 Nginx 访问和错误日志。缺少访问记录时，可在 A 抓取握手阶段的 TCP/TLS 元数据，区分未到达 A、握手中断和代理错误。HTTP 的备案拦截页无法单独确认某次 HTTPS 重置的来源。 [阿里云连接重置排查](https://help.aliyun.com/zh/eip/support/faq-about-internet-connectivity) |

从 A 本机验证 HTTPS 时，可用 `curl --resolve guanheng.example.com:443:127.0.0.1 https://guanheng.example.com/v1/auth/setup` 连接回环 Nginx，同时校验公网域名的证书。外部设备的结果用于验证公网链路。当前域名证书需要匹配访问地址，直接填公网 IP 会用 IP 校验证书，也会改变观衡校验的登录来源。 [TLS 服务身份校验](https://www.rfc-editor.org/rfc/rfc9525.html#section-6.4)

如需停用公网入口，先在 B 停止并禁用隧道任务，再将 `public_origin` 清空并重启 Guanheng Server。A 上的站点可随之停用并重载 Nginx。B 的本机 Web 继续通过配置的 `server_port` 使用。
