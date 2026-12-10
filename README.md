# SteamPY 国区 CDKey 价格监控

盯住 steampy.com 国区（`/cdKey/cdKey`）指定游戏的最低到手价，跌破你设定的目标价时发邮件提醒。

**它只读不写**：不下单、不挂求购单、不碰你的资金。

---

## 为什么是「监控 + 邮件」而不是「自动下单」

通过分析站点前端 bundle，确认了这些事实：

1. **页面数据全部走 `/xboot/*` 接口**，纯 JSON，比抓 DOM 稳定得多。无登录态访问会 `302 → /xboot/common/needLogin`，所以必须带 `accessToken`。
2. **下单链路有验证码 + 支付密码 + Steam 账号绑定**（极验验证码与 `keyCaptchaV2`/`keyTokenV2` 系列接口）。全自动抢单要处理这些，属于用户协议灰区，账号风险高。
3. **站点自带求购单**（`/wantKeyOrder/*`）。想「到价自动成交」，正确做法是**你自己在网站上挂一张目标价求购单**，卖家挂出不高于该价时平台自动撮合——零风险、无需脚本。
4. 站点**没有内置降价提醒**，所以提醒部分必须自己轮询。

因此本工具的定位：**用最稳的只读轮询补上「提醒」这一环**，成交交给官方求购单。

---

## 目录

```
steampy_watch/
  __main__.py   CLI：dump / once / test-mail / history / run
  config.py     YAML 加载与校验（热重载）
  api.py        xboot 客户端：token 注入、参数名探测、价格解析
  store.py      SQLite：采样 / 状态 / 事件
  notify.py     SMTP 邮件 + 托盘图标
  engine.py     轮询循环、触发判定、冷却
config.yaml     你的配置
data/           watch.db、api_profile.json
debug/          dump 出来的原始 JSON
logs/           watch.log（滚动 2MB × 4）
```

## 安装

```bash
git clone https://github.com/shushi2012/steampy-cdkey-watcher.git
cd steampy-cdkey-watcher
pip install -r requirements.txt
```

`requests` / `ruamel.yaml` 若已存在会跳过；`pystray` + `Pillow` 只用于托盘图标，装不上也能跑（自动降级为纯后台）。

## 配置

```bash
cp config.example.yaml config.yaml     # Windows CMD 用 copy
```

然后填三处：

**1. `steampy.access_token`**

浏览器登录 steampy.com → F12 → Application → Cookies → `https://steampy.com` → 复制 `accessToken` 的值。

**2. `mail`**（QQ 邮箱为例）

- `smtp_host: smtp.qq.com`，`smtp_port: 465`
- `user`: 你的 QQ 邮箱
- `password`: **授权码**，不是登录密码。QQ 邮箱 → 设置 → 账户 → 开启「IMAP/SMTP 服务」→ 生成授权码
- `to`: 收件邮箱（可以和 `user` 相同）

**3. `games`**

```yaml
games:
  - appid: 1245620      # Steam App ID，商店页 URL 里那串数字
    name: ELDEN RING    # 仅用于邮件展示
    edition: standard   # 版本，可省略（默认 standard）
    target: 130         # 到手价 ≤ 130 就提醒
```

`edition` 指定监控哪个版本：

| 值 | 含义 |
|---|---|
| `standard` | 游戏本体（默认，不写就是它） |
| `deluxe` | 豪华版 / 终极版等加价版本 |
| `other` | 其他衍生版（如「预购奖励」版，原价与本体相同但内容不同） |

**同一个 appid 可以写多条**，分别盯不同版本、各设各的目标价：

```yaml
games:
  - appid: 1245620
    name: ELDEN RING
    edition: standard
    target: 130
  - appid: 1245620
    name: ELDEN RING
    edition: deluxe
    target: 180
```

同一 appid 的同一版本只能写一次，重复会报配置错误。

## 使用

### ① 验证登录态并标定字段（必须先做）

```bash
python -m steampy_watch dump 1245620
```

