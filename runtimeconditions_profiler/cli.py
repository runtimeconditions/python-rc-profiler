from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from importlib import metadata
from pathlib import Path

from .errors import RuntimeConditionsError
from .profile.writer import ProfileYamlWriter
from .project.environment import select_environment
from .project.installed import InstalledBindingDiscovery
from .project.verify import InstalledBindingVerifier, VerifiedBindingSet
from .profile.generated import GeneratedBindingExtractor
from .profile.semantic import CORE_VERSION, GeneratedProfileValidator

NAME = "runtimeconditions-python-profiler"


class RuntimeConditionsArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        usage = USAGE.replace(NAME, get_command_prefix())
        self.exit(
            2,
            f"usage: {usage}\n"
            f"runtimeconditions: error: {message}\n",
        )

USAGE = (
    f"{NAME} verify-bindings --project DIR [--python PATH] [--json]\n"
    f"       {NAME} generate --project DIR --name NAME "
    "--workload-uri URI [--workload-version VERSION] [--out FILE] [--python PATH] [--json]\n"
    f"       {NAME} --version [--json]"
)

PYTHON_HELP = (
    "path to the Python interpreter of the workload's environment. Defaults to the active "
    "virtual environment ($VIRTUAL_ENV), then .venv or venv in the project, then this "
    "profiler's own interpreter. The chosen interpreter is run once to read its module "
    "search path."
)


def get_command_prefix() -> str:
    return os.environ.get("RC_COMMAND_PREFIX", NAME)

def version() -> str:
    try:
        return metadata.version("runtimeconditions-profiler")
    except metadata.PackageNotFoundError:
        return "0.0.0+unknown"


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["--version"]:
        # The rc command asks for this to see which core profile schema the add-on emits.
        if "--json" in argv[1:]:
            print(json.dumps({"name": NAME, "version": version(), "coreSchemas": [CORE_VERSION]}, separators=(",", ":")))
        else:
            print(version())
        return 0

    usage = USAGE.replace(NAME, get_command_prefix())
    parser = RuntimeConditionsArgumentParser(prog=get_command_prefix(), usage=usage)
    subparsers = parser.add_subparsers(dest="command", required=True)

    profile_generate = subparsers.add_parser(
        "generate",
        usage=(
            f"{get_command_prefix()} generate --project DIR --name NAME "
            "--workload-uri URI [--workload-version VERSION] [--out FILE] [--python PATH] [--json]"
        ),
    )
    profile_generate.add_argument("--project", default=".")
    profile_generate.add_argument("--name", required=True)
    profile_generate.add_argument("--workload-uri", required=True)
    profile_generate.add_argument("--workload-version")
    profile_generate.add_argument("--out")
    profile_generate.add_argument("--python", help=PYTHON_HELP)
    profile_generate.add_argument("--json", action="store_true")

    profile_verify = subparsers.add_parser(
        "verify-bindings",
        help="verify installed generated bindings without importing application or binding code",
        usage=f"{get_command_prefix()} verify-bindings --project DIR [--python PATH] [--json]",
    )
    profile_verify.add_argument("--project", default=".")
    profile_verify.add_argument("--python", help=PYTHON_HELP)
    profile_verify.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    command = args.command

    try:
        if command == "generate":
            return run_profile_generate(args)
        if command == "verify-bindings":
            return run_profile_verify_bindings(args)
    except RuntimeConditionsError as exc:
        if getattr(args, "json", False):
            error = {
                "stage": exc.stage,
                "message": exc.args[0],
            }
            if exc.location:
                error["location"] = exc.location
            print(json.dumps({"error": error}, separators=(",", ":")), file=sys.stderr)
        else:
            print(f"runtimeconditions: {exc}", file=sys.stderr)
        return 1
    return 0


def run_profile_generate(args: argparse.Namespace) -> int:
    verified = verified_installed_bindings(Path(args.project), args.python)
    extracted = GeneratedBindingExtractor(verified).extract(Path(args.project))
    profile = GeneratedProfileValidator(verified).build(
        extracted, args.name, args.workload_uri, args.workload_version,
    )
    yaml_text = ProfileYamlWriter.write(profile)
    if args.out:
        destination = Path(args.out)
        temporary: Path | None = None
        try:
            descriptor, name = tempfile.mkstemp(prefix=f".{destination.name}.", dir=destination.parent)
            temporary = Path(name)
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(yaml_text)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, destination)
        except OSError as exc:
            raise RuntimeConditionsError(f"cannot write profile {destination}: {exc}") from exc
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    else:
        print(yaml_text, end="")
    return 0


def verified_installed_bindings(project: Path, python: str | None = None) -> VerifiedBindingSet:
    environment = select_environment(project.absolute().resolve(), python)
    discovery = InstalledBindingDiscovery().discover(project, environment)
    return InstalledBindingVerifier().verify(discovery)


def run_profile_verify_bindings(args: argparse.Namespace) -> int:
    verified = verified_installed_bindings(Path(args.project), args.python)
    direct = {item.installed.distribution for item in verified.imported_packages}
    packages = [
        {
            "distribution": item.installed.distribution,
            "direct": item.installed.distribution in direct,
            "version": item.installed.version,
            "importPackage": item.installed.import_package,
            "extensionId": item.model["rootExtension"]["id"],
            "extensionVersion": item.model["rootExtension"]["version"],
            "modelSha256": item.model["metadata"]["semanticSha256"],
        }
        for item in verified.packages
    ]
    environment = verified.environment
    python = {"executable": environment.executable, "version": ".".join(map(str, environment.version))}
    if args.json:
        print(json.dumps({"packages": packages, "python": python}, sort_keys=True))
    else:
        print(f"read packages from {python['executable']} (Python {python['version']})")
        for item in packages:
            marker = "" if item["direct"] else " (dependency)"
            print(f"verified {item['distribution']}=={item['version']} ({item['importPackage']}){marker}")
    return 0


