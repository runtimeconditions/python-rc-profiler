from __future__ import annotations

from runtimeconditions_profiler.extension.identity import parse_identifier

import sys
import json
import base64
import hashlib
from types import SimpleNamespace
from pathlib import Path, PurePosixPath

import pytest
import yaml

from runtimeconditions_profiler import cli
from runtimeconditions_profiler.errors import RuntimeConditionsError
from runtimeconditions_profiler.project import installed
from runtimeconditions_profiler.project import verify
from runtimeconditions_profiler.profile.generated import ExtractedCondition, GeneratedBindingExtractor
from runtimeconditions_profiler.profile.semantic import (
    CORE_ID, CORE_SEMANTIC_SHA256, CORE_VERSION, GeneratedProfileValidator,
)


class DistributionRecord:
    def __init__(self, root: Path, name: str, files: list[PurePosixPath], import_package: str = "example_binding") -> None:
        self.root = root
        self.metadata = {"Name": name, "Requires-Python": ">=3.11"}
        self.version = "1.2.3"
        self.files = files
        self.requires: list[str] = []
        self.import_package = import_package

    def locate_file(self, file: PurePosixPath) -> Path:
        return self.root.joinpath(*file.parts)


def binding_distribution(
    tmp_path: Path, name: str = "example-binding", missing: str | None = None,
    import_package: str = "example_binding",
) -> DistributionRecord:
    root = tmp_path / name
    package = root / import_package
    package.mkdir(parents=True)
    # Importing the binding package during discovery would execute this file.
    (package / "__init__.py").write_text("raise AssertionError('package was imported')\n")
    files = [PurePosixPath(import_package) / "__init__.py"]
    for resource in installed.RESOURCE_NAMES:
        if resource != missing:
            (package / resource).write_bytes(resource.encode())
            files.append(PurePosixPath(import_package) / resource)
    return DistributionRecord(root, name, files, import_package)


def set_distributions(monkeypatch: pytest.MonkeyPatch, *records: DistributionRecord) -> None:
    owners: dict[str, list[str]] = {}
    for record in records:
        owners.setdefault(record.import_package, []).append(record.metadata["Name"])
    monkeypatch.setattr(
        installed.metadata,
        "packages_distributions",
        lambda: owners,
    )
    monkeypatch.setattr(
        installed.metadata,
        "distribution",
        lambda name: next(record for record in records if record.metadata["Name"] == name),
    )


def test_imports_resolve_to_recorded_resources_without_importing_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workload = tmp_path / "workload"
    workload.mkdir()
    (workload / "app.py").write_text(
        "import example_binding as binding\n"
        "from example_binding import service as declare\n"
        "from example_binding.bindings import Region\n"
        "from example_binding import *\n"
        "import json\n"
    )
    record = binding_distribution(tmp_path)
    monkeypatch.syspath_prepend(str(record.root))
    set_distributions(monkeypatch, record)

    result = installed.InstalledBindingDiscovery().discover(workload)

    assert len(result.packages) == 1
    package = result.packages[0]
    assert (package.import_package, package.distribution, package.version) == (
        "example_binding",
        "example-binding",
        "1.2.3",
    )
    assert package.resources == {
        name: name.encode() for name in installed.RESOURCE_NAMES
    }
    assert set(package.resource_paths) == set(installed.RESOURCE_NAMES)
    assert [(item.source_import.module, item.source_import.symbol, item.source_import.alias) for item in result.imports] == [
        ("example_binding", None, "binding"),
        ("example_binding", "service", "declare"),
        ("example_binding.bindings", "Region", "Region"),
        ("example_binding", "*", "*"),
    ]
    assert all(item.package is package for item in result.imports)
    assert "example_binding" not in sys.modules


def test_missing_package_resource_fails_before_profile_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    workload = tmp_path / "workload"
    workload.mkdir()
    (workload / "app.py").write_text("from example_binding import service\n")
    set_distributions(
        monkeypatch,
        binding_distribution(tmp_path, missing="runtimeconditions.binding-model.yaml"),
    )
    output = tmp_path / "profile.yaml"

    status = cli.main(
        [
            "generate", "--project", str(workload), "--name", "sample",
            "--workload-uri", "example/sample", "--workload-version", "1", "--out", str(output),
        ]
    )

    assert status == 1
    assert "missing package data: runtimeconditions.binding-model.yaml" in capsys.readouterr().err
    assert not output.exists()


def test_profile_command_rejects_placeholder_core_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    workload = tmp_path / "workload"
    workload.mkdir()
    (workload / "app.py").write_text("from example_binding import service\n")
    set_distributions(monkeypatch, verified_distribution(tmp_path))
    output = tmp_path / "profile.yaml"

    status = cli.main(
        [
            "generate", "--project", str(workload), "--name", "sample",
            "--workload-uri", "example/sample", "--workload-version", "1", "--out", str(output),
        ]
    )

    assert status == 1
    assert "binding model core profile schema identity or digest mismatch" in capsys.readouterr().err
    assert not output.exists()


def test_profile_command_reports_unresolved_declaration_without_writing_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    workload = tmp_path / "workload"
    workload.mkdir()
    (workload / "app.py").write_text(
        "from example_binding import service\nservice(dynamic_value())\n"
    )
    set_distributions(monkeypatch, verified_distribution(tmp_path))
    output = tmp_path / "profile.yaml"
    status = cli.main([
        "generate", "--project", str(workload), "--name", "sample",
        "--workload-uri", "example/sample", "--workload-version", "1", "--out", str(output),
    ])
    assert status == 1
    diagnostic = capsys.readouterr().err
    assert f"{workload / 'app.py'}:2:1" in diagnostic
    assert "kind:service: unresolved name dynamic_value" in diagnostic
    assert not output.exists()


