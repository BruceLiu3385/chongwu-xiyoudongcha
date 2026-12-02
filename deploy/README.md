# 服务器部署和 GitHub 更新

GitHub `main` 是本项目的发布来源。服务器上的工作台通过 [正式站点](https://ziyanghao.wszzl.cn) 访问。Nginx 转发至 `127.0.0.1:8765`，工作台使用 `127.0.0.1:3307` 的独立数据库。源码在 `/opt/xiyou-workbench/app`，Python 3.12 虚拟环境在 `/opt/xiyou-workbench/venv`，持久化文件在 `/var/lib/xiyou-workbench`。

## 初次部署

1. 为域名配置 Nginx 和有效的 TLS 证书。宝塔管理的站点配置在 `/www/server/panel/vhost/nginx/ziyanghao.wszzl.cn.conf`。应用和数据库端口供服务器本机使用。
2. 创建工作台专用 MySQL 数据库和账号。服务账号只需要该数据库的建表与读写权限。选品数据、运行记录和工作台用户保存在数据库，已导入的亚马逊类目目录及部分配置保存在工作台数据目录。
3. 从 GitHub 拉取代码，创建 Python 3.12 虚拟环境并安装依赖。用专用系统用户运行工作台，给它项目目录的读取权限和工作台数据目录的写入权限。

```bash
git clone --branch main https://github.com/BruceLiu3385/chongwu-xiyoudongcha.git /opt/xiyou-workbench/app
cd /opt/xiyou-workbench/app
python3.12 -m venv /opt/xiyou-workbench/venv
/opt/xiyou-workbench/venv/bin/python -m pip install -r deploy/requirements.txt
```

服务环境配置在 `/etc/xiyou-workbench/workbench.env`，由服务管理器读取。把该文件的权限设为仅管理员可读写，密钥值只在服务器环境文件中填写。

```dotenv
WORKBENCH_PUBLIC_ORIGIN=https://ziyanghao.wszzl.cn
WORKBENCH_PORT=8765
WORKBENCH_STATE_DIR=/var/lib/xiyou-workbench
WORKBENCH_BOOTSTRAP_SECRET=<独立生成的高强度一次性初始化码>
MYSQL_HOST=127.0.0.1
MYSQL_PORT=3307
MYSQL_DATABASE=xiyou_workbench
MYSQL_USER=xiyou_app
MYSQL_PASSWORD=<服务器数据库密码>
XYDC_API_KEY=<西柚 REST 凭据>
XYDC_MCP_TOKEN=<西柚 MCP 凭据>
```

`WORKBENCH_PUBLIC_ORIGIN` 填写浏览器实际打开的 HTTPS 来源，包含域名和必要的端口。若调整应用端口，一并更新 `WORKBENCH_PORT`、Gunicorn 的 `--bind` 和 Nginx 上游地址。新数据库完成首次管理员设置前，需在页面输入服务侧的初始化码。可用 `openssl rand -hex 32` 为该次设置生成随机码。设置成功后，按正常维护流程移除服务环境中的初始化码并重启。

生产 systemd 配置维护在 [xiyou-workbench.service](xiyou-workbench.service)。它使用单工作进程和多线程，由同机的 `xiyou-mysql.service` 提供独立数据库。

```ini
[Unit]
Description=Xiyou Selection Workbench
After=network-online.target

[Service]
Type=simple
User=xiyou-workbench
Group=xiyou-workbench
WorkingDirectory=/opt/xiyou-workbench/app
EnvironmentFile=/etc/xiyou-workbench/workbench.env
ExecStart=/opt/xiyou-workbench/venv/bin/gunicorn --bind 127.0.0.1:8765 --workers 1 --threads 8 --timeout 120 deploy.wsgi:application
Restart=on-failure
UMask=0077

[Install]
WantedBy=multi-user.target
```

正式的 Nginx 绑定见 [ziyanghao.wszzl.cn.conf](ziyanghao.wszzl.cn.conf)。证书由 Certbot 经 `/var/www/xiyou-acme` 的 HTTP 验证目录签发，[配套计时器](xiyou-workbench-cert-renew.timer)每日检查续期。代理须向工作台传递外部 Host 与 HTTPS 协议，且用代理实际获取的来访 IP 覆盖客户端提供的请求头。

```nginx
client_max_body_size 34m;

location / {
    proxy_pass http://127.0.0.1:8765;
    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Real-IP $remote_addr;
}
```

启用服务后检查 `systemctl status xiyou-workbench`、`nginx -t` 和 `curl -fsS https://ziyanghao.wszzl.cn/api/auth/session`。未登录会话接口应返回 `user: null`。再通过浏览器完成首次设置，打开批次、结果集和连接状态页面确认。Gunicorn 使用一个工作进程管理后台任务队列和调用频率，任务和历史在 MySQL 里保存。[Gunicorn 使用说明](https://docs.gunicorn.org/en/stable/run.html)

## GitHub 访问

当前是公开仓库，服务器可直接通过 HTTPS 拉取。本机的 Git Credential Manager 继续用于开发和推送。若仓库以后改为私有，在服务器生成仓库级 SSH Deploy key，只将公钥加到仓库的 Settings → Deploy keys，并保留默认只读权限。首次连接前用 GitHub 公布的主机指纹校验 `github.com`。[Deploy keys](https://docs.github.com/en/authentication/connecting-to-github-with-ssh/managing-deploy-keys) · [GitHub SSH 主机指纹](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/githubs-ssh-key-fingerprints)

如果服务器临时无法连接 GitHub，可在本机从已经推送并确认的 `main` 生成 `git bundle create xiyou-workbench.bundle main`，用 `git bundle verify xiyou-workbench.bundle` 校验后通过管理连接传到服务器。服务器可用 `git clone --branch main <bundle 文件> /opt/xiyou-workbench/app` 启动。服务器恢复 GitHub 连接后，将 `origin` 设置为该 GitHub 仓库地址。[Git bundle 文档](https://git-scm.com/docs/git-bundle)

## 常规更新

在本机验证、提交并推送变更。服务器从 GitHub 更新前，记下当前提交号并备份 MySQL。若工作台存在正在执行的付费查询，等到批次或补查记录稳定后再选择重启时机。来自西柚的已确认补查响应由 MySQL 保存，恢复时会沿用原任务记录。

```bash
cd /opt/xiyou-workbench/app
git status --short
git rev-parse HEAD
git fetch origin
git log --oneline HEAD..origin/main
```

把已确认的 GitHub `main` 完整提交号交给 `deploy/update.sh`。脚本核对服务器工作树干净、分支可快进、远端提交符合预期，在安装该版本依赖后更新代码并重启工作台服务。使用有权写入部署目录并重启该服务的账号运行。[Git merge 文档](https://git-scm.com/docs/git-merge)

```bash
release_sha=$(git rev-parse refs/remotes/origin/main)
bash deploy/update.sh "$release_sha"
```

之后检查服务状态、HTTPS 会话接口和 `git rev-parse HEAD`。上传新类目或调整连接等维护操作所用的 `/var/lib/xiyou-workbench` 和 `/etc/xiyou-workbench/workbench.env` 由服务器保管。若需要回退，使用先前记录的提交，先核对它与当前数据库结构的兼容性，再切换代码、按对应版本安装依赖并验证服务。
