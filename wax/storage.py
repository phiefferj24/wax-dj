import os
from pathlib import Path
from tempfile import TemporaryDirectory


def cache_root() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache").expanduser() / "wax"


def atomic_write(path: Path, data: bytes) -> None:
    with TemporaryDirectory(prefix=".wax-write-", dir=path.parent) as temp:
        staged = Path(temp) / path.name
        with staged.open("wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        if path.is_file():
            staged.chmod(path.stat().st_mode & 0o777)
        staged.replace(path)