def test_ambiguous_installed_package_owner_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workload = tmp_path / "workload"
    workload.mkdir()
    (workload / "app.py").write_text("import example_binding\n")
    set_distributions(
        monkeypatch,
        binding_distribution(tmp_path, "first-binding"),
        binding_distribution(tmp_path, "second-binding"),
    )

    with pytest.raises(RuntimeConditionsError, match="ambiguous distribution ownership"):
        installed.InstalledBindingDiscovery().discover(workload)


def test_resources_at_wrong_package_location_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workload = tmp_path / "workload"
    workload.mkdir()
    (workload / "app.py").write_text("import example_binding\n")
    record = binding_distribution(tmp_path)
    package = record.root / "example_binding"
    other = package / "resources"
    other.mkdir()
    for name in installed.RESOURCE_NAMES:
        (package / name).rename(other / name)
    record.files = [
        PurePosixPath("example_binding/__init__.py"),
        *(PurePosixPath("example_binding/resources") / name for name in installed.RESOURCE_NAMES),
    ]
    set_distributions(monkeypatch, record)

    with pytest.raises(RuntimeConditionsError, match="outside the fixed example_binding/ package location"):
        installed.InstalledBindingDiscovery().discover(workload)


def test_workload_package_shadowing_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workload = tmp_path / "workload"
    package = workload / "example_binding"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("\n")
    (workload / "app.py").write_text("import example_binding\n")
    set_distributions(monkeypatch, binding_distribution(tmp_path))

    with pytest.raises(RuntimeConditionsError, match="shadows installed binding package"):
        installed.InstalledBindingDiscovery().discover(workload)


class HashedRecord:
    def __init__(self, path: str, data: bytes) -> None:
        self.path = PurePosixPath(path)
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
        self.hash = SimpleNamespace(mode="sha256", value=digest)

    def __str__(self) -> str:
        return str(self.path)

    @property
    def parts(self) -> tuple[str, ...]:
        return self.path.parts


class NoAliasDumper(yaml.SafeDumper):
    def ignore_aliases(self, data: object) -> bool:
        return True


def yaml_bytes(document: dict[str, object]) -> bytes:
    return yaml.dump(document, Dumper=NoAliasDumper, sort_keys=False).encode()


def replace_resource(record: DistributionRecord, resource: str, document: dict[str, object]) -> None:
    path = f"{record.import_package}/{resource}"
    data = yaml_bytes(document)
    (record.root / path).write_bytes(data)
    record.files = [item for item in record.files if str(item) != path]
    record.files.append(HashedRecord(path, data))


def verified_distribution(
    tmp_path: Path, name: str = "example-binding", import_package: str = "example_binding",
    extension_id: str = "https://example.test/extension:1.0.0", kind: str = "service",
    root_closure_fields: dict[str, object] | None = None,
    model_root_fields: dict[str, object] | None = None,
) -> DistributionRecord:
    record = binding_distribution(tmp_path, name=name, import_package=import_package)
    package = record.root / import_package
    (package / "bindings.py").write_text("raise AssertionError('binding code was imported')\n")
    for source in ("__init__.py", "bindings.py"):
        path = f"{import_package}/{source}"
        record.files = [item for item in record.files if str(item) != path]
        record.files.append(HashedRecord(path, (package / source).read_bytes()))
    extension = {
        "apiVersion": "runtimeconditions.io/v1alpha1",
        "kind": "RuntimeConditionsExtensionDefinition",
        "metadata": {"id": extension_id, "version": "1.0.0"},
        "spec": {"kinds": [{"name": kind}]},
    }
    semantic = verify._semantic_value(
        extension,
        verify._schemas()[verify.SCHEMAS["runtimeconditions.extension.yaml"]],
        verify._schemas()[verify.SCHEMAS["runtimeconditions.extension.yaml"]],
    )
    extension_digest = verify._canonical_sha256(semantic)
    root = {"id": extension["metadata"]["id"], "version": extension["metadata"]["version"], "semanticSha256": extension_digest}
    package_id = {"language": "python", "coordinate": name, "name": import_package, "version": "1.2.3", "minimumPythonVersion": "3.11"}
    model = {
        "apiVersion": "runtimeconditions.io/binding-model/v1alpha1",
        "kind": "RuntimeConditionsBindingModel",
        "metadata": {"normalizer": {"name": "test-normalizer", "version": "1", "sha256": "0" * 64}},
        "coreProfileSchema": {"id": "https://example.test/core", "version": "1", "semanticSha256": "0" * 64},
        "rootExtension": {**root, **(model_root_fields or {})},
        "extensions": [{**root, **(root_closure_fields or {})}],
        "vocabulary": {"ownedDeclarations": [{"coordinate": f"kind:{kind}", "owner": root["id"], "kind": kind, "provenance": {"owner": root["id"], "extensionSha256": extension_digest, "coordinate": f"kind:{kind}"}}]},
    }
    model_digest = verify._canonical_sha256(model)
    model["metadata"]["semanticSha256"] = model_digest
    manifest = {
        "apiVersion": "runtimeconditions.io/bindings/v1alpha2",
        "kind": "RuntimeConditionsBindingManifest",
        "generated": {"nonEditable": True, "emitter": "test-emitter@sha256:" + "0" * 64, "version": "1"},
        "model": {"apiVersion": model["apiVersion"], "semanticSha256": model_digest},
        "extension": dict(root),
        "package": package_id,
        "declarations": [{"modelRef": {"coordinate": f"kind:{kind}"}, "owner": root["id"], "sourceName": kind, "function": kind, "markerInterface": f"{kind.title()}Marker", "markerMethod": f"{kind}_marker", "file": "bindings.py"}],
        "importedMarkerContracts": [],
        "rootBindings": [],
        "types": [],
    }
    release = {
        "apiVersion": "runtimeconditions.io/binding-release/v1alpha1",
        "kind": "RuntimeConditionsBindingRelease",
        "package": {**package_id, "packageKey": name, "publicationMode": "registry", "registryId": "local-test"},
        "model": manifest["model"],
        "rootExtension": root,
        "dependencyLock": {"extensions": [{"id": root["id"], "version": root["version"], "semanticSha256": extension_digest, "sourceSha256": "", "sourceBackend": "package", "sourceLocator": f"installed:{name}"}]},
        "packageDependencies": [],
        "provenance": {"mode": "test-fixture", "fixtureAssembler": {"name": "test", "version": "1", "sha256": "0" * 64}, "profiler": {"name": "python-rc-profiler", "version": "1", "sha256": "0" * 64}},
    }
    documents = {
        "runtimeconditions.bindings.yaml": manifest,
        "runtimeconditions.binding-model.yaml": model,
        "runtimeconditions.extension.yaml": extension,
        "runtimeconditions.binding-release.yaml": release,
    }
    for name, document in documents.items():
        if name == "runtimeconditions.extension.yaml":
            data = yaml_bytes(document)
            release["dependencyLock"]["extensions"][0]["sourceSha256"] = hashlib.sha256(data).hexdigest()
    for name, document in documents.items():
        replace_resource(record, name, document)
    return record


