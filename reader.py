"""Explicit project registrations shared by the local CLI and the read-only reader."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath


ROOT = Path(os.environ.get("READER_PROJECT_ROOT", Path.home())).expanduser().absolute()
REGISTRY = Path(os.environ.get(
    "READER_PROJECTS_FILE", Path(__file__).resolve().parent / "cache" / "projects.txt"
)).expanduser()
MAX_BYTES = 20 * 1024 * 1024
EXTENSIONS = {".md", ".html", ".htm"}
EXCLUDED = {"agents.md", "claude.md"}


def identifier(relative: str) -> str:
    return hashlib.sha256(relative.encode()).hexdigest()[:24]


def project_url(folder: str) -> str:
    return "/projects/" + identifier(folder)


def document_url(relative: str, doc_id: str | None = None) -> str:
    return project_url(str(PurePosixPath(relative).parent)) + "/" + (doc_id or identifier(relative))


def display_link(route: str) -> str:
    origin = os.environ.get("READER_BASE_URL", "").rstrip("/")
    if origin and not re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::[0-9]+)?", origin):
        raise ValueError("READER_BASE_URL 只能是 HTTPS 站点地址，不能带路径、认证信息或查询参数")
    return origin + route


def allowed_path(relative: str) -> bool:
    parts = relative.split("/")
    return (
        all(part and not part.startswith(".") and part.casefold() != "opsdata" for part in parts)
        and "\\" not in relative
        and relative.isprintable()
    )


def allowed_document(relative: str) -> bool:
    document = PurePosixPath(relative)
    return (
        allowed_path(relative)
        and document.suffix.lower() in EXTENSIONS
        and document.name.casefold() not in EXCLUDED
    )


@dataclass
class Subscriptions:
    folders: set[str] = field(default_factory=set)
    single: set[str] = field(default_factory=set)
    excluded: set[str] = field(default_factory=set)

    def lines(self) -> set[str]:
        return self.single | {folder + "/" for folder in self.folders} | {
            "-\t" + name for name in self.excluded
        }


def subscriptions(path: Path | None = None) -> Subscriptions:
    rules = Subscriptions()
    try:
        lines = (path or REGISTRY).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        if path is not None:
            raise
        return rules
    for line in lines:
        if line.endswith("/") and allowed_path(line[:-1]):
            rules.folders.add(line[:-1])
        elif line.startswith("-\t") and allowed_document(line[2:]):
            rules.excluded.add(line[2:])
        elif allowed_document(line):
            folder = os.path.dirname(line)
            if folder:
                rules.folders.add(folder)
            else:
                rules.single.add(line)
        else:
            raise ValueError("登记清单含无效路径，已停止读取")
    if any(os.path.dirname(name) not in rules.folders for name in rules.excluded):
        raise ValueError("排除项必须属于已登记目录")
    return rules


def atomic_write(destination: Path, data: str) -> None:
    descriptor, name = tempfile.mkstemp(dir=destination.parent, prefix=".projects-")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(data)
        os.replace(name, destination)
    finally:
        Path(name).unlink(missing_ok=True)


def save_registry(files: set[str], path: Path | None = None) -> None:
    atomic_write(path or REGISTRY, "".join(name + "\n" for name in sorted(files)))


@dataclass
class Document:
    key: str
    ids: list[str]
    blocked_by: str = ""


@dataclass
class Catalog:
    entries: dict[str, Document] = field(default_factory=dict)
    retired: set[str] = field(default_factory=set)

    @classmethod
    def read(cls, path: Path) -> Catalog:
        try:
            data = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return cls()
        if not data:
            return cls()
        try:
            raw = json.loads(data)
            catalog = cls({name: Document(**value) for name, value in raw["entries"].items()},
                          set(raw["retired"]))
            for name, entry in catalog.entries.items():
                if not allowed_document(name) or not all(re.fullmatch("[0-9a-f]{24}", link) for link in entry.ids):
                    raise ValueError("文档索引无效")
            return catalog
        except (KeyError, TypeError, AttributeError) as error:
            raise ValueError("文档索引无效") from error

    def write(self, path: Path) -> None:
        data = {"entries": {name: asdict(entry) for name, entry in self.entries.items()},
                "retired": sorted(self.retired)}
        atomic_write(path, json.dumps(data, ensure_ascii=False, sort_keys=True))

    def visible(self) -> dict[str, list[str]]:
        return {name: entry.ids for name, entry in self.entries.items() if entry.ids and not entry.blocked_by}

    def refresh(self, found: dict[str, str], excluded: set[str]) -> Catalog:
        previous = {entry.key: entry for entry in self.entries.values()}
        if len(set(found.values())) != len(found):
            raise ValueError("同目录文件标识冲突，无法安全匹配")
        reserved = self.retired.union(link for entry in previous.values() for link in entry.ids)
        updated = Catalog()
        for name, key in sorted(found.items()):
            prior = previous.get(key)
            blocked = name if name in excluded else ""
            if prior and prior.blocked_by in excluded:
                blocked = prior.blocked_by
            ids = []
            if not blocked:
                ids = list(prior.ids) if prior else []
                path_id = identifier(name)
                if not ids or path_id not in reserved:
                    while path_id in reserved:
                        path_id = identifier(path_id + "\0next")
                    ids.append(path_id)
                reserved.update(ids)
            updated.entries[name] = Document(key, ids, blocked)
        updated.retired = reserved.difference(link for entry in updated.entries.values() for link in entry.ids)
        return updated

    def restore(self, old_route: str, current_route: str) -> None:
        for name, ids in self.visible().items():
            if current_route not in {document_url(name, link) for link in ids}:
                continue
            old_id = old_route.rsplit("/", 1)[-1]
            if not re.fullmatch("[a-f0-9]{24}", old_id) or document_url(name, old_id) != old_route:
                raise ValueError("只能恢复同一项目内的旧链接")
            if old_id in ids:
                return
            if old_id in self.retired or any(old_id in links for links in self.visible().values()):
                raise ValueError("不能复用已撤销或被占用的链接")
            ids.append(old_id)
            return
        raise ValueError("当前文档未找到")


def read_document(relative: str) -> str:
    if not allowed_document(relative):
        raise ValueError("无效文档")
    parts = relative.split("/")
    directory = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        descriptor = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
            raise ValueError("文档不可用")
        content = stream.read(MAX_BYTES + 1)
        if len(content) > MAX_BYTES:
            raise ValueError("文档过大")
        return content.decode("utf-8-sig")


def target_path(raw: str, registering: bool) -> str:
    if not raw.strip():
        raise ValueError("路径不能为空")
    target = Path(os.path.abspath(os.path.expanduser(raw)))
    if not target.is_relative_to(ROOT) or target in (ROOT, Path.home()):
        raise ValueError("请指定项目根范围内的具体文件或子目录")
    relative = target.relative_to(ROOT).as_posix()
    if not allowed_path(relative) or (registering and target.resolve() != target):
        raise ValueError("不允许隐藏路径、受保护目录或符号链接")
    return relative


def local_files(root: Path, rules: Subscriptions) -> dict[str, str]:
    found = {}

    def add(item: Path) -> None:
        name = item.relative_to(root).as_posix()
        if not allowed_document(name):
            return
        try:
            info = item.lstat()
        except FileNotFoundError:
            return
        if stat.S_ISREG(info.st_mode) and info.st_size <= MAX_BYTES:
            identity = f"{info.st_dev}:{info.st_ino}:{getattr(info, 'st_birthtime', '')}"
            if info.st_nlink > 1:
                identity += ":" + item.name
            found[name] = identifier(f"{os.path.dirname(name)}\0{identity}")

    for folder in rules.folders:
        directory = root / folder
        if directory.resolve() != directory or not directory.is_dir():
            continue
        for item in directory.iterdir():
            add(item)
    for name in rules.single:
        add(root / name)
    return found


def remote_files(binary: str, source: str, rules: Subscriptions) -> dict[str, str]:
    found = {name: identifier(name) for name in rules.single}
    for folder in sorted(rules.folders):
        remote = source + ("" if source.endswith((":", "/")) else "/") + folder
        result = subprocess.run([binary, "lsjson", remote, "--files-only", "--no-modtime",
                                 "--no-mimetype"], stdout=subprocess.PIPE, encoding="utf-8", check=True)
        for item in json.loads(result.stdout):
            filename = item["Path"]
            name = folder + "/" + filename
            if ("/" in filename or not allowed_document(name) or item.get("IsDir")
                    or not 0 <= item["Size"] <= MAX_BYTES):
                continue
            if not item.get("ID"):
                raise ValueError("同步源未提供稳定的文件 ID")
            found[name] = identifier(folder + "\0" + item["ID"])
    return found


def local_index() -> Path:
    key = identifier(f"{ROOT}\0{REGISTRY.absolute()}")
    return Path.home() / ".cache" / "md-reader" / (key + ".json")


@contextmanager
def locked_index(dry_run: bool = False):
    index = local_index()
    if dry_run:
        yield index
        return
    index.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with index.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield index


def documents() -> dict[str, list[str]]:
    marker = REGISTRY.parent / ".reader-cache"
    if ROOT == REGISTRY.parent / "files" and marker.is_file():
        manifest = REGISTRY.resolve(strict=True)
        names = load_registry(manifest)
        index = manifest.parent / ".reader-cache"
        if not index.stat().st_size:
            return {name: [identifier(name)] for name in names}
        visible = Catalog.read(index).visible()
        if names != visible.keys():
            raise ValueError("镜像索引与清单不一致")
        return visible
    if not REGISTRY.exists() and not local_index().exists():
        return {}
    with locked_index() as index:
        rules = subscriptions()
        previous = Catalog.read(index)
        catalog = previous.refresh(local_files(ROOT, rules), rules.excluded)
        if catalog != previous:
            catalog.write(index)
        return catalog.visible()


def load_registry(path: Path | None = None) -> set[str]:
    if path is None:
        return set(documents())
    lines = path.read_text(encoding="utf-8").splitlines()
    if not all(allowed_document(line) for line in lines):
        raise ValueError("镜像清单含无效路径")
    return set(lines)


def update(action: str, relative: str, dry_run: bool) -> None:
    rules = subscriptions()
    original = rules.lines()
    directory = relative in rules.folders or (ROOT / relative).is_dir()
    folder = relative if directory else os.path.dirname(relative)
    if not directory and not allowed_document(relative):
        raise ValueError("请指定有效文档或目录")
    if action == "register":
        display_link("/")
    with locked_index(dry_run) as index:
        previous = Catalog.read(index)
        found = local_files(ROOT, rules)
        before = previous.refresh(found, rules.excluded)
        if action == "register":
            if folder:
                rules.folders.add(folder)
            else:
                rules.single.add(relative)
            found = local_files(ROOT, rules)
            if not directory:
                if relative not in found:
                    raise ValueError("文件不存在、不是普通文件或超过 20 MiB")
                rules.excluded.discard(relative)
                if relative in before.entries:
                    rules.excluded.discard(before.entries[relative].blocked_by)
        elif directory and folder in rules.folders:
            rules.folders.remove(folder)
            rules.excluded = {name for name in rules.excluded if os.path.dirname(name) != folder}
            found = {name: key for name, key in found.items() if os.path.dirname(name) != folder}
        elif relative in rules.single:
            rules.single.remove(relative)
            found.pop(relative, None)
        elif folder in rules.folders:
            rules.excluded.add(relative)
        else:
            raise ValueError("该路径尚未登记")
        updated = before.refresh(found, rules.excluded)
        visible = updated.visible()
        changed = set(visible) ^ set(before.visible())
        if action == "register":
            affected = {name for name in visible if os.path.dirname(name) == folder} if folder else {relative}
            route = project_url(folder) if directory else document_url(relative, visible[relative][0])
        else:
            affected = changed
        if not dry_run:
            if original != rules.lines():
                save_registry(rules.lines())
            if updated != previous:
                updated.write(index)
    label = "登记" if action == "register" else "撤销"
    if action == "register" and folder:
        print("将持续发现该目录当层的 Markdown 和 HTML，不含子目录")
    print(f"{'预览，未写入 · ' if dry_run else ''}{label} {len(affected)} 份，变更 {len(changed)} 份")
    for name in sorted(affected):
        print(name)
    if action == "register" and not dry_run:
        print(f"Reader 入口（未验证线上同步）：{display_link(route)}")


def pull(source: str, mirror: Path, restore_link: list[str] | None = None) -> None:
    if not source or source.startswith("-") or not mirror.is_absolute():
        raise ValueError("需要明确的同步源和专用缓存绝对路径")
    mirror.mkdir(mode=0o750, parents=True, exist_ok=True)
    current = mirror / "current"
    binary = os.environ.get("RCLONE_BIN", "rclone")

    def transfer(names: set[str], destination: Path, limit: str) -> None:
        subprocess.run([
            binary, "copy", source, str(destination), "--files-from-raw", "-", "--no-traverse",
            "--max-transfer", limit, "--checkers", "4", "--transfers", "2",
        ], input="".join(name + "\n" for name in sorted(names)), encoding="utf-8", check=True)

    with (mirror / ".pull.lock").open("a") as lock, tempfile.TemporaryDirectory(dir=mirror) as work:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = os.readlink(current) if current.is_symlink() else ""
        if old and (not re.fullmatch(r"reader-[a-f0-9]{24}", old)
                    or not (mirror / old / ".reader-cache").is_file()):
            raise ValueError("拒绝替换其他目录的链接")
        if current.exists() and not old:
            raise ValueError("缓存位置已被占用")
        transfer({"_Reader/projects.txt"}, Path(work), "2M")
        rules = subscriptions(Path(work) / "_Reader" / "projects.txt")
        previous = Catalog.read(mirror / old / ".reader-cache") if old else Catalog()
        if ":" not in source:
            found = local_files(Path(source).resolve(strict=True), rules)
        else:
            found = remote_files(binary, source, rules)
        catalog = previous.refresh(found, rules.excluded)
        if restore_link:
            catalog.restore(*restore_link)
        selected = set(catalog.visible())
        staging = Path(work) / "snapshot"
        staging.mkdir(mode=0o750)
        documents = staging / "files"
        documents.mkdir()
        if selected:
            transfer(selected, documents, "128M")
        for name in selected:
            item = documents / name
            if not item.is_file() or item.is_symlink() or item.stat().st_size > MAX_BYTES:
                raise ValueError("文件缺失或超限，取消本次切换")
            item.chmod(0o640)
        manifest = staging / "projects.txt"
        save_registry(selected, manifest)
        manifest.chmod(0o640)
        index = staging / ".reader-cache"
        catalog.write(index)
        index.chmod(0o640)
        generation = "reader-" + os.urandom(12).hex()
        pointer = mirror / (generation + ".link")
        pointer.symlink_to(generation)
        try:
            os.rename(staging, mirror / generation)
            os.replace(pointer, current)
        finally:
            pointer.unlink(missing_ok=True)
        if old and (mirror / old).is_dir():
            shutil.rmtree(mirror / old)
        print(f"项目文档已就绪 {len(selected)} 份，不可用 0 份")


def main() -> None:
    parser = argparse.ArgumentParser(prog="reader", description="按需登记项目文档，不上传、不改动原件")
    commands = parser.add_subparsers(dest="action", required=True)
    for action, label in (("register", "订阅文件所在目录或指定目录的当层文档"), ("unregister", "排除单份文件或撤销整个目录")):
        command = commands.add_parser(action, help=label)
        command.add_argument("path", help="指定文件或目录；当前目录请明确传入 .")
        command.add_argument("--dry-run", action="store_true", help="只预览范围，不写入清单")
    commands.add_parser("list", help="列出已登记文件及阅读路径")
    sync = commands.add_parser("pull", help="接收端按远端登记清单拉取文档，独立于知识库")
    sync.add_argument("source", help="rclone 源根目录，清单固定为其下的 _Reader/projects.txt")
    sync.add_argument("mirror", type=Path, help="接收端专用缓存目录的绝对路径")
    sync.add_argument("--restore-link", nargs=2, metavar=("OLD", "CURRENT"), help="迁移已核实的同项目历史书签")
    args = parser.parse_args()
    try:
        if args.action == "pull":
            pull(args.source, args.mirror, args.restore_link)
            return
        if args.action == "list":
            files = documents()
            print(f"已登记 {len(files)} 份")
            for name in sorted(files):
                print(f"{name}\t{display_link(document_url(name, files[name][0]))}")
            return
        relative = target_path(args.path, args.action == "register")
        if args.dry_run:
            update(args.action, relative, True)
            return
        REGISTRY.parent.mkdir(parents=True, exist_ok=True)
        with REGISTRY.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            update(args.action, relative, False)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