它会把各接口的原始 JSON 存进 `debug/`，并打印每个接口是否成功、返回了哪些字段。
**如果某个接口显示 ✗，说明站点字段有变动**，需要对照 `debug/` 里的真实响应调整
`steampy_watch/api.py` 中的 `PRICE_KEYS` / `STOCK_KEYS` 等字段名。

### ② 测试邮件通道

```bash
python -m steampy_watch test-mail
```

收到邮件即通道正常。失败会提示常见原因（授权码 / SMTP 未开启）。

### ③ 跑一轮看结果

```bash
python -m steampy_watch once
```

会打印每个游戏的当前价、目标价、库存，以及本轮是否触发。

### ④ 查历史价格

```bash
python -m steampy_watch history                        # 全部，默认最近 30 天
python -m steampy_watch history 1245620                # 某游戏的所有版本
python -m steampy_watch history 1245620 deluxe         # 某游戏的指定版本
python -m steampy_watch history 1245620 --days 14
python -m steampy_watch history --days 0               # 全部历史
```

输出示例（数据攒够多天后会显示逐日走势，条越短越便宜）：

```
ELDEN RING  (appid 1245620)
  采样 467 条，覆盖 12.0 天（2026-11-25 16:58 ~ 2026-12-07 16:53）
  统计到的最低 CDKey 价：¥112.40  （首次出现 2026-12-04 03:43）
  你的目标价：¥130.00    已低于目标价

  日期                 最低       均价       最高     采样  走势（越短越便宜）
  2026-11-28     121.50   125.30   128.60     36  ██████████████████████
  2026-11-30     115.20   119.80   123.40     36  ██····················
  2026-12-04     112.40   117.60   120.90     36  █·····················
```

**重要：历史数据从你启动监控那天开始累积。** 站点没有提供 CDKey 历史价格接口
（试过 5 个可能的路径全部 404），第三方站点（gg.deals / steamdb）也都拒绝访问。
所以「近几个月的最低价」只能靠自己跑出来——按 30 秒一轮、每个游戏 2 次请求估算，
N 个游戏每天约 `2880 × N` 条采样。

### ⑤ 常驻监控

```bash
start_debug.bat     # 前台，能看到日志，适合调通阶段
start_hidden.bat    # 后台无窗口
```

托盘图标颜色：🟢 正常 · 🟡 有失败/到价 · 🔴 token 失效或连续失败 · ⚪ 已停止。
右键菜单：立即检查 / 打开到价列表 / 退出。

### 开机自启

`Win+R` → `shell:startup` → 把 `start_hidden.bat` 的快捷方式丢进去。

## 触发规则

五个条件同时满足才发信：

| 闸门 | 规则 | 为什么 |
|---|---|---|
| 版本 | 按配置的 `edition` 精确选取 | 同一 appid 会返回「本体/豪华版/预购奖励版」，选错会盯成贵一截的版本 |
| 价格 | 明细最低挂牌价 ≤ target | 下单页 `lastAmount = data.keyPrice`，这就是实付价 |
| 库存 | 最低价那一档有货 | 过滤无货钓鱼挂单 |
| 连续确认 | 连续 2 轮都满足 | 过滤瞬时抖动 |
| 冷却 | 同游戏 6 小时内不重复 | 除非又创新低 |

### 四个实测踩到的坑（已在代码里处理）

**1. 同一 appid 对应多个商品**

某个 appid 可能返回 4 条：`游戏名 豪华版 (预购奖励)`、`游戏名 豪华版`、`游戏名(预购奖励)`、`游戏名`，
价格各不相同。取第一条会盯错版本。

站点**没有**「是否豪华版」的布尔字段，只能靠两个信号推断：

| 判定 | 依据 |
|---|---|
| 本体 | `basicFlag == "1"` |
| 豪华版 | `basicFlag == "0"` 且 `oriPrice` 高于本体原价 |
| 其他衍生版 | `basicFlag == "0"` 且 `oriPrice` 等于本体原价（如预购奖励版） |

判定逻辑在 `api.py` 的 `classify_editions()`。用 `edition` 配置项选择要盯哪个版本，
同一 appid 的不同版本可以同时监控，历史数据和提醒冷却各自独立。