def test_installed_binding_verifies_without_importing_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workload = tmp_path / "workload"
    workload.mkdir()
    (workload / "app.py").write_text("from example_binding import service as declare\n")
    record = verified_distribution(tmp_path)
    set_distributions(monkeypatch, record)
    discovered = installed.InstalledBindingDiscovery().discover(workload)
    result = verify.InstalledBindingVerifier().verify(discovered)
    assert len(result.packages) == 1
    assert result.imported_packages[0].manifest["declarations"][0]["function"] == "service"
    assert "example_binding" not in sys.modules


def verify_example_workload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: DistributionRecord) -> verify.VerifiedBindingSet:
    workload = tmp_path / "workload"
    workload.mkdir()
    (workload / "app.py").write_text("from example_binding import service\n")
    set_distributions(monkeypatch, record)
    return verify.InstalledBindingVerifier().verify(installed.InstalledBindingDiscovery().discover(workload))


def test_root_closure_entry_may_carry_the_description_the_specification_defines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = verified_distribution(tmp_path, root_closure_fields={"description": "An example extension."})
    assert len(verify_example_workload(tmp_path, monkeypatch, record).packages) == 1


def test_closure_only_fields_come_from_the_binding_model_schema() -> None:
    assert verify._closure_entry_only_fields() == {"dependencies", "description"}


def test_root_closure_entry_must_otherwise_equal_the_root_extension(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = verified_distribution(
        tmp_path, root_closure_fields={"description": "An example extension.", "semanticSha256": "1" * 64})
    with pytest.raises(RuntimeConditionsError, match="model root is absent from extension closure"):
        verify_example_workload(tmp_path, monkeypatch, record)


@pytest.mark.parametrize(
    ("closure_fields", "root_fields", "unexpected"),
    [
        ({"notes": "not in the specification"}, {}, "notes"),
        ({}, {"description": "rootExtension has no description in the specification"}, "description"),
    ],
)
def test_fields_outside_the_specification_are_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    closure_fields: dict[str, object], root_fields: dict[str, object], unexpected: str,
) -> None:
    record = verified_distribution(tmp_path, root_closure_fields=closure_fields, model_root_fields=root_fields)
    with pytest.raises(RuntimeConditionsError, match=f"binding-model.yaml.*{unexpected}"):
        verify_example_workload(tmp_path, monkeypatch, record)


def test_modified_generated_binding_source_fails_record_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workload = tmp_path / "workload"
    workload.mkdir()
    (workload / "app.py").write_text("from example_binding import service\n")
    record = verified_distribution(tmp_path)
    set_distributions(monkeypatch, record)
    (record.root / "example_binding/bindings.py").write_text("altered after installation\n")
    discovered = installed.InstalledBindingDiscovery().discover(workload)
    with pytest.raises(RuntimeConditionsError, match="bindings.py fails installed RECORD hash"):
        verify.InstalledBindingVerifier().verify(discovered)


