"""東京の 20 図郭を空間的に細分し、入力ファイル数を増やした試験データを作る。"""

import argparse
import hashlib
import json
from contextlib import ExitStack
from pathlib import Path

import laspy
import numpy as np

from pointcloud2dem.cloud import CHUNK, indices
from pointcloud2dem.workspace import workspace

from . import gmt_seams as g


def split_sheet(path, key, target, divisions):
    """Preserve point records byte for byte and retain their order within each part."""
    west, _, _, north = g.region(key, 0)
    width, height = g.COLS // divisions, g.ROWS // divisions
    target.mkdir()
    hashes, outputs = {}, {}
    total = 0
    with laspy.open(path) as src, ExitStack() as stack:
        crs = src.header.parse_crs()
        if crs is not None and crs.to_epsg() != 6677:
            raise ValueError(f"EPSG:6677 と異なる入力: {path}")
        for block in src.chunk_iterator(CHUNK):
            x, y = indices(block, src.header, g.STEP)
            c = (x - round(west / g.STEP)) // width
            r = (round(north / g.STEP) - 1 - y) // height
            if np.any((c < 0) | (r < 0) | (c >= divisions) | (r >= divisions)):
                raise ValueError(f"担当図郭の外に点があります: {path}")
            groups = r * divisions + c
            for number in np.unique(groups):
                row, col = divmod(int(number), divisions)
                part = target / f"{g.name(key)}_{row:02}_{col:02}.las"
                if part not in outputs:
                    outputs[part] = stack.enter_context(
                        laspy.open(part, mode="w", header=src.header)
                    )
                    hashes[part] = hashlib.sha256()
                data = block[groups == number]
                hashes[part].update(data.array.tobytes())
                outputs[part].write_points(data)
                total += len(data)
        if total != src.header.point_count:
            raise ValueError(f"点数が一致しません: {path}")
    restored = 0
    for part, expected in hashes.items():
        actual = hashlib.sha256()
        with laspy.open(part) as stream:
            for chunk in stream.chunk_iterator(CHUNK):
                actual.update(chunk.array.tobytes())
                restored += len(chunk)
        if actual.digest() != expected.digest():
            raise ValueError(f"元の点レコードと一致しません: {part}")
    if restored != total:
        raise ValueError(f"分割後の点数が一致しません: {path}")
    return total, len(outputs)


def split(folder, out, divisions=4):
    if not 1 <= divisions <= 10 or g.ROWS % divisions or g.COLS % divisions:
        raise ValueError("分割数は 1〜10 で図郭の縦横を割り切れる整数にしてください。")
    if out.exists() or out.resolve().is_relative_to(folder.resolve()):
        raise ValueError("入力フォルダの外に新しい出力先を指定してください。")
    files = g.resolve_sheets(folder)
    out.parent.mkdir(parents=True, exist_ok=True)
    total = pieces = 0
    with workspace(out.parent, ".split-") as temp:
        stage = Path(temp) / "las"
        stage.mkdir()
        for key in g.SHEETS:
            stem = g.name(key)
            count, size = split_sheet(files[stem], key, stage / stem, divisions)
            total += count
            pieces += size
        if total != 118_354_472:
            raise ValueError("東京 20 図郭の点数と一致しません。")
        if out.exists():
            raise FileExistsError(out)
        stage.rename(out)
    return {
        "input_sheets": len(files),
        "output_files": pieces,
        "points": total,
        "block_size": [g.COLS // divisions, g.ROWS // divisions],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("-o", "--out", type=Path, required=True)
    parser.add_argument("--divisions", type=int, default=4)
    print(json.dumps(split(**vars(parser.parse_args())), indent=2))
