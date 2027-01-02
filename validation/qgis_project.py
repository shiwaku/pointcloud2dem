"""QGIS 3.34 同梱 Python で検証用プロジェクトとプレビューを作る。"""

import json
import sys
from pathlib import Path

from qgis.core import (
    Qgis,
    QgsApplication,
    QgsColorRampShader,
    QgsCoordinateReferenceSystem,
    QgsFeature,
    QgsField,
    QgsFillSymbol,
    QgsGeometry,
    QgsHillshadeRenderer,
    QgsMapRendererParallelJob,
    QgsMapSettings,
    QgsPalLayerSettings,
    QgsProject,
    QgsRasterLayer,
    QgsRasterShader,
    QgsRectangle,
    QgsReferencedRectangle,
    QgsSingleBandPseudoColorRenderer,
    QgsTextBufferSettings,
    QgsTextFormat,
    QgsVectorFileWriter,
    QgsVectorLayer,
    QgsVectorLayerSimpleLabeling,
)
from qgis.PyQt.QtCore import QSize, QVariant
from qgis.PyQt.QtGui import QColor, QFont

ELEVATION = [
    (220, "#135675"),
    (275, "#258c91"),
    (325, "#78b596"),
    (375, "#bbd69b"),
    (425, "#f1e7b0"),
    (475, "#e8c184"),
    (550, "#cd885c"),
    (625, "#9f594a"),
    (700, "#734756"),
    (760, "#f6e8e7"),
]


def add(project, group, layer, checked=True):
    if not layer.isValid():
        raise ValueError(layer.name())
    project.addMapLayer(layer, False)
    node = group.addLayer(layer)
    node.setExpanded(False)
    node.setItemVisibilityChecked(checked)
    return layer


def color(layer, stops, exact=False):
    ramp = QgsColorRampShader()
    ramp.setColorRampType(QgsColorRampShader.Exact if exact else QgsColorRampShader.Interpolated)
    ramp.setColorRampItemList(
        [
            QgsColorRampShader.ColorRampItem(v, QColor(c), label[0] if label else str(v))
            for v, c, *label in stops
        ]
    )
    lo, hi = stops[0][0], stops[-1][0]
    ramp.setMinimumValue(lo)
    ramp.setMaximumValue(hi)
    shader = QgsRasterShader(lo, hi)
    shader.setRasterShaderFunction(ramp)
    renderer = QgsSingleBandPseudoColorRenderer(layer.dataProvider(), 1, shader)
    renderer.setClassificationMin(lo)
    renderer.setClassificationMax(hi)
    layer.setRenderer(renderer)


def add_sites(project, root, folder):
    report = json.loads((folder / "qa/summary.json").read_text(encoding="utf-8"))
    mem = QgsVectorLayer("Polygon?crs=EPSG:6677", "sites", "memory")
    provider = mem.dataProvider()
    provider.addAttributes(
        [
            QgsField("site", QVariant.String),
            QgsField("tin_cells", QVariant.Int),
            QgsField("dsm_cells", QVariant.Int),
            QgsField("above", QVariant.Int),
        ]
    )
    mem.updateFields()
    for name, x, y in [
        ("A", -70700, 13300),
        ("B", -70400, 13100),
        ("C", -71200, 12700),
        ("D", -70050, 12800),
    ]:
        r = report["sites"][name]
        f = QgsFeature(mem.fields())
        f.setGeometry(QgsGeometry.fromRect(QgsRectangle(x, y, x + 100, y + 100)))
        f.setAttributes([name, r["tin"], r["dsm"], r["above"]])
        provider.addFeature(f)
    mem.updateExtents()
    path = folder / "qa/sites.gpkg"
    opts = QgsVectorFileWriter.SaveVectorOptions()
    opts.driverName = "GPKG"
    opts.layerName = "sites"
    err = QgsVectorFileWriter.writeAsVectorFormatV3(
        mem, str(path), project.transformContext(), opts
    )
    if err[0] != QgsVectorFileWriter.NoError:
        raise RuntimeError(str(err))
    layer = QgsVectorLayer(str(path) + "|layername=sites", "検証区 A–D   /   100 m 四方", "ogr")
    symbol = QgsFillSymbol.createSimple(
        {"style": "no", "outline_color": "#192e43", "outline_width": "0.55"}
    )
    layer.renderer().setSymbol(symbol)
    labels = QgsPalLayerSettings()
    labels.fieldName = "site"
    labels.placement = Qgis.LabelPlacement.OverPoint
    fmt = QgsTextFormat()
    fmt.setFont(QFont("Arial", 11, QFont.Bold))
    fmt.setSize(11)
    fmt.setColor(QColor("#142940"))
    buf = QgsTextBufferSettings()
    buf.setEnabled(True)
    buf.setSize(1.1)
    buf.setColor(QColor("#ffffff"))
    fmt.setBuffer(buf)
    labels.setFormat(fmt)
    layer.setLabeling(QgsVectorLayerSimpleLabeling(labels))
    layer.setLabelsEnabled(True)
    return add(project, root, layer)


def render(project, layers, path):
    settings = QgsMapSettings()
    settings.setLayers(layers)
    settings.setOutputSize(QSize(1440, 1020))
    settings.setDestinationCrs(project.crs())
    settings.setBackgroundColor(QColor("#f1f4f6"))
    settings.setExtent(project.viewSettings().defaultViewExtent())
    job = QgsMapRendererParallelJob(settings)
    job.start()
    job.waitForFinished()
    if job.errors() or not job.renderedImage().save(str(path)):
        raise RuntimeError(f"Cannot render {path}")