def test_installed_cli_verifies_binding_from_unrelated_workload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    workload = tmp_path / "workload"
    workload.mkdir()
    (workload / "app.py").write_text("import example_binding as binding\n")
    record = verified_distribution(tmp_path)
    set_distributions(monkeypatch, record)
    assert cli.main(["verify-bindings", "--project", str(workload), "--json"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["packages"][0]["distribution"] == "example-binding"
    assert output["packages"][0]["extensionId"] == "https://example.test/extension:1.0.0"
    assert "example_binding" not in sys.modules


@pytest.mark.parametrize(
    ("resource", "field", "value", "expected"),
    [
        ("runtimeconditions.bindings.yaml", "apiVersion", "wrong", "apiVersion"),
        ("runtimeconditions.binding-model.yaml", "kind", "wrong", "kind"),
        ("runtimeconditions.binding-release.yaml", "package", {"language": "python"}, "package"),
    ],
)
def test_malformed_binding_resource_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    resource: str, field: str, value: object, expected: str,
) -> None:
    workload = tmp_path / "workload"
    workload.mkdir()
    (workload / "app.py").write_text("from example_binding import service\n")
    record = verified_distribution(tmp_path)
    path = record.root / "example_binding" / resource
    document = yaml.safe_load(path.read_text())
    document[field] = value
    replace_resource(record, resource, document)
    set_distributions(monkeypatch, record)
    discovered = installed.InstalledBindingDiscovery().discover(workload)
    with pytest.raises(RuntimeConditionsError, match=expected):
        verify.InstalledBindingVerifier().verify(discovered)


def test_altered_resource_fails_record_hash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workload = tmp_path / "workload"
    workload.mkdir()
    (workload / "app.py").write_text("from example_binding import service\n")
    record = verified_distribution(tmp_path)
    (record.root / "example_binding/runtimeconditions.bindings.yaml").write_text("tampered: true\n")
    set_distributions(monkeypatch, record)
    discovered = installed.InstalledBindingDiscovery().discover(workload)
    with pytest.raises(RuntimeConditionsError, match="fails installed RECORD hash"):
        verify.InstalledBindingVerifier().verify(discovered)


def test_extension_yaml_presentation_can_change_when_source_lock_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workload = tmp_path / "workload"
    workload.mkdir()
    (workload / "app.py").write_text("from example_binding import service\n")
    record = verified_distribution(tmp_path)
    path = record.root / "example_binding/runtimeconditions.extension.yaml"
    data = path.read_bytes().replace(b"  kinds:\n", b"  kinds: &declared_kinds\n")
    path.write_bytes(data)
    record.files = [item for item in record.files if str(item) != "example_binding/runtimeconditions.extension.yaml"]
    record.files.append(HashedRecord("example_binding/runtimeconditions.extension.yaml", data))
    release = yaml.safe_load((record.root / "example_binding/runtimeconditions.binding-release.yaml").read_text())
    release["dependencyLock"]["extensions"][0]["sourceSha256"] = hashlib.sha256(data).hexdigest()
    replace_resource(record, "runtimeconditions.binding-release.yaml", release)
    set_distributions(monkeypatch, record)
    discovered = installed.InstalledBindingDiscovery().discover(workload)
    assert len(verify.InstalledBindingVerifier().verify(discovered).packages) == 1


def test_unlisted_import_fails_before_profile_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    workload = tmp_path / "workload"
    workload.mkdir()
    (workload / "app.py").write_text("from example_binding import unknown\n")
    record = verified_distribution(tmp_path)
    set_distributions(monkeypatch, record)
    output = tmp_path / "profile.yaml"
    status = cli.main([
        "generate", "--project", str(workload), "--name", "sample",
        "--workload-uri", "example/sample", "--workload-version", "1", "--out", str(output),
    ])
    assert status == 1
    assert "unknown is not a declared symbol" in capsys.readouterr().err
    assert not output.exists()


@pytest.mark.parametrize(
    ("resource", "change", "expected"),
    [
        (
            "runtimeconditions.binding-model.yaml",
            lambda document: document["vocabulary"]["ownedDeclarations"][0].update(kind="other"),
            "binding model semantic digest mismatch",
        ),
        (
            "runtimeconditions.extension.yaml",
            lambda document: document["spec"]["kinds"][0].update(name="other"),
            "root extension identity or digest mismatch",
        ),
        (
            "runtimeconditions.binding-release.yaml",
            lambda document: document["package"].update(version="9.9.9"),
            "release package identity",
        ),
        (
            "runtimeconditions.binding-release.yaml",
            lambda document: document["dependencyLock"]["extensions"][0].update(sourceSha256="f" * 64),
            "dependency lock source digest mismatch",
        ),
    ],
)
def test_cross_resource_mismatches_fail_even_with_updated_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    resource: str, change: object, expected: str,
) -> None:
    workload = tmp_path / "workload"
    workload.mkdir()
    (workload / "app.py").write_text("from example_binding import service\n")
    record = verified_distribution(tmp_path)
    document = yaml.safe_load((record.root / "example_binding" / resource).read_text())
    change(document)
    replace_resource(record, resource, document)
    set_distributions(monkeypatch, record)
    discovery = installed.InstalledBindingDiscovery().discover(workload)
    with pytest.raises(RuntimeConditionsError, match=expected):
        verify.InstalledBindingVerifier().verify(discovery)


def test_installed_dependency_metadata_must_match_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workload = tmp_path / "workload"
    workload.mkdir()
    (workload / "app.py").write_text("from example_binding import service\n")
    record = verified_distribution(tmp_path)
    record.requires = ["undeclared-package>=1"]
    set_distributions(monkeypatch, record)
    discovery = installed.InstalledBindingDiscovery().discover(workload)
    with pytest.raises(RuntimeConditionsError, match="Requires-Dist differs"):
        verify.InstalledBindingVerifier().verify(discovery)


