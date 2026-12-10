"""轮询引擎：采样 → 判定 → 提醒。"""

from __future__ import annotations

import dataclasses
import json
import logging
import time
from pathlib import Path
from typing import Optional

from . import config as cfgmod
from .api import EDITION_LABELS, ApiError, AuthError, Client, Quote
from .notify import Mailer, Tray, price_alert_body, problem_body
from .store import Store

log = logging.getLogger(__name__)

CONFIRM_ROUNDS = 2          # 连续满足多少轮才触发
ALERT_COOLDOWN = 6 * 3600   # 同游戏冷却 6 小时
PROBLEM_COOLDOWN = 24 * 3600  # 异常邮件每天最多一封
WEEK = 7 * 24 * 3600


@dataclasses.dataclass
class Hit:
    """一次到价事件。"""

    name: str
    appid: int
    price: float
    target: float
    stock: Optional[int]
    week_low: Optional[float]
    all_low: Optional[float]
    url: str
    edition: str = "standard"
    steam_low: Optional[float] = None


class Engine:
    def __init__(
        self,
        config_path: Path,
        data_dir: Path,
    ) -> None:
        self.config_path = config_path
        self.data_dir = data_dir

        self._config_mtime = 0.0
        self.cfg: cfgmod.Config = cfgmod.load(config_path)
        self.store = Store(data_dir / "watch.db")
        self.mailer = Mailer(self.cfg.mail)
        self.client = Client(
            self.cfg.access_token,
            timeout=self.cfg.request_timeout,
            jitter_ms=self.cfg.jitter_ms,
            profile_path=data_dir / "api_profile.json",
        )
        self.tray = Tray(
            on_check=self.trigger_check,
            on_open_pending=self.open_pending,
            on_quit=self.stop,
        )

        self._stop = False
        self._force_check = False
        self._pending: list[Hit] = []
        self._fail_streak = 0
        self._auth_broken = False
        self._last_ok_ts = 0

    # ---- 生命周期 ----

    def stop(self) -> None:
        self._stop = True

    def trigger_check(self) -> None:
        self._force_check = True

    def open_pending(self) -> None:
        import webbrowser

        for hit in self._pending:
            webbrowser.open(hit.url)
            break  # 只打开最新的一个，避免炸出十几个标签页

    def reload_if_changed(self) -> None:
        try:
            mtime = self.config_path.stat().st_mtime
        except OSError:
            return
        if mtime == self._config_mtime:
            return
        self._config_mtime = mtime
        try:
            new_cfg = cfgmod.load(self.config_path)
        except cfgmod.ConfigError as exc:
            log.error("配置热重载失败，继续用旧配置：%s", exc)
            return
        if new_cfg.access_token != self.cfg.access_token:
            self.client = Client(
                new_cfg.access_token,
                timeout=new_cfg.request_timeout,
                jitter_ms=new_cfg.jitter_ms,
                profile_path=self.data_dir / "api_profile.json",
            )
            self._auth_broken = False
            log.info("accessToken 已更新，客户端已重建")
        self.cfg = new_cfg
        log.info("配置已热重载：%d 个游戏", len(new_cfg.games))

    # ---- 单轮 ----

    def run_round(self) -> list[Hit]:
        self.reload_if_changed()
        hits: list[Hit] = []

        for game in self.cfg.games:
            if self._stop:
                break
            try:
                quote = self.client.quote(
                    game.appid, fallback_name=game.name, edition=game.edition
                )
            except AuthError as exc:
                self._on_auth_error(str(exc))
                return hits
            except ApiError as exc:
                self._on_game_error(game.appid, game.edition, str(exc))
                continue

            hit = self._handle_quote(game, quote)
            if hit is not None:
                hits.append(hit)

        if not self._auth_broken:
            self._fail_streak = 0
            self._last_ok_ts = int(time.time())

        if hits:
            self._pending = hits
        return hits

    @staticmethod
    def _ref_line(quote: Quote, rec_low: Optional[float]) -> str:
        """拼出「Steam 史低 / 本地 CDKey 最低」参考段。

        两个数字口径不同，必须分开标注，否则容易误判：
          * Steam 史低 = 商店打折史低，不是 CDKey 市场价
          * CDKey 最低 = 本程序自己采样到的最低到手价，只有跑起来之后才累积
        """
        parts: list[str] = []
        if quote.steam_low is not None:
            parts.append(f"Steam史低 ¥{quote.steam_low:.2f}")
        if rec_low is not None:
            parts.append(f"CDKey最低 ¥{rec_low:.2f}")
        return "  " + " · ".join(parts) if parts else ""

    def _handle_quote(self, game: cfgmod.Game, quote: Quote) -> Optional[Hit]:
        now = int(time.time())
        self.store.add_sample(
            appid=game.appid,
            game_id=quote.game_id,
            name=quote.name,
            price=quote.price,
            stock=quote.stock,
            raw=json.dumps(quote.raw, ensure_ascii=False)[:4000],
            edition=game.edition,
        )
        self.store.save_state(
            game.appid,
            game.edition,
            game_id=quote.game_id,
            last_price=quote.price,
            last_stock=quote.stock,
            last_ok_ts=now,
            last_error=None,
        )

        if quote.price is None:
            log.warning("%s：本轮未取到价格（可能下架或接口变更）", game.label)
            return None

        satisfied = quote.price <= game.target and quote.ok
        st = self.store.get_state(game.appid, game.edition)
        consecutive = int(st.get("consecutive") or 0)
        consecutive = consecutive + 1 if satisfied else 0
        self.store.save_state(game.appid, game.edition, consecutive=consecutive)

        # 本地统计到的 CDKey 最低价（含本轮），与触发口径一致：排除无货挂单
        rec_low, _ = self.store.record_low(game.appid, game.edition)
        log.info(
            "%s：¥%.2f（目标 ¥%.2f，库存 %s）%s%s",
            game.label,
            quote.price,
            game.target,
            quote.stock if quote.stock is not None else "?",
            self._ref_line(quote, rec_low),
            f"  连续 {consecutive}/{CONFIRM_ROUNDS} 命中" if satisfied else "",
        )

        if consecutive < CONFIRM_ROUNDS:
            return None

        last_alert_ts = int(st.get("last_alert_ts") or 0)
        last_alert_price = st.get("last_alert_price")
        new_low = last_alert_price is None or quote.price < float(last_alert_price) - 1e-9
        cooling = now - last_alert_ts < ALERT_COOLDOWN

        if cooling and not new_low:
            log.info("%s：在冷却期内且未创新低，跳过提醒", game.label)
            return None

        week_low = self.store.lowest_since(game.appid, now - WEEK, game.edition)
        all_low = self.store.lowest_ever(game.appid, game.edition)
        hit = Hit(
            name=quote.name or game.label,
            appid=game.appid,
            edition=game.edition,
            price=quote.price,
            target=game.target,
            stock=quote.stock,
            week_low=week_low,
            all_low=all_low,
            url=quote.detail_url,
            steam_low=quote.steam_low,
        )
        self._alert(hit)
        self.store.save_state(
            game.appid,
            game.edition,
            last_alert_ts=now,
            last_alert_price=quote.price,
            consecutive=0,
        )
        self.store.add_event(
            "alert",
            game.appid,
            f"¥{quote.price:.2f} <= ¥{game.target:.2f}",
            game.edition,
        )
        return hit

    # ---- 提醒 ----

    def _alert(self, hit: Hit) -> None:
        subject, text, html_body = price_alert_body(
            name=hit.name,
            appid=hit.appid,
            price=hit.price,
            target=hit.target,
            stock=hit.stock,
            week_low=hit.week_low,
            all_low=hit.all_low,
            url=hit.url,
            steam_low=hit.steam_low,
            edition_label=EDITION_LABELS.get(hit.edition, ""),
        )
        self.mailer.send(subject, text, html_body)
        self.tray.notify(f"{hit.name} 已到价", f"¥{hit.price:.2f} ≤ ¥{hit.target:.2f}")
        log.info("已触发提醒：%s ¥%.2f", hit.name, hit.price)

    def _on_auth_error(self, detail: str) -> None:
        self._auth_broken = True
        self._fail_streak += 1
        self.store.add_event("auth_error", None, detail)
        log.error("登录态失效：%s", detail)
        self.tray.set_status("token 失效，请更新配置", "error")
        self._send_problem_once(
            "accessToken 已失效",
            [
                detail,
                "请在浏览器登录 steampy.com，F12 → Application → Cookies 复制新的 accessToken，",
                f"写入 {self.config_path.name} 后保存即可（无需重启，会自动热重载）。",
            ],
            key="auth_error",
        )

    def _on_game_error(self, appid: int, edition: str, detail: str) -> None:
        self._fail_streak += 1
        self.store.save_state(appid, edition, last_error=detail)
        self.store.add_event("api_error", appid, detail, edition)
        log.warning("appid %s [%s] 本轮失败：%s", appid, edition, detail)
        if self._fail_streak >= 3:
            self.tray.set_status(f"连续 {self._fail_streak} 次失败", "error")
            self._send_problem_once(
                "接口连续失败",
                [
                    f"已连续 {self._fail_streak} 次请求失败。",
                    f"最后一次错误：{detail}",
                    "可能原因：网络中断、站点维护、或接口字段变更。",
                    "监控仍在运行，恢复后会自动继续。",
                ],
                key="api_error",
            )
        else:
            self.tray.set_status("运行中（有失败）", "warn")

    def _send_problem_once(self, title: str, lines: list[str], key: str) -> None:
        now = int(time.time())
        if now - self.store.last_event_ts(f"problem_sent:{key}") < PROBLEM_COOLDOWN:
            log.info("异常邮件在冷却期内，跳过：%s", title)
            return
        subject, text, html_body = problem_body(title, lines)
        self.mailer.send(subject, text, html_body)
        self.store.add_event(f"problem_sent:{key}", None, title)

    # ---- 主循环 ----

    def run(self) -> None:
        self.tray.start()
        self.tray.set_status("启动中", "warn")
        log.info("监控启动：%d 个游戏，间隔 %ds", len(self.cfg.games), self.cfg.interval_seconds)

        try:
            while not self._stop:
                started = time.time()
                self._force_check = False
                try:
                    hits = self.run_round()
                except Exception as exc:  # noqa: BLE001 - 单轮异常不应终止进程
                    log.exception("本轮异常：%s", exc)
                    self.store.add_event("crash", None, f"{type(exc).__name__}: {exc}")
                    hits = []

                if not self._auth_broken:
                    ts = time.strftime("%H:%M:%S")
                    if hits:
                        self.tray.set_status(f"{ts} 到价 {len(hits)} 个", "warn")
                    else:
                        self.tray.set_status(f"运行中 · 上次 {ts}", "ok")

                elapsed = time.time() - started
                wait = max(1.0, self.cfg.interval_seconds - elapsed)
                deadline = time.time() + wait
                while time.time() < deadline and not self._stop:
                    if self._force_check:
                        break
                    time.sleep(0.5)
        finally:
            self.tray.set_status("已停止", "paused")
            self.store.add_event("stop", None, "")
            self.store.close()
            self.tray.stop()
            log.info("监控已停止")


def run_once(config_path: Path, data_dir: Path) -> list[Hit]:
    """跑一轮就退出（调试用）。"""
    engine = Engine(config_path=config_path, data_dir=data_dir)
    try:
        return engine.run_round()
    finally:
        engine.store.close()