def create(folder):
    project = QgsProject.instance()
    project.clear()
    report = json.loads((folder / "qa/summary.json").read_text(encoding="utf-8"))
    gmt = report.get("method") == "gmt triangulate"
    project.setTitle(
        "埼玉県西部  |  GMT TIN・DSM  0.5 m  |  辺長制限なし"
        if gmt
        else "埼玉県西部  |  DEM・DSM 検証  1 m"
    )
    crs = QgsCoordinateReferenceSystem("EPSG:6677")
    project.setCrs(crs)
    project.setBackgroundColor(QColor("#f1f4f6"))
    project.setFilePathStorage(Qgis.FilePathType.Relative)
    extent = QgsRectangle(-71500, 12000, -68000, 14438)
    extent.scale(1.035)
    project.viewSettings().setDefaultViewExtent(QgsReferencedRectangle(extent, crs))
    root = project.layerTreeRoot()
    sites = add_sites(project, root, folder)
    rev = QgsRasterLayer(str(folder / "qa/dem_above_dsm.tif"), "逆転箇所   /   DEM > DSM")
    color(rev, [(0, "#00000000", "逆転なし"), (1, "#ff0060", "逆転あり")], True)
    add(project, root, rev, False)
    edge_path = folder / "qa/tin_edge.tif"
    if gmt and edge_path.is_file():
        edge = QgsRasterLayer(str(edge_path), "外周の補間を確認する箇所   /   GMT TIN")
        color(edge, [(0, "#00000000", "未検出"), (1, "#ffac00", "要確認")], True)
        add(project, root, edge, False)
    surfaces = root.addGroup("表示を切替   /   埼玉県西部")
    views = {}
    pairs = (
        [
            ("tin", "DEM   /   GMT TIN  0.5 m・制限なし", "dem/dem_gmt.tif"),
            ("dsm", "DSM   /   表面  ·  最高値", "dsm/dsm.tif"),
        ]
        if gmt
        else [
            ("tin", "DEM   /   地盤  ·  TIN 4 m", "dem/dem_tin.tif"),
            ("dsm", "DSM   /   表面  ·  最高値", "dsm/dsm.tif"),
            ("idw", "旧 DEM   /   平均 + IDW", "reference/dem_idw.tif"),
        ]
    )
    for key, title, rel in pairs:
        group = surfaces.addGroup(title)
        path = folder / rel
        shade = QgsRasterLayer(str(path), "陰影   /   30%")
        hill = QgsHillshadeRenderer(shade.dataProvider(), 1, 315, 45)
        hill.setOpacity(0.3)
        shade.setRenderer(hill)
        add(project, group, shade)
        base = QgsRasterLayer(str(path), "標高   /   m")
        color(base, ELEVATION)
        add(project, group, base)
        msg, ok = base.saveNamedStyle(str(path.with_suffix(".qml")))
        if not ok:
            raise RuntimeError(msg)
        views[key] = [sites, shade, base]
        group.setExpanded(key == "tin")
    qa = [
        (
            "地盤点数   /   点・セル単位",
            "qa/ground_count.tif",
            [(0, "#eeeef2"), (1, "#a8d7d6"), (3, "#42a5a0"), (8, "#216289"), (16, "#132b56")],
            False,
        ),
        (
            "TIN の有効範囲",
            "qa/dem_status.tif",
            [
                (0, "#e4e7eb", "欠測"),
                (1, "#126862", "地盤点あり"),
                (2, "#ecab4a", "地盤点なし・内挿"),
            ],
            True,
        ),
        (
            "比高   /   DSM − DEM  (m)",
            "qa/dsm_minus_dem.tif",
            [
                (-1, "#c23055"),
                (0, "#fbf8ee"),
                (5, "#c3d795"),
                (15, "#489d75"),
                (25, "#185a64"),
                (40, "#152741"),
            ],
            False,
        ),
        (
            "DSM 欠測部の内挿   /   GMT",
            "qa/dem_without_dsm.tif",
            [(0, "#d2dfdc", "DSM あり"), (1, "#dd6745", "DSM なし")],
            True,
        )
        if gmt
        else (
            "差分   /   TIN − 旧 DEM  (m)",
            "reference/tin_minus_idw.tif",
            [(-1, "#174476"), (-0.2, "#88beda"), (0, "#fffdf6"), (0.2, "#f5b97b"), (1, "#a3293a")],
            False,
        ),
    ]
    for name, rel, stops, exact in qa:
        layer = QgsRasterLayer(str(folder / rel), name)
        color(layer, stops, exact)
        add(project, surfaces, layer)
    surfaces.setIsMutuallyExclusive(True, 0)
    path = folder / ("saitama_gmt_05m.qgz" if gmt else "saitama.qgz")
    project.setPresetHomePath("")
    if not project.write(str(path)):
        raise RuntimeError(project.error())
    for key, layers in views.items():
        render(project, layers, folder / f"preview_{key}.png")
    views.clear()
    project.clear()
    if not project.read(str(path)) or not all(t.isValid() for t in project.mapLayers().values()):
        raise RuntimeError("Failed to reload project")
    active = [n.layer().name() for n in project.layerTreeRoot().findLayers() if n.isVisible()]
    if len(active) != 3:
        raise RuntimeError(str(active))
    print("QGIS", Qgis.QGIS_VERSION, "layers", len(project.mapLayers()), "active", active)
    project.clear()


if __name__ == "__main__":
    app = QgsApplication([], False)
    app.initQgis()
    try:
        directory = Path(sys.argv[1]).resolve()
        if list(directory.glob("*.qgz")) or (directory / "qa/sites.gpkg").exists():
            raise FileExistsError("QGIS project or site layers already present")
        create(directory)
    finally:
        app.exitQgis()