def test_direct_binding_dependency_is_resolved_from_installed_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workload = tmp_path / "workload"
    workload.mkdir()
    (workload / "app.py").write_text("from example_binding import service\n")
    root_record = verified_distribution(tmp_path)
    dependency_record = verified_distribution(
        tmp_path, name="dependency-binding", import_package="dependency_binding",
        extension_id="https://example.test/dependency:1.0.0", kind="dependency",
    )

    def read(record: DistributionRecord, name: str) -> dict[str, object]:
        return yaml.safe_load((record.root / record.import_package / name).read_text())

    dependency_model = read(dependency_record, "runtimeconditions.binding-model.yaml")
    dependency_root = dependency_model["rootExtension"]
    dependency_extension = read(dependency_record, "runtimeconditions.extension.yaml")
    root_extension = read(root_record, "runtimeconditions.extension.yaml")
    root_extension["spec"]["dependencies"] = [dependency_root["id"]]
    root_schema = verify._schemas()[verify.SCHEMAS["runtimeconditions.extension.yaml"]]
    root_digest = verify._canonical_sha256(verify._semantic_value(root_extension, root_schema, root_schema))
    replace_resource(root_record, "runtimeconditions.extension.yaml", root_extension)

    model = read(root_record, "runtimeconditions.binding-model.yaml")
    model["rootExtension"]["semanticSha256"] = root_digest
    model["extensions"][0]["semanticSha256"] = root_digest
    model["extensions"][0]["dependencies"] = [dependency_root["id"]]
    model["extensions"].append(dependency_root)
    model["dependencyEdges"] = [{"from": model["rootExtension"]["id"], "to": dependency_root["id"]}]
    model["vocabulary"]["ownedDeclarations"][0]["provenance"]["extensionSha256"] = root_digest
    model["vocabulary"]["importedDeclarations"] = [{
        "coordinate": "kind:dependency", "owner": dependency_root["id"],
        "kind": "dependency", "provenance": {
            "owner": dependency_root["id"], "extensionSha256": dependency_root["semanticSha256"],
            "coordinate": "kind:dependency",
        },
    }]
    model["metadata"].pop("semanticSha256")
    model_digest = verify._canonical_sha256(model)
    model["metadata"]["semanticSha256"] = model_digest
    replace_resource(root_record, "runtimeconditions.binding-model.yaml", model)

    manifest = read(root_record, "runtimeconditions.bindings.yaml")
    manifest["model"]["semanticSha256"] = model_digest
    manifest["extension"]["semanticSha256"] = root_digest
    manifest["importedMarkerContracts"] = [{
        "modelRef": {"coordinate": "kind:dependency"},
        "owner": dependency_root["id"], "sourceName": "dependency",
        "markerInterface": "DependencyMarker", "markerMethod": "dependency_marker",
        "providerPackage": "dependency_binding",
    }]
    replace_resource(root_record, "runtimeconditions.bindings.yaml", manifest)

    release = read(root_record, "runtimeconditions.binding-release.yaml")
    release["model"]["semanticSha256"] = model_digest
    release["rootExtension"]["semanticSha256"] = root_digest
    release["dependencyLock"]["extensions"][0]["semanticSha256"] = root_digest
    release["dependencyLock"]["extensions"][0]["sourceSha256"] = hashlib.sha256(
        (root_record.root / "example_binding/runtimeconditions.extension.yaml").read_bytes()
    ).hexdigest()
    release["dependencyLock"]["extensions"][0]["dependencies"] = [dependency_root["id"]]
    release["dependencyLock"]["extensions"].append({
        "id": dependency_root["id"], "version": dependency_root["version"],
        "semanticSha256": dependency_root["semanticSha256"],
        "sourceSha256": hashlib.sha256(
            (dependency_record.root / "dependency_binding/runtimeconditions.extension.yaml").read_bytes()
        ).hexdigest(),
        "sourceBackend": "package", "sourceLocator": "installed:dependency-binding",
    })
    release["packageDependencies"] = [{
        "extension": dependency_root["id"], "coordinate": "dependency-binding",
        "name": "dependency_binding", "testedVersion": "1.2.3",
        "compatibleVersionRange": {"minimumInclusive": "1.2.3", "nextBreakingExclusive": "2.0.0"},
        "artifact": {"kind": "python-wheel", "sha256": "0" * 64},
    }]
    replace_resource(root_record, "runtimeconditions.binding-release.yaml", release)
    root_record.requires = ["dependency-binding>=1.2.3,<2.0.0"]
    set_distributions(monkeypatch, root_record, dependency_record)

    discovered = installed.InstalledBindingDiscovery().discover(workload)
    verified = verify.InstalledBindingVerifier().verify(discovered)
    assert len(discovered.packages) == 1
    assert [item.installed.distribution for item in verified.packages] == [
        "dependency-binding", "example-binding",
    ]
    assert "dependency_binding" not in sys.modules


def semantic_package(
    extension_id: str, import_package: str, spec: dict[str, object],
    manifest: dict[str, object] | None = None,
) -> verify.VerifiedBindingPackage:
    root = {
        "id": extension_id, "version": "1.0.0",
        "semanticSha256": hashlib.sha256(extension_id.encode()).hexdigest(),
    }
    model = {
        "coreProfileSchema": {
            "id": CORE_ID, "version": CORE_VERSION, "semanticSha256": CORE_SEMANTIC_SHA256,
        },
        "rootExtension": root,
        "extensions": [root],
    }
    installed_package = SimpleNamespace(
        import_package=import_package, distribution=import_package, version="1.0.0",
    )
    return verify.VerifiedBindingPackage(
        installed_package, manifest or {"declarations": [], "rootBindings": [], "types": []},
        model, {"spec": spec}, {},
    )


def semantic_set(*packages: verify.VerifiedBindingPackage) -> verify.VerifiedBindingSet:
    by_id = {parse_identifier(item.model["rootExtension"]): item for item in packages}
    versions = {identifier: version for identifier, version in by_id}
    for package in packages:
        seen: set[str] = set()
        pending = [parse_identifier(package.model["rootExtension"])]
        while pending:
            current = pending.pop()
            if current in seen or current not in by_id:
                continue
            seen.add(current)
            pending.extend(
                (ref, versions[ref]) if isinstance(ref, str) and ref in versions else parse_identifier(ref)
                for ref in by_id[current].extension["spec"].get("dependencies", [])
            )
        package.model["extensions"] = [by_id[item].model["rootExtension"] for item in sorted(seen)]
    return verify.VerifiedBindingSet(tuple(packages), tuple(packages))


def base_semantic_package() -> verify.VerifiedBindingPackage:
    extension_id = "https://example.test/base:1.0.0"
    manifest = {
        "declarations": [{
            "modelRef": {"coordinate": "kind:service"}, "owner": extension_id,
            "sourceName": "service", "function": "service",
        }],
        "rootBindings": [{
            "role": "interface", "modelRef": {"coordinate": "schema:service"},
            "declarationCoordinate": "kind:service", "scope": {"kind": "service", "interfaceType": "http"},
            "sourceName": "http", "path": [{"name": "interface"}],
            "value": {"type": "Http"}, "fixedInterfaceType": "http",
        }],
        "types": [{
            "modelRef": {"coordinate": "schema:service"}, "nativeName": "Http",
            "construct": "object", "fields": [],
            "implements": [{"declarationCoordinate": "kind:service"}],
        }],
    }
    spec = {
        "kinds": [{"name": "service"}],
        "interfaceTypes": [{"name": "http", "targetKind": "service"}],
        "schemas": [{
            "id": "base", "appliesToKind": "service", "appliesToInterfaceType": "http",
            "schema": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object", "required": ["kind", "interface"],
                "properties": {
                    "kind": {"const": "service"},
                    "interface": {"type": "object", "required": ["type"],
                                  "properties": {"type": {"const": "http"}}},
                },
                "additionalProperties": True,
            },
        }],
    }
    return semantic_package(extension_id, "example_binding", spec, manifest)


