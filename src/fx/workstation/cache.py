"""Copy verified workstation cache files and maintain the worker cache alias."""
from __future__ import annotations

import hashlib
from contextlib import contextmanager
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile


DIGEST = re.compile(r"[a-f0-9]{64}")


def exists(path: Path) -> bool:
    return os.path.lexists(path)


def is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def select_directory(root: Path, text: str) -> Path:
    path = Path(text)
    if not path.is_absolute() or (os.name == "nt" and len(path.drive) != 2):
        raise ValueError("請指定本機磁碟上的絕對資料目錄")
    if os.path.normcase(os.path.abspath(path)) == os.path.normcase(str(root / "cache")):
        return root / "cache"
    if os.name == "nt":
        path = Path(os.path.abspath(path))
        for component in (path, *path.parents):
            if exists(component) and is_link(component.lstat()):
                raise ValueError("外部快取路徑不能經過連結或重新解析點")
    path = path.resolve()
    if path == root or path.is_relative_to(root) or root.is_relative_to(path) or path == Path(path.anchor):
        raise ValueError("請指定工作站安裝目錄以外的專用資料目錄")
    if exists(path) and not path.is_dir():
        raise ValueError("指定的資料目錄已被檔案佔用")
    return path


def validate_alias(root: Path, settings: dict) -> Path:
    alias = root / "cache"
    destination = Path(settings.get("data_dir", str(alias)))
    if destination == alias:
        if exists(alias) and (is_link(alias.lstat()) or not alias.is_dir()):
            raise OSError("預設資料目錄無法使用")
    elif not alias.is_dir() or alias.resolve() != destination:
        raise OSError("工作站快取連結與設定的資料目錄不符")
    return alias


def make_junction(link: Path, target: Path) -> None:
    if os.name != "nt":
        link.symlink_to(target, target_is_directory=True)
        return
    env = dict(os.environ, FX_WORKSTATION_LINK=str(link), FX_WORKSTATION_TARGET=str(target))
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
         "$ErrorActionPreference='Stop'; New-Item -ItemType Junction "
         "-Path $env:FX_WORKSTATION_LINK -Target $env:FX_WORKSTATION_TARGET | Out-Null"],
        env=env, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW, timeout=20,
    )
    if result.returncode or not link.is_dir() or link.resolve() != target:
        raise OSError("無法建立工作站快取目錄連結")


def remove_junction(link: Path) -> None:
    if not is_link(link.lstat()):
        raise OSError("工作站快取連結已變更")
    if os.name == "nt":
        link.rmdir()
    else:
        link.unlink()


def file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _validate_external_cache(directory: Path) -> None:
    if not exists(directory):
        return
    if is_link(directory.lstat()):
        raise ValueError("外部快取目錄不能使用連結或重新解析點")
    for item in directory.iterdir():
        info = item.lstat()
        if (is_link(info) or not stat.S_ISREG(info.st_mode) or item.suffix != ".parquet"
                or not DIGEST.fullmatch(item.stem) or file_digest(item) != item.stem):
            raise ValueError("請選擇專用的空資料夾，或僅包含正確工作站快取檔案的資料夾")


_GRANT_CACHE_ACCESS = r"""
$sidType = [Security.Principal.SecurityIdentifier]
$owner = (Get-Acl -LiteralPath $env:FX_CACHE_ROOT).GetOwner($sidType)
if ($owner.Value -notmatch '^S-1-5-21-(\d+-){3}\d+$') { throw 'Worker owner is not a local user' }
$user = Get-LocalUser -SID $owner
if (!$user.Enabled) { throw 'Worker owner is unavailable' }
if ($owner -eq [Security.Principal.WindowsIdentity]::GetCurrent().User) { return }
$directory = $env:FX_CACHE_TARGET
$acl = Get-Acl -LiteralPath $directory
$section = [Security.AccessControl.AccessControlSections]::Access
$previous = $acl.GetSecurityDescriptorSddlForm($section)
$allow = [Security.AccessControl.AccessControlType]::Allow
$folderInheritance = [Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit'
$modify = [Security.AccessControl.FileSystemRights]::Modify
function Assert-Compatible($descriptor) {
    if ($descriptor.GetAccessRules($true, $true, $sidType) | Where-Object { $_.AccessControlType -ne $allow }) {
        throw 'Cache ACL contains a deny rule'
    }
}
Assert-Compatible $acl
$children = @(Get-ChildItem -LiteralPath $directory -Force)
foreach ($child in $children) {
    $childAcl = Get-Acl -LiteralPath $child.FullName
    if ($childAcl.AreAccessRulesProtected) { throw 'A cache file disallows inherited permissions' }
    Assert-Compatible $childAcl
}
$request = [Security.AccessControl.FileSystemAccessRule]::new($owner, $modify, $folderInheritance,
    [Security.AccessControl.PropagationFlags]::None, $allow)
try {
    $acl.AddAccessRule($request)
    Set-Acl -LiteralPath $directory -AclObject $acl
    function Assert-WorkerAccess($path, $inheritance) {
        $rules = (Get-Acl -LiteralPath $path).GetAccessRules($true, $true, $sidType)
        if (!($rules | Where-Object { $_.IdentityReference -eq $owner -and $_.AccessControlType -eq $allow -and
                ($_.FileSystemRights -band $modify) -eq $modify -and
                ($_.InheritanceFlags -band $inheritance) -eq $inheritance -and
                ($_.PropagationFlags -band [Security.AccessControl.PropagationFlags]::InheritOnly) -eq 0 })) {
            throw 'Worker permissions could not be verified'
        }
    }
    Assert-WorkerAccess $directory $folderInheritance
    foreach ($child in $children) { Assert-WorkerAccess $child.FullName 0 }
} catch {
    $acl.SetSecurityDescriptorSddlForm($previous, $section)
    Set-Acl -LiteralPath $directory -AclObject $acl
    throw
}
$previous
"""