**2. 列表接口的 `keyPrice` 是占位值**

`searchByAppId` 里 `keyPrice` 恒为 `0.1`/`0.3` 这类起价，不是真实价格。
当游戏暂无在售时**绝不能退回这个字段**，否则会产生「¥0.1 到价」的假提醒。

**3. `keyTxAmt` 是缓存值，会滞后**

`keyTxAmt` 看着像权威价（详情页「平台最低价」用它），但它有 `updateTime` 缓存，
会落后于实际挂单——你网页看到的价格可能比它低 0.1~1 元。

下单页的实付价逻辑确认了这一点：

```js
getParams: this.lastAmount = this.data.keyPrice   // 实付 = 挂单价
```

所以价格改为**实时从 `listSale` 明细算最低 `keyPrice`**，`keyTxAmt` 只做兜底。
（早期版本还错误地自己加 `handCost`，那是双重计费，已删除。）

**4. 实体 id 超出 int64**

`gameId` 是 19~22 位的超长数字串，超出 64 位整数范围（int64 上限约 9.2×10¹⁸）。
全程按字符串处理，SQLite 里 `game_id` 列是 `TEXT`。

## 日志里两个参考价的区别

每轮日志长这样：

```
ELDEN RING：¥128.50（目标 ¥130.00，库存 7）  Steam史低 ¥178.00 · CDKey最低 ¥128.50
```

| 字段 | 含义 | 来源 |
|---|---|---|
| 当前价 | 现在能买到的最低到手价 | `listSale` 明细实时算 |
| Steam史低 | **商店**打折史低 | `hisPrice` 字段 |
| CDKey最低 | **本程序采样到**的最低 CDKey 价 | 本地 SQLite |

**`Steam史低` 和 `CDKey最低` 是两个完全不同的市场，不要直接比。**
商店史低往往远高于 CDKey 市场价——CDKey 通常便宜得多。

## 邮件内容

主题：`【SteamPY到价】ELDEN RING ¥128.50 ≤ ¥130.00`

正文含：当前到手价 / 目标价 / 库存 / 7 日最低 / 历史最低 / Steam 史低 / 「立即前往购买」按钮（直达该游戏 CDKey 详情页）。

异常邮件前缀 `【SteamPY异常】`，**每天最多 1 封**：
- accessToken 失效 → 提示怎么重新获取（改完 `config.yaml` 保存即自动热重载，不用重启）
- 接口连续 3 次失败 → 提示可能原因

## 常见问题

**Q：token 多久过期？**
未知，取决于站点策略。失效时托盘变红 + 收到一封异常邮件，改配置即恢复。

**Q：偶尔出现 `Read timed out` 怎么办？**
已内置重试：超时、连接中断、5xx 会自动重试 3 次（间隔 1.5s、3s 递增）。
认证失效和业务错误不重试——重试也没用，只会拖慢一轮。
若某个版本连续多轮失败，日志里会有 WARNING，托盘变黄。

**Q：会被限流吗？**
默认 30 秒一轮、每请求 300–800ms 随机抖动。每个游戏每轮 2 次请求，
N 个游戏即 `N × 4` 次/分钟。若日志里频繁出现 429 或失败，把 `interval_seconds` 调回 60–300。

**Q：为什么 `dump` 里有些接口报「缺少必须输入的参数」？**
参数名实测是 `appId`（驼峰）。代码会依次试 `appId`/`appid`/`steamAppId` 等写法，
成功即记进 `data/api_profile.json`，后续直接复用。日志里其他写法报错属正常。

**Q：能查到这个游戏过去几个月的 CDKey 最低价吗？**
不能，站点没有这个接口。只能从启动监控那天开始自己积累，
用 `history` 命令查看。跑得越久数据越有价值。

**Q：想直接自动下单？**
不建议，理由见开头。要「到价自动成交」，去站内挂目标价求购单，这是官方支持且零风险的路径。

## 免责

仅做个人价格提醒，请求频率保持克制。请遵守站点用户协议。
