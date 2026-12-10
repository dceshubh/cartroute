# Price scans: error coding and stability

5 identical scans (5 staples × every brand within 5 mi, empty cache), run folders:
- `20261209T064541915428Z_price_sources`
- `20261209T064748648034Z_price_sources`
- `20261209T073614007568Z_price_sources`
- `20261209T073756652642Z_price_sources`
- `20261209T074009893941Z_price_sources`

## Why a store-item pair has no price (ranked)

340 store-item pairs across the runs; 200 ended without a fresh price.

| Code | Pairs | | Meaning |
|---|---:|---|---|
| `search.no_result` | 151 | ██████████████████████████████ | Nothing found and no reason recorded (the store doesn't list it online, or search missed it) |
| `source.home_page` | 16 | ███ | The cited URL was the site's home page |
| `source.category_page` | 15 | ███ | A category or aisle page: many products, no single price |
| `source.non_product_page_accepted_then` | 11 | ██ | Accepted when the scan ran; cites a category, search or storefront page (rule added later) |
| `source.other_non_product_page` | 5 | █ | Another non-product page |
| `source.store_page` | 2 | █ | A store-locator or weekly-ad landing page |

Rows the checks rejected (a pair can lose several rows before it ends unpriced):

- `source.home_page`: 16
- `source.category_page`: 16
- `source.no_citation`: 5
- `source.other_non_product_page`: 5
- `source.store_page`: 4

Re-validated: 11 rows accepted when they ran cite a page the current rules reject (category, search or storefront pages); they count as unpriced here: target 6, walmart 5.

## Stability across identical runs

- Priced pairs per run: 21, 28, 31, 33, 27 (of 85).
- Pairs priced in at least one run: 42; in every run: 19 → consistency 45% (95% CI 31%–60%).
- Of 29 pairs priced in 2+ runs: price within 5% every time 26; same source kind every time 28.

| Store | Item | Priced | Price range | Spread | Source kinds | Products seen |
|---|---|---:|---|---:|---|---:|
| costco | paneer | 4/5 | $10.45–$10.45 | 0% | delivery_app | 1 |
| fred_meyer | bananas | 5/5 | $0.55–$0.55 | 0% | kroger_api | 1 |
| fred_meyer | basmati rice | 5/5 | $3.99–$3.99 | 0% | kroger_api | 1 |
| fred_meyer | eggs | 5/5 | $2.65–$2.65 | 0% | kroger_api | 1 |
| fred_meyer | milk | 5/5 | $3.59–$3.59 | 0% | kroger_api | 1 |
| fred_meyer | paneer | 5/5 | $6.49–$6.49 | 0% | kroger_api | 1 |
| local-chef-store | bananas | 1/5 | $2.29–$2.29 | 0% | delivery_app | 1 |
| local-chef-store | basmati rice | 1/5 | $22.49–$22.49 | 0% | delivery_app | 1 |
| local-chef-store | eggs | 1/5 | $3.39–$3.39 | 0% | delivery_app | 1 |
| local-chef-store | milk | 1/5 | $9.02–$9.02 | 0% | delivery_app | 1 |
| local-chef-store | paneer | 1/5 | $30.81–$30.81 | 0% | delivery_app | 1 |
| local-metropolitan-market | bananas | 1/5 | $0.89–$0.89 | 0% | delivery_app | 1 |
| local-metropolitan-market | eggs | 1/5 | $3.99–$3.99 | 0% | delivery_app | 1 |
| local-metropolitan-market | milk | 1/5 | $5.89–$5.89 | 0% | delivery_app | 1 |
| local-pcc-community-markets | bananas | 5/5 | $0.44–$1.09 | 148% | delivery_app | 2 |
| local-pcc-community-markets | basmati rice | 1/5 | $4.49–$4.49 | 0% | delivery_app | 1 |
| local-pcc-community-markets | eggs | 5/5 | $6.99–$6.99 | 0% | delivery_app | 1 |
| local-pcc-community-markets | milk | 5/5 | $6.99–$6.99 | 0% | delivery_app | 2 |
| local-pcc-community-markets | paneer | 1/5 | $8.99–$8.99 | 0% | delivery_app | 1 |
| local-uwajimaya | bananas | 4/5 | $1.19–$1.19 | 0% | delivery_app | 1 |
| local-uwajimaya | eggs | 4/5 | $4.39–$4.39 | 0% | delivery_app | 1 |
| local-uwajimaya | milk | 4/5 | $3.59–$3.59 | 0% | delivery_app | 2 |
| qfc | bananas | 5/5 | $0.75–$0.75 | 0% | kroger_api | 1 |
| qfc | basmati rice | 5/5 | $3.99–$3.99 | 0% | kroger_api | 1 |
| qfc | eggs | 5/5 | $4.79–$4.79 | 0% | kroger_api | 1 |
| qfc | milk | 5/5 | $4.99–$4.99 | 0% | kroger_api | 1 |
| qfc | paneer | 5/5 | $7.99–$7.99 | 0% | kroger_api | 1 |
| safeway | bananas | 5/5 | $0.32–$0.89 | 178% | delivery_app | 4 |
| safeway | eggs | 5/5 | $1.99–$2.29 | 15% | delivery_app | 1 |
| safeway | milk | 5/5 | $4.69–$4.69 | 0% | delivery_app | 1 |
| target | bananas | 5/5 | $0.29–$0.29 | 0% | delivery_app, store_website | 3 |
| target | basmati rice | 2/5 | $3.89–$3.89 | 0% | store_website | 1 |
| target | eggs | 4/5 | $1.49–$1.49 | 0% | store_website | 2 |
| target | milk | 3/5 | $2.99–$2.99 | 0% | store_website | 2 |
| trader_joes | bananas | 5/5 | $0.23–$0.23 | 0% | store_website | 4 |
| trader_joes | basmati rice | 5/5 | $2.99–$2.99 | 0% | store_website | 2 |
| trader_joes | eggs | 3/5 | $5.99–$5.99 | 0% | store_website | 2 |
| walmart | basmati rice | 2/5 | $8.93–$8.93 | 0% | delivery_app | 1 |
| walmart | eggs | 1/5 | $1.67–$1.67 | 0% | delivery_app | 1 |
| walmart | milk | 2/5 | $3.68–$3.68 | 0% | delivery_app | 1 |
| walmart | paneer | 1/5 | $5.00–$5.00 | 0% | delivery_app | 1 |
| whole_foods | eggs | 1/5 | $3.99–$3.99 | 0% | store_website | 1 |

## Store accuracy: agent price vs the store's own website

Ground truth: 12 prices read on safeway.com, target.com, walmart.com and wholefoodsmarket.com with a store selected. Every agent row for the same store and item, across the runs, is compared (rows whose product or store differs from the truth are listed but not counted).

- Within 5% of the store's price: 13/30 (43%, 95% CI 27%–61%).
- delivery_app: 8/22 within; median |error| 9%; mean error +57%
- store_website: 5/8 within; median |error| 0%; mean error -6%
- 2 agent rows priced an item the store does not stock (online only).

| Store | Item | Agent | Store price | Error | Source | Agent says 'this store' | Counted |
|---|---|---:|---:|---:|---|---|---|
| safeway | milk | $4.69 | $4.29 | +9% | delivery_app | yes | yes |
| safeway | eggs | $1.99 | $1.99 | +0% | delivery_app | yes | yes |
| safeway | bananas | $0.75 | $0.18 | +317% | delivery_app | yes | yes |
| target | milk | $2.99 | $3.59 | -17% | store_website | no | yes |
| target | bananas | $0.29 | $0.29 | +0% | delivery_app | yes | yes |
| safeway | eggs | $2.29 | $1.99 | +15% | delivery_app | yes | yes |
| safeway | bananas | $0.32 | $0.18 | +78% | delivery_app | yes | yes |
| target | eggs | $1.49 | $1.69 | -12% | store_website | no | no |
| target | bananas | $0.29 | $0.29 | +0% | store_website | no | yes |
| walmart | milk | $3.68 | $3.72 | -1% | delivery_app | no | yes |
| walmart | basmati rice | $8.93 | $8.93 | +0% | delivery_app | no | yes |
| whole_foods | eggs | $3.99 | $2.99 | +33% | store_website | no | no |
| safeway | bananas | $0.89 | $0.18 | +394% | delivery_app | yes | yes |
| walmart | eggs | $1.67 | $1.97 | -15% | delivery_app | no | yes |
| target | basmati rice | $3.89 | $3.89 | +0% | store_website | no | yes (online only) |
