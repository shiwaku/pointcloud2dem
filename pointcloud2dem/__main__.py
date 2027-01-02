"""分類済み LAS / LAZ を点検し、共通格子に DEM と DSM を作成する。"""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from zipfile import BadZipFile

import fiona
import rasterio
from pyproj.exceptions import CRSError

from .cloud import Selection, inspect
from .engine import Run
from .state import State, exclusive
from .usage import Usage

DEFAULTS = {
    "name": "surface",
    "epsg": None,
    "resolution": 0.5,
    "block_size": None,
    "grid_margin": 0,
    "products": ["dem", "dsm"],
    "ground_classes": [2],
    "exclude_classes": [7, 18],
    "dsm_classes": None,
    "max_radius": 2,
    "check_duplicate_xy": False,
    "duplicate_xy": "keep",
}


def _items(value):
    return value.split(",") if isinstance(value, str) else value


def _classes(value):
    items = _items(value)
    if not isinstance(items, (tuple, list)) or any(not str(v).strip().isdigit() for v in items):
        raise ValueError("クラスはカンマ区切りの整数で指定してください。")
    return tuple(sorted({int(v) for v in items}))


def settings(args):
    cfg = DEFAULTS.copy()
    if args.config:
        supplied = json.loads(args.config.read_text(encoding="utf-8-sig"))
    elif (
        (args.resume or args.dry_run or args.force)
        and args.out
        and (args.out / "manifest.json").is_file()
    ):
        supplied = json.loads((args.out / "manifest.json").read_text(encoding="utf-8")).get(
            "config", {}
        )
    else:
        supplied = {}
    if not isinstance(supplied, dict) or supplied.keys() - DEFAULTS.keys():
        raise ValueError(
            f"設定ファイルの項目を確認してください。指定可能な項目は {', '.join(DEFAULTS)} です。"
        )
    cfg.update(supplied)
    cfg.update({k: v for k, v in vars(args).items() if k in cfg and v is not None})
    if not re.fullmatch(r"[\w-][\w.-]*", cfg["name"]) or cfg["name"].endswith("."):
        raise ValueError("成果名には英数字、ひらがな、漢字、ハイフン、下線などを指定してください。")
    products = _items(cfg["products"])
    if not products or set(products) - {"dem", "dsm"}:
        raise ValueError("--products は dem、dsm または dem,dsm です。")
    cfg["products"] = sorted(set(products))
    if cfg["block_size"] is not None:
        dims = _items(cfg["block_size"])
        if isinstance(dims, int):
            dims = [dims]
        if len(dims) not in (1, 2) or not all(str(n).isdigit() and int(n) > 0 for n in dims):
            raise ValueError("--block-size は正のセル数を 1 つまたは列数,行数で指定してください。")
        cfg["block_size"] = [int(dims[0]), int(dims[-1])]
    if cfg["duplicate_xy"] not in ("keep", "min", "max"):
        raise ValueError("--duplicate-xy は keep、min または max です。")
    if type(cfg["check_duplicate_xy"]) is not bool:
        raise ValueError("check_duplicate_xy には真偽値を指定してください。")
    xy_requested = (
        args.check_duplicate_xy
        or args.duplicate_xy
        or (args.config and (cfg["check_duplicate_xy"] or cfg["duplicate_xy"] != "keep"))
    )
    if args.inspect and xy_requested:
        raise ValueError(
            "同じ XY の点検・標高の指定は --inspect を外して DEM 作成時に行ってください。"
        )
    if "dem" not in cfg["products"] and xy_requested:
        raise ValueError("同じ XY の地盤点を点検するには DEM を指定してください。")
    if type(cfg["grid_margin"]) is not int or cfg["grid_margin"] not in (0, 1):
        raise ValueError("--grid-margin には 0 または 1 を指定してください。")
    if not isinstance(cfg["max_radius"], int) or cfg["max_radius"] < 0:
        raise ValueError("--max-radius は 0 以上の整数で指定してください。")
    if cfg["epsg"] is not None:
        cfg["epsg"] = int(str(cfg["epsg"]).upper().removeprefix("EPSG:"))
        if cfg["epsg"] <= 0:
            raise ValueError("EPSG コードを確認してください。")
    cfg["resolution"] = float(cfg["resolution"])
    for field in ("ground_classes", "exclude_classes", "dsm_classes"):
        if cfg[field] is not None:
            cfg[field] = list(_classes(cfg[field]))
    selection = Selection(
        tuple(cfg["ground_classes"]),
        tuple(cfg["exclude_classes"]),
        tuple(cfg["dsm_classes"]) if cfg["dsm_classes"] is not None else None,
    )
    return cfg, selection


def execute(args):
    if args.inspect or args.dry_run:
        return _execute(args)
    with Usage() as usage:
        return _execute(args, usage)


