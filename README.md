# pointcloud2dem

分類済み点群から地盤の高さを表す DEM と、建物や植生を含む DSM を同じ格子で作り、必要に応じて国土数値情報の行政区域（N03）で切り出すプロジェクトです。

**開発中です。** 点群からの生成は埼玉県の 4 図郭で **LAS・LAZ と両形式の混在**に対応しています。行政区域によるクリッピングは独立したコマンドで、ほかの地域の既存 GeoTIFF にも使えます。任意の LAS / LAZ を一括処理する汎用 CLI と 3 形式の標高タイル生成は設計段階です。

| 工程 | 現在の動作 |
|---|---|
| [DEM・DSM の生成](validation/gmt_saitama.py) | DEM は Class 2 を GMT `triangulate` で TIN 内挿。**0.5 m・最大辺長の制限なし**。DSM はクラス 7・18 と Withheld を除き、PDAL でセル内の最高標高を採用。空セルは補間せず NoData |
| [行政区域での切り出し](pointcloud2dem/clip.py) | 都道府県や市区町村をコードで選択。補間後に区域外だけを NoData にし、格子位置、区域内の高さ、欠測を維持 |
| [品質確認・表示](docs/validation.md) | 地盤点数、欠測、DEM と DSM の逆転箇所を出力。4 図郭の検証用に QGIS プロジェクトと陰影付きプレビューを作成可能 |

## 環境を用意する

リポジトリ直下で実行します。以下は Bash の例です。

```bash
conda env create -f environment.yml
conda activate pointcloud2dem
python -m pointcloud2dem.clip --help
```

[環境定義](environment.yml)には LAZ の読み込みに使う `lazrs-python` を含めています。既存環境は `conda env update -n pointcloud2dem -f environment.yml` で更新できます。QGIS プロジェクトの作成には別途 PyQGIS が必要です。

## 埼玉県の点群から作る

埼玉県の[山間部の 3 次元点群データ](https://www.geospatial.jp/ckan/dataset/mountainous-area-pointcloud-saitama)の `09jc521`、`09jc522`、`09jc523`、`09jc524` を `input/saitama/` 以下に置きます。各図郭につき原本の LAS か、同じ点群を可逆圧縮した LAZ を 1 ファイルずつ用意します。

- 例として `09jc521.las`、`09jc522.laz`、`09jc523.las`、`09jc524.laz` を一緒に処理できます。サブフォルダも検索し、ファイル名の大文字・小文字は区別しません。
- 同じ図郭に LAS と LAZ が両方ある場合や、4 図郭がそろわない場合は停止します。点群の TXT・CSV・XYZ・ZIP は読み込みません。

```bash
python -m validation.gmt_saitama input/saitama -o output/saitama_gmt_05m
```

主な出力は `dem/dem_gmt.tif`、`dsm/dsm.tif`、`qa/summary.json` です。区域で切る前に隣接図郭の地盤点も使って内挿します。[実行条件と検証結果](docs/validation.md)で入力範囲と注意点を確認できます。

## 皆野町の範囲を切り出す

[国土数値情報の行政区域データ（2026 年版）](https://nlftp.mlit.go.jp/ksj/gml/datalist/KsjTmplt-N03-2026.html)から埼玉県の `N03-20260101_11_GML.zip` を取得し、`input/` に置きます。ZIP は展開せずに使えます。

```bash
python -m pointcloud2dem.clip \
  --dem output/saitama_gmt_05m/dem/dem_gmt.tif \
  --dsm output/saitama_gmt_05m/dsm/dsm.tif \
  --n03 input/N03-20260101_11_GML.zip \
  --prefecture 11 --municipality 11362 \
  -o output/minano_11362
```

| 指定例 | 残す区域 |
|---|---|
| `--prefecture 11` | 入力範囲のうち埼玉県に含まれる部分 |
| `--municipality 11362` | 皆野町 |
| `--prefecture 11 --municipality 11362` | 埼玉県のうち皆野町だけ |
| `--municipality 11362,11383` | 皆野町と神川町を結合した区域 |

- `--dem` と `--dsm` は片方だけでも使えます。入力は北が上、メートル単位の投影座標系、NoData 設定済みの単バンド Float32 GeoTIFF です。両方指定した場合は格子が一致する必要があります。
- N03 は配布 ZIP（SHP が 1 つ）、Shapefile、GeoJSON、GeoPackage に対応します。複数レイヤの GeoPackage は `--layer` で対象を指定します。コードの先頭のゼロは保持してください。
- 出力先には新しいディレクトリを指定します。元のファイルは上書きしません。セル中心が区域外にある場所だけを欠測にするため、画像の幅と高さは変わりません。

| 出力先からの相対パス | 内容 |
|---|---|
| `dem/dem.tif`、`dsm/dsm.tif` | 指定した成果の Cloud Optimized GeoTIFF（COG）。入力に同名の QML があれば併せてコピー |
| `qa/clip_mask.tif` | 区域内は 1、区域外は 0。元の標高が欠測でも区域内外を判別可能 |
| `qa/clip_summary.json` | 使用した行政区域、格子、成果別の処理前後の有効セル数と除外数 |

4 図郭での検証では、県境で除外された DEM は 0 セルでした。皆野町で切り出すと外周の大きな三角形に加え、町外の地盤点がある場所も除かれます。**行政区域は成果の対象範囲を決めるためのものです。** 町内にある大きな三角形は残ります。[検証値と比較方法](docs/validation.md#5-行政区域での切り出し)を参照してください。

## テストと設計資料

```bash
python -m unittest discover -s tests -v
```

合成した LAS・LAZ・ラスタ・行政区域データで形式別と混在時の結果の一致、地盤点抽出、GMT の内挿、DSM の最高値、区域の選択、格子・標高の保持を検証します。自動テストには埼玉県の原本や QGIS は不要です。

- [要件定義](docs/requirements.md) と [基本設計](docs/design.md)
- [標高タイルの設計](docs/tiles.md)　Mapbox Terrain-RGB、Terrarium、地理院標高タイル
- [埼玉県での検証記録](docs/validation.md)　生成手順、クリッピング結果、QGIS での表示方法

[pointcloud2dsm](https://github.com/shiwaku/pointcloud2dsm) を基にした独立プロジェクトです。DEM は [GMT で 0.5 m DEM を作成する手順](https://qiita.com/shi-works/items/a60f34d3aca841aa7abc)を参照し、タイル生成は [dem2tiles](https://github.com/shiwaku/dem2tiles) と連携する設計です。

## ライセンスと出典

コードと文書のライセンスは [MIT](LICENSE) です。検証値は埼玉県の[山間部の 3 次元点群データ](https://www.geospatial.jp/ckan/dataset/mountainous-area-pointcloud-saitama)と、国土交通省の[国土数値情報（行政区域データ、2026 年版）](https://nlftp.mlit.go.jp/ksj/gml/datalist/KsjTmplt-N03-2026.html)を加工・集計したものです。原本と生成した地理空間データはリポジトリに含めません。元データと外部ソフトウェアにはそれぞれの利用条件が適用されます。
