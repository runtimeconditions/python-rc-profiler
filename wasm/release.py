#!/usr/bin/env python3
"""Package the WebAssembly bundle for a release, and attach it to the release.

    python wasm/release.py package --bundle DIR --version VERSION --out DIR
    python wasm/release.py attach --out DIR --repository OWNER/NAME --tag TAG --commit SHA

package writes runtimeconditions-profiler-<version>-wasm.tgz, a flat archive of
the bundle and wasm/README.md, and WASM-SHA256SUMS. attach adds both to the
published GitHub Release of the tag, after scripts/release_artifacts.py has
published the wheel and source distribution.

The archive is a .tgz and has its own checksum file so the release's
SHA256SUMS keeps covering exactly the two Python distributions, and
release_artifacts.py's checks of those stay as they are. attach follows the
same rule as publishing them: it verifies the tag still points at the tested
commit, and a retry may add a missing asset or confirm an existing one, but
never replaces bytes.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tarfile
import tempfile
from pathlib import Path
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "scripts"))
from release_artifacts import checked_gh, sha256, verify_remote_tag  # noqa: E402

CHECKSUMS = "WASM-SHA256SUMS"
FILE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def archive_name(version: str) -> str:
    return f"runtimeconditions-profiler-{version}-wasm.tgz"


def package(bundle: Path, version: str, out: Path) -> list[Path]:
    info = json.loads((bundle / "bundle.json").read_text(encoding="utf-8"))
    if info["profiler"] != version:
        raise ValueError(f"the bundle holds profiler {info['profiler']}, not {version}")
    files = sorted(path for path in bundle.iterdir())
    for path in files:
        if not path.is_file() or path.is_symlink() or not FILE_NAME.fullmatch(path.name):
            raise ValueError(f"the bundle may only hold plain files, not {path.name}")
    if any(path.name == "README.md" for path in files):
        raise ValueError("the bundle already has a README.md")
    out.mkdir(parents=True, exist_ok=True)
    archive = out / archive_name(version)
    with tarfile.open(archive, "w:gz", format=tarfile.PAX_FORMAT) as tar:
        for path in [*files, HERE / "README.md"]:
            member = tar.gettarinfo(str(path), arcname=path.name)
            member.uid = member.gid = 0
            member.uname = member.gname = ""
            member.mode = 0o644
            with path.open("rb") as stream:
                tar.addfile(member, stream)
    checksums = out / CHECKSUMS
    checksums.write_text(f"{sha256(archive)}  {archive.name}\n", encoding="ascii")
    return [archive, checksums]


def verified_assets(out: Path) -> list[Path]:
    lines = (out / CHECKSUMS).read_text(encoding="ascii").splitlines()
    entries = [re.fullmatch(r"([0-9a-f]{64})  (runtimeconditions-profiler-[^/\\]+-wasm\.tgz)", line) for line in lines]
    if len(entries) != 1 or entries[0] is None:
        raise ValueError(f"{CHECKSUMS} must list exactly one WebAssembly archive")
    archive = out / entries[0][2]
    if sha256(archive) != entries[0][1]:
        raise ValueError(f"checksum mismatch: {archive.name}")
    return [archive, out / CHECKSUMS]


def attach(out: Path, repository: str, tag: str, commit: str) -> list[str]:
    assets = verified_assets(out)
    if assets[0].name != archive_name(tag.removeprefix("v")):
        raise ValueError(f"{assets[0].name} is not the archive of {tag}")
    verify_remote_tag(repository, tag, commit)
    release = json.loads(checked_gh("api", f"repos/{repository}/releases/tags/{quote(tag, safe='')}"))
    if release["draft"]:
        raise ValueError("the release is still a draft; publish the Python distributions first")
    existing = {asset["name"] for asset in release["assets"]}
    with tempfile.TemporaryDirectory(prefix="rc-wasm-assets-") as temporary:
        for path in assets:
            if path.name not in existing:
                continue
            checked_gh("release", "download", tag, "--repo", repository, "--pattern", path.name, "--dir", temporary)
            if sha256(Path(temporary) / path.name) != sha256(path):
                raise ValueError(f"release already has different bytes for {path.name}; assets are never overwritten")
    missing = [path for path in assets if path.name not in existing]
    if missing:
        checked_gh("release", "upload", tag, *[str(path.resolve()) for path in missing], "--repo", repository)
    return [path.name for path in missing]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    package_parser = commands.add_parser("package")
    package_parser.add_argument("--bundle", type=Path, required=True)
    package_parser.add_argument("--version", required=True)
    package_parser.add_argument("--out", type=Path, required=True)
    attach_parser = commands.add_parser("attach")
    attach_parser.add_argument("--out", type=Path, required=True)
    attach_parser.add_argument("--repository", required=True)
    attach_parser.add_argument("--tag", required=True)
    attach_parser.add_argument("--commit", required=True)
    args = parser.parse_args()
    try:
        if args.command == "package":
            for path in package(args.bundle, args.version, args.out):
                print(path)
        else:
            added = attach(args.out, args.repository, args.tag, args.commit)
            print(f"attached {', '.join(added)}" if added else "the release already has the verified WebAssembly assets")
    except (ValueError, KeyError, OSError, RuntimeError) as exc:
        parser.exit(1, f"wasm release failed: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
