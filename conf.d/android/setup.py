"""Bootstrap Android SDK command-line tools, platform-tools, emulator, and licenses."""

import argparse
import hashlib
import io
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "setup"))
from downloads import download
from runtime import HOME, regular_parents

REPOSITORY_BASE = "https://dl.google.com/android/repository"
REPOSITORY_INDEX = f"{REPOSITORY_BASE}/repository2-3.xml"


def sdk_root(system: str | None = None, env: dict[str, str] | None = None) -> Path:
    variables = os.environ if env is None else env
    configured = variables.get("ANDROID_HOME") or variables.get("ANDROID_SDK_ROOT")
    if configured:
        return Path(configured).expanduser()
    target = platform.system() if system is None else system
    if target == "Darwin":
        return HOME / "Library/Android/sdk"
    return HOME / "Android/Sdk"


def host_platform(
    system: str | None = None, machine: str | None = None
) -> tuple[str, str]:
    target_os = platform.system() if system is None else system
    target_arch = (platform.machine() if machine is None else machine).lower()
    if target_os == "Darwin":
        host_os = "macosx"
    elif target_os == "Linux":
        host_os = "linux"
    else:
        raise RuntimeError(f"Unsupported OS for Android SDK: {target_os}")

    if target_arch in {"arm64", "aarch64"}:
        host_arch = "aarch64"
    elif target_arch in {"x86_64", "amd64"}:
        host_arch = "x64"
    else:
        raise RuntimeError(f"Unsupported architecture for Android SDK: {target_arch}")
    return host_os, host_arch


def required_packages(
    system: str | None = None, machine: str | None = None
) -> list[tuple[str, Path]]:
    host_os, host_arch = host_platform(system, machine)
    if host_os == "linux" and host_arch == "aarch64":
        # Google does not publish Linux arm64 platform-tools or emulator archives.
        return []
    return [
        ("platform-tools", Path("platform-tools/adb")),
        ("emulator", Path("emulator/emulator")),
    ]


def cmdline_tools_archive(
    xml_data: bytes,
    *,
    system: str | None = None,
    machine: str | None = None,
) -> tuple[str, str]:
    host_os, host_arch = host_platform(system, machine)
    tree = ET.fromstring(xml_data)
    fallback: tuple[str, str] | None = None
    for package in tree.findall("remotePackage"):
        if package.attrib.get("path") != "cmdline-tools;latest":
            continue
        for archive in package.findall(".//archive"):
            archive_os = archive.findtext("host-os")
            archive_arch = archive.findtext("host-arch")
            if archive_os != host_os:
                continue
            if archive_arch not in {None, host_arch}:
                continue
            complete = archive.find("complete")
            if complete is None:
                continue
            url = (complete.findtext("url") or "").strip()
            checksum_el = complete.find("checksum")
            checksum = (
                (checksum_el.text or "").strip() if checksum_el is not None else ""
            )
            checksum_type = (
                checksum_el.attrib.get("type", "sha1")
                if checksum_el is not None
                else "sha1"
            )
            if (
                not url
                or checksum_type != "sha1"
                or not re.fullmatch(r"[a-fA-F0-9]{40}", checksum)
            ):
                continue
            if not url.startswith("https://"):
                if "://" in url or url.startswith("/"):
                    continue
                url = f"{REPOSITORY_BASE}/{url}"
            candidate = (url, checksum.lower())
            if archive_arch == host_arch:
                return candidate
            if fallback is None:
                fallback = candidate
    if fallback is not None:
        return fallback
    raise RuntimeError(
        f"Android cmdline-tools archive not found for {host_os}/{host_arch}"
    )


