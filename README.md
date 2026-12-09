# plusone-meow-data

喜加一喵的**公开数据仓库**：采集脚本 + Actions + 对外 JSON。

App 从这里的 `data/version.json` 和 `data/freebies.json` 拉数据，走
`raw.githubusercontent.com` → GitHub Pages → jsDelivr 三级降级。

> **这个仓库必须保持 public。** raw 与 jsDelivr 对私有仓库一律 404，
> 私有化会直接让 App 拉不到数据。

## 目录

```
data/freebies.json          条目数组（契约见下）
data/version.json           {"hash","count","updated_at"}，hash 排除 fetched_at
collector/collect.py        Steam / Epic / Keylol 采集，支持 --dry-run / --only
collector/requirements.txt  只有 requests
.github/workflows/collect.yml  每 30 分钟一轮，concurrency 互斥 + Diff 降噪
```

## 契约

单条：

```json
{
  "id": "steam-2073620",
  "platform": "steam",
  "title": "暗区突围：无限",
  "url": "https://store.steampowered.com/app/2073620/",
  "free_type": "keep",
  "status": "active",
  "start_at": null,
  "end_at": null,
  "source": "steam_api",
  "confidence": "high",
  "fetched_at": "2026-12-09T03:00:00Z",
  "extra": {
    "app_id": "2073620",
    "sub_id": "1268275",
    "original_price": null,
    "is_f2p_conversion": true,
    "claim_channel": "api"
  }
}
```

`free_type` 五值：`keep` / `limited` / `key` / `dlc` / `unknown`。
`confidence` 三值：`high` / `medium` / `low`，**只有 `keep + high` 才会在 App 里出现自动入库按钮**。

## 本地跑

```bash
pip install -r collector/requirements.txt
python collector/collect.py --out data            # 写文件
python collector/collect.py --out data --dry-run  # 只打印
python collector/collect.py --only epic           # 只跑一个源
```

## 采集判据（别改坏）

- **Steam**：`price_overview.discount_percent == 100 且 final == 0` 才算限免；
  DLC 归到 `free_type: dlc`，不进入自动入库；试玩/Demo/原声一律过滤。
- **Steam 包号**：优先从页面里的 `AddFreeLicense(n)` / `data-packageid` 取；
  只有在确认 `-100%` 的前提下才允许回落到 `packages[]`。
  **绝不要**用常驻 F2P 页面的 `add_to_cart` 表单当包号——那是付费包
  （实测 CS2 的 `54029` 是 $14.99 的 Prime 升级包）。
- **Epic**：`price.totalPrice.discountPrice == 0` **且** 在
  `promotions.promotionalOffers[0].promotionalOffers[0]` 的时间窗内；
  不要用 `discountPercentage`（有折扣百分比为 0 但价格已归零的样本）。
- **Epic URL**：只能取 `offerMappings[0].pageSlug`。
  `productSlug` 对免费游戏常为 `null`，`urlSlug` 是裸 hex，**不是 URL 段**。
- **Keylol** 只是线索源：必须回查 `appdetails`，能解析出包号才升级 `confidence: high`。

## 首次部署清单

1. 仓库 Public，默认分支 `main`。
2. `Settings → Actions → General → Workflow permissions` 选 **Read and write permissions**
   （否则 Actions 没有权限把 `data/` 提交回去）。
3. `Actions` 里手动跑一次 `collect`，确认有提交产生。
4. 确认这两条能打开：
   - `https://raw.githubusercontent.com/<owner>/plusone-meow-data/main/data/version.json`
   - `https://raw.githubusercontent.com/<owner>/plusone-meow-data/main/data/freebies.json`
5. 回到 App：设置 → 数据源填 `<owner>/plusone-meow-data` → 保存并同步。

## 合规

采集端只读取公开接口与公开 RSS，不登录、不带任何凭证。
App 侧的自动领取完全在用户手机上执行，与本仓库无关。