def _cache_acl(script: str, root: Path, destination: Path, **context: str) -> str:
    env = dict(os.environ, FX_CACHE_ROOT=str(root), FX_CACHE_TARGET=str(destination), **context)
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", "$ErrorActionPreference='Stop';\n" + script],
            env=env, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW, timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise OSError("無法確認工作站帳號的快取目錄權限") from exc
    if result.returncode:
        raise OSError("無法確認工作站帳號的快取目錄權限，請選擇可管理權限的專用資料夾")
    return result.stdout.decode("ascii").strip()


@contextmanager
def prepare_external_cache(root: Path, source: Path, destination: Path):
    if os.name == "nt":
        _validate_external_cache(destination)
        if source.is_dir():
            _validate_external_cache(source.resolve())
    with copy_cache(source, destination):
        previous = _cache_acl(_GRANT_CACHE_ACCESS, root, destination) if os.name == "nt" else ""
        try:
            yield
        except Exception:
            if previous:
                _cache_acl(r"""
$directory = $env:FX_CACHE_TARGET
$acl = Get-Acl -LiteralPath $directory
$acl.SetSecurityDescriptorSddlForm($env:FX_CACHE_DACL, [Security.AccessControl.AccessControlSections]::Access)
Set-Acl -LiteralPath $directory -AclObject $acl
""", root, destination, FX_CACHE_DACL=previous)
            raise


def _copy_tree(source: Path, destination: Path, copied: list[Path]) -> None:
    for entry in sorted(source.iterdir()):
        info = entry.lstat()
        target = destination / entry.name
        if is_link(info):
            raise ValueError(f"快取內有無法搬移的連結：{entry.name}")
        if stat.S_ISDIR(info.st_mode):
            if exists(target) and (is_link(target.lstat()) or not target.is_dir()):
                raise ValueError(f"目的地已有同名項目：{entry.name}")
            target.mkdir(exist_ok=True)
            _copy_tree(entry, target, copied)
            continue
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"快取內有無法搬移的項目：{entry.name}")
        expected = file_digest(entry)
        if entry.suffix == ".parquet" and DIGEST.fullmatch(entry.stem) and expected != entry.stem:
            raise ValueError(f"來源快取的校驗碼不符：{entry.name}")
        if exists(target):
            if is_link(target.lstat()) or not target.is_file() or file_digest(target) != expected:
                raise ValueError(f"目的地已有內容不同的同名檔案：{entry.name}")
            continue
        with entry.open("rb") as stream, target.open("xb") as output:
            copied.append(target)
            shutil.copyfileobj(stream, output)
            output.flush()
            os.fsync(output.fileno())
        if file_digest(target) != expected:
            raise OSError(f"搬移後的快取校驗碼不符：{entry.name}")


@contextmanager
def copy_cache(source: Path, destination: Path):
    destination.mkdir(parents=True, exist_ok=True)
    copied: list[Path] = []
    try:
        with tempfile.TemporaryFile(dir=destination):
            pass
        if source.is_dir():
            _copy_tree(source, destination, copied)
        yield
    except Exception:
        for path in reversed(copied):
            path.unlink(missing_ok=True)
        raise


def publish(source: Path, alias: Path, digest: str) -> None:
    alias.mkdir(parents=True, exist_ok=True)
    target = alias / f"{digest}.parquet"
    fd, name = tempfile.mkstemp(prefix=".transfer-", suffix=".tmp", dir=alias)
    staged = Path(name)
    try:
        with os.fdopen(fd, "wb") as output, source.open("rb") as stream:
            shutil.copyfileobj(stream, output)
            output.flush()
            os.fsync(output.fileno())
        if file_digest(staged) != digest:
            raise ValueError("上傳的行情資料校驗碼不符")
        os.replace(staged, target)
    finally:
        staged.unlink(missing_ok=True)


def usage(directory: Path) -> tuple[int, int]:
    file_count = total_bytes = 0
    for root, subdirs, files in os.walk(directory):
        for name in subdirs.copy():
            path = Path(root, name)
            try:
                if is_link(path.lstat()):
                    subdirs.remove(name)
            except OSError:
                subdirs.remove(name)
        for name in files:
            try:
                info = Path(root, name).lstat()
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode) and not is_link(info):
                file_count += 1
                total_bytes += info.st_size
    return file_count, total_bytes
