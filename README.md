# pointcloud2dem

分類済みのオリジナル点群から、地盤の高さを表す DEM と建物・植生を含む DSM を共通の格子で作るプロジェクトです。

**現在は要件定義・基本設計と、埼玉県の LAS 4 図郭での検証段階です。** 検証スクリプトで DEM・DSM と品質確認用の GeoTIFF を作れます。任意の LAS / LAZ を扱う汎用 CLI と標高タイル出力は設計中です。

| 成果 | 埼玉県での処理 |
|---|---|
| DEM | Class 2 → **GMT `triangulate` で TIN 内挿、0.5 m、最大辺長の制限なし** → GDAL で格子を整列 |
| DSM | クラス 7・18 と Withheld を除外 → PDAL で 0.5 m セル内の最高標高を取得 |
| 品質確認 | 地盤点数、DEM 有効範囲、DSM 欠測部の補間、DSM − DEM、DEM > DSM の位置 |
| 表示 | QGIS 用の相対パスのプロジェクト、QML、陰影付きプレビュー |

## 埼玉県のデータで検証する

[埼玉県の山間部の 3 次元点群データ](https://www.geospatial.jp/ckan/dataset/mountainous-area-pointcloud-saitama)から `09jc521.las`、`09jc522.las`、`09jc523.las`、`09jc524.las` を同じフォルダに置きます。以下は `input/saitama` に置いた場合の例です。出力先には新しいディレクトリを指定します。

```bash
conda env create -f environment.yml
conda activate pointcloud2dem
python -m validation.gmt_saitama input/saitama -o output/saitama_gmt_05m
```

主な出力は `dem/dem_gmt.tif`、`dsm/dsm.tif`、`qa/summary.json` です。QGIS プロジェクトは別工程で作成します。[検証手順と結果](docs/validation.md)に実行方法、格子の定義、外周の補間に関する注意点をまとめています。

## 設計資料

| 文書 | 内容 |
|---|---|
| [要件定義](docs/requirements.md) | 入力条件、必要な機能、受け入れ試験 |
| [基本設計](docs/design.md) | 地盤点抽出、GMT・GDAL の処理順、DSM、図郭境界と再開 |
| [標高タイル](docs/tiles.md) | Mapbox Terrain-RGB、Terrarium、地理院標高タイルの 3 形式 |
| [埼玉県の検証記録](docs/validation.md) | 4 図郭の実測値、再現用のコマンド、過去の比較実験へのリンク |

[pointcloud2dsm](https://github.com/shiwaku/pointcloud2dsm) を基にした独立プロジェクトです。DEM は [GMT で 0.5 m DEM を作成する手順](https://qiita.com/shi-works/items/a60f34d3aca841aa7abc)を参照し、標高タイルは [dem2tiles](https://github.com/shiwaku/dem2tiles) と連携する設計です。

## テスト

```bash
python -m unittest discover -s tests -v
```

合成データで Class 2 の抽出、GMT・GDAL の内挿、格子、欠測、PDAL の最高値を確認します。テストに埼玉県の LAS や QGIS は不要です。

## ライセンスと出典

コードと文書は [MIT License](LICENSE) で公開します。検証値は埼玉県の[山間部の 3 次元点群データ](https://www.geospatial.jp/ckan/dataset/mountainous-area-pointcloud-saitama)を抽出・加工・集計したものです。原本と生成した地理空間データはリポジトリに含めません。元データと外部ソフトウェアの利用には、それぞれの提供条件が適用されます。
