# dem2tiles への受け渡しと結合検証

[概要](../README.md) ／ [埼玉の DEM・DSM](validation.md) ／ [東京の分割 DEM](seams.md) ／ [検証コード](../validation/check_dem2tiles.py) ／ [集計 JSON](../validation/results/dem2tiles.json)

`pointcloud2dem` は COG と品質情報を作成する。標高タイルが必要なときは、**同じ種類の標高 GeoTIFF だけが入ったフォルダ**を [dem2tiles](https://github.com/shiwaku/dem2tiles/tree/618498906954a1d2b8e999e8dfbd4b412bf64459) に渡す。点群処理から Docker を起動する処理はない。

| 渡すフォルダ | 内容 |
|---|---|
| `output/saitama_gmt_05m/dem/` | 埼玉の DEM 1 枚 |
| `output/saitama_gmt_05m/dsm/` | 同じ格子の DSM 1 枚 |
| `output/minano_11362/dem/` または `dsm/` | 皆野町で切り出した各 1 枚 |
| `output/tokyo-seams/dem/` | 東京の隣接する DEM 12 枚 |
| `output/padded/clipped/dem/` または `clipped/dsm/` | 汎用 CLI で作成し、皆野町で切り出した各 4 枚 |

入力はサブフォルダも検索されるため、DEM・DSM・`qa/` を含む親フォルダは渡さない。点数やマスクも TIFF として取り込まれてしまう。出力先も面ごとに分ける。同一ファイル名で標高を更新した場合は、新しい出力先を使う。検証版の再開判定は入力のパス一覧を使うため、ファイル名を変えず中身を置き換えたことを検出できない。

## 1. VRT と GeoTIFF の役割

[検証した起動スクリプト](https://github.com/shiwaku/dem2tiles/blob/618498906954a1d2b8e999e8dfbd4b412bf64459/docker_entrypoint.sh#L186-L225)は `.tif`・`.tiff` を大文字小文字にかかわらず収集する。入力側で VRT を作る必要はない。コンテナ内の `gdalinfo` で開ける VRT だけを入力に置いた試験では、`no GeoTIFF found under /input` で終了した。

```text
/input 以下の GeoTIFF 群
  → input_files.txt → merged.vrt
  → gdalwarp で merged.tif（今回の設定は EPSG:4326、bilinear）
      ├─ merged_rgb.vrt とその概観 → Terrain-RGB・Terrarium
      └─ merged.tif の標高 → 地理院標高タイル
```

[RGB 形式の処理](https://github.com/shiwaku/dem2tiles/blob/618498906954a1d2b8e999e8dfbd4b412bf64459/tile_driver.py)は、元の `merged.vrt` も参照してタイルの対象範囲を絞る。複数枚をそのまま渡す場合も、`pointcloud2dem` 側で結合済みの巨大な 1 枚を用意する必要はない。

## 2. 再現方法

Bash と Docker を使用する。以下はリポジトリ直下で、[埼玉の生成手順](../README.md)を実行した後の例。検証には `dem2tiles` のコミット `6184989` をそのまま使用した。

```bash
set -eu
mkdir -p output/tiles-check
git clone https://github.com/shiwaku/dem2tiles.git output/tiles-check/tool
git -C output/tiles-check/tool checkout --detach 618498906954a1d2b8e999e8dfbd4b412bf64459
docker build -t dem2tiles:6184989 output/tiles-check/tool

check_surface() {
  src="$PWD/$1"
  dest="$PWD/output/tiles-check/$2"
  mkdir "$dest"
  docker run --rm --network none --cpus=6 -e JOBS=4 \
    --mount "type=bind,source=$src,target=/input,readonly" \
    --mount "type=bind,source=$dest,target=/output" \
    dem2tiles:6184989
  python -m validation.check_dem2tiles "$src" "$dest"
}

check_surface output/saitama_gmt_05m/dem saitama-dem
check_surface output/saitama_gmt_05m/dsm saitama-dsm
```

[皆野町の切り出し](../README.md)や[東京 20 図郭の検証](seams.md)も行った場合は、同じシェルで対応する行を実行する。東京の一括 DEM は `--keep-reference` で保存できる。

```bash
check_surface output/minano_11362/dem minano-dem
check_surface output/minano_11362/dsm minano-dsm
check_surface output/tokyo-seams/dem tokyo-split
check_surface output/tokyo-seams/reference tokyo-one

python output/tiles-check/tool/scripts/verify_tiles.py \
  --old output/tiles-check/tokyo-one --old-ext webp --new output/tiles-check/tokyo-split
```

検証コードには WebP を読める GDAL / Rasterio が必要。最後の [dem2tiles 付属の比較スクリプト](https://github.com/shiwaku/dem2tiles/blob/618498906954a1d2b8e999e8dfbd4b412bf64459/scripts/verify_tiles.py)は Pillow も使用する。標高の生成、クリッピング、自動テストには Docker やこの比較スクリプトは不要。

## 3. 出力の確認

すべて EPSG:6677、0.5 m、Float32、NoData −9999 の GeoTIFF から作成した。既定の Terrain-RGB と Terrarium は 512 px の可逆 WebP と MBTiles、地理院形式は 256 px の数値 PNG。表は XYZ の枚数で、MBTiles 内の同じ画像は重複して数えていない。

| 入力 | GeoTIFF | Terrain-RGB | Terrarium | 地理院 | 計 |
|---|---:|---:|---:|---:|---:|
| 埼玉 DEM | 1 | 196 | 196 | 654 | 1,046 |
| 埼玉 DSM | 1 | 192 | 192 | 631 | 1,015 |
| 皆野町 DEM | 1 | 176 | 176 | 574 | 926 |
| 皆野町 DSM | 1 | 176 | 176 | 574 | 926 |
| 埼玉 DEM を 32 × 32 に分割 | 1,024 | 196 | 196 | 654 | 1,046 |
| 東京 DEM を 20 図郭から分割処理 | 12 | 59 | 59 | 181 | 299 |
| 同じ範囲の東京 DEM を一括処理 | 1 | 59 | 59 | 181 | 299 |

- **多数の GeoTIFF**　埼玉 DEM の 7,002 列と 4,877 行をそれぞれ 32 分割し、画素を再サンプリングせず 1,024 枚に保存した。境界は `np.linspace(0, n, 33, dtype=int)`。有効値のある 774 枚と全欠測の 250 枚すべてが VRT に収録された。入力 1 枚の場合と `merged.tif` がバイト単位で一致し、全 1,046 タイルの座標と復号画素も一致した。この試験で増やしたのはファイル数で、測量範囲や総画素数は同じ。
- **複数の TIN**　東京では分割と一括の DEM を別々にタイル化した。中間の `merged.tif` には最大約 4.77 × 10⁻⁷ m の差があったが、全 299 タイルで座標と復号画素が一致した。
- **ズーム**　埼玉と皆野町の RGB は z5〜17、東京の RGB は z6〜17。東京では z5 の対象 1 枚が全画素欠測となり、両実行とも出力されなかった。地理院は全ケースで z5〜18。
- **格納形式**　RGB の全 XYZ と各 MBTiles 内のバイト列を、TMS の行番号を反転して照合した。埼玉の DEM・DSM では RGB の保存形式を PNG に変更して再実行し、WebP と計 776 枚の復号画素が一致した。別途、一定値の区画を並べた合成 DEM で −10 m、−0.5 m、0 m、120.5 m、500 m、欠測を 3 形式とも区別できた。

## 4. 標高差の読み方

**タイルと同じ位置で検査する。** 出力された RGB の z17 全タイルについて、`merged.tif` を各タイルの EPSG:3857 格子に双一次補間した。復号した値との欠測位置の差は 0 画素、最大絶対差は Terrain-RGB で 0.05 m、Terrarium で 1/256 m 以下だった。すべてのズームで RGB 2 形式の有効範囲は一致し、両形式間の最大絶対差は 0.053125 m だった。

**形式間の違い。** 同じ範囲の Terrarium z17（512 px）と地理院 z18（256 px を 2 × 2 枚）で、最高ズームの全画素を比較した。地理院形式は [gdal2NPtiles の数値タイル処理](https://github.com/smellman/gdal2NPtiles/blob/4eaccba50f67f067143d0caebc7f6d4be1f1884c/gdal2NPtiles.py#L1456-L1524)を通る。両形式の差には再投影や画素の読み出し方の違いも含まれる。

| 入力 | Terrarium だけ有効 | 地理院だけ有効 | 両方有効で標高差が 0.1 m 超 | 最大絶対差 |
|---|---:|---:|---:|---:|
| 埼玉 DEM | 0 | 33 | 88 | 1.0416 m |
| 埼玉 DSM | 342 | 1,249 | 154,011 | 45.4122 m |
| 皆野町 DEM・DSM（各面） | 0 | 0 | 0 | 0.0099 m 以下 |
| 東京 DEM | 0 | 4,956 | 12,429 | 2.6880 m |

今回、欠測の違いと 0.1 m 超の標高差が出たのは、`merged.tif` の外周にかかる z18 タイルだけだった。東京の欠測位置の違いは出力外周から 0.68 m 以内にあり、分割・一括とも同じ結果だった。埼玉の最大差は DSM の z18、x=232330、y=102825、左上から列 58、行 193（0 始まり）で、Terrarium は 516.9921875 m、地理院は 471.58 m。形式間の差は同じ形式で分割処理と一括処理を比較した結果と区別する。

**元の COG のセル中心でも調べる。** 各ファイルで行・列とも 0 始まりの 32 から 64 セルおきに抽出し、その座標を含む最高ズームの画素と比べた。表は Terrarium の結果。標高差は両方で有効な点だけを対象とした。分割方法によって抽出位置が変わるため、分割と一括の比較には上記の全タイルの復号画素を使用した。

| 入力 | 標本数 | 両方有効 | 元だけ有効 | タイルだけ有効 | 絶対差の中央値 | 95 パーセンタイル | 最大 |
|---|---:|---:|---:|---:|---:|---:|---:|
| 埼玉 DEM | 8,284 | 5,986 | 0 | 0 | 0.0526 m | 0.2122 m | 1.1315 m |
| 埼玉 DSM | 8,284 | 5,371 | 78 | 85 | 0.2523 m | 2.5645 m | 19.5608 m |
| 皆野町 DEM | 8,284 | 5,085 | 0 | 0 | 0.0526 m | 0.2099 m | 0.8189 m |
| 皆野町 DSM | 8,284 | 4,748 | 77 | 85 | 0.2622 m | 2.6448 m | 19.5608 m |
| 東京 DEM 12 枚 | 1,296 | 1,296 | 0 | 0 | 0.0034 m | 0.0232 m | 0.6668 m |

再投影と補間により元のセル中心とタイル画素の中心がずれる。高さが急変する DSM や欠測の境界では影響が大きい。**元のセル最高値や欠測範囲を使う解析には COG を使う。** 3 形式の詳細と標本数は[集計 JSON](../validation/results/dem2tiles.json)を参照。

## 5. 1,024 枚に分けた後で皆野町を切り出す

埼玉県の 4 図郭から作成した DEM と DSM をそれぞれ 32 列 × 32 行に分け、国土数値情報 N03（2026 年版）の皆野町（11362）で切り出した。行政区域の形状は簡略化せず、セルの中心で判定した。一括版には各面 1 枚、分割版には各面 1,024 枚のクリッピング済み COG を使った。

以下の例では、[README の埼玉県の手順](../README.md#埼玉県の点群から-dem-と-dsm-を作成する)で作成した COG と、2 節でビルドした Docker イメージを使う。出力先には新しいフォルダを指定する。

```bash
set -eu
python -m validation.clip_tiles prepare \
  --dem output/saitama_gmt_05m/dem/dem_gmt.tif \
  --dsm output/saitama_gmt_05m/dsm/dsm.tif \
  --n03 input/N03-20260101_11_GML.zip --out output/clip-tiles

root="$PWD/output/clip-tiles"
for variant in one many; do
  for surface in dem dsm; do
    dest="$root/tiles/$variant/$surface"
    mkdir -p "$dest"
    docker run --rm --network none --cpus=6 -e JOBS=4 \
      --mount "type=bind,source=$root/$variant/$surface,target=/input,readonly" \
      --mount "type=bind,source=$dest,target=/output" \
      dem2tiles:6184989
  done
done
python -m validation.clip_tiles check output/clip-tiles
```

1,024 枚のうち、596 枚が区域内、75 枚が一部だけ区域内、353 枚が区域外だった。区域外の 353 枚は、すべてのセルを欠測として残した。各面の全 34,148,754 セルで、格子、区域マスク、標高の有効範囲と値が一括版と一致した。切り出し後の有効セル数は DEM が 20,990,717、DSM が 19,973,051 だった。

| 面 | Terrain-RGB | Terrarium | 地理院標高タイル | 比較したタイル数 |
|---|---:|---:|---:|---:|
| DEM | 176 | 176 | 574 | 926 |
| DSM | 176 | 176 | 574 | 926 |

同じ形式の一括版と分割版を比較すると、計 1,852 枚すべてで XYZ の一覧、復号後の欠測位置と標高が一致した。形式ごとに画素数や標高の表現方法が異なるため、異なる形式の値を直接比較した結果とは区別する。[検証結果の JSON](../validation/results/clip-tiles.json) に、原本のハッシュ値と各形式の有効画素数も記載した。

## 6. 点群を分割処理してからタイル化する

5 節では補間後の COG を 1,024 枚に切り分けた。ここでは[汎用 CLI で点群を処理する段階から 4 分割](workflow.md#5-公開点群での比較)し、皆野町の範囲を切り出した。分割位置は原本の図郭境界と異なる。

`--grid-margin 1` で従来の検証用コマンドと同じ範囲にそろえ、5 節の一括版と比較する。5 節の出力先に `tiles/padded/` がない状態で次のコマンドを実行する。

```bash
set -eu
root="$PWD/output/clip-tiles"
mkdir "$root/tiles/padded"
for surface in dem dsm; do
  dest="$root/tiles/padded/$surface"
  mkdir "$dest"
  docker run --rm --network none --cpus=6 -e JOBS=4 \
    --mount "type=bind,source=$PWD/output/padded/clipped/$surface,target=/input,readonly" \
    --mount "type=bind,source=$dest,target=/output" \
    dem2tiles:6184989
  python -m validation.clip_tiles compare "$root/tiles/one/$surface" "$dest"
done
```

切り出し後の DEM と DSM は各 4 枚で、タイル化する前の全 34,148,754 セルが従来の一括版と一致した。タイル化後も、各面 926 枚、計 1,852 枚で XYZ、復号後の有効マスクと標高が一致した。

外周の余白を除いた 7,000 列 × 4,875 行でも、同じ範囲の一括版と 4 分割版は全 1,852 枚で一致した。**余白の有無が異なる出力同士では、タイル化後の画素に差が生じた。** 外周がすべて欠測でも、再投影に使う範囲の違いが結果に影響する。再現時には比較対象の格子をそろえる。[検証値の一覧](../validation/results/workflow.json)に、余白の有無ごとに集計した有効画素数を記載した。
