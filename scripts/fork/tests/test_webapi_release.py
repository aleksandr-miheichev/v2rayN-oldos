"""Execute WebAPI workflow guards against local release and Git fixtures."""

from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[3]
BASH = shutil.which("bash") if os.name != "nt" else r"C:\Program Files\Git\bin\bash.exe"
DESKTOP = (
    "manifest.json", "v2rayN-public-key.asc",
    "v2rayN-linux-64.deb",
)
WEB = (
    "v2rayN-linux-64-WebAPI.zip", "v2rayN-linux-64-WebAPI-update.zip",
    "v2rayN-linux-arm64-WebAPI.zip", "v2rayN-linux-arm64-WebAPI-update.zip",
    "v2rayN-windows-64-WebAPI.zip", "v2rayN-windows-64-WebAPI-update.zip",
    "v2rayN-windows-arm64-WebAPI.zip", "v2rayN-windows-arm64-WebAPI-update.zip",
    "WebAPI-update.json",
)
GH_STUB = r'''
import json, os, pathlib, subprocess, sys
sys.stdout.reconfigure(newline="\n")
root = pathlib.Path(os.environ["GH_FIXTURE"])
args = sys.argv[1:]
releases = json.loads((root / "releases.json").read_text())
if args[:2] == ["release", "list"]:
    result = releases
elif args[:2] == ["release", "view"]:
    result = next(r for r in releases if r["tagName"] == args[2])
    if ".assets" in args:
        counter = root / "asset-reads"
        count = int(counter.read_text()) + 1 if counter.exists() else 1
        counter.write_text(str(count))
        if count > 1 and (root / "second-assets.json").exists():
            result = dict(result, assets=json.loads((root / "second-assets.json").read_text()))
else:
    raise SystemExit("Unexpected gh operation: " + repr(args))
if "--jq" in args:
    query = args[args.index("--jq") + 1]
    process = subprocess.run(["jq", "-r", query], input=json.dumps(result), text=True, capture_output=True)
    sys.stdout.write(process.stdout)
    sys.stderr.write(process.stderr)
    raise SystemExit(process.returncode)
print(json.dumps(result))
'''


def workflow_step(workflow: str, job: str, *, name: str | None = None, step_id: str | None = None) -> str:
    document = yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text(encoding="utf-8"))
    steps = document["jobs"].get(job, {}).get("steps", [])
    for step in steps:
        if (name and step.get("name") == name) or (step_id and step.get("id") == step_id):
            return step["run"]
    raise AssertionError(f"Missing executable guard in {workflow}, job {job}: {name or step_id}")


def git(directory: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "core.autocrlf=false", "-c", "user.name=Release fixture",
         "-c", "user.email=fixture@example.invalid", "-C", str(directory), *args],
        check=True, capture_output=True, text=True,
    )


def catalog(names: tuple[str, ...]) -> str:
    return "\n".join(names) + "\n"


def assets(names: tuple[str, ...], *, recent: bool = False) -> list[dict[str, str]]:
    date = "2099-01-01T00:00:00Z" if recent else "2020-01-01T00:00:00Z"
    result = []
    for name in names:
        result.append({"name": name, "updatedAt": date})
        if name not in ("manifest.json", "v2rayN-public-key.asc"):
            result.append({"name": name + ".sig", "updatedAt": date})
    return result


class ShellFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="webapi-release-")
        self.addCleanup(self.temporary.cleanup)
        self.work = Path(self.temporary.name)

    def shell(self, script: str, env: dict[str, str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        path = self.work / "step.sh"
        path.write_text(script, encoding="utf-8", newline="\n")
        return subprocess.run(
            [BASH, "--noprofile", "--norc", "-eo", "pipefail", path.as_posix()],
            cwd=cwd or self.work, env=dict(os.environ, **env),
            capture_output=True, text=True, timeout=120,
        )

class WorkflowGuards(ShellFixture):
    def test_four_component_build_identity_preserves_the_release_version(self) -> None:
        script = workflow_step("build-WebAPI.yml", "identity", step_id="resolve")
        output = self.work / "output"
        result = self.shell(script, {"RELEASE_TAG": "7.25.6.42", "GITHUB_OUTPUT": output.as_posix()})
        self.assertEqual(result.returncode, 0, result.stderr)
        values = dict(line.split("=", 1) for line in output.read_text().splitlines())
        self.assertEqual(values["version"], "7.25.6.42")
        self.assertEqual(values["tag"], "7.25.6.42")
        self.assertEqual(values["release"], "true")

    def test_malformed_official_tags_cannot_enter_the_release_path(self) -> None:
        script = workflow_step("build-WebAPI.yml", "identity", step_id="resolve")
        for tag in ("v7.25.6.42", "7.25.6.042", "7.25.6.42.1", "7.25.6.42-dev"):
            with self.subTest(tag=tag):
                result = self.shell(script, {"RELEASE_TAG": tag, "GITHUB_OUTPUT": (self.work / "output").as_posix()})
                self.assertNotEqual(result.returncode, 0)

    def test_development_build_remains_non_releasing(self) -> None:
        script = workflow_step("build-WebAPI.yml", "identity", step_id="resolve")
        output = self.work / "output"
        result = self.shell(script, {"RELEASE_TAG": "", "GITHUB_OUTPUT": output.as_posix()})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("release=false", output.read_text().splitlines())

    def test_release_source_must_match_its_tag(self) -> None:
        script = workflow_step("release-WebAPI.yml", "source", name="Validate release source")
        for ref_type, ref_name, expected in (("tag", "7.25.6.42", 0), ("branch", "oldos", 1), ("tag", "7.25.6.41", 1)):
            with self.subTest(ref_type=ref_type, ref_name=ref_name):
                result = self.shell(script, {"RELEASE_TAG": "7.25.6.42", "RELEASE_REF_TYPE": ref_type, "RELEASE_REF_NAME": ref_name})
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)


class AutoReleaseRecovery(ShellFixture):
    def setUp(self) -> None:
        super().setUp()
        git(self.work, "init", "--quiet")
        (self.work / "v2rayN").mkdir()
        (self.work / "v2rayN/Directory.Build.props").write_text(
            "<Project><PropertyGroup><Version>7.25.6</Version></PropertyGroup></Project>\n",
            encoding="utf-8",
        )
        (self.work / "product.cs").write_text("class Product { }\n", encoding="utf-8")
        git(self.work, "add", ".")
        git(self.work, "commit", "--quiet", "-m", "previous release")
        git(self.work, "tag", "7.25.6.9")

    def change(self, relative: str) -> None:
        path = self.work / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("changed\n", encoding="utf-8")
        git(self.work, "add", relative)
        git(self.work, "commit", "--quiet", "-m", "new change")

    def decide(self, *, event: str = "workflow_dispatch", allow: bool = False,
               ignore_quiet: bool = True) -> dict[str, str]:
        output = self.work / "output"
        output.write_text("", encoding="utf-8")
        script = workflow_step("auto-release.yml", "release", step_id="decide")
        for expression, value in (
            ("${{ github.event_name }}", event),
            ("${{ inputs.allow_ci_only_recovery }}", str(allow).lower()),
            ("${{ inputs.ignore_quiet_period }}", str(ignore_quiet).lower()),
        ):
            script = script.replace(expression, value)
        result = self.shell(script, {"GITHUB_OUTPUT": output.as_posix(), "QUIET_MINUTES": "90"}, self.work)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return dict(line.split("=", 1) for line in output.read_text().splitlines())

    def test_manual_recovery_can_replace_a_tag_after_ci_only_changes(self) -> None:
        self.change(".github/workflows/verify-macos.yml")
        values = self.decide(allow=True)
        self.assertEqual(values["release"], "true")
        self.assertEqual(values["tag"], "7.25.6.10")
        self.assertEqual(values.get("recovery"), "true")

    def test_ci_only_changes_still_wait_without_manual_recovery(self) -> None:
        self.change(".github/workflows/verify-macos.yml")
        self.assertEqual(self.decide()["release"], "false")

    def test_schedule_cannot_enable_manual_recovery(self) -> None:
        self.change(".github/workflows/verify-macos.yml")
        self.assertEqual(self.decide(event="schedule", allow=True)["release"], "false")

    def test_manual_recovery_does_not_bypass_the_quiet_period(self) -> None:
        self.change(".github/workflows/verify-macos.yml")
        self.assertEqual(self.decide(allow=True, ignore_quiet=False)["release"], "false")

    def test_repeated_recovery_on_an_already_tagged_head_creates_nothing(self) -> None:
        self.change(".github/workflows/verify-macos.yml")
        git(self.work, "tag", "7.25.6.10")
        self.assertEqual(self.decide(allow=True)["release"], "false")

    def test_product_changes_keep_the_normal_release_path(self) -> None:
        self.change("product.cs")
        values = self.decide(event="schedule")
        self.assertEqual(values["release"], "true")
        self.assertEqual(values["tag"], "7.25.6.10")
        self.assertEqual(values.get("recovery"), "false")


class PatchWhitespaceGuard(ShellFixture):
    def setUp(self) -> None:
        super().setUp()
        git(self.work, "init", "--quiet")
        self.upstream = self.work / ".git/upstream"
        shutil.copyfile(ROOT / ".gitattributes", self.work / ".gitattributes")
        git(self.work, "add", ".gitattributes")
        git(self.work, "commit", "--quiet", "-m", "fixture attributes")

    def check_added_file(self, relative: str, content: str,
                         base_sha: str = "") -> subprocess.CompletedProcess[str]:
        target = self.work / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")
        git(self.work, "add", relative)
        git(self.work, "commit", "--quiet", "-m", "fixture change")
        script = workflow_step("build-WebAPI.yml", "verify", name="Check patch whitespace")
        return self.shell(script, {"BASE_SHA": base_sha, "UPSTREAM_REPOSITORY": str(self.upstream)}, self.work)

    def prepare_rebased_push(self) -> str:
        (self.work / "old-fork.txt").write_text("old fork\n", encoding="utf-8")
        git(self.work, "add", "old-fork.txt")
        git(self.work, "commit", "--quiet", "-m", "old fork tip")
        before = subprocess.check_output(
            ["git", "-C", str(self.work), "rev-parse", "HEAD"], text=True,
        ).strip()
        git(self.work, "checkout", "--quiet", "--detach", "HEAD^")
        git(self.work, "update-ref", "refs/remotes/origin/master", "HEAD")
        # Existing upstream whitespace is outside the fork's contribution.
        (self.work / "upstream.cs").write_text("class Upstream { } \n", encoding="utf-8")
        git(self.work, "add", "upstream.cs")
        git(self.work, "commit", "--quiet", "-m", "upstream ahead of the mirror")
        self.upstream.mkdir()
        git(self.upstream, "init", "--quiet", "--bare")
        git(self.work, "push", "--quiet", str(self.upstream), "HEAD:refs/heads/master")
        return before

    def test_missing_before_commit_checks_the_complete_fork_overlay(self) -> None:
        self.prepare_rebased_push()
        result = self.check_added_file("v2rayN/Example.cs", "class Example { }\n", "f" * 40)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_available_nonancestor_before_uses_the_upstream_baseline(self) -> None:
        before = self.prepare_rebased_push()
        result = self.check_added_file("v2rayN/Example.cs", "class Example { }\n", before)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_missing_before_commit_still_rejects_fork_whitespace(self) -> None:
        self.prepare_rebased_push()
        result = self.check_added_file("v2rayN/Example.cs", "class Example { } \n", "f" * 40)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("v2rayN/Example.cs", result.stdout)
        self.assertIn("trailing whitespace", result.stdout)

    def test_missing_before_and_unavailable_upstream_fail_closed(self) -> None:
        result = self.check_added_file("v2rayN/Example.cs", "class Example { }\n", "f" * 40)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_missing_before_does_not_hide_whitespace_in_an_earlier_fork_commit(self) -> None:
        self.prepare_rebased_push()
        (self.work / "fork-change.cs").write_text("class ForkChange { } \n", encoding="utf-8")
        git(self.work, "add", "fork-change.cs")
        git(self.work, "commit", "--quiet", "-m", "earlier fork change")
        result = self.check_added_file("v2rayN/Example.cs", "class Example { }\n", "f" * 40)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("fork-change.cs", result.stdout)
        self.assertIn("trailing whitespace", result.stdout)

    def test_embedded_patch_context_does_not_block_the_release(self) -> None:
        relative = "scripts/fork/patches/v2rayN/GlobalHotKeys/0001-allow-null-lpwindowname.patch"
        result = self.check_added_file(relative, (ROOT / relative).read_text(encoding="utf-8"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_source_trailing_whitespace_still_blocks_the_release(self) -> None:
        result = self.check_added_file("v2rayN/Example.cs", "class Example { } \n")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("trailing whitespace", result.stdout)

    def test_non_patch_trailing_whitespace_still_blocks_the_release(self) -> None:
        result = self.check_added_file("scripts/fork/check.sh", "exit 0 \n")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("trailing whitespace", result.stdout)


@unittest.skipUnless(shutil.which("pwsh"), "PowerShell 7 is required for the x86 release steps")
class X86CoreGuards(ShellFixture):
    def powershell(self, script: str) -> subprocess.CompletedProcess[str]:
        path = self.work / "step.ps1"
        path.write_text(script.replace("${{ matrix.flavor }}", "wpf"), encoding="utf-8", newline="\n")
        workflow = yaml.safe_load((ROOT / ".github/workflows/build-windows-x86.yml").read_text(encoding="utf-8"))
        env = dict(os.environ, **workflow["jobs"]["package-x86"].get("env", {}))
        return subprocess.run(
            [shutil.which("pwsh"), "-NoProfile", "-NonInteractive", "-File", str(path)],
            cwd=self.work, env=env, capture_output=True, text=True, timeout=60,
        )

    def test_unverified_core_archive_is_never_extracted(self) -> None:
        # Stub only the network and expansion boundaries; execute the real hash guard.
        stubs = r'''
function Invoke-WebRequest { param($Uri, $OutFile)
    [IO.File]::WriteAllText((Join-Path $PWD $OutFile), 'tampered download')
}
function Expand-Archive {
    [IO.File]::WriteAllText((Join-Path $PWD 'extracted'), 'unsafe extraction')
    throw 'An unverified archive reached expansion'
}
'''
        script = workflow_step("build-windows-x86.yml", "package-x86", name="Download x86 cores and rule assets")
        result = self.powershell(stubs + script)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("SHA256 mismatch", result.stderr)
        self.assertFalse((self.work / "extracted").exists(), result.stdout + result.stderr)

    def test_x64_core_cannot_pass_the_x86_startup_gate(self) -> None:
        binary = bytearray(128)
        binary[0x3c:0x40] = (64).to_bytes(4, "little")
        binary[68:70] = (0x8664).to_bytes(2, "little")
        path = self.work / "publish/wpf/bin/xray/xray.exe"
        path.parent.mkdir(parents=True)
        path.write_bytes(binary)
        script = workflow_step("build-windows-x86.yml", "package-x86", name="Verify packaged x86 core startup")
        result = self.powershell(script)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Expected an x86 PE binary", result.stderr)


class PackageSdkBootstrap(ShellFixture):
    def bootstrap(self, package_script: str, *, require_sdk_deps: bool = False, foreign_cwd: bool = False, relative_sdk_root: bool = False) -> subprocess.CompletedProcess[str]:
        # Exercise each real dependency entry point without changing the host OS.
        source = (ROOT / package_script).read_text(encoding="utf-8")
        target_script = self.work / package_script
        target_script.parent.mkdir(parents=True, exist_ok=True)
        target_script.write_text(source.rsplit('main "$@"', 1)[0], encoding="utf-8")
        (self.work / "global.json").write_text('{"sdk":{"version":"10.0.777"}}', encoding="utf-8")
        helper = ROOT / "scripts/fork/install-dotnet-sdk.sh"
        if helper.exists():
            target = self.work / "scripts/fork/install-dotnet-sdk.sh"
            target.parent.mkdir(parents=True)
            shutil.copyfile(helper, target)
        (self.work / "installer.sh").write_text(r'''#!/usr/bin/env bash
set -euo pipefail
version= directory=
while (($#)); do
  case "$1" in
    --version) version="$2"; shift 2 ;;
    --install-dir) directory="$2"; shift 2 ;;
    --no-path) shift ;;
    *) echo "Unexpected installer selector: $1" >&2; exit 91 ;;
  esac
done
[[ "$version" == 10.0.777 ]] || exit 92
mkdir -p "$directory"
cat > "$directory/dotnet" <<'SDK'
#!/usr/bin/env bash
if [[ "${1:-}" == --version && -n "${ASSERT_SDK_CWD:-}" && "$PWD" != "$ASSERT_SDK_CWD" ]]; then
  echo 'SDK resolved against the wrong global.json' >&2
  exit 95
fi
echo 10.0.777
SDK
chmod +x "$directory/dotnet"
''', encoding="utf-8", newline="\n")
        (self.work / "bin").mkdir()
        old_sdk = self.work / "bin/dotnet"
        old_sdk.write_text("#!/usr/bin/env bash\necho 10.0.113\n", encoding="utf-8", newline="\n")
        old_sdk.chmod(0o755)
        script = r'''
cd "$FIXTURE_ROOT"
export FORK_DOTNET_ROOT="$PWD/sdk" PATH="$PWD/bin:$PATH" FIXTURE_INSTALLER="$PWD/installer.sh"
sudo() {
  if [[ "$1" == dnf && "$REQUIRE_SDK_DEPS" == 1 ]]; then
    local dependency
    for dependency in "${@:4}"; do
      [[ "$dependency" =~ ^[a-zA-Z0-9][a-zA-Z0-9._+-]*$ ]] || { echo "Invalid RPM dependency: $dependency" >&2; return 93; }
    done
    for dependency in glibc libgcc ca-certificates openssl-libs libstdc++ libicu tzdata krb5-libs; do
      [[ " $* " == *" $dependency "* ]] || { echo "Missing SDK dependency: $dependency" >&2; return 94; }
    done
  fi
}
apt-get() { :; }
dnf() { :; }
curl() {
  local output=
  while (($#)); do
    if [[ "$1" == -o ]]; then output="$2"; shift 2; else shift; fi
  done
  cp "$FIXTURE_INSTALLER" "$output"
}
wget() { cp "$FIXTURE_INSTALLER" dotnet-install.sh; }
export -f sudo apt-get dnf curl wget
source "$PWD/$PACKAGE_SCRIPT"
OS_ID=fixture HOST_ARCH=x86_64
OUTPUT_DIR="$PWD/output"
if [[ "$FOREIGN_CWD" == 1 ]]; then
  export ASSERT_SDK_CWD="$PWD"
  mkdir foreign
  cd foreign
  if [[ "$RELATIVE_SDK_ROOT" == 1 ]]; then export FORK_DOTNET_ROOT=../sdk; fi
fi
install_dependencies
cd "$FIXTURE_ROOT"
[[ "$(dotnet --version)" == 10.0.777 ]]
'''
        return self.shell(script, {
            "FIXTURE_ROOT": self.work.as_posix(), "PACKAGE_SCRIPT": package_script,
            "REQUIRE_SDK_DEPS": "1" if require_sdk_deps else "0",
            "FOREIGN_CWD": "1" if foreign_cwd else "0",
            "RELATIVE_SDK_ROOT": "1" if relative_sdk_root else "0",
        })

    def test_debian_installs_the_pinned_sdk_without_a_channel_alias(self) -> None:
        result = self.bootstrap("scripts/package-debian.sh")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_rpm_replaces_an_incompatible_distribution_sdk(self) -> None:
        result = self.bootstrap("scripts/package-rhel.sh")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_rpm_provisions_native_dependencies_before_the_manual_sdk(self) -> None:
        result = self.bootstrap("scripts/package-rhel.sh", require_sdk_deps=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_sdk_verification_uses_the_repository_instead_of_the_callers_directory(self) -> None:
        result = self.bootstrap("scripts/package-debian.sh", foreign_cwd=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_relative_sdk_root_survives_the_package_working_directory_change(self) -> None:
        result = self.bootstrap("scripts/package-debian.sh", foreign_cwd=True, relative_sdk_root=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_keep_mode_uses_the_explicit_fork_version_without_checkout(self) -> None:
        for package_script in ("scripts/package-debian.sh", "scripts/package-rhel.sh"):
            with self.subTest(package_script=package_script):
                source = (ROOT / package_script).read_text(encoding="utf-8")
                target_script = self.work / package_script
                target_script.parent.mkdir(parents=True, exist_ok=True)
                target_script.write_text(source.rsplit('main "$@"', 1)[0], encoding="utf-8")
                script = r'''
cd "$FIXTURE_ROOT"
source "$PACKAGE_SCRIPT"
FORK_VERSION=0.0.0.0
apply_channel_or_keep keep
[[ "$VERSION" == 0.0.0.0 ]]
'''
                result = self.shell(script, {"FIXTURE_ROOT": self.work.as_posix(), "PACKAGE_SCRIPT": package_script})
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class PackageZipIdentity(ShellFixture):
    def variables(self, target: str, arch: str, aot: bool = False) -> dict[str, str]:
        script = workflow_step("package-zip.yml", "package", step_id="package-vars")
        script = script.replace("${{ matrix.arch }}", arch)
        output = self.work / "output"
        output.write_text("", encoding="utf-8")
        result = self.shell(script, {
            "INPUT_TARGET": target, "INPUT_IS_AOT": "true" if aot else "false",
            "Target": "windows" if target == "windows-desktop" else target,
            "Arch": "64" if arch == "x64" else arch, "GITHUB_OUTPUT": output.as_posix(),
        })
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return dict(line.split("=", 1) for line in output.read_text().splitlines())

    def test_non_aot_packages_keep_the_existing_release_asset_names(self) -> None:
        cases = (
            ("linux", "x64", "v2rayN-linux-64.zip"),
            ("linux", "arm64", "v2rayN-linux-arm64.zip"),
            ("macos", "x64", "v2rayN-macos-64.zip"),
            ("macos", "arm64", "v2rayN-macos-arm64.zip"),
            ("windows", "x64", "v2rayN-windows-64.zip"),
            ("windows", "arm64", "v2rayN-windows-arm64.zip"),
            ("windows-desktop", "x64", "v2rayN-windows-64-desktop.zip"),
            ("windows-desktop", "arm64", "v2rayN-windows-arm64-desktop.zip"),
        )
        for target, arch, expected in cases:
            with self.subTest(target=target, arch=arch):
                values = self.variables(target, arch)
                self.assertEqual(values["final_package_file"], expected)
                self.assertEqual(values["build_artifact_name"], arch)

    def test_upstream_aot_artifacts_have_distinct_names(self) -> None:
        values = self.variables("windows-desktop", "arm64", aot=True)
        self.assertEqual(values["final_package_file"], "v2rayN-windows-arm64-desktop-aot.zip")
        self.assertEqual(values["build_artifact_name"], "arm64-aot")

    @unittest.skipUnless(shutil.which("dotnet"), "the pinned .NET SDK is required")
    def test_windows_x86_matrix_stamps_the_release_tag_in_both_flavors(self) -> None:
        workflow = yaml.safe_load((ROOT / ".github/workflows/build-windows-x86.yml").read_text(encoding="utf-8"))
        job = workflow["jobs"]["package-x86"]
        release_tag = "8.0.5.42"
        fork_version = job.get("env", {}).get("FORK_VERSION", "").replace("${{ inputs.release_tag }}", release_tag)
        matrix = job["strategy"]["matrix"]["include"]
        self.assertCountEqual([build["flavor"] for build in matrix], ["wpf", "desktop"])
        for build in matrix:
            with self.subTest(flavor=build["flavor"]):
                properties_file = self.work / f"{build['flavor']}-properties.json"
                result = subprocess.run(
                    ["dotnet", "msbuild", build["project"], "-nologo", "-getProperty:AssemblyVersion,FileVersion",
                     f"-getResultOutputFile:{properties_file}",
                     "-p:RuntimeIdentifier=win-x86", "-p:SelfContained=true", "-p:EnableWindowsTargeting=true"],
                    cwd=ROOT, env=dict(os.environ, FORK_VERSION=fork_version),
                    capture_output=True, text=True, encoding="utf-8", timeout=60,
                )
                self.assertEqual(0, result.returncode, result.stdout + result.stderr)
                properties = json.loads(properties_file.read_text(encoding="utf-8-sig"))["Properties"]
                self.assertEqual({"AssemblyVersion": release_tag, "FileVersion": release_tag}, properties)


class NativePackageVersionResolution(ShellFixture):
    def resolve(self, packager: str, fork_version: str, requested: str = "") -> subprocess.CompletedProcess[str]:
        source = (ROOT / "scripts" / f"package-{packager}.sh").read_text(encoding="utf-8")
        script = self.work / "package-debian.sh"
        script.write_text(source.rsplit('main "$@"', 1)[0], encoding="utf-8", newline="\n")
        return self.shell(r'''
source "$PACKAGE_SCRIPT"
git() { return 1; }
if [[ -n "$REQUESTED_VERSION" ]]; then
  parse_args "$REQUESTED_VERSION"
else
  parse_args --buildfrom 3
fi
resolve_version
printf 'resolved=%s\n' "$VERSION"
''', {
            "PACKAGE_SCRIPT": script.as_posix(), "FORK_VERSION": fork_version,
            "REQUESTED_VERSION": requested,
        })

    def test_release_identity_survives_unavailable_git(self) -> None:
        for packager in ("debian", "rhel"):
            with self.subTest(packager=packager):
                result = self.resolve(packager, "7.25.6.42")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("resolved=7.25.6.42", result.stdout.splitlines())

    def test_conflicting_release_identities_fail_instead_of_packaging_another_version(self) -> None:
        for packager in ("debian", "rhel"):
            with self.subTest(packager=packager):
                result = self.resolve(packager, "7.25.6.42", "7.25.6.41")
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("7.25.6.41", result.stderr)
                self.assertIn("7.25.6.42", result.stderr)

    def test_development_identity_survives_unavailable_git(self) -> None:
        for packager in ("debian", "rhel"):
            with self.subTest(packager=packager):
                result = self.resolve(packager, "0.0.0.0")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("resolved=0.0.0.0", result.stdout.splitlines())


@unittest.skipIf(os.name == "nt", "The container's POSIX sh is exercised on Linux")
class NativePackageWorkflow(ShellFixture):
    def invoke(self, job_name: str, tag: str) -> subprocess.CompletedProcess[str]:
        jobs = yaml.safe_load((ROOT / ".github/workflows/build-linux.yml").read_text())["jobs"]
        job = jobs[job_name]
        step = next(s for s in job["steps"] if s.get("name", "").startswith("Package "))
        package_script = self.work / "scripts" / ("package-debian.sh" if job_name == "deb" else "package-rhel.sh")
        package_script.parent.mkdir(exist_ok=True)
        package_script.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$INVOCATION_OUTPUT"\n', encoding="utf-8")
        package_script.chmod(0o755)
        command = self.work / "package-step.sh"
        command.write_text(step["run"], encoding="utf-8")
        shell = step.get("shell", job.get("defaults", {}).get("run", {}).get("shell", "sh"))
        return subprocess.run(
            [shell, "-e", command.as_posix()], cwd=self.work,
            env=dict(os.environ, RELEASE_TAG=tag, INVOCATION_OUTPUT=str(self.work / "arguments")),
            capture_output=True, text=True, timeout=30,
        )

    def test_release_tag_reaches_both_native_packagers(self) -> None:
        for job in ("deb", "rpm"):
            with self.subTest(job=job):
                result = self.invoke(job, "7.25.6.42")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual((self.work / "arguments").read_text().splitlines(),
                                 ["7.25.6.42", "--arch", "all"])

    def test_development_packaging_keeps_the_current_source(self) -> None:
        for job in ("deb", "rpm"):
            with self.subTest(job=job):
                result = self.invoke(job, "")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stderr, "")
                self.assertEqual((self.work / "arguments").read_text().splitlines(),
                                 ["--buildfrom", "3", "--arch", "all"])


class DebianStartupGate(ShellFixture):
    def run_startup(self, rc: int, database: str, *, system: str = "debian:12") -> subprocess.CompletedProcess[str]:
        startup_step = workflow_step("verify-compat.yml", "deb-install", name="Start the application headless")
        startup_step = startup_step.replace("/tmp/v2rayn.log", '"$FIXTURE_LOG"')
        stubs = r'''
timeout() {
  case "$DATABASE" in
    fresh) cp "$DATABASE_FIXTURE" "$DEBIAN_DB_PATH" ;;
    empty) : > "$DEBIAN_DB_PATH" ;;
  esac
  return "$STARTUP_EXIT"
}
find() {
  if [[ -e "$DEBIAN_DB_PATH" ]]; then printf '%s\n' "$DEBIAN_DB_PATH"; fi
}
'''
        with tempfile.TemporaryDirectory(dir=self.work) as directory:
            trial = Path(directory)
            database_fixture = trial / "fixture.db"
            with closing(sqlite3.connect(database_fixture)) as connection:
                connection.execute("CREATE TABLE profiles (id INTEGER PRIMARY KEY)")
                connection.commit()
            database_path = trial / "guiNDB.db"
            if database == "preexisting":
                shutil.copyfile(database_fixture, database_path)
            return self.shell(stubs + startup_step, {
                "SYSTEM": system, "DEBIAN_DB_PATH": database_path.as_posix(),
                "DATABASE": database, "DATABASE_FIXTURE": database_fixture.as_posix(),
                "STARTUP_EXIT": str(rc), "FIXTURE_LOG": (trial / "app.log").as_posix(),
            })

    def test_debian_requires_the_application_to_survive_the_timeout(self) -> None:
        result = self.run_startup(0, "fresh")
        self.assertNotEqual(0, result.returncode, result.stdout + result.stderr)

    def test_debian_requires_a_nonempty_database(self) -> None:
        for database in ("missing", "empty"):
            with self.subTest(database=database):
                result = self.run_startup(124, database)
                self.assertNotEqual(0, result.returncode, result.stdout + result.stderr)

    def test_debian_rejects_a_database_present_before_launch(self) -> None:
        result = self.run_startup(124, "preexisting")
        self.assertNotEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertNotIn("exit code:", result.stdout)

    def test_debian_accepts_a_full_startup_with_a_new_database(self) -> None:
        result = self.run_startup(124, "fresh")
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    def test_ubuntu_retains_its_existing_startup_check(self) -> None:
        result = self.run_startup(124, "missing", system="ubuntu:22.04")
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)


@unittest.skipUnless(shutil.which("dpkg-deb") and shutil.which("dpkg-architecture"),
                     "Native Debian packaging tools are required")
class DebianMetadataGate(ShellFixture):
    def setUp(self) -> None:
        super().setUp()
        self.dist = self.work / "dist/deb"
        self.dist.mkdir(parents=True)
        self.build_package("64", "amd64")
        self.build_package("arm64", "arm64")

    def build_package(self, asset_arch: str, architecture: str, version: str = "7.25.6.42",
                      package: str = "v2rayn") -> Path:
        stage = self.work / f"stage-{asset_arch}"
        (stage / "DEBIAN").mkdir(parents=True, exist_ok=True)
        (stage / "DEBIAN/control").write_text(
            f"Package: {package}\nVersion: {version}\nArchitecture: {architecture}\n"
            "Maintainer: Test <test@example.invalid>\nDescription: Metadata fixture\n",
            encoding="utf-8",
        )
        archive = self.dist / f"v2rayN-linux-{asset_arch}.deb"
        subprocess.run(["dpkg-deb", "-Zgzip", "--root-owner-group", "--build", str(stage), str(archive)],
                       check=True, capture_output=True)
        return archive

    def publish(self, expected: str = "7.25.6.42",
                fork_version: str = "0.0.0.0") -> tuple[subprocess.CompletedProcess[str], bool]:
        # Execute the real steps between collection and the artifact upload.
        job = yaml.safe_load((ROOT / ".github/workflows/build-linux.yml").read_text())["jobs"]["deb"]
        collected = False
        result = subprocess.CompletedProcess([], 0, "", "")
        for step in job["steps"]:
            if step.get("name") == "Collect DEBs into workspace":
                collected = True
                continue
            if not collected:
                continue
            if step.get("uses", "").startswith("actions/upload-artifact@"):
                return result, True
            if "run" in step:
                result = self.shell(step["run"], {
                    "GITHUB_WORKSPACE": self.work.as_posix(), "RELEASE_TAG": expected,
                    "FORK_VERSION": fork_version,
                }, ROOT)
                if result.returncode:
                    return result, False
        self.fail("The Debian job has no artifact upload")

    def test_matching_metadata_for_both_architectures_can_reach_upload(self) -> None:
        result, uploaded = self.publish()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(uploaded, result.stdout + result.stderr)

    def test_wrong_version_on_either_architecture_blocks_upload(self) -> None:
        for asset, architecture in (("64", "amd64"), ("arm64", "arm64")):
            with self.subTest(architecture=architecture):
                self.build_package(asset, architecture, "0.0.0")
                result, uploaded = self.publish()
                self.assertFalse(uploaded, result.stdout)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("0.0.0", result.stderr)
                self.build_package(asset, architecture)

    def test_missing_arm64_package_blocks_upload(self) -> None:
        (self.dist / "v2rayN-linux-arm64.deb").unlink()
        result, uploaded = self.publish()
        self.assertFalse(uploaded, result.stdout)
        self.assertNotEqual(result.returncode, 0)

    def test_wrong_architecture_blocks_upload(self) -> None:
        self.build_package("arm64", "amd64")
        result, uploaded = self.publish()
        self.assertFalse(uploaded, result.stdout)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Architecture", result.stderr)

    def test_corrupt_package_blocks_upload(self) -> None:
        (self.dist / "v2rayN-linux-arm64.deb").write_bytes(b"not a Debian archive")
        result, uploaded = self.publish()
        self.assertFalse(uploaded, result.stdout)
        self.assertNotEqual(result.returncode, 0)

    def test_unexpected_package_blocks_upload(self) -> None:
        self.build_package("extra", "amd64")
        result, uploaded = self.publish()
        self.assertFalse(uploaded, result.stdout)
        self.assertNotEqual(result.returncode, 0)

    def test_wrong_package_identity_blocks_upload(self) -> None:
        self.build_package("arm64", "arm64", package="unrelated")
        result, uploaded = self.publish()
        self.assertFalse(uploaded, result.stdout)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Package", result.stderr)

    def test_empty_expected_version_blocks_upload(self) -> None:
        result, uploaded = self.publish("", "")
        self.assertFalse(uploaded, result.stdout)
        self.assertNotEqual(result.returncode, 0)

    def test_development_packages_are_checked_against_the_development_version(self) -> None:
        self.build_package("64", "amd64", "0.0.0.0")
        self.build_package("arm64", "arm64", "0.0.0.0")
        result, uploaded = self.publish("")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(uploaded, result.stdout + result.stderr)

    def test_production_packager_embeds_the_explicit_version_on_both_architectures(self) -> None:
        source = (ROOT / "scripts/package-debian.sh").read_text(encoding="utf-8")
        script = self.work / "package-debian.sh"
        script.write_text(source.rsplit('main "$@"', 1)[0], encoding="utf-8", newline="\n")
        result = self.shell(r'''
source "$PACKAGE_SCRIPT"
git() { return 1; }
stage_runtime_assets() { :; }
resolve_version
PROJECT="$FIXTURE_ROOT/project/Desktop.csproj"
OUTPUT_DIR="$FIXTURE_ROOT/output"
mkdir -p "$OUTPUT_DIR"
for spec in x64:linux-x64:amd64 arm64:linux-arm64:arm64; do
  IFS=: read -r short rid architecture <<< "$spec"
  publish="$FIXTURE_ROOT/project/bin/Release/net10.0/$rid/publish"
  mkdir -p "$publish"
  printf 'fixture\n' > "$publish/payload.txt"
  package_binary "$short" "$rid" "$architecture"
done
''', {
            "PACKAGE_SCRIPT": script.as_posix(), "FIXTURE_ROOT": self.work.as_posix(),
            "FORK_VERSION": "7.25.6.42",
        })
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for architecture in ("amd64", "arm64"):
            archive = self.work / f"output/v2rayn_7.25.6.42_{architecture}.deb"
            result = subprocess.run(["dpkg-deb", "--field", str(archive), "Version"],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "7.25.6.42")


class FinalizerContract(ShellFixture):
    def setUp(self) -> None:
        super().setUp()
        self.origin = self.work / "origin"
        self.origin.mkdir()
        git(self.origin, "init", "--quiet")
        self.list_path = self.origin / "scripts/fork/expected-release-assets.txt"
        self.list_path.parent.mkdir(parents=True)
        for tag, text in (("7.25.6.1", catalog(DESKTOP)), ("7.25.6.2", catalog(DESKTOP + WEB)),
                          ("7.25.6.3", "# Empty contract\n")):
            self.list_path.write_text(text, encoding="utf-8", newline="\n")
            git(self.origin, "add", ".")
            git(self.origin, "commit", "--quiet", "-m", "fixture")
            git(self.origin, "tag", tag)
        git(self.origin, "rm", "--quiet", "scripts/fork/expected-release-assets.txt")
        git(self.origin, "commit", "--quiet", "-m", "missing contract")
        git(self.origin, "tag", "7.25.6.4")
        self.repo = self.work / "checkout"
        subprocess.run(["git", "clone", "--quiet", str(self.origin), str(self.repo)], check=True, capture_output=True)
        git(self.repo, "checkout", "--quiet", "7.25.6.2")
        self.bin = self.work / "bin"
        self.bin.mkdir()
        (self.work / "gh.py").write_text(GH_STUB, encoding="utf-8", newline="\n")
        for name, body in (("gh", '#!/bin/sh\nexec "$GH_PYTHON" "$GH_SCRIPT" "$@"\n'),
                           ("sleep", "#!/bin/sh\nexit 0\n")):
            path = self.bin / name
            path.write_text(body, encoding="utf-8", newline="\n")
            path.chmod(0o755)

    def pick(self, tag: str, present: list[dict[str, str]], second: list[dict[str, str]] | None = None):
        release = {"tagName": tag, "isPrerelease": True, "isDraft": False, "assets": present}
        (self.work / "releases.json").write_text(json.dumps([release]), encoding="utf-8")
        if second is not None:
            (self.work / "second-assets.json").write_text(json.dumps(second), encoding="utf-8")
        output = self.work / "output"
        output.write_text("", encoding="utf-8")
        script = workflow_step("finalize-release.yml", "finalize", step_id="pick").replace("${{ inputs.tag }}", tag)
        prefix = 'if command -v cygpath >/dev/null 2>&1; then GH_BIN="$(cygpath -u "$GH_BIN")"; fi\nexport PATH="$GH_BIN:$PATH"\n'
        result = self.shell(prefix + script, {
            "GH_FIXTURE": self.work.as_posix(), "GH_PYTHON": Path(sys.executable).as_posix(),
            "GH_SCRIPT": (self.work / "gh.py").as_posix(), "GH_BIN": self.bin.as_posix(),
            "GITHUB_OUTPUT": output.as_posix(), "SETTLE_MINUTES": "0",
        }, self.repo)
        values = dict(line.split("=", 1) for line in output.read_text().splitlines() if "=" in line)
        return result, values

    def test_old_release_uses_its_tagged_desktop_contract(self) -> None:
        result, values = self.pick("7.25.6.1", assets(DESKTOP))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(values.get("ready"), "true", result.stdout)

    def test_new_release_waits_for_webapi_assets(self) -> None:
        result, values = self.pick("7.25.6.2", assets(DESKTOP))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(values.get("ready"), "false", result.stdout)

    def test_new_release_waits_for_the_manifest_signature(self) -> None:
        present = [a for a in assets(DESKTOP + WEB) if a["name"] != "WebAPI-update.json.sig"]
        result, values = self.pick("7.25.6.2", present)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(values.get("ready"), "false", result.stdout)

    def test_complete_new_release_is_ready(self) -> None:
        result, values = self.pick("7.25.6.2", assets(DESKTOP + WEB))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(values.get("ready"), "true", result.stdout)

    def test_empty_contract_fails_closed(self) -> None:
        result, _ = self.pick("7.25.6.3", assets(DESKTOP + WEB))
        self.assertNotEqual(result.returncode, 0, result.stdout)

    def test_missing_contract_fails_closed(self) -> None:
        result, _ = self.pick("7.25.6.4", assets(DESKTOP + WEB))
        self.assertNotEqual(result.returncode, 0, result.stdout)

    def test_unknown_tag_fails_closed(self) -> None:
        result, _ = self.pick("7.25.6.9", assets(DESKTOP + WEB))
        self.assertNotEqual(result.returncode, 0, result.stdout)

    def test_settle_recheck_retains_the_tagged_signature_contract(self) -> None:
        second = [a for a in assets(DESKTOP + WEB) if a["name"] != "WebAPI-update.json.sig"]
        result, values = self.pick("7.25.6.2", assets(DESKTOP + WEB, recent=True), second)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(values.get("ready"), "false", result.stdout)


class MacCoreRuntimeGate(ShellFixture):
    def run_cores(self, reject_mihomo: bool, missing: str = "") -> subprocess.CompletedProcess[str]:
        for relative in ("xray/xray", "sing_box/sing-box", "mihomo/mihomo"):
            if relative == missing:
                continue
            target = self.work / "v2rayN.app/Contents/MacOS/bin" / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            rejects_cpu = reject_mihomo and relative == "mihomo/mihomo"
            message = "AMD64 processors with v3 microarchitecture support" if rejects_cpu else "fixture core version"
            target.write_text(
                f"#!/usr/bin/env bash\nprintf '%s\\n' '{message}'\nexit {int(rejects_cpu)}\n",
                encoding="utf-8", newline="\n",
            )
        script = workflow_step("verify-macos.yml", "package", name="Run every bundled core on this macOS")
        script = script.replace("${{ matrix.exec_prefix }}", "prefix_stub")
        return self.shell('prefix_stub() { "$@"; }\nsw_vers() { echo 15.8.2; }\n' + script, {})

    def test_cpu_refusal_is_a_failed_core_startup(self) -> None:
        result = self.run_cores(reject_mihomo=True)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("::error::bin/mihomo/mihomo cannot run", result.stdout)

    def start_application(self, body: str) -> subprocess.CompletedProcess[str]:
        target = self.work / "v2rayN.app/Contents/MacOS/v2rayN"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8", newline="\n")
        target.chmod(0o755)
        script = workflow_step("verify-macos.yml", "package", name="Start the application")
        script = script.replace("/tmp/v2rayn.log", "v2rayn.log")
        return self.shell('sleep() { command sleep 1; }\nsw_vers() { echo 15.8.2; }\n' + script, {})

    def test_an_application_that_does_not_stay_up_blocks_the_package(self) -> None:
        for body in ("kill -KILL $$", "exit 0"):
            with self.subTest(body=body):
                result = self.start_application(body)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("::error::the application exited", result.stdout)

    def test_an_application_that_stays_up_passes(self) -> None:
        result = self.start_application("exec sleep 20")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("still running after 30 seconds", result.stdout)

    def test_a_missing_core_blocks_the_package(self) -> None:
        result = self.run_cores(reject_mihomo=False, missing="sing_box/sing-box")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("::error::bin/sing_box/sing-box is missing", result.stdout)

    def test_all_three_successful_core_startups_pass(self) -> None:
        result = self.run_cores(reject_mihomo=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for relative in ("bin/xray/xray", "bin/sing_box/sing-box", "bin/mihomo/mihomo"):
            self.assertIn(f"runs    {relative}:", result.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
