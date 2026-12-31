# 基本設計 v0.3　点群から共通格子の DEM・DSM を作る

[概要](../README.md) ／ [要件](requirements.md) ／ [タイル設計](tiles.md) ／ [検証結果](validation.md)

## 1. 責務と既存資産

[pointcloud2dsm.sh](https://github.com/shiwaku/pointcloud2dsm/blob/main/pointcloud2dsm.sh) の CLI、PDAL パイプライン保存、GDAL の COG 化、QML 生成を新しいプロジェクト側で引き継ぐ。処理の入口は Bash、設定解決・処理区画の管理・品質集計は Python、地盤点抽出は laspy、TIN 内挿は GMT `triangulate`、DSM の集計は PDAL、格子の整列とラスタ出力は GDAL を想定する。初期対象環境は WSL2 / Linux。原本と参照元に書き込まない。

| 元の工程 | 新しい処理 |
|---|---|
| 1〜4　結合、LAZ 化、メタ情報、CRS 付与 | 個別点検 → 共通格子 → 必要な範囲の読み出し。全域の結合 LAS と CRS の強制上書きを省く |
| 5　DSM グリッド化 | 地盤点の TIN と表面最高値の 2 系統に分ける |
| 6　COG・QML | 成果別の COG・QML に加え、点数・欠測・逆転を記録 |
| 7〜8　VRT・数値 PNG | [dem2tiles](https://github.com/shiwaku/dem2tiles) を成果別に呼び、3 形式のタイルを生成 |
| 9　ビューア | 初版はタイルと利用情報を出力する。ビューアは後段で接続できる構成 |

[pointcloud-parquet-lab の地盤点抽出実験](https://github.com/shiwaku/pointcloud-parquet-lab/tree/main/experiments/ground) を参考に、分類コードを条件に直接 LAS / LAZ から点を選ぶ。[grid2geotiff](https://github.com/shiwaku/grid2geotiff) と同様に、点検だけで終了できるようにする。

## 2. 操作と構成

次は設計中の CLI 例。まだ実行できない。

```bash
# 点検のみ
./pointcloud2dem.sh -i las/saitama --inspect -r 0.5

# 埼玉で両面と全 3 形式を作る案
./pointcloud2dem.sh -i las/saitama -o output/saitama -n saitama -e 6677 \
  -r 0.5 --products dem,dsm --ground-classes 2 --exclude-classes 7,18 \
  --tiles all

# 確定済みの DEM から Terrarium のみ再処理
./pointcloud2dem.sh -o output/saitama --tiles-only --products dem --tiles terrarium
```

- `-i` はファイルまたはディレクトリ。省略時は `las/`。`-o` は入力と分離した出力先。`-n` は成果名。既定は両面の COG まで。タイルは `--tiles all` または形式名で有効化する。
- `-e` は欠落時の水平 CRS。既知の CRS と矛盾する指定は拒否する。高さ基準は提供元の資料と照合し、未確認なら記録する。
- `-r` は m 単位の正の格子間隔で、既定値は 0.5 m。GMT の三角網に最大辺長の制限を設けない。格子間隔や内挿条件を点密度に応じて自動変更しない。
- `--ground-classes` は地盤点の採用集合、`--exclude-classes` は共通除外、`--dsm-classes` は任意の DSM 採用集合。共通除外と採用の衝突はエラー。Withheld は別フラグとして除外。全リターンを対象にする。
- `--config` の JSON で再利用可能。優先順は CLI、地域設定、既定値。`--dry-run` は実行計画のみ、`--resume` は同一条件で再開、`--force` は指定成果だけを再構築する。

## 3. 共通格子と区画

1. 原本ごとの範囲、座標系、スケール、点数、クラス、フラグ、水平・高さの単位を点検する。重複パスは拒否し、重複範囲は報告する。LAS の X を東、Y を北として扱う。
2. 原本の点を選別する前に処理範囲を決める。原点を (0, 0)、格子間隔を r とし、各軸で `floor(min / r) × r` から `(floor(max / r) + 1) × r` までの範囲を確保する。境界では LAS 整数と scale / offset を参照する。DSM のセルは西・南を含み東・北を除く。
3. GMT はこの範囲の両端を含む格子点で内挿する。GDAL から見ると格子点の両側に半セル分の広がりがある。`gdalwarp -tr 0.5 0.5 -tap -r bilinear` で整列した画素の左上端、行列数、画素サイズ、CRS が最終格子となる。最終画素は GMT 格子点の位置から半セルずれるため、両者を区別する。
4. DSM と点数はセル単位で集計する。最終格子に合わせ、必要な外周だけに空セルを追加する。セル内の最高標高や点数を再サンプリングしない。単独処理でも同じ格子定義を使う。

埼玉の検証では、入力範囲は東西 −71,500〜−68,000 m、南北 12,000〜14,437.5 m。GMT の格子点は 7,001 × 4,876、最終出力は左上 (−71,500.5, 14,438)、7,002 × 4,877 画素となった。

## 4. DEM の TIN 内挿

[参考記事](https://qiita.com/shi-works/items/a60f34d3aca841aa7abc)に合わせ、GMT `triangulate` に地盤点の X・Y・Z を直接渡す。

```text
分類済み LAS / LAZ
  → laspy で地盤点を抽出し ID,X,Y,Z を記録
  → gmt triangulate -i1,2,3 -I0.5 -R… -E-9999 -Gground.grd
  → gdal_translate で座標参照系と NoData を指定した VRT を作成
  → gdalbuildvrt で結合
  → gdalwarp で出力格子に整列
  → Float32 COG に変換し、変換前と全画素を比較
```

- 埼玉の入力は Class 2、XYZ が 1 cm 刻みのため座標を小数 2 桁で書き出す。汎用化時は入力精度を保持する。元の点順とファイルの処理順を記録し、同じ XY の点は事前に中央値などへ集約しない。
- 1 回の `triangulate` に対象の全ファイルを与える。GMT が XY で Delaunay 三角網を構成し、各三角形の頂点の高さを使って格子点の Z を線形内挿する。最大辺長は制限しない。三角網が覆わない格子点は −9999。別方式による穴埋めや DSM による切り抜きは行わない。
- 地盤点が 3 点未満または一直線上にある場合は三角網を構築できない。局所的な点不足と処理全域での不足を区別し、対象範囲と原因を報告する。
- [埼玉県での検証](validation.md)は 4 図郭を一括処理した。広域分割では周辺の図郭を含めて三角網を作り、出力範囲を格子単位で割り当てる。記事の 100 m 移動は図郭の切り出し方法の一例。辺長に上限がないため、一定の外周幅で分割結果の一致を保証できない。重複範囲で有効マスクと高さを照合し、差があれば参照範囲を拡大する。解消しない場合は区画を統合するか、差異を残して停止する。

## 5. DSM と品質

[既存のグリッド定義](https://github.com/shiwaku/pointcloud2dsm/blob/main/templates/grid-pipeline.json) をもとに、[writers.gdal](https://pdal.io/en/stable/stages/writers.gdal.html) を `binmode=true, output_type=max, window_size=0` で使用する。共通除外後の点から必要に応じて採用クラスを絞り、同一セルに属する最高標高を求める。空セルの穴埋めは行わない。

既存テンプレートは `binmode` と `radius` が未指定で、隣接セルの点も最高値に影響し得る。新設計ではこの違いと格子原点の変更があり、旧 DSM との単純な画素一致を求めない。

| 品質ファイル | 内容 |
|---|---|
| `qa/ground_count.tif` | 各セルの有効地盤点数。原本から抽出した点を数える。0 点も情報として保持 |
| `qa/dem_status.tif` | 0 は DEM 欠測、1 は DEM 有効かつ地盤点あり、2 は DEM 有効かつ地盤点なし。1 と 2 はどちらも内挿値 |
| `qa/dem_above_dsm.tif` | 両面を作るときに Float32 で比較。1 は DEM > DSM、0 はそれ以外、255 は比較不能。標高を自動補正しない |
| `qa/dsm_minus_dem.tif` | 両者が有効なセルの DSM − DEM。比較できないセルは欠測 |
| `qa/dem_without_dsm.tif` | 1 は DEM のみ有効、0 は両方有効、255 は DEM 欠測 |
| `qa/summary.json` | 格子全体と各有効域の分母、クラス別点数、標高範囲、欠測率、逆転数・最大差、継ぎ目検査、処理資源 |

DEM と DSM の有効域は独立。例えば点がないセル中心でも地盤の三角形に覆われれば DEM が有効になり得る。逆に地盤点が存在してもセル中心を覆う三角形が不成立なら欠測になる。

## 6. 保存・再開

区画ごとに検査し、VRT で結合して各成果を Float32 COG に変換する。DEFLATE 圧縮、標高の NoData は −9999 を初期値とし、有効値との衝突は拒否。概観は標高が平均、品質区分が最近傍。成果別に QML を併置する。

入力内容、格子、選別条件、各工程のパラメータと依存バージョンを `manifest.json` に記録。GMT と GDAL のコマンドは `qa/dem_commands.json`、GMT のログは `qa/gmt.log`、PDAL の実行 JSON は `pipelines/` に保存する。終了コード、ログ、再読込、格子、値範囲、欠測を確認してから一時名を確定名へ切り替える。成果と工程別の完了状態を最後に更新する。

| 変更 | 再作成する範囲 |
|---|---|
| 入力、共通格子、共通除外 | 両面、品質、対応タイル |
| 地盤クラス | DEM、地盤点数、関連品質、DEM タイル |
| DSM 採用クラス | DSM、関連品質、DSM タイル |
| タイルの画像形式・ズーム | 影響する形式だけ。点群と COG は再利用 |

[タイル工程](tiles.md) には検査済みの選択成果だけを読み取り専用で渡す。
