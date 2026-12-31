# 標高タイルの設計 v0.4

[概要](../README.md) ／ [要件定義](requirements.md) ／ [基本設計](design.md)

## 1. 成果と形式を独立に選ぶ

[dem2tiles の参照版](https://github.com/shiwaku/dem2tiles/tree/618498906954a1d2b8e999e8dfbd4b412bf64459) に合わせる。**標高の種類は DEM と DSM の 2 種、符号化方式は各 3 種。** PNG と WebP は画像の保存形式であり、符号化方式の数には含めない。

| 形式 | 指定名 | 画像と既定サイズ | 量子化幅 | NoData | 成果 |
|---|---|---|---:|---|---|
| Mapbox Terrain-RGB | `mapbox` | 可逆 WebP または PNG、512 px | 0.1 m | アルファ 0 | XYZ ＋ MBTiles |
| Terrarium | `terrarium` | 可逆 WebP または PNG、512 px | 1/256 m | アルファ 0 | XYZ ＋ MBTiles |
| 地理院標高タイル | `gsidem` | 数値 PNG、256 px | 0.01 m | RGB (128, 0, 0) | XYZ |

地理院形式は互換性を優先して 256 px、0.01 m、予約値での欠測を標準とする。参照実装のオプションで完全透過も選択できる。RGB 系は WebP を既定とし、PNG に切替可能。量子化幅は原データの標高精度を表さない。

| CLI 案 | 生成範囲 |
|---|---|
| `--products dem,dsm --tiles all` | 2 成果 × 3 形式で 6 セット。RGB 系は計 4 個の MBTiles も出力 |
| `--products dem --tiles gsidem,terrarium` | DEM の地理院・Terrarium のみ |
| `--products dsm --tiles mapbox --tiles-only` | 既存 DSM から Terrain-RGB だけ再作成 |
| `--tiles none` または省略 | COG・QML・品質確認まで。Docker は不要 |

## 2. 連携境界

行政区域を指定した場合、[切り出し済みの COG](design.md)だけをタイルの入力とする。区域コードや N03 の版が変わった場合は切り出し結果に対応するタイルを再作成する。

[エントリーポイント](https://github.com/shiwaku/dem2tiles/blob/618498906954a1d2b8e999e8dfbd4b412bf64459/docker_entrypoint.sh) は入力配下の TIFF を再帰的に探して統合する。そのため **1 回の呼び出しにつき 1 成果** とする。対象 COG だけを含むディレクトリを `/input:ro` に、対象専用の作業領域を `/output` に割り当てる。DEM と DSM の高さ、品質マスク、中間 TIFF の混入を防ぐ。最初は直列 2 回とし、点群は再読込しない。

```text
output/saitama/
├── dem/saitama_dem.tif          ＋ 同名 QML
├── dsm/saitama_dsm.tif          ＋ 同名 QML
├── qa/                          品質 TIFF と集計 JSON
├── pipelines/                   実行した PDAL 定義
├── work/dem2tiles/{dem,dsm}/    merged.tif、VRT、.state 等の非公開作業領域
├── tiles/
│   ├── dem/
│   │   ├── mapbox/{z}/{x}/{y}.webp
│   │   ├── mapbox.mbtiles
│   │   ├── terrarium/{z}/{x}/{y}.webp
│   │   ├── terrarium.mbtiles
│   │   └── gsidem/{z}/{x}/{y}.png
│   └── dsm/                     同じ 3 形式と MBTiles
└── manifest.json                有効な成果と生成条件
```

参照実装が生成した各セットを検査し、選択した XYZ フォルダと MBTiles のみを `tiles/` に反映する。未選択の旧成果を新規成果として登録しない。途中失敗時は検査済みセットと元の COG を保つ。公開先を決める作業は別途行う。

## 3. 設定の受け渡し

| 設定 | 初期値と動作 |
|---|---|
| `OUTPUTS` | 選択した形式だけを空白区切りで渡す。all は `mapbox terrarium gsidem` に展開。未知名は拒否 |
| `TILE_FORMAT` | `webp` または `png`。RGB 系のみ。非可逆圧縮、色補正、RGB 符号化後の画像補間は禁止 |
| `RGB_TILE_SIZE / GSIDEM_TILE_SIZE` | 512 / 256。各々 256、512 を選べる。配信仕様と一致させる |
| `MIN_ZOOM / GSIDEM_MIN_ZOOM` | 5 / 5。入力に応じて明示指定できる |
| `RGB_MAX_ZOOM / GSIDEM_MAX_ZOOM` | 各々 `auto`。中心緯度・格子間隔・画素数から決める。最小より小さい場合は見直しを促す |
| `SRC_NODATA / DST_NODATA` | 入力 COG の欠測値を読み、出力の作業値は既定 −9999。0 m は有効 |
| `TARGET_SRS / RESAMPLING` | 参照実装の中間処理は EPSG:4326、bilinear。元の投影座標 COG は変更しない。最終配列は Web Mercator XYZ |
| `JOBS` | 実行環境に合わせて制限。参照イメージの版と実効値を保存 |

[probe.py](https://github.com/shiwaku/dem2tiles/blob/618498906954a1d2b8e999e8dfbd4b412bf64459/probe.py) の計算で、埼玉の外接矩形の中心緯度は約 36.12°。埼玉の 0.5 m 格子なら 512 px は **z17**、256 px は **z18** までが目安。

各セットの `manifest.json` 内の項目に成果名、エンコード名、XYZ 相対パス、拡張子、サイズ、実際に生成されたズーム範囲、枚数、欠測方式、MBTiles の有無、元 COG の識別子を持たせる。

## 4. 受け入れ試験

1. 地盤と屋根の高さが明らかに異なるテストデータで、各 3 形式が対応する COG に由来することを確認する。XYZ の Y と MBTiles の TMS 行を反転して同じ位置を照合する。
2. 同じ標高を表す定数セルで負値、ゼロ、正値、欠測を復号する。欠測は欠測のまま、正負とゼロの差は量子化 1 段以内を条件とする。実地形では再投影後の標高と同じ位置で比較し、リサンプリングの差を別に記録する。
3. [tile_driver.py](https://github.com/shiwaku/dem2tiles/blob/618498906954a1d2b8e999e8dfbd4b412bf64459/tile_driver.py) と同様、RGB 系はアルファを先に判定する。地理院形式は予約値を先に判定する。透明画素の RGB だけから標高を復元しない。
4. XYZ の範囲・枚数・実画像サイズ、MBTiles のメタ情報、同一画素の PNG と可逆 WebP の復号結果を確認する。空のタイルセットを成功扱いしない。
5. DSM の 1 形式を途中で停止し、再開時にほかのセットと COG の内容が変わらないことを確認する。

**今回確認できた範囲**　参照版と同一の [復号関数](https://github.com/shiwaku/dem2tiles/blob/618498906954a1d2b8e999e8dfbd4b412bf64459/scripts/verify_tiles.py) で、手作りの −10、−0.5、0、120.5、500 m と欠測をテスト。RGB 系の PNG・可逆 WebP、地理院 PNG の計 5 通りで復号値が一致した。これは小さな画像での符号化仕様の照合。Docker デーモンに接続できず、埼玉の COG から 6 セットを生成する結合試験は未実施。
