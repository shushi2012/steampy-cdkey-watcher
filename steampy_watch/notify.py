"""邮件通知 + 托盘图标。"""

from __future__ import annotations

import html
import logging
import smtplib
import ssl
import threading
from email.message import EmailMessage
from email.utils import formataddr, formatdate
from typing import Optional

from .config import MailConfig

log = logging.getLogger(__name__)


class Mailer:
    """异步发信：绝不阻塞监控主循环。"""

    def __init__(self, cfg: MailConfig) -> None:
        self._cfg = cfg
        self._lock = threading.Lock()
        self.last_error: Optional[str] = None

    def send(self, subject: str, text: str, html_body: str, timeout: float = 20.0) -> None:
        t = threading.Thread(
            target=self._send_sync,
            args=(subject, text, html_body, timeout),
            daemon=True,
            name="mailer",
        )
        t.start()

    def send_sync(self, subject: str, text: str, html_body: str, timeout: float = 20.0) -> bool:
        return self._send_sync(subject, text, html_body, timeout)

    def _send_sync(self, subject: str, text: str, html_body: str, timeout: float) -> bool:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = formataddr(("SteamPY 监控", self._cfg.user))
        msg["To"] = self._cfg.to
        msg["Date"] = formatdate(localtime=True)
        msg.set_content(text)
        msg.add_alternative(html_body, subtype="html")

        try:
            if self._cfg.use_ssl:
                ctx = ssl.create_default_context()
                with smtplib.SMTP_SSL(
                    self._cfg.smtp_host, self._cfg.smtp_port, timeout=timeout, context=ctx
                ) as smtp:
                    smtp.login(self._cfg.user, self._cfg.password)
                    smtp.send_message(msg)
            else:
                with smtplib.SMTP(self._cfg.smtp_host, self._cfg.smtp_port, timeout=timeout) as smtp:
                    smtp.ehlo()
                    smtp.starttls(context=ssl.create_default_context())
                    smtp.login(self._cfg.user, self._cfg.password)
                    smtp.send_message(msg)
        except Exception as exc:  # noqa: BLE001 - 邮件失败不应中断监控
            with self._lock:
                self.last_error = f"{type(exc).__name__}: {exc}"
            log.error("发信失败：%s", self.last_error)
            return False

        with self._lock:
            self.last_error = None
        log.info("邮件已发送：%s", subject)
        return True


def price_alert_body(
    name: str,
    appid: int,
    price: float,
    target: float,
    stock: Optional[int],
    week_low: Optional[float],
    all_low: Optional[float],
    url: str,
    steam_low: Optional[float] = None,
    edition_label: str = "",
) -> tuple[str, str, str]:
    """构造到价邮件的主题 / 纯文本 / HTML。

    edition_label 用于区分本体与豪华版，例如「豪华版」。同一 appid 同时监控
    多个版本时，主题里必须带上它，否则两封邮件看起来一模一样。
    若游戏名里已经含该标签（如「某游戏 豪华版」），不再重复拼接。
    """
    need_tag = bool(edition_label) and edition_label != "本体" and edition_label not in name
    tag = f"·{edition_label}" if need_tag else ""
    subject = f"【SteamPY到价】{name}{tag} ¥{price:.2f} ≤ ¥{target:.2f}"

    def fmt(v: Optional[float]) -> str:
        return "—" if v is None else f"¥{v:.2f}"

    stock_txt = "未知" if stock is None else str(stock)
    text = (
        f"{name}{tag}（appid {appid}）已到价\n\n"
        f"当前到手价：¥{price:.2f}\n"
        f"你的目标价：¥{target:.2f}\n"
        f"当前库存  ：{stock_txt}\n"
        f"7 日最低  ：{fmt(week_low)}\n"
        f"历史最低  ：{fmt(all_low)}\n"
        f"Steam史低 ：{fmt(steam_low)}（商店价，非 CDKey 市场价）\n\n"
        f"立即购买：{url}\n\n"
        f"提示：如需锁价，可在站内挂一张目标价 ¥{target:.2f} 的求购单。\n"
    )

    def row(k: str, v: str, strong: bool = False) -> str:
        style = "font-weight:600;" if strong else ""
        return (
            f'<tr><td style="padding:6px 12px;color:#666;">{html.escape(k)}</td>'
            f'<td style="padding:6px 12px;{style}">{html.escape(v)}</td></tr>'
        )

    html_body = f"""<!DOCTYPE html>
<html><body style="font-family:-apple-system,'Segoe UI',Roboto,sans-serif;background:#f6f7f9;padding:24px;">
  <div style="max-width:560px;margin:0 auto;background:#fff;border-radius:10px;padding:24px;">
    <h2 style="margin:0 0 4px;font-size:20px;color:#1a1a1a;">{html.escape(name)}{html.escape(tag)} 已到价</h2>
    <p style="margin:0 0 18px;color:#888;font-size:13px;">appid {appid} · SteamPY 国区 CDKey{html.escape(" · " + edition_label) if edition_label else ""}</p>
    <table style="border-collapse:collapse;width:100%;font-size:14px;">
      {row("当前到手价", f"¥{price:.2f}", True)}
      {row("你的目标价", f"¥{target:.2f}")}
      {row("当前库存", stock_txt)}
      {row("7 日最低", fmt(week_low))}
      {row("历史最低", fmt(all_low))}
      {row("Steam 史低", fmt(steam_low))}
    </table>
    <p style="margin:22px 0;">
      <a href="{html.escape(url)}"
         style="display:inline-block;background:#1f6feb;color:#fff;text-decoration:none;
                padding:12px 26px;border-radius:8px;font-size:15px;font-weight:600;">立即前往购买</a>
    </p>
    <p style="margin:0;color:#888;font-size:12px;line-height:1.6;">
      如需锁价，可在站内挂一张目标价 ¥{target:.2f} 的求购单，卖家挂出不高于该价时系统自动撮合。<br>
      「7 日最低 / 历史最低」是本程序自己采样到的 CDKey 市场价；「Steam 史低」是商店打折史低，两者口径不同。
    </p>
  </div>
</body></html>"""
    return subject, text, html_body


