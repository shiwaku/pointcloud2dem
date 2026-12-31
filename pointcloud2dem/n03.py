"""国土数値情報 N03 から処理対象とする行政区域を取得する。"""

import re
from pathlib import Path
from zipfile import ZipFile

import fiona
from pyproj import Transformer
from shapely import get_parts, union_all
from shapely.geometry import box, shape
from shapely.ops import transform


def _vector_source(path: Path) -> str:
    if not path.is_file():
        raise ValueError(f"行政区域ファイルが見つかりません: {path}")
    if path.suffix.lower() != ".zip":
        return str(path)
    # N03 の配布 ZIP には同一の区域を表す複数の形式が入っている。
    with ZipFile(path) as archive:
        files = [n for n in archive.namelist() if n.lower().endswith(".shp")]
    if len(files) != 1:
        raise ValueError("ZIP 内の Shapefile を特定できません。展開して .shp を指定してください。")
    return f"zip://{path.resolve().as_posix()}!{files[0]}"


def _codes(values, length):
    codes = {code.strip() for value in values for code in value.split(",")}
    for code in codes:
        if not re.fullmatch(rf"[0-9]{{{length}}}", code) or not 1 <= int(code[:2]) <= 47:
            raise ValueError(f"行政区域コードを確認してください（半角 {length} 桁）: {code!r}")
    return codes


def select_boundary(path, crs, bounds, *, prefectures=(), municipalities=(), layer=None):
    """選んだ区域を出力 CRS に変換し、処理範囲に重なる部分を結合する。"""
    prefs = _codes(prefectures, 2)
    towns = _codes(municipalities, 5)
    if not (prefs or towns):
        raise ValueError("--prefecture または --municipality で対象区域を指定してください。")
    if prefs and towns and any(code[:2] not in prefs for code in towns):
        raise ValueError("指定された都道府県の外に市区町村コードがあります。")
    frame = box(*bounds)
    selected = set()
    parts = []
    skipped = 0
    source = _vector_source(Path(path))
    if layer is None and Path(path).suffix.lower() == ".gpkg" and len(fiona.listlayers(source)) > 1:
        raise ValueError("複数レイヤの GeoPackage には --layer を指定してください。")
    with fiona.open(source, layer=layer) as features:
        if not features.crs or "N03_007" not in features.schema["properties"]:
            raise ValueError("N03 の座標参照系と N03_007 属性が必要です。")
        project = Transformer.from_crs(features.crs, crs, always_xy=True)
        for feature in features:
            raw = feature.properties["N03_007"]
            if raw is None or not str(raw).strip():
                skipped += 1
                continue
            code = str(raw).strip()
            if not re.fullmatch(r"[0-9]{5}", code):
                raise ValueError(f"N03_007 の値が5桁ではありません: {code!r}")
            if (towns and code not in towns) or (prefs and code[:2] not in prefs):
                continue
            if not feature.geometry:
                raise ValueError(f"ポリゴンが空です: {code}")
            geom = shape(feature.geometry)
            if geom.geom_type not in {"Polygon", "MultiPolygon"} or geom.is_empty:
                raise ValueError(f"面データを指定してください: {code}")
            projected = transform(project.transform, geom)
            if not projected.is_valid:
                raise ValueError(f"有効な行政区域ポリゴンを取得できません: {code}")
            selected.add(code)
            if projected.intersects(frame):
                clipped = projected.intersection(frame)
                parts.extend(p for p in get_parts(clipped) if p.area > 0)
        metadata = {
            "file": Path(path).name,
            "layer": features.name,
            "source_crs": features.crs.to_string(),
            "prefectures": sorted(prefs),
            "municipalities": sorted(towns),
            "selected_codes": sorted(selected),
            "skipped_uncoded_features": skipped,
        }
    missing = towns - selected
    if not towns:
        missing = prefs - {code[:2] for code in selected}
    if missing:
        raise ValueError("N03 に存在しないコード: " + ", ".join(sorted(missing)))
    if not parts:
        raise ValueError("指定区域と標高ラスタの範囲が重なりません。")
    return union_all(parts), metadata
