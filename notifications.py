"""预约结果邮件；SMTP 凭据从独立文件读取。"""
import logging
from pathlib import Path
import smtplib
import ssl
from email.message import EmailMessage


def notify(config, account, day, start, end, result):
    if not config:
        return
    try:
        message = EmailMessage()
        message["Subject"] = f"图书馆预约结果：{result}"
        message["From"] = config["sender"]
        message["To"] = ", ".join(config["recipients"])
        message.set_content(f"账号：{account}\n日期：{day}\n时段：{start}-{end}\n结果：{result}\n")
        with smtplib.SMTP_SSL(config["host"], config.get("port", 465),
                              timeout=15, context=ssl.create_default_context()) as smtp:
            smtp.login(config["username"], Path(config["password_file"]).read_text().strip())
            refused = smtp.send_message(message)
            if refused:
                logging.error("结果邮件发送失败：部分收件人被拒绝 count=%s", len(refused))
            else:
                logging.info("结果邮件已被 SMTP 接受")
    except Exception as exc:
        logging.error("结果邮件发送失败 type=%s", type(exc).__name__)
