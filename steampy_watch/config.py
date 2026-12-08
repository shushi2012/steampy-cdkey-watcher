"""配置加载与校验。"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML


class ConfigError(Exception):
    """配置文件内容不合法。"""


@dataclasses.dataclass(frozen=True)
class Game:
    appid: int
    target: float
    name: str = ""

    @property
    def label(self) -> str:
        return self.name or f"appid {self.appid}"


@dataclasses.dataclass(frozen=True)
class MailConfig:
    smtp_host: str
    smtp_port: int
    user: str
    password: str
    to: str

    @property
    def use_ssl(self) -> bool:
        return self.smtp_port == 465


@dataclasses.dataclass(frozen=True)
class Config:
    access_token: str
    interval_seconds: int
    request_timeout: int
    jitter_ms: tuple[int, int]
    mail: MailConfig
    games: tuple[Game, ...]

    @property
    def token_looks_unset(self) -> bool:
        t = self.access_token.strip()
        return not t or "粘贴" in t or t.upper().startswith("YOUR")


def _require(section: dict, key: str, where: str) -> Any:
    if key not in section or section[key] in (None, ""):
        raise ConfigError(f"{where} 缺少必填项：{key}")
    return section[key]


def load(path: Path) -> Config:
    if not path.is_file():
        raise ConfigError(f"配置文件不存在：{path}")

    yaml = YAML(typ="safe")
    with path.open("r", encoding="utf-8") as fh:
        raw = yaml.load(fh) or {}

    sp = raw.get("steampy") or {}
    token = str(_require(sp, "access_token", "steampy")).strip()
    interval = int(sp.get("interval_seconds", 60))
    if interval < 10:
        raise ConfigError("steampy.interval_seconds 不能小于 10 秒")
    timeout = int(sp.get("request_timeout", 15))
    jitter = sp.get("request_jitter_ms") or [300, 800]
    if not (isinstance(jitter, (list, tuple)) and len(jitter) == 2):
        raise ConfigError("steampy.request_jitter_ms 必须是两个数字，例如 [300, 800]")
    jitter_ms = (int(jitter[0]), int(jitter[1]))
    if jitter_ms[0] > jitter_ms[1]:
        raise ConfigError("steampy.request_jitter_ms 下限不能大于上限")

    m = raw.get("mail") or {}
    mail = MailConfig(
        smtp_host=str(_require(m, "smtp_host", "mail")),
        smtp_port=int(m.get("smtp_port", 465)),
        user=str(_require(m, "user", "mail")),
        password=str(_require(m, "password", "mail")),
        to=str(m.get("to") or _require(m, "user", "mail")),
    )

    games: list[Game] = []
    seen: set[int] = set()
    for idx, item in enumerate(raw.get("games") or [], start=1):
        if not isinstance(item, dict):
            raise ConfigError(f"games 第 {idx} 项不是键值对")
        try:
            appid = int(_require(item, "appid", f"games 第 {idx} 项"))
            target = float(_require(item, "target", f"games 第 {idx} 项"))
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"games 第 {idx} 项 appid/target 必须是数字：{exc}") from exc
        if target <= 0:
            raise ConfigError(f"games 第 {idx} 项 target 必须大于 0")
        if appid in seen:
            raise ConfigError(f"appid {appid} 重复配置")
        seen.add(appid)
        games.append(Game(appid=appid, target=target, name=str(item.get("name") or "")))

    if not games:
        raise ConfigError("games 至少配置一个游戏")

    return Config(
        access_token=token,
        interval_seconds=interval,
        request_timeout=timeout,
        jitter_ms=jitter_ms,
        mail=mail,
        games=tuple(games),
    )
