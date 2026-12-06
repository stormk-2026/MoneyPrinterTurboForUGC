"""统一源码版和安装版的资源、配置及运行数据目录。"""

import os
import shutil
import sys
import tempfile
from pathlib import Path


SOURCE_ROOT = Path(__file__).resolve().parent.parent
BUNDLED_ROOT = Path(__file__).resolve().parent / "_assets"


def is_source_checkout() -> bool:
    return (SOURCE_ROOT / "pyproject.toml").is_file() and (
        SOURCE_ROOT / "cli.py"
    ).is_file()


def runtime_root() -> Path:
    """源码沿用项目目录；安装版使用用户目录，也允许显式指定 MPT_HOME。"""
    override = os.environ.get("MPT_HOME", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    if is_source_checkout():
        return SOURCE_ROOT
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "MoneyPrinterTurbo"
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
        if not base.is_absolute():
            base = Path.home() / ".local" / "share"
    return base / "MoneyPrinterTurbo"


def config_template() -> Path:
    base = SOURCE_ROOT if is_source_checkout() else BUNDLED_ROOT
    return base / "config.example.toml"


def storage_root() -> Path:
    if os.environ.get("MPT_DESKTOP") == "1":
        override = os.environ.get("MPT_DESKTOP_STORAGE_DIR")
        if override:
            return Path(override)
    return runtime_root() / "storage"


def _copy_missing_resource(source: Path, target: Path) -> None:
    """原子补齐内置资源；并发启动和升级都不覆盖用户已有的文件。"""
    if target.exists():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".resource-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as destination, source.open("rb") as origin:
            shutil.copyfileobj(origin, destination)
        try:
            # Windows rename 拒绝覆盖；POSIX 使用硬链接实现同样的独占发布。
            if os.name == "nt":
                os.rename(temporary, target)
            else:
                os.link(temporary, target)
        except FileExistsError:
            pass
    finally:
        Path(temporary).unlink(missing_ok=True)


def resource_directory(sub_dir: str = "") -> Path:
    root = runtime_root()
    target = root / "resource" / sub_dir
    # Only seed guides and curated presets. Never copy personal uploads
    # when switching MPT_HOME inside a source checkout.
    private = {"ugc_actors", "ugc_hooks"}
    preset_subdirs = {"ugc_actors": "actors", "ugc_hooks": "hooks"}
    if Path(sub_dir).parts and Path(sub_dir).parts[0] in private:
        if target.resolve() != root.resolve() / "resource" / sub_dir:
            raise ValueError("Unsafe resource directory.")
        target.mkdir(parents=True, exist_ok=True)
        if sub_dir in private:
            base = SOURCE_ROOT if is_source_checkout() else BUNDLED_ROOT
            guide = base / "resource" / sub_dir / "README.txt"
            if guide.is_file() and guide.resolve() == guide:
                _copy_missing_resource(guide, target / "README.txt")
            preset_origin = base / "resource" / "ugc_presets" / preset_subdirs[sub_dir]
            if preset_origin.is_dir() and preset_origin.resolve() == preset_origin:
                for source in preset_origin.rglob("*"):
                    rel = source.relative_to(preset_origin)
                    destination = target / rel
                    if (
                        source.is_file()
                        and not any(part.startswith(".") for part in rel.parts)
                        and rel.name != "README.txt"
                        and source.resolve() == source
                        and destination.resolve() == destination
                    ):
                        _copy_missing_resource(source, destination)
        return target
    if is_source_checkout() and root == SOURCE_ROOT:
        return target

    # 字体和音乐仍可由用户扩充。放在运行目录，避免 WebUI 上传或后续升级写入
    # site-packages；只补齐缺失文件，保留用户编辑过的资源。
    origin = (SOURCE_ROOT if is_source_checkout() else BUNDLED_ROOT) / "resource" / sub_dir
    if origin.is_dir():
        for source in origin.rglob("*"):
            if not sub_dir and source.relative_to(origin).parts[0] in private:
                continue
            if source.is_file() and not source.name.startswith("."):
                _copy_missing_resource(source, target / source.relative_to(origin))
    return target
