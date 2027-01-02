"""Record verified intermediate artifacts and publish only a completed run."""

import hashlib
import json
import os
import shutil
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from .catalog import digest
from .workspace import workspace

FORMAT = 1


def save_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}-{uuid4().hex}.tmp")
    try:
        tmp.write_text(
            json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
            encoding="utf-8",
        )
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def owned(root, relative):
    path = root / relative
    if (
        Path(relative).is_absolute()
        or ".." in Path(relative).parts
        or not path.resolve().is_relative_to(root.resolve())
        or path.is_symlink()
    ):
        raise ValueError(f"成果のパスが不正です: {relative}")
    return path


def matches(path, sha):
    return path.is_file() and digest(path) == sha


@contextmanager
def exclusive(out):
    """OS locks are released even if the process is killed mid-job."""
    with (out / ".run.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError(f"別の処理がこの出力先を使用中です: {out}") from exc
        yield


class State:
    def __init__(self, out, *, resume=False, force=False, dry_run=False):
        self.out = out
        self.cache = out / ".verified"
        self.path = out / "manifest.json"
        self.force = force
        self.dry_run = dry_run
        if self.path.is_file():
            if not (resume or force or dry_run):
                raise FileExistsError("既存の出力先を使うには --resume を指定してください。")
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
            if self.data.get("format") != FORMAT or self.data.get("tool") != "pointcloud2dem":
                raise ValueError("このバージョンの処理記録ではありません。")
        else:
            if out.exists() and any(p.name != ".run.lock" for p in out.iterdir()):
                raise FileExistsError("処理記録のない既存の出力先には書き込めません。")
            self.data = {"tool": "pointcloud2dem", "format": FORMAT, "records": {}, "published": {}}
        if self.cache.is_symlink() or self.path.is_symlink():
            raise ValueError("処理記録や作業領域にシンボリックリンクは使用できません。")
        self.records = self.data["records"]
        self.progress = owned(self.cache, "progress.jsonl")
        if self.data.get("status") == "running" and self.progress.is_file():
            # A hard stop may leave the last line incomplete. The last full
            # record for that stage still says "writing", so it cannot be reused.
            with self.progress.open("rb") as stream:
                for line in stream:
                    if not line.endswith(b"\n"):
                        break
                    item = json.loads(line)
                    if item["run"] == self.data.get("run"):
                        self.records[item["name"]] = item["record"]
        self.actions = {}
        self.active = set()

    def begin(self):
        # Snapshot once per run. Appending only the changed stage avoids
        # rewriting the whole survey twice per stage on large mosaics.
        self.data["run"] = uuid4().hex
        self.data.pop("actions", None)
        self.cache.mkdir(exist_ok=True)
        save_json(self.path, self.data)
        self.progress.write_bytes(b"")

    def checkpoint(self, name):
        row = {"run": self.data["run"], "name": name, "record": self.records[name]}
        with self.progress.open("ab") as stream:
            stream.write((json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n").encode())

    def save(self):
        if not self.dry_run:
            save_json(self.path, self.data)
            self.progress.unlink(missing_ok=True)

    def reason(self, name, dependencies):
        record = self.records.get(name)
        if self.force:
            return "強制再処理"
        if not record:
            return "未処理"
        if (
            record.get("status") != "complete"
            or record.get("verified") is not True
            or not record.get("files")
        ):
            return "中断または検査未完了"
        old = record["dependencies"]
        changed = sorted(
            k for k in old.keys() | dependencies.keys() if old.get(k) != dependencies.get(k)
        )
        if changed:
            return "変更: " + ", ".join(changed)
        for rel, sha in record["files"].items():
            if not matches(owned(self.cache, rel), sha):
                return "検査済みファイルの欠損・破損: " + rel
            if self.data["published"].get(rel) == sha and not matches(owned(self.out, rel), sha):
                return "公開ファイルの欠損・破損: " + rel
        return None

    def plan(self, name, dependencies, reason=None):
        self.active.add(name)
        why = reason or self.reason(name, dependencies)
        self.actions[name] = {"action": "build" if why else "reuse", "reason": why}
        return bool(why)

    @contextmanager
    def write(self, name, dependencies):
        """A stage remains incomplete until its outputs pass their own read-back checks."""
        entry = self.records[name] = {"status": "writing", "dependencies": dependencies}
        self.checkpoint(name)
        try:
            with workspace(self.out, ".stage-") as tmp:
                folder = Path(tmp)
                stats = {}
                yield folder, stats
                artifacts = {}
                for src in sorted(folder.rglob("*")):
                    if not src.is_file():
                        continue
                    rel = src.relative_to(folder).as_posix()
                    target = owned(self.cache, rel)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    artifacts[rel] = digest(src)
                    src.replace(target)
                if not artifacts:
                    raise ValueError(f"工程の成果がありません: {name}")
                entry.update(status="complete", verified=True, files=artifacts, stats=stats)
        except BaseException:
            entry["status"] = "failed"
            raise
        finally:
            self.checkpoint(name)

    def style(self, name, rel, data):
        # The range of a surface is known only after every block has been checked.
        # A changed range should not trigger another interpolation.
        files = self.records[name]["files"]
        sha = hashlib.sha256(data).hexdigest()
        path = owned(self.cache, rel)
        if files.get(rel) == sha and matches(path, sha):
            return
        temp = path.with_name(f".{path.name}-{uuid4().hex}.tmp")
        try:
            temp.write_bytes(data)
            if digest(temp) != sha:
                raise ValueError(f"QGIS スタイルの書き込みに失敗しました: {rel}")
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
        files[rel] = sha
        self.checkpoint(name)

    def publish(self):
        """Use verified copies to repair interrupted publication. Leave unowned files alone."""
        wanted = {}
        for name in sorted(self.active):
            entry = self.records[name]
            if entry["status"] != "complete" or entry.get("verified") is not True:
                raise ValueError(f"未完了の工程があります: {name}")
            for rel, sha in entry["files"].items():
                if not rel.startswith("internal/"):
                    if rel in wanted:
                        raise ValueError(f"出力ファイルの重複: {rel}")
                    wanted[rel] = sha
        old = self.data["published"]
        # Preserve unrelated files. Reject stray rasters before exposing product directories.
        for directory in ("dem", "dsm", "clipped/dem", "clipped/dsm"):
            for f in owned(self.out, directory).rglob("*"):
                if f.is_file() and f.suffix.lower() in {".tif", ".tiff"}:
                    rel = f.relative_to(self.out).as_posix()
                    if rel not in old and (rel not in wanted or not matches(f, wanted[rel])):
                        raise FileExistsError(f"管理対象外の GeoTIFF があります: {f}")
        for rel, sha in wanted.items():
            dst = owned(self.out, rel)
            if dst.exists() and rel not in old and not matches(dst, sha):
                raise FileExistsError(dst)
        for rel, sha in wanted.items():
            src, dst = owned(self.cache, rel), owned(self.out, rel)
            if matches(dst, sha):
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_name(f".{dst.name}-{uuid4().hex}.tmp")
            try:
                shutil.copy2(src, tmp)
                if digest(tmp) != sha:
                    raise ValueError(f"成果のコピーが一致しません: {rel}")
                tmp.replace(dst)
            finally:
                tmp.unlink(missing_ok=True)
        for rel in old.keys() - wanted.keys():
            path = owned(self.out, rel)
            if path.exists():
                archived = owned(self.out, ".retired/" + uuid4().hex + "/" + rel)
                archived.parent.mkdir(parents=True, exist_ok=True)
                path.rename(archived)
        self.data.update(published=wanted, actions=self.actions)
