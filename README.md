# pointcloud2dem

pointcloud2dem は、クラス分類済みのオリジナル点群データ（LAS・LAZ）から、数値標高モデル（DEM）と数値表層モデル（DSM）を作成するツールです。

DEM は地盤の標高を、DSM は建物の屋根や樹冠などを含む地表面の標高を表します。どちらも同じ格子にそろえて Cloud Optimized GeoTIFF（COG）形式で出力するため、セルごとに標高を比較できます。

国土数値情報の行政区域データ（N03）を使うと、都道府県や市区町村の境界に沿って DEM や DSM を切り出せます。標高タイルの作成には、別のツール [dem2tiles](https://github.com/shiwaku/dem2tiles) を使います。

## 現在の開発状況

点群を処理するコマンドは、埼玉県と東京都の特定の図郭を使った検証用です。任意の LAS・LAZ ファイルを一括処理する汎用 CLI は設計中です。

| 機能 | 対応範囲 |
|---|---|
| [DEM・DSM の作成](validation/gmt_saitama.py) | 埼玉県の4図郭を一括処理し、格子間隔 0.5 m の DEM と DSM を作成します。 |
| [分割処理の検証](docs/seams.md) | 東京都区部の20図郭から12枚の DEM を作成し、継ぎ目に欠測や標高のずれがないかを調べます。 |
| [行政区域での切り出し](pointcloud2dem/clip.py) | 既存の GeoTIFF から指定した区域を切り出します。埼玉県や東京都以外のデータにも使えます。 |

## 実行環境の準備

以下のコマンドはリポジトリのルートディレクトリで実行してください。ここでは Bash を使います。点群処理とクリッピングに Docker は不要です。

```bash
conda env create -f environment.yml
conda activate pointcloud2dem
python -m pointcloud2dem.clip --help
```

[environment.yml](environment.yml) には、LAZ の読み込みに必要な `lazrs-python` も含まれています。既存の環境は `conda env update -n pointcloud2dem -f environment.yml` で更新できます。

## 埼玉県の点群から DEM と DSM を作成する

埼玉県が公開している[山間部の3次元点群データ](https://www.geospatial.jp/ckan/dataset/mountainous-area-pointcloud-saitama)のうち、以下の4図郭を使います。`input/saitama/` に、図郭ごとに元の LAS ファイルか、それを可逆圧縮した LAZ ファイルを1つずつ置いてください。LAS と LAZ が混在していても構いません。

```text
input/saitama/
├── 09jc521.las
├── 09jc522.laz
├── 09jc523.las
└── 09jc524.laz
```

- サブフォルダも検索します。ファイル名の大文字と小文字は区別しません。
- 4図郭がそろっていない場合や、同じ図郭のファイルが複数ある場合はエラーになります。
- TXT・CSV・XYZ・ZIP 形式の点群には対応していません。

出力フォルダは実行時に作成されます。`-o` には、既存のフォルダや入力フォルダ内のパスを指定できません。

```bash
python -m validation.gmt_saitama input/saitama -o output/saitama_gmt_05m
```

4図郭をまとめて処理し、**DEM と DSM を1枚ずつ** `output/saitama_gmt_05m/` に出力します。どちらも格子間隔は 0.5 m で、7,002列 × 4,877行です。

| 主な出力ファイル | 内容 |
|---|---|
| `dem/dem_gmt.tif` | 4図郭の地盤点（クラス 2）から GMT の `triangulate` で不規則三角網（TIN）を作り、標高を補間します。三角形の辺の長さに上限は設けません。 |
| `dsm/dsm.tif` | クラス 7・18 の点と Withheld フラグが付いた点を除き、PDAL でセルごとの最高標高を求めます。有効な点がないセルは欠測（NoData）のまま残します。 |
| `qa/tin_edge.tif` | 周辺の点群を追加すると補間結果が変わる可能性のあるセルを 1 で示します。隣接図郭がなくても確認できます。 |
| `qa/summary.json` | 地盤点数、DEM と DSM の有効セル数、DEM の標高が DSM を上回るセル数などを記録します。 |

`qa/` には、セルごとの地盤点数、欠測箇所、DSM と DEM の標高差を地図上で確認できる GeoTIFF も出力します。

処理条件や QGIS での表示方法は、[埼玉県での検証記録](docs/validation.md)にまとめています。検証用の QGIS プロジェクトと陰影付きのプレビュー画像を作成するには、別途 PyQGIS が必要です。

## 皆野町の範囲を切り出す

作成した DEM と DSM から、埼玉県皆野町の境界に沿って町内の部分を切り出します（クリッピング）。対象は4図郭と皆野町が重なる範囲です。

[国土数値情報の行政区域データ（2026年版）](https://nlftp.mlit.go.jp/ksj/gml/datalist/KsjTmplt-N03-2026.html)から埼玉県版の `N03-20260101_11_GML.zip` をダウンロードし、展開せずに `input/` に置きます。

```bash
python -m pointcloud2dem.clip \
  --dem output/saitama_gmt_05m/dem/dem_gmt.tif \
  --dsm output/saitama_gmt_05m/dsm/dsm.tif \
  --n03 input/N03-20260101_11_GML.zip \
  --prefecture 11 --municipality 11362 \
  -o output/minano_11362
```

### 行政区域の指定方法

都道府県は2桁、市区町村は5桁のコードで指定します。先頭のゼロは省略しないでください。

| 指定例 | 標高を残す範囲 |
|---|---|
| `--prefecture 11` | 埼玉県内 |
| `--municipality 11362` | 皆野町内 |
| `--prefecture 11 --municipality 11362` | 皆野町内（市区町村コードが指定した県に属することも確認） |
| `--municipality 11362,11383` | 皆野町と神川町の両方 |

### 入力ファイルの条件

- `--dem` と `--dsm` はどちらか一方でも指定できます。両方を指定する場合は、座標系、原点、セルの大きさ、行数、列数をそろえてください。
- 標高データには、NoData を設定した単バンドの Float32 GeoTIFF を使います。北が上で、投影座標の単位がメートルのものを用意してください。
- `--n03` には、配布 ZIP（Shapefile を1つ含むもの）、Shapefile、GeoJSON、GeoPackage を指定できます。複数のレイヤを含む GeoPackage では、`--layer` で対象のレイヤを指定します。

### 切り出し後のファイル

クリッピングには、N03 の行政区域ポリゴンを簡略化せずに使います。**セルの中心が区域外にある場合だけ、そのセルを NoData にします。** 格子の位置や行数・列数は変わらず、区域内の標高や欠測もそのまま残ります。

上の例では、次のファイルを新しいフォルダ `output/minano_11362/` に出力します。元のファイルは上書きしません。

| 出力ファイル | 内容 |
|---|---|
| `dem/dem.tif`、`dsm/dsm.tif` | 指定した DEM や DSM から皆野町の範囲を切り出した GeoTIFF（COG 形式）です。 |
| `qa/clip_mask.tif` | 区域内を 1、区域外を 0 で示すマスクです。標高が欠測のセルでも、区域内かどうかを判別できます。 |
| `qa/clip_summary.json` | 使用した行政区域と格子の情報、DEM・DSM それぞれの切り出し前後の有効セル数と除外したセル数を記録します。 |

入力の GeoTIFF と同名の QGIS スタイルファイル（`.qml`）があれば、出力先にもコピーします。

### 県境と町境で切り出した結果の違い

今回の4図郭では、DEM の有効セルはすべて埼玉県内にありました。県境で切り出しても有効範囲は変わりませんが、皆野町を指定すると、町外の 3,689,796 セル（約 92.24 ha）が除外されます。

町外では、実際に地盤点があるセルも除外されます。町内では、離れた地盤点を結ぶ大きな三角形を使って補間した標高も残ります。詳しくは[行政区域ごとの検証結果](docs/validation.md#5-行政区域での切り出し)を参照してください。

皆野町では、点群の南端で DEM が DSM を最大 11.12 m 上回りました。[南側の2図郭を追加した検証](docs/south.md)では、同じ行で差が 1 m を超えたセルが115個から0個に減りました。

## 標高タイルを作成する

[dem2tiles](https://github.com/shiwaku/dem2tiles) は、入力フォルダとそのサブフォルダにある GeoTIFF をまとめて処理します。皆野町で切り出したデータをタイル化する場合は、DEM と DSM を別々に処理し、出力先も分けてください。

| タイル化するデータ | 入力フォルダ |
|---|---|
| DEM | `output/minano_11362/dem/` |
| DSM | `output/minano_11362/dsm/` |

親フォルダの `output/minano_11362/` を指定すると、DEM と DSM に加えて `qa/` のマスクも読み込まれます。複数の GeoTIFF を処理する場合も、事前に VRT を作成する必要はありません。

Mapbox Terrain-RGB、Terrarium、地理院標高タイルの作成方法は、[dem2tiles の実行手順と検証結果](docs/tiles.md)を参照してください。

## 東京都の20図郭で継ぎ目を調べる

東京都区部の20図郭（4列 × 5行）を使い、分割処理と一括処理で作成した DEM を比較しました。分割処理では、隣接する4図郭を1組とし、GMT の出力範囲を東と南に 100 m ずつずらして、内側の12区画に DEM を1枚ずつ作成しました。

隣り合う DEM の境界は全部で17本あり、そのうち3本で標高や欠測の位置に違いが見つかりました。この3本の境界を挟む計6区画で、補間に使う点群の範囲を広げて再処理しました。その結果、欠測がなくなり、全576万セルで一括処理との標高差が 0.0001 m 以内に収まりました。

対象の図郭、実行手順、再処理前後の比較図は[東京都区部での継ぎ目の検証](docs/seams.md)に掲載しています。

## 自動テスト

```bash
python -m unittest discover -s tests -v
```

テストには合成データを使うため、自治体が配布する点群データや QGIS、Docker は不要です。主な確認項目は次のとおりです。

- 同じ点群を LAS のみ、LAZ のみ、両形式の混在の3通りで処理したときに結果が一致するか
- 地盤点を正しく抽出し、GMT で標高を補間できるか
- 分割した DEM の継ぎ目で標高や欠測の違いを検出できるか
- DSM の各セルに、有効な点の最高標高が記録されるか
- 指定した行政区域で切り出した後も、格子と区域内の標高が保たれるか

## 設計資料と参考情報

- [要件定義](docs/requirements.md)
- [基本設計](docs/design.md)

pointcloud2dem は [pointcloud2dsm](https://github.com/shiwaku/pointcloud2dsm) を基に、独立したツールとして開発しています。DEM の作成には、[GMT で格子間隔 0.5 m の DEM を作成する手順](https://qiita.com/shi-works/items/a60f34d3aca841aa7abc)を参考にしました。

## ライセンスと出典

コードとドキュメントには [MIT ライセンス](LICENSE)を適用します。検証結果と比較図は、以下のデータを加工・集計して作成しました。

- 埼玉県 [山間部の3次元点群データ](https://www.geospatial.jp/ckan/dataset/mountainous-area-pointcloud-saitama)
- 東京都 [区部点群データ](https://www.geospatial.jp/ckan/dataset/tokyopc-23ku-2024)
- 国土交通省 [国土数値情報 行政区域データ（2026年版）](https://nlftp.mlit.go.jp/ksj/gml/datalist/KsjTmplt-N03-2026.html)

元データと生成した地理空間データはリポジトリに含めていません。各データと外部ツールの利用条件は、それぞれの配布元でご確認ください。
