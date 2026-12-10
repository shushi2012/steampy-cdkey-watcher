"""命令行入口。

用法：
    python -m steampy_watch dump 1245620      # 标定：抓原始 JSON 到 debug/
    python -m steampy_watch once             # 跑一轮，打印结果
    python -m steampy_watch test-mail        # 发一封测试邮件
    python -m steampy_watch run              # 常驻监控（带托盘）
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from . import config as cfgmod
from .api import ApiError, AuthError, Client
from .engine import Engine, run_once

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config.yaml"
DATA_DIR = ROOT / "data"
DEBUG_DIR = ROOT / "debug"
LOG_DIR = ROOT / "logs"


def setup_logging(verbose: bool = False) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s | %(message)s")

    file_handler = RotatingFileHandler(
        LOG_DIR / "watch.log", maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    file_handler.setFormatter(fmt)

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)

    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    root.handlers.clear()
    root.addHandler(file_handler)
    root.addHandler(console)


def cmd_dump(args: argparse.Namespace) -> int:
    cfg = cfgmod.load(CONFIG_PATH)
    if cfg.token_looks_unset:
        print("请先在 config.yaml 里填好 steampy.access_token", file=sys.stderr)
        return 2

    client = Client(
        cfg.access_token,
        timeout=cfg.request_timeout,
        jitter_ms=cfg.jitter_ms,
        profile_path=DATA_DIR / "api_profile.json",
    )
    name = ""
    for game in cfg.games:
        if game.appid == args.appid:
            name = game.name
            break

    print(f"正在抓取 appid {args.appid} 的原始响应…")
    try:
        data = client.dump(args.appid, fallback_name=name)
    except AuthError as exc:
        print(f"登录态失效：{exc}", file=sys.stderr)
        return 3
    except ApiError as exc:
        print(f"接口错误：{exc}", file=sys.stderr)
        return 4

    DEBUG_DIR.mkdir(parents=True, exist_ok=True)
    out = DEBUG_DIR / f"dump_{args.appid}_{time.strftime('%Y%m%d_%H%M%S')}.json"
    out.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"已保存：{out}")
    print(f"探测到的 appid 参数名：{data.get('detected_appid_param')}")
    for key, value in data["calls"].items():
        if isinstance(value, str):
            print(f"  ✗ {key} → {value}")
        elif isinstance(value, dict):
            keys = ", ".join(list(value.keys())[:8])
            content = value.get("content")
            n = len(content) if isinstance(content, list) else "-"
            print(f"  ✓ {key} → 字段 [{keys}] content={n}")
        elif isinstance(value, list):
            print(f"  ✓ {key} → list[{len(value)}]")
        else:
            print(f"  ? {key} → {type(value).__name__}")
    return 0


def cmd_once(args: argparse.Namespace) -> int:
    cfg = cfgmod.load(CONFIG_PATH)
    if cfg.token_looks_unset:
        print("请先在 config.yaml 里填好 steampy.access_token", file=sys.stderr)
        return 2
    hits = run_once(CONFIG_PATH, DATA_DIR)
    if not hits:
        print("本轮没有到价。")
    else:
        for hit in hits:
            print(f"到价：{hit.name} ¥{hit.price:.2f} ≤ ¥{hit.target:.2f}  {hit.url}")
    return 0


def cmd_test_mail(args: argparse.Namespace) -> int:
    from .notify import Mailer, price_alert_body

    cfg = cfgmod.load(CONFIG_PATH)
    mailer = Mailer(cfg.mail)
    subject, text, html_body = price_alert_body(
        name="测试游戏 ELDEN RING",
        appid=1245620,
        price=128.50,
        target=130.00,
        stock=7,
        week_low=131.20,
        all_low=118.00,
        url="https://steampy.com/cdKey/cdKey",
        steam_low=178.00,
    )
    subject = subject.replace("【SteamPY到价】", "【SteamPY测试】")
    print(f"正在通过 {cfg.mail.smtp_host}:{cfg.mail.smtp_port} 发送到 {cfg.mail.to} …")
    ok = mailer.send_sync(subject, text, html_body)
    if ok:
        print("发送成功，请查收（含垃圾箱）。")
        return 0
    print(f"发送失败：{mailer.last_error}", file=sys.stderr)
    print("常见原因：密码栏应填「授权码」而非登录密码；QQ 邮箱需先在设置里开启 SMTP 服务。")
    return 5


def cmd_history(args: argparse.Namespace) -> int:
    """查本地采样到的 CDKey 历史价格。"""
    from .api import EDITION_LABELS
    from .store import Store

    cfg = cfgmod.load(CONFIG_PATH)
    by_key = {g.key: g for g in cfg.games}

    # 待查列表：(appid, edition)
    targets: list[tuple[int, str]] = []
    if args.appid:
        appid = int(args.appid)
        if args.edition:
            targets = [(appid, args.edition)]
        else:
            # 指定 appid 但没指定版本时，查该 appid 下所有有数据的版本
            probe = Store(DATA_DIR / "watch.db")
            try:
                targets = [(a, e) for a, e in probe.all_targets() if a == appid]
            finally:
                probe.close()
            if not targets:
                targets = [(appid, "standard")]
    else:
        probe = Store(DATA_DIR / "watch.db")
        try:
            targets = probe.all_targets()
        finally:
            probe.close()
        if not targets:
            print("还没有任何采样数据。先启动监控：python -m steampy_watch run")
            return 1

    store = Store(DATA_DIR / "watch.db")
    try:
        since = int(time.time()) - args.days * 86400 if args.days else 0
        for appid, edition in targets:
            game = by_key.get(f"{appid}:{edition}")
            ed_label = EDITION_LABELS.get(edition, edition)
            label = game.label if game else f"appid {appid}"

            n, first_ts, last_ts = store.span(appid, edition)
            print("=" * 62)
            print(f"{label}  (appid {appid} · {ed_label})")

            if not n:
                print("  暂无采样数据")
                continue

            lo, lo_ts = store.record_low(appid, edition)
            span_days = (last_ts - first_ts) / 86400 if first_ts and last_ts else 0
            print(
                f"  采样 {n} 条，覆盖 {span_days:.1f} 天"
                f"（{time.strftime('%Y-%m-%d %H:%M', time.localtime(first_ts))}"
                f" ~ {time.strftime('%Y-%m-%d %H:%M', time.localtime(last_ts))}）"
            )
            if lo is not None:
                when = time.strftime("%Y-%m-%d %H:%M", time.localtime(lo_ts))
                print(f"  统计到的最低 CDKey 价：¥{lo:.2f}  （首次出现 {when}）")
            if game:
                print(f"  你的目标价：¥{game.target:.2f}", end="")
                if lo is not None:
                    gap = lo - game.target
                    print(f"    距最低价还差 ¥{gap:.2f}" if gap > 0 else "    已低于目标价")
                else:
                    print()

            rows = store.daily_stats(appid, since, edition)
            if not rows:
                print(f"  近 {args.days} 天无数据")
                continue

            if len(rows) == 1:
                r = rows[0]
                print()
                print(
                    f"  仅 1 天数据（{r['day']}）：最低 ¥{r['low']:.2f}"
                    f"  均价 ¥{r['avg']:.2f}  最高 ¥{r['high']:.2f}  采样 {r['n']} 条"
                )
                print("  跑满多天后这里会显示逐日走势。")
                continue

            print()
            print(f"  {'日期':<12}{'最低':>9}{'均价':>9}{'最高':>9}{'采样':>7}  走势（越短越便宜）")
            lows = [r["low"] for r in rows]
            hi, lw = max(lows), min(lows)
            for r in rows:
                bar = _sparkline(r["low"], lw, hi, width=22)
                print(
                    f"  {r['day']:<12}{r['low']:>9.2f}{r['avg']:>9.2f}"
                    f"{r['high']:>9.2f}{r['n']:>7}  {bar}"
                )
    finally:
        store.close()
    return 0


def _sparkline(value: float, low: float, high: float, width: int = 22) -> str:
    """价格映射成横条：越便宜越短，最贵占满宽度。"""
    if high - low < 1e-9:
        filled = width // 2
    else:
        # low -> 1 格，high -> 满宽，避免最便宜的显示成 0 格看不见
        ratio = (value - low) / (high - low)
        filled = 1 + round(ratio * (width - 1))
    filled = max(1, min(width, filled))
    return "█" * filled + "·" * (width - filled)


def cmd_run(args: argparse.Namespace) -> int:
    cfg = cfgmod.load(CONFIG_PATH)
    if cfg.token_looks_unset:
        print("请先在 config.yaml 里填好 steampy.access_token", file=sys.stderr)
        return 2
    engine = Engine(config_path=CONFIG_PATH, data_dir=DATA_DIR)
    try:
        engine.run()
    except KeyboardInterrupt:
        engine.stop()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="steampy_watch", description="SteamPY 国区 CDKey 价格监控"
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")
    sub = parser.add_subparsers(dest="command", required=True)

    p_dump = sub.add_parser("dump", help="抓取原始接口响应，用于标定字段")
    p_dump.add_argument("appid", type=int)
    p_dump.set_defaults(func=cmd_dump)

    p_once = sub.add_parser("once", help="跑一轮后退出")
    p_once.set_defaults(func=cmd_once)

    p_mail = sub.add_parser("test-mail", help="发一封测试邮件")
    p_mail.set_defaults(func=cmd_test_mail)

    p_hist = sub.add_parser("history", help="查本地采样到的历史价格")
    p_hist.add_argument("appid", nargs="?", type=int, help="只查某个游戏（默认全部）")
    p_hist.add_argument(
        "edition",
        nargs="?",
        choices=["standard", "deluxe", "other"],
        help="只查某个版本（默认该 appid 下所有版本）",
    )
    p_hist.add_argument(
        "--days", type=int, default=30, help="统计最近多少天，默认 30；0 表示全部"
    )
    p_hist.set_defaults(func=cmd_history)

    p_run = sub.add_parser("run", help="常驻监控")
    p_run.set_defaults(func=cmd_run)

    args = parser.parse_args(argv)
    setup_logging(args.verbose)
    try:
        return args.func(args)
    except cfgmod.ConfigError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        print(f"请检查 {CONFIG_PATH}（可参考 config.example.yaml）", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
