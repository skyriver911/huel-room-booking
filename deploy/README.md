# Ubuntu 22.04 部署与配置

在使用 systemd 的新服务器上以 root 执行以下命令。预约进程使用独立的 library-booking 用户。已部署过的机器请先看第 6 步，避免覆盖凭据或启用重复调度。

## 1. 前提及代码获取

服务器需要 Python 3.9+，可访问学校 CAS `cas.huel.edu.cn`、预约站点 `libytj.huel.edu.cn`、依赖下载源及 SMTP 服务。浏览器登录需要可用的 Chromium 系统依赖。HTTP 200 不代表登录或预约成功，必须运行应用预检。

```sh
apt-get update
apt-get install -y git python3 python3-venv sqlite3 ca-certificates sudo logrotate nano
```

学校请求和 SMTP 都使用 TLS，勿关闭证书校验。Linux 预检会运行 `timedatectl`：

```sh
timedatectl show -p NTPSynchronized --value
```

预期输出为 yes。若未同步，先修复系统时间同步服务。

从公开仓库取得本版代码，后续命令均在项目根目录运行。

```sh
git clone --branch V1.0.2 --depth 1 https://github.com/skyriver911/huel-room-booking.git /opt/library-booking
cd /opt/library-booking
```
## 2. 用户、目录及依赖

首次安装执行；已有用户或目录时检查现状，不重复创建用户或覆盖配置。

```sh
useradd --system --user-group --no-create-home library-booking
install -d -m 750 -o root -g library-booking /etc/library-booking
install -d -m 700 -o library-booking -g library-booking /var/lib/library-booking
cd /opt/library-booking
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
PLAYWRIGHT_BROWSERS_PATH=/opt/library-booking-browsers .venv/bin/playwright install --with-deps chromium
```

代码、虚拟环境及浏览器由 root 管理，服务用户只需可读、可执行。Chromium 路径必须与 unit 中 `PLAYWRIGHT_BROWSERS_PATH` 一致。后续升级依赖时重新安装对应浏览器。

| 路径 | 所有者/权限 | 用途 |
| --- | --- | --- |
| `/opt/library-booking` | root 管理，服务账号可读及执行 | 代码与虚拟环境 |
| `/etc/library-booking` | root:library-booking，0750 | 私有配置和密码 |
| `config.json`、`*.password` | root:library-booking，0640 | 服务用户只读 |
| `/var/lib/library-booking` | library-booking:library-booking，0700 | 会话、数据库、锁 |
| 会话文件 | library-booking，0600 | 程序自动创建/更新 |

## 3. 多账号与邮件配置

下面按多账号示例安装两个账号；单账号改用 `config.example.json`，并只创建其 `password_file` 对应文件。以下 `install /dev/null` 命令仅限首次创建，重复执行会清空已有密码。

```sh
cd /opt/library-booking
install -m 640 -o root -g library-booking config.multi.example.json /etc/library-booking/config.json
install -m 640 -o root -g library-booking /dev/null /etc/library-booking/account1.password
install -m 640 -o root -g library-booking /dev/null /etc/library-booking/account2.password
```

用可信本地编辑器填写每个密码文件的一行学校密码，再编辑 `config.json` 中所有占位字段。示例里房间、楼层、人数和时段仍需根据自己资格核对。不要把密码写在 shell 命令参数或 Git 文件中。密码和会话路径应为服务器路径，不能照搬开发机 `/Users/...`。

如果需要邮件通知，在配置顶层添加 README 中的 `email` 对象。首次创建授权码文件：

```sh
install -m 640 -o root -g library-booking /dev/null /etc/library-booking/smtp.password
```

填写 SMTP 授权码并把 `email.password_file` 指向它。QQ 邮箱使用 `smtp.qq.com:465` 和隐式 TLS；代码没有 STARTTLS 支持，不使用 587。`recipients` 是字符串列表。账号内的完整 `email` 对象可覆盖共用设置。

### 填写配置示例