def test_transitive_marker_reexport_and_scoped_interface_are_static(
    tmp_path: Path,
) -> None:
    leaf_id, middle_id, root_id = (
        "https://example.test/leaf:1.0.0", "https://example.test/middle:1.0.0", "https://example.test/root:1.0.0",
    )
    model_ref = {"coordinate": "kind:worker"}
    declaration = {
        "modelRef": model_ref, "owner": leaf_id, "sourceName": "worker",
        "function": "worker", "markerInterface": "WorkerField", "markerMethod": "worker_marker",
    }
    contract = {key: declaration[key] for key in (
        "modelRef", "owner", "sourceName", "markerInterface", "markerMethod",
    )}
    leaf = semantic_package(leaf_id, "leaf_binding", {"kinds": [{"name": "worker"}]}, {
        "declarations": [declaration], "importedMarkerContracts": [], "rootBindings": [], "types": [],
    })
    middle = semantic_package(middle_id, "middle_binding", {
        "dependencies": [leaf_id], "interfaceTypes": [{"name": "process", "targetKind": "worker"}],
    }, {
        "declarations": [], "importedMarkerContracts": [{**contract, "providerPackage": "leaf_binding"}],
        "rootBindings": [], "types": [],
    })
    root = semantic_package(root_id, "root_binding", {
        "dependencies": [middle_id],
        "conditionFields": [{"name": "command", "appliesToKinds": ["worker"],
                             "appliesToInterfaceTypes": ["process"]}],
    }, {
        "declarations": [], "importedMarkerContracts": [{**contract, "providerPackage": "middle_binding"}],
        "rootBindings": [{
            "role": "condition-field", "modelRef": {"coordinate": "schema:command"},
            "declarationCoordinate": "kind:worker", "scope": {"kind": "worker", "interfaceType": "process"},
            "path": [{"name": "command"}], "value": {"type": "Command"},
        }],
        "types": [{
            "modelRef": {"coordinate": "schema:command"}, "nativeName": "Command",
            "construct": "wrapper", "fields": [{
                "modelRef": {"coordinate": "schema:command"}, "nativeName": "value",
                "sourceName": "command", "required": True, "value": {"builtin": "str"},
            }],
            "implements": [{"declarationCoordinate": "kind:worker"}],
        }],
    })
    bindings = semantic_set(leaf, middle, root)
    provider, resolved = verify.resolve_marker_declaration(
        root.manifest["importedMarkerContracts"][0], bindings.packages,
        {parse_identifier(item) for item in root.model["extensions"]},
    )
    assert provider is leaf and resolved is declaration
    (tmp_path / "app.py").write_text(
        "import root_binding as b\nb.worker(b.Command(value='sample'))\n",
    )
    extracted = GeneratedBindingExtractor(bindings).extract(tmp_path)
    assert extracted[0].condition == {
        "kind": "worker", "command": "sample", "interface": {"type": "process"},
    }
    profile = GeneratedProfileValidator(bindings).build(extracted, "sample", "example/sample", "1")
    assert profile["extensions"] == [f"{item}:1.0.0" for item in sorted((leaf_id, middle_id, root_id))]

    middle.manifest["importedMarkerContracts"][0]["providerPackage"] = "root_binding"
    with pytest.raises(RuntimeConditionsError, match="provider cycle"):
        verify.resolve_marker_declaration(
            root.manifest["importedMarkerContracts"][0], bindings.packages,
            {parse_identifier(item) for item in root.model["extensions"]},
        )


def semantic_candidate(condition: dict[str, object], *extensions: str) -> ExtractedCondition:
    return ExtractedCondition(Path("/workload/app.py"), 3, 1, condition, tuple((item, "1.0.0") for item in extensions))


def test_semantic_validator_emits_direct_ids_and_uses_transitive_schema_closure() -> None:
    base = base_semantic_package()
    middle = semantic_package("https://example.test/middle:1.0.0", "middle_binding", {
        "dependencies": [{"id": "https://example.test/base:1.0.0", "version": "1.0.0"}],
        "schemas": [{"id": "middle", "appliesToKind": "service", "schema": {
            "type": "object", "properties": {"interface": {"type": "object"}},
        }}],
    })
    addon = semantic_package("https://example.test/addon:1.0.0", "addon_binding", {
        "dependencies": [{"id": "https://example.test/middle:1.0.0", "version": "1.0.0"}],
        "conditionFields": [{"name": "extra", "appliesToKinds": ["service"]}],
        "schemas": [{"id": "addon", "appliesToKind": "service", "schema": {
            "type": "object", "required": ["extra"],
            "properties": {"extra": {"const": "enabled"}},
        }}],
    })
    bindings = semantic_set(base, middle, addon)
    candidate = semantic_candidate(
        {"kind": "service", "interface": {"type": "http"}, "extra": "enabled"},
        "https://example.test/base:1.0.0", "https://example.test/addon:1.0.0",
    )
    profile = GeneratedProfileValidator(bindings).build((candidate,), "sample", "example/sample", "1")
    assert profile["extensions"] == [f"{item}:1.0.0" for item in ["https://example.test/addon:1.0.0", "https://example.test/base:1.0.0"]]
    assert "https://example.test/middle:1.0.0" not in profile["extensions"]

    addon.extension["spec"]["schemas"][0]["schema"]["properties"]["extra"]["const"] = "disabled"
    with pytest.raises(RuntimeConditionsError, match=r"extension schema \('https://example.test/addon:1.0.0', '1.0.0'\)/addon"):
        GeneratedProfileValidator(bindings).build((candidate,), "sample", "example/sample", "1")