def problem_body(title: str, lines: list[str]) -> tuple[str, str, str]:
    subject = f"【SteamPY异常】{title}"
    text = title + "\n\n" + "\n".join(lines) + "\n"
    items = "".join(
        f'<li style="margin:4px 0;">{html.escape(x)}</li>' for x in lines
    )
    html_body = f"""<!DOCTYPE html>
<html><body style="font-family:-apple-system,'Segoe UI',Roboto,sans-serif;background:#f6f7f9;padding:24px;">
  <div style="max-width:560px;margin:0 auto;background:#fff;border-radius:10px;padding:24px;">
    <h2 style="margin:0 0 14px;font-size:19px;color:#b42318;">{html.escape(title)}</h2>
    <ul style="margin:0;padding-left:20px;color:#333;font-size:14px;line-height:1.7;">{items}</ul>
  </div>
</body></html>"""
    return subject, text, html_body


# ---- 托盘 ----

_TRAY_COLORS = {
    "ok": (46, 160, 67),        # 绿
    "warn": (219, 171, 10),     # 黄
    "error": (218, 54, 51),     # 红
    "paused": (128, 128, 128),  # 灰
}


class Tray:
    """pystray 托盘图标。未安装 pystray 时自动降级为无托盘。"""

    def __init__(self, on_check, on_open_pending, on_quit) -> None:
        self._on_check = on_check
        self._on_open_pending = on_open_pending
        self._on_quit = on_quit
        self._icon = None
        self._status = "启动中"
        self._color = "warn"
        self._available = False

    def start(self) -> None:
        try:
            import pystray
            from PIL import Image, ImageDraw
        except Exception as exc:  # noqa: BLE001
            log.warning("托盘不可用（%s），以纯后台模式运行", exc)
            return

        self._pystray = pystray
        self._Image = Image
        self._ImageDraw = ImageDraw
        self._available = True
        self._icon = pystray.Icon(
            "steampy_watch",
            self._make_image("warn"),
            "SteamPY 价格监控",
            menu=pystray.Menu(
                pystray.MenuItem(lambda _: self._status, None, enabled=False),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("立即检查", lambda: self._on_check()),
                pystray.MenuItem("打开到价列表", lambda: self._on_open_pending()),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("退出", lambda: self._on_quit()),
            ),
        )
        threading.Thread(target=self._icon.run, daemon=True, name="tray").start()

    def _make_image(self, color: str):
        Image, ImageDraw = self._Image, self._ImageDraw
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.ellipse((6, 6, 58, 58), fill=_TRAY_COLORS.get(color, (128, 128, 128)))
        d.ellipse((24, 24, 40, 40), fill=(255, 255, 255, 230))
        return img

    def set_status(self, status: str, color: str = "ok") -> None:
        self._status = status
        self._color = color
        if not self._available or self._icon is None:
            return
        try:
            self._icon.title = f"SteamPY 价格监控 — {status}"
            self._icon.icon = self._make_image(color)
            self._icon.update_menu()
        except Exception:  # noqa: BLE001
            pass

    def notify(self, title: str, message: str) -> None:
        if not self._available or self._icon is None:
            return
        try:
            self._icon.notify(message, title)
        except Exception:  # noqa: BLE001 - 部分系统不支持托盘气泡
            pass

    def stop(self) -> None:
        if self._available and self._icon is not None:
            try:
                self._icon.stop()
            except Exception:  # noqa: BLE001
                pass
