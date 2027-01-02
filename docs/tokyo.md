# 東京の20図郭で分割処理の精度を確かめる

東京都の[区部点群データ](https://www.geospatial.jp/ckan/dataset/tokyopc-23ku-2024)を使い、汎用コマンドで作成した DEM と DSM を一括処理の結果と比較した。[継ぎ目の検証](seams.md)で扱った20図郭に外周の余白を加えず、全体を 3,200 列 × 3,000 行の格子にそろえた。

**20図郭の全960万セルで、再処理後の DEM は一括処理と欠測位置が一致し、標高差も 0.0001 m 以内に収まった。** ただし、共有する格子点を調べるだけでは区画内部の差を見逃すことがある。

| 入力と検査方法 | 比較したセル数 | 一括 DEM で有効、分割 DEM で欠測 | 標高差が 0.0001 m を超えたセル数 | 最大標高差 |
|---|---:|---:|---:|---:|
| 20図郭、共有位置のみ | 9,600,000 | 0 | 4 | 0.012433 m |
| 20図郭、一括 DEM と照合して再処理 | 9,600,000 | 0 | 0 | 0.00000048 m |
| 310ファイル、共有位置のみ | 9,300,000 | 11,337 | 985 | 0.227601 m |
| 310ファイル、一括 DEM と照合して再処理 | 9,300,000 | 0 | 0 | 0.00000048 m |

標高差は両方で有効なセルについて集計した。いずれの条件でも、分割 DEM だけが有効なセルはなかった。再処理後は DSM、地盤点数、補間状態、DSM と DEM の差、両面の高低が逆転した箇所、DSM が欠測で DEM が有効な箇所も照合し、欠測位置の違いや許容差を超える差がないことを確認した。

## 1. 20図郭の全セルを比較する

入力は `09LD1853` から `09LD1896` までのうち、末尾が 3〜6 の20図郭。総数は 118,354,472 点で、地盤点は 25,045,004 点。水平座標系の情報を欠く3図郭には、ほかの図郭と同じ EPSG:6677 を指定した。鉛直基準が不明な場合は Z をメートルと仮定している。

20ファイルだけを同じフォルダに置き、ファイル名順に読み込む。1図郭は東西 400 m、南北 300 m で、0.5 m 格子の 800 列 × 600 行に相当する。

```bash
python -m pointcloud2dem -i input/tokyo -e 6677 -n tokyo -o output/one
python -m pointcloud2dem -i input/tokyo -e 6677 -n tokyo -o output/split \
  --block-size 800,600 --check-duplicate-xy

# 再処理前の差を確認する。この例では4セルに差があるため終了コードは1
python -m validation.compare_workflow output/one output/split

# 一括 DEM と照合して該当区画を再処理する
python -m pointcloud2dem -o output/split --resume --max-radius 3 \
  --reference-dem output/one/dem/tokyo.tif
python -m validation.compare_workflow output/one output/split
```

共有辺31本と対角の24組には差がなかった。全セルを比較すると、`09LD1894` の内部で4セルの標高差が許容差を超えた。既定の上限である2周では差が残り、3周に広げると解消した。2周で停止した処理を再開する試験では、同じ区画の DEM とそれに依存する品質情報だけを再計算した。

## 2. 同じ XY にある地盤点の影響を調べる

同じ XY で標高が異なる地盤点は3か所にあった。`09LD1894` では標高が 0.789 m と 0.855 m の2点が重なっていた。周囲の点群を使って片方ずつ残すと、低い点を使った場合は分割時、高い点を使った場合は一括時の4セルの値を再現できた。

| 図郭 | 地盤点の標高差 | DEM の変動幅が 0.0001 m を超えたセル数 |
|---|---:|---:|
| 09LD1865 | 0.007 m | 4 |
| 09LD1866 | 0.005 m | 0 |
| 09LD1894 | 0.066 m | 4 |

`--check-duplicate-xy` は同じ位置にある点の標高の選び方で DEM がどれだけ変わり得るかを調べる。8セルのうち4セルが、上記の一括・分割処理で実際に差が出た位置に当たる。元の20ファイルと細分した310ファイルをそれぞれ一括処理すると、点の読み込み順が変わり、8セルすべてで許容差を超える差が生じた。

点検結果の検証には、同じ XY の最低値を使った DEM と最高値を使った DEM を別々に作成した。2枚の差と点検用の `duplicate_z_range.tif` の差は、最大でも約 0.000000081 m だった。一括・分割の両方で最低値を使うと、参照 DEM がなくてもこの20図郭では全セルが許容差以内に収まった。最低値と最高値のどちらが実際の地盤に近いかは、別途確認が必要になる。

```bash
python -m pointcloud2dem -i input/tokyo -e 6677 -n tokyo -o output/low --duplicate-xy min
python -m pointcloud2dem -i input/tokyo -e 6677 -n tokyo -o output/high --duplicate-xy max
python -m pointcloud2dem -i input/tokyo -e 6677 -n tokyo -o output/low-split \
  --block-size 800,600 --duplicate-xy min --check-duplicate-xy
python -m validation.compare_workflow output/low output/low-split \
  --extremes output/low/dem/tokyo.tif output/high/dem/tokyo.tif
```

## 3. 同じ点群を310ファイルに分けて処理する

各図郭を縦横4分割し、100 m × 75 m の区画に分けた。320区画のうち10区画には点がなく、310ファイルができた。分割前後で点の総数を照合し、各ファイルの点レコードが元の点群から取り出した順にバイト単位で一致することを確認した。点数と測量範囲を固定し、入力ファイル数と出力区画数を増やした試験である。

分割処理の対象は入力ファイルの外接矩形が重なる区画に限られる。残る10区画の30万セルは比較対象外で、このうち181,516セルは一括 DEM では周囲の地盤点から補間された。DSM はこの10区画すべてで欠測だった。**この範囲を含めて960万セルを出力する場合は、元の20図郭を使う。**

```bash
python -m validation.tokyo_split input/tokyo -o output/input310
python -m pointcloud2dem -i output/input310 -e 6677 -n tokyo -o output/many-one
python -m pointcloud2dem -i output/input310 -e 6677 -n tokyo -o output/many \
  --block-size 200,150 --check-duplicate-xy --max-radius 7 \
  --reference-dem output/many-one/dem/tokyo.tif
python -m validation.compare_workflow output/many-one output/many
```

参照 DEM を使わない試験では、共有辺583本と対角の551組を調べた。参照範囲の上限を2周にすると4区画、4周にすると2区画で差が残った。5周まで広げると共有位置での差は解消したが、表のとおり区画内部には欠測と標高差が残った。全セルを照合した試験では最大7周を要した。必要な範囲は点群の分布と区画の大きさによって変わる。

### 参照 DEM がない場合に欠測を調べる

```bash
python -m pointcloud2dem -i output/input310 -e 6677 -n tokyo -o output/edges \
  --block-size 200,150 --max-radius 8 --check-duplicate-xy
python -m validation.check_coverage output/edges
```

`check_coverage` は作成時の原本を読み、地盤点の全体を囲む最小の凸多角形（凸包）を求める。その頂点だけを使い、元の処理と同じ GMT と GDAL で補間できる範囲を調べる。点群全体から一括 DEM を作る必要はない。

この方法で7区画の欠測11,337セルをすべて検出した。該当セルがあると区画ごとの数を表示して終了コード1を返す。再処理後は0セルだった。検査対象は切り出し前の DEM の欠測位置に限る。すでに値のあるセルの標高差を確認するには、一括 DEM との照合が必要になる。

## 4. 処理時間とメモリ

| 処理 | 時間（秒） | 最大常駐メモリ（GiB） | 点群・TIN の一時ファイル（GiB） |
|---|---:|---:|---:|
| 20ファイルを一括処理 | 83.9 | 4.60 | 1.52 |
| 20区画、共有位置のみ | 197.4 | 2.53 | 1.48 |
| 20区画、一括 DEM と照合 | 239.4 | 4.06 | 1.48 |
| 20区画に同一 XY の点検を追加 | 140.0 | 2.33 | 1.04 |
| 20区画、変更なしで再開 | 6.3 | 0.10 | 0.00 |
| 310ファイルを一括処理 | 77.9 | 4.65 | 0.92 |
| 310区画、一括 DEM と照合し同一 XY も点検 | 523.5 | 1.94 | 0.96 |
| 310区画、変更なしで再開 | 27.3 | 0.11 | 0.00 |

310区画を最初から処理した試験では、270区画が周囲1周で確定し、7周まで広げたのは2区画だった。同じ条件で再開すると、DEM、DSM、品質情報、同一 XY の点検結果の計1,240工程をすべて再利用できた。

Windows、Python 3.12、GMT 6.6.0、Rasterio 1.4.3 で測定した。メモリと一時ファイルの容量は一定間隔で観測した最大値で、成果と再開用コピーは一時ファイルに含めていない。一部の試験は同時に実行したため、処理時間は目安となる。一括 DEM を別途作成する時間は分割処理に含めていない。

[集計結果の JSON](../validation/results/tokyo-workflow.json)と[汎用コマンドの使い方](workflow.md)も参照。