@pytest.mark.parametrize(
    ("condition", "message"),
    [
        ({"kind": "service"}, "core schema"),
        ({"kind": "service", "interface": {"type": "http"}, "rogue": 1}, "condition field 'rogue'"),
        ({"kind": "unknown", "interface": {"type": "http"}}, "exactly one vocabulary owner"),
    ],
)
def test_semantic_errors_are_source_located(condition: dict[str, object], message: str) -> None:
    bindings = semantic_set(base_semantic_package())
    candidate = semantic_candidate(condition, "https://example.test/base:1.0.0")
    with pytest.raises(RuntimeConditionsError) as failure:
        GeneratedProfileValidator(bindings).build((candidate,), "sample", "example/sample", "1")
    assert "/workload/app.py:3:1: conditions[0]" in str(failure.value).replace("\\", "/")
    assert message in str(failure.value)


def test_semantic_validator_rejects_core_identity_and_missing_dependency() -> None:
    base = base_semantic_package()
    base.model["coreProfileSchema"]["semanticSha256"] = "0" * 64
    with pytest.raises(RuntimeConditionsError, match="core profile schema identity or digest mismatch"):
        GeneratedProfileValidator(semantic_set(base))
    base.model["coreProfileSchema"]["semanticSha256"] = CORE_SEMANTIC_SHA256
    base.extension["spec"]["dependencies"] = [{"id": "https://example.test/missing:1.0.0", "version": "1.0.0"}]
    candidate = semantic_candidate({"kind": "service", "interface": {"type": "http"}}, "https://example.test/base:1.0.0")
    with pytest.raises(RuntimeConditionsError, match="no verified installed binding package"):
        GeneratedProfileValidator(semantic_set(base)).build((candidate,), "sample", "example/sample", "1")


def test_semantic_validator_checks_complete_core_profile_and_duplicate_names() -> None:
    bindings = semantic_set(base_semantic_package())
    condition = {"kind": "service", "interface": {"type": "http"}, "name": "same"}
    candidate = semantic_candidate(condition, "https://example.test/base:1.0.0")
    with pytest.raises(RuntimeConditionsError, match="core schema"):
        GeneratedProfileValidator(bindings).build((candidate,), "", "example/sample", "1")
    with pytest.raises(RuntimeConditionsError, match="duplicate Condition name") as failure:
        GeneratedProfileValidator(bindings).build((candidate, candidate), "sample", "example/sample", "1")
    assert "/workload/app.py:3:1: conditions[1]/name" in str(failure.value).replace("\\", "/")


def test_semantic_validator_checks_scoped_values_and_rejects_external_schema_refs() -> None:
    base = base_semantic_package()
    base.extension["spec"]["interfaceFields"] = [
        {"name": "mode", "targetKind": "service", "targetType": "http"},
    ]
    base.extension["spec"]["fieldValues"] = [
        {"field": "interface.mode", "targetKind": "service", "targetType": "http",
         "values": ["direct", "proxy"]},
    ]
    bindings = semantic_set(base)
    invalid = semantic_candidate(
        {"kind": "service", "interface": {"type": "http", "mode": "unknown"}},
        "https://example.test/base:1.0.0",
    )
    with pytest.raises(RuntimeConditionsError, match="outside the owned domain"):
        GeneratedProfileValidator(bindings).build((invalid,), "sample", "example/sample", "1")
    valid = semantic_candidate(
        {"kind": "service", "interface": {"type": "http", "mode": "direct"}},
        "https://example.test/base:1.0.0",
    )
    assert GeneratedProfileValidator(bindings).build((valid,), "sample", "example/sample", "1")["conditions"]
    base.extension["spec"]["schemas"][0]["schema"] = {"$ref": "https://example.invalid/missing"}
    with pytest.raises(RuntimeConditionsError, match="could not resolve"):
        GeneratedProfileValidator(bindings).build((valid,), "sample", "example/sample", "1")


def test_cli_writes_validated_profile_and_preserves_existing_output_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    workload = tmp_path / "workload"
    workload.mkdir()
    (workload / "app.py").write_text("import example_binding as b\nb.service(b.Http())\n")
    base = base_semantic_package()
    bindings = semantic_set(base)
    monkeypatch.setattr(cli, "verified_installed_bindings", lambda project, python=None: bindings)
    output = tmp_path / "profile.yaml"
    args = [
        "generate", "--project", str(workload), "--name", "sample",
        "--workload-uri", "example/sample", "--workload-version", "1", "--out", str(output),
    ]
    assert cli.main(args) == 0
    profile = yaml.safe_load(output.read_text())
    assert profile["extensions"] == ["https://example.test/base:1.0.0:1.0.0"]
    assert profile["conditions"] == [{"kind": "service", "interface": {"type": "http"}}]
    assert capsys.readouterr().out == ""

    base.extension["spec"]["schemas"][0]["schema"]["properties"]["interface"]["required"] = ["type", "endpoint"]
    assert cli.main(args) == 1
    assert "extension schema" in capsys.readouterr().err
    assert yaml.safe_load(output.read_text()) == profile
    assert cli.main(args[:-2]) == 1  # stdout mode also validates before emitting.
    assert capsys.readouterr().out == ""


def test_cli_preserves_existing_output_if_atomic_replace_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    workload = tmp_path / "workload"
    workload.mkdir()
    (workload / "app.py").write_text("import example_binding as b\nb.service(b.Http())\n")
    bindings = semantic_set(base_semantic_package())
    monkeypatch.setattr(cli, "verified_installed_bindings", lambda project, python=None: bindings)
    output = tmp_path / "profile.yaml"
    output.write_text("previous result\n")

    def fail_replace(source: Path, destination: Path) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(cli.os, "replace", fail_replace)
    status = cli.main([
        "generate", "--project", str(workload), "--name", "sample",
        "--workload-uri", "example/sample", "--workload-version", "1", "--out", str(output),
    ])
    assert status == 1
    assert "replace failed" in capsys.readouterr().err
    assert output.read_text() == "previous result\n"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["profile.yaml", "workload"]


