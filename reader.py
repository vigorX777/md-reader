"""Explicit project registrations shared by the local CLI and the read-only reader."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import os
import re
import shutil
import stat
import subprocess
import tempfile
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


def document_url(relative: str) -> str:
    return project_url(str(PurePosixPath(relative).parent)) + "/" + identifier(relative)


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


def load_registry(path: Path | None = None) -> set[str]:
    try:
        lines = (path or REGISTRY).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        if path is not None:
            raise
        return set()
    if not all(allowed_document(line) for line in lines):
        raise ValueError("登记清单含无效路径，已停止读取")
    return set(lines)


def save_registry(files: set[str], path: Path | None = None) -> None:
    destination = path or REGISTRY
    data = "".join(relative + "\n" for relative in sorted(files))
    descriptor, name = tempfile.mkstemp(dir=destination.parent, prefix=".projects-")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(data)
        os.replace(name, destination)
    finally:
        Path(name).unlink(missing_ok=True)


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


def select_files(relative: str) -> set[str]:
    target = ROOT / relative
    candidates = target.iterdir() if target.is_dir() else [target]
    selected = set()
    for item in candidates:
        name = item.relative_to(ROOT).as_posix()
        if not allowed_document(name):
            continue
        info = item.lstat()
        if stat.S_ISREG(info.st_mode) and info.st_size <= MAX_BYTES:
            selected.add(name)
    if not selected:
        raise ValueError("未找到可登记的 Markdown 或 HTML 文件（仅当前层，单文件 ≤ 20 MiB）")
    return selected


def update(action: str, relative: str, dry_run: bool) -> None:
    files = load_registry()
    if action == "register":
        affected = select_files(relative)
        updated = files | affected
        link = display_link(document_url(relative) if relative in affected else project_url(relative))
    else:
        affected = {name for name in files if name == relative or str(PurePosixPath(name).parent) == relative}
        if not affected:
            raise ValueError("该路径尚未登记")
        updated = files - affected
    if not dry_run and updated != files:
        save_registry(updated)
    label = "登记" if action == "register" else "撤销"
    print(f"{'预览，未写入 · ' if dry_run else ''}{label} {len(affected)} 份，变更 {len(updated ^ files)} 份")
    for name in sorted(affected):
        print(name)
    if action == "register" and not dry_run:
        print(f"Reader 入口（未验证线上同步）：{link}")


def pull(source: str, mirror: Path) -> None:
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
        selected = load_registry(Path(work) / "_Reader" / "projects.txt")
        staging = Path(work) / "snapshot"
        staging.mkdir(mode=0o750)
        documents = staging / "files"
        documents.mkdir()
        if selected:
            transfer(selected, documents, "128M")
        available = set()
        for name in selected:
            item = documents / name
            if item.is_file():
                if item.stat().st_size > MAX_BYTES:
                    item.unlink()
                    continue
                item.chmod(0o640)
                available.add(name)
        manifest = staging / "projects.txt"
        save_registry(available, manifest)
        manifest.chmod(0o640)
        (staging / ".reader-cache").touch()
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
        print(f"项目文档已就绪 {len(available)} 份，不可用 {len(selected - available)} 份")


def main() -> None:
    parser = argparse.ArgumentParser(prog="reader", description="按需登记项目文档，不上传、不改动原件")
    commands = parser.add_subparsers(dest="action", required=True)
    for action, label in (("register", "登记文件或目录当层文档"), ("unregister", "撤销文件或目录当层的登记")):
        command = commands.add_parser(action, help=label)
        command.add_argument("path", help="指定文件或目录；当前目录请明确传入 .")
        command.add_argument("--dry-run", action="store_true", help="只预览范围，不写入清单")
    commands.add_parser("list", help="列出已登记文件及阅读路径")
    sync = commands.add_parser("pull", help="接收端按远端登记清单拉取文档，独立于知识库")
    sync.add_argument("source", help="rclone 源根目录，清单固定为其下的 _Reader/projects.txt")
    sync.add_argument("mirror", type=Path, help="接收端专用缓存目录的绝对路径")
    args = parser.parse_args()
    try:
        if args.action == "pull":
            pull(args.source, args.mirror)
            return
        if args.action == "list":
            files = load_registry()
            print(f"已登记 {len(files)} 份")
            for name in sorted(files):
                print(f"{name}\t{display_link(document_url(name))}")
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