def extract_cmdline_tools(archive: bytes, destination: Path) -> None:
    staging = destination.parent / f".{destination.name}.tmp.{os.getpid()}"
    if staging.exists() or staging.is_symlink():
        shutil.rmtree(staging)
    staging.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            for member in bundle.infolist():
                mode = member.external_attr >> 16
                if stat.S_ISLNK(mode):
                    raise RuntimeError(
                        f"Refusing symlink inside cmdline-tools archive: {member.filename}"
                    )
                raw = Path(member.filename)
                if (
                    raw.is_absolute()
                    or ".." in raw.parts
                    or not raw.parts
                    or raw.parts[0] != "cmdline-tools"
                ):
                    raise RuntimeError(
                        f"Unexpected path inside cmdline-tools archive: {member.filename}"
                    )
                relative = Path(*raw.parts[1:])
                if not relative.parts:
                    continue
                target = staging / relative
                if member.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with bundle.open(member) as source, target.open("wb") as output:
                    shutil.copyfileobj(source, output)
                file_mode = stat.S_IMODE(mode)
                if file_mode:
                    os.chmod(target, file_mode)
                elif relative.parts[0] == "bin":
                    os.chmod(target, 0o755)
        sdkmanager = staging / "bin/sdkmanager"
        if not sdkmanager.is_file():
            raise RuntimeError(
                "Android cmdline-tools archive is missing bin/sdkmanager"
            )
        if not os.access(sdkmanager, os.X_OK):
            os.chmod(sdkmanager, 0o755)
        staging.rename(destination)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def ensure_cmdline_tools(root: Path, *, fetch=download) -> Path:
    latest = root / "cmdline-tools/latest"
    sdkmanager = latest / "bin/sdkmanager"
    if sdkmanager.is_file():
        return sdkmanager
    if latest.exists() or latest.is_symlink():
        raise RuntimeError(f"Refusing unexpected Android cmdline-tools path: {latest}")
    regular_parents(latest)
    latest.parent.mkdir(parents=True, exist_ok=True)
    url, expected_sha1 = cmdline_tools_archive(fetch(REPOSITORY_INDEX, timeout=30))
    archive = fetch(url, timeout=120)
    if hashlib.sha1(archive).hexdigest() != expected_sha1:
        raise RuntimeError(
            "Android cmdline-tools archive SHA-1 does not match repository metadata"
        )
    extract_cmdline_tools(archive, latest)
    return sdkmanager


def run_sdkmanager(sdkmanager: Path, root: Path, *args: str) -> None:
    env = {
        **os.environ,
        "ANDROID_HOME": str(root),
        "ANDROID_SDK_ROOT": str(root),
    }
    subprocess.run(
        [str(sdkmanager), f"--sdk_root={root}", *args],
        input=b"y\n" * 64,
        env=env,
        check=True,
    )


def ensure_sdk(
    *,
    root: Path | None = None,
    update: bool = False,
    fetch=download,
    runner=run_sdkmanager,
) -> Path:
    target = sdk_root() if root is None else root
    regular_parents(target)
    if target.is_symlink() or (target.exists() and not target.is_dir()):
        raise RuntimeError(f"Refusing unowned Android SDK path: {target}")
    target.mkdir(parents=True, exist_ok=True)
    sdkmanager = ensure_cmdline_tools(target, fetch=fetch)

    missing = [
        package
        for package, marker in required_packages()
        if not (target / marker).is_file()
    ]
    if update:
        runner(sdkmanager, target, "--update")
    if missing:
        runner(sdkmanager, target, "--install", *missing)
    if update or missing or not (target / "licenses").is_dir():
        runner(sdkmanager, target, "--licenses")
    return target


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--update",
        action="store_true",
        help="Update installed Android SDK packages and refresh licenses",
    )
    args = parser.parse_args()
    target = ensure_sdk(update=args.update)
    print(f"Android SDK ready: {target}")


if __name__ == "__main__":
    try:
        main()
    except (
        RuntimeError,
        ValueError,
        OSError,
        ET.ParseError,
        zipfile.BadZipFile,
        subprocess.SubprocessError,
    ) as error:
        sys.exit(str(error))