用 `nano /etc/library-booking/config.json` 编辑，字段逐项说明见[配置表](../README.md#配置说明)。

1. 将两个 account 换为各自的学校登录名，保留双引号。members 只填对应同行人的登录名，不能把预约人自己再填一次。
2. 分别用 `nano /etc/library-booking/account1.password` 和 `nano /etc/library-booking/account2.password` 写入对应密码。单账号示例只用 `/etc/library-booking/session.password`，权限同上，跳过双账号文件检查。
3. 示例默认先 402 再 502。如需先 502 再 402，把每个账号的 rooms 改成 `[100455376, 100455356]`，保留两个 floor_ids。上午和下午时段分别延后 0 秒和 5 秒提交。
4. 如需邮件，把[邮件示例](../README.md#邮件通知)中的 email 键值放在 database 同一级，字段之间用逗号分隔。替换示例地址，填写 SMTP 授权码文件，执行下方检查。

检查 JSON 语法及服务用户权限：

```sh
python3 -m json.tool /etc/library-booking/config.json > /dev/null
sudo -u library-booking test -r /etc/library-booking/config.json
sudo -u library-booking test -r /etc/library-booking/account1.password
sudo -u library-booking test -r /etc/library-booking/account2.password
sudo -u library-booking test -w /var/lib/library-booking
```

预期均退出 0。配置字段定义见根目录 README。首次会话文件不需要手工创建，但其父目录必须存在且可写。数据库父目录也需存在。


## 4. 启动前验证

从 `/opt/library-booking` 执行：

```sh
.venv/bin/python -m unittest discover -s tests -v
sudo -u library-booking env PLAYWRIGHT_BROWSERS_PATH=/opt/library-booking-browsers .venv/bin/python booking.py --config /etc/library-booking/config.json check
sudo -u library-booking env PLAYWRIGHT_BROWSERS_PATH=/opt/library-booking-browsers .venv/bin/python booking.py --config /etc/library-booking/config.json run --dry-run
```

预期离线测试全部通过，每个账号显示“预检通过”，两个应用命令均退出 0。检查、演练不会提交或发送邮件，但会访问学校并刷新会话。出现验证码、身份不符、成员不唯一或网络错误时先处理，不启动定时提交。

单独验证邮件时，用服务用户运行下面脚本；会向首个账号配置的收件人实际发送一封邮件，不提交预约：

```sh
sudo -u library-booking .venv/bin/python - <<'PY'
import logging
from booking import load, now
from notifications import notify
logging.basicConfig(level=logging.INFO)
c = load('/etc/library-booking/config.json')
a = c.get('accounts', [c])[0]
if not a.get('email'):
    raise SystemExit('首个账号未配置 email')
notify(a['email'], '部署邮件测试', str(now().date()), '00:00', '00:00',
       '通知测试，不代表已提交预约')
PY
```

预期日志“结果邮件已被 SMTP 接受”，并在收件箱或垃圾箱确认收到。`notify` 会捕获发送异常，不能仅凭脚本退出 0 判断邮件成功；部分收件人拒收也会记录错误。

若 Gmail 收不到通知，先在所有邮件及垃圾邮件中搜索“图书馆预约结果”。确认发件地址后，可用发件地址和该主题共同创建过滤器，勾选“不要将其发送至垃圾邮件”。

## 5. 安装服务与观察

确认没有其他设备运行同一预约任务后再执行。以下步骤会启用真实预约和每日轮转。logrotate 调试输出应识别一个日志文件，默认保留 30 份，最大 30 天：

```sh
install -m 644 deploy/library-booking.logrotate /etc/logrotate.d/library-booking
logrotate -d /etc/logrotate.d/library-booking
systemctl enable --now logrotate.timer
install -m 644 deploy/library-booking.service /etc/systemd/system/library-booking.service
systemctl daemon-reload
systemctl enable --now library-booking
systemctl status library-booking --no-pager
journalctl -u library-booking -n 100 --no-pager
```

预期为 `active (running)`，不等同于已成功预约。unit 设置网络和时间同步依赖、服务专用用户、状态目录、0077 umask、失败后 60 秒重启和基础隔离。退出码 3 阻止自动重启，但普通登录失败可能被账号线程捕获，仍需观察日志和邮件。

```sh
journalctl -u library-booking -f
systemctl stop library-booking
systemctl start library-booking
```

按需要单独执行对应命令。`stop` 会停止服务，`disable --now` 可同时取消开机启动。配置修改不会自动重载，检查完成后在放号窗口外重启。不要同时运行另一套调度；同一数据库锁只防止共享该路径的进程，无法防止不同数据库或不同服务器重复提交。


## 6. 备份、改配置及恢复

等本轮结束，在放号窗口外执行。以下命令针对默认路径，要求服务已经运行并创建数据库。

```sh
systemctl stop library-booking
backup=$(mktemp -d /var/backups/library-booking.XXXXXXXX)
cp -a /etc/library-booking "$backup/config"
sqlite3 /var/lib/library-booking/tasks.sqlite ".backup '$backup/tasks.sqlite'"
chmod 600 "$backup/tasks.sqlite"
echo "$backup"
```

修改配置后重新执行第 4 步的预检和演练。通过后执行 `systemctl start library-booking`，并按第 5 步查看状态。若新配置有误，从上面输出的备份目录恢复改过的配置和密码文件，保留权限，再次预检后启动。保留当前数据库，旧备份可能缺少最近的提交记录。

查看最近的预约状态，不输出账号和回执编号。

```sh
sqlite3 -readonly /var/lib/library-booking/tasks.sqlite 'SELECT day,start,end,room,state FROM attempts ORDER BY day DESC,start LIMIT 10;'
```

遇到 pending 先在学校页面核对。日志可能包含身份信息，只在受限环境中查看。