def run_cli(args: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    status = cli.main(args)
    captured = capsys.readouterr()
    return status, captured.out, captured.err


def test_version_reports_the_core_schema_the_rc_command_looks_for(capsys: pytest.CaptureFixture[str]) -> None:
    status, out, _ = run_cli(["--version", "--json"], capsys)
    document = json.loads(out)
    assert status == 0 and out.count("\n") == 1 and " " not in out
    assert document == {"name": "runtimeconditions-python-profiler", "version": cli.version(), "coreSchemas": [CORE_VERSION]}
    status, out, _ = run_cli(["--version"], capsys)
    assert (status, out) == (0, cli.version() + "\n")


def generated_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: list[str], source: str, name: str = "workload") -> str:
    workload = tmp_path / name
    workload.mkdir()
    (workload / "app.py").write_text(source)
    monkeypatch.setattr(cli, "verified_installed_bindings", lambda project, python=None: semantic_set(base_semantic_package()))
    output = tmp_path / f"{name}.yaml"
    assert cli.main([*args, "--project", str(workload), "--name", "sample", "--workload-uri", "example/sample", "--out", str(output)]) == 0
    return output.read_text(encoding="utf-8")


SERVICE = "import example_binding as b\nb.service(b.Http())\n"


def test_cli_accepts_subcommands_directly_as_rc_passes_them_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = generated_profile(tmp_path, monkeypatch, ["generate"], SERVICE)
    assert "kind: service" in profile

def test_the_workload_version_is_optional_and_left_out_when_not_given(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    without = yaml.safe_load(generated_profile(tmp_path, monkeypatch, ["generate"], SERVICE, "a"))
    assert without["workload"] == {"uri": "example/sample"}
    given = yaml.safe_load(generated_profile(tmp_path, monkeypatch, ["generate", "--workload-version", "2.4.0"], SERVICE, "b"))
    assert given["workload"] == {"uri": "example/sample", "version": "2.4.0"}


def test_the_profile_is_laid_out_like_the_other_profilers_write_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    text = generated_profile(tmp_path, monkeypatch, ["generate", "--workload-version", "1"], SERVICE)
    assert text == (
        "apiVersion: runtimeconditions.io/v1alpha1\n"
        "kind: RuntimeConditionsProfile\n"
        "metadata:\n  name: sample\n"
        "workload:\n  uri: example/sample\n  version: '1'\n"
        "extensions:\n  - https://example.test/base:1.0.0:1.0.0\n"
        "conditions:\n  - kind: service\n    interface:\n      type: http\n"
    )


def test_the_yaml_writer_keeps_unicode_and_never_folds_a_long_value() -> None:
    from runtimeconditions_profiler.yamlio import dump_yaml

    long_value = "https://example.test/" + "a" * 200
    text = dump_yaml({"café": "latte", "list": ["x", {"nested": [long_value]}]})
    assert text == f"café: latte\nlist:\n  - x\n  - nested:\n      - {long_value}\n"


def test_verify_bindings_says_which_packages_the_workload_imports_and_which_only_its_dependencies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    base = base_semantic_package()
    extra = semantic_package("https://example.test/extra:1.0.0", "extra_binding", {"dependencies": [base.model["rootExtension"]["id"]]})
    both = semantic_set(base, extra)
    for package in both.packages:
        package.model["metadata"] = {"semanticSha256": "0" * 64}
    imported_extra_only = verify.VerifiedBindingSet(both.packages, (extra,))
    monkeypatch.setattr(cli, "verified_installed_bindings", lambda project, python=None: imported_extra_only)
    status, out, _ = run_cli(["verify-bindings", "--project", str(tmp_path)], capsys)
    assert status == 0
    by_name = {line.split()[1].split("==")[0]: line for line in out.splitlines()}
    assert "(dependency)" not in by_name["extra_binding"]
    assert by_name[base.installed.distribution].endswith("(dependency)")
    status, out, _ = run_cli(["verify-bindings", "--project", str(tmp_path), "--json"], capsys)
    assert {item["distribution"]: item["direct"] for item in json.loads(out)["packages"]} == {
        "extra_binding": True, base.installed.distribution: False}

def test_generate_json_returns_structured_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    (tmp_path / "app.py").write_text("print('hello')\n", encoding="utf-8")
    status = cli.main([
        "generate", "--project", str(tmp_path),
        "--name", "sample", "--workload-uri", "example/sample", "--json",
    ])

    captured = capsys.readouterr()
    assert status == 1
    assert json.loads(captured.err) == {
        "error": {
            "stage": "profile",
            "message": (
                "no installed generated binding imports found in workload. "
                "Ensure the required generated binding packages are installed "
                "and imported in your Python source files. "
                f"Packages were read from the environment of {sys.executable}; "
                "use --python to read the workload's environment instead."
            ),
        }
    }

def test_command_prefix_is_used_in_usage(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("RC_COMMAND_PREFIX", "rc profile python")

    with pytest.raises(SystemExit) as exc:
        cli.main(["--help"])

    assert exc.value.code == 0
    assert "usage: rc profile python" in capsys.readouterr().out

def test_missing_project_directory_returns_actionable_error(
    tmp_path: Path,
) -> None:
    missing = tmp_path / "missing"
    with pytest.raises(RuntimeConditionsError, match="workload directory does not exist"):
        installed.InstalledBindingDiscovery().discover(missing)


def test_empty_project_returns_actionable_error(
    tmp_path: Path,
) -> None:
    with pytest.raises(RuntimeConditionsError, match="no Python source files found"):
        installed.InstalledBindingDiscovery().discover(tmp_path)