def _execute(args, usage=None):
    cfg, selection = settings(args)
    previous = {}
    if (
        args.out
        and (args.resume or args.force or args.dry_run)
        and (args.out / "manifest.json").is_file()
    ):
        previous = json.loads((args.out / "manifest.json").read_text(encoding="utf-8"))
    inspected = previous.get("inspection", {})
    sources = args.input or [Path(p) for p in inspected.get("input_roots", ["las"])]
    if (
        previous.get("reference")
        and not args.reference_dem
        and not args.no_reference_dem
        and "dem" in cfg["products"]
    ):
        args.reference_dem = Path(previous["reference"]["path"])
    region = previous.get("region")
    if region and not args.no_clip and region.get("path"):
        previous_path = Path(region["path"])
        args.n03 = args.n03 or previous_path
        if not args.prefecture and not args.municipality:
            args.prefecture = region["n03"]["prefectures"]
            args.municipality = region["n03"]["municipalities"]
        if not args.layer and args.n03.resolve() == previous_path:
            args.layer = region.get("layer")
    if not args.inspect and not args.out:
        raise ValueError("-o で出力先を指定してください。")
    if args.out and not args.inspect:
        dst = args.out.resolve()
        if any(dst.is_relative_to(p.resolve()) or p.resolve().is_relative_to(dst) for p in sources):
            raise ValueError("点群入力と出力先は別のフォルダにしてください。")
        if args.n03 and args.n03.resolve().is_relative_to(dst):
            raise ValueError("行政区域の原本は出力先の外に置いてください。")
        if args.reference_dem and args.reference_dem.resolve().is_relative_to(dst):
            raise ValueError("比較する一括 DEM は出力先の外に置いてください。")
    if not args.n03 and (args.prefecture or args.municipality or args.layer):
        raise ValueError("--n03 を指定してください。")
    inspection = inspect(
        sources,
        cfg["resolution"],
        selection,
        cfg["epsg"],
        previous=None if args.force or args.inspect else inspected,
    )
    for warning in inspection["warnings"]:
        print(warning, file=sys.stderr)
    if args.inspect:
        return {"config": cfg, **inspection}
    if "dem" in cfg["products"] and sum(r["ground"] for r in inspection["files"]) < 3:
        raise ValueError(
            "地盤点が 3 点未満です。クラスを確認するか --products dsm を指定してください。"
        )

    def process():
        state = State(dst, resume=args.resume, force=args.force, dry_run=args.dry_run)
        run = Run(state, inspection, selection, cfg)
        if args.reference_dem:
            run.set_reference(args.reference_dem)
        if args.n03:
            run.region(args.n03, args.prefecture, args.municipality, args.layer)
        elif state.data.get("region") and not args.no_clip:
            raise ValueError(
                "前回の切り出しを再現するには --n03 と対象区域を指定してください。切り出さない場合は --no-clip を指定してください。"
            )
        return run.run(usage)

    if args.dry_run:
        return process()
    if dst.exists() and not (args.resume or args.force):
        raise FileExistsError("新しい出力先を指定するか --resume を使用してください。")
    if (
        dst.exists()
        and not (dst / "manifest.json").is_file()
        and any(p.name != ".run.lock" for p in dst.iterdir())
    ):
        raise FileExistsError("処理記録のない出力先は使用できません。")
    dst.mkdir(parents=True, exist_ok=True)
    with exclusive(dst):
        return process()


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "-i", "--input", type=Path, action="append", help="LAS、LAZ またはフォルダ。複数回指定可"
    )
    p.add_argument("-o", "--out", type=Path, help="成果の保存先")
    p.add_argument("-e", "--epsg", help="水平 CRS がない入力に適用する EPSG コード")
    p.add_argument("-r", "--resolution", type=float, help="格子間隔（m）。既定は 0.5")
    p.add_argument("-n", "--name", help="成果名")
    p.add_argument("--config", type=Path, help="再利用する config.json")
    p.add_argument("--products", help="dem、dsm、dem,dsm のいずれか")
    p.add_argument("--ground-classes", help="地盤クラス。既定は 2")
    p.add_argument("--exclude-classes", help="共通の除外クラス。既定は 7,18")
    p.add_argument("--dsm-classes", help="DSM に採用するクラス。既定は共通除外後の全クラス")
    p.add_argument("--block-size", help="区画の列数,行数。正方形は数値 1 つ。省略時は一括処理")
    p.add_argument(
        "--grid-margin", type=int, choices=(0, 1), help="全体の外周に加える欠測セル数。既定は 0"
    )
    p.add_argument("--max-radius", type=int, help="参照する周辺区画の最大周数。既定は 2")
    p.add_argument(
        "--check-duplicate-xy",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="同じ XY の地盤点に標高差がある場合、DEM に及ぶ影響を点検",
    )
    p.add_argument(
        "--duplicate-xy",
        choices=("keep", "min", "max"),
        help="同じ XY の地盤点の標高。既定は原本のまま。min は最低値、max は最高値",
    )
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--inspect", action="store_true", help="原本の点検のみ")
    mode.add_argument("--dry-run", action="store_true", help="再利用・再処理の計画だけを表示")
    save = p.add_mutually_exclusive_group()
    save.add_argument("--resume", action="store_true", help="前回の検査済み成果を再利用")
    save.add_argument("--force", action="store_true", help="選択した工程を再計算")
    reference = p.add_mutually_exclusive_group()
    reference.add_argument("--reference-dem", type=Path, help="区画内部も比較するための一括 DEM")
    reference.add_argument("--no-reference-dem", action="store_true", help="前回の一括比較を省く")
    area = p.add_mutually_exclusive_group()
    area.add_argument("--n03", type=Path, help="行政区域の原本")
    area.add_argument("--no-clip", action="store_true", help="今回の成果から切り出しを省く")
    p.add_argument("--prefecture", action="append", default=[], help="都道府県コード")
    p.add_argument("--municipality", action="append", default=[], help="市区町村コード")
    p.add_argument("--layer", help="行政区域レイヤ名")
    return p


def main():
    p = parser()
    try:
        result = execute(p.parse_args())
    except (
        ValueError,
        TypeError,
        OSError,
        RuntimeError,
        subprocess.SubprocessError,
        CRSError,
        fiona.errors.FionaError,
        rasterio.errors.RasterioError,
        BadZipFile,
    ) as e:
        p.error(str(e))
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
