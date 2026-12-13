"""Check the fork's SQLite override using evaluated MSBuild items."""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[3]
SQLITE = "SQLite"


@unittest.skipUnless(shutil.which("dotnet"), "the pinned .NET SDK is required")
class SqliteProviderTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        shutil.copyfile(ROOT / "v2rayN/Directory.Build.targets", self.directory / "Directory.Build.targets")

    def declare_upstream_pin(self, version):
        item = f'<PackageVersion Include="{SQLITE}" Version="{version}" />' if version else ""
        (self.directory / "Directory.Packages.props").write_text(
            f"""<Project>
  <PropertyGroup>
    <ManagePackageVersionsCentrally>true</ManagePackageVersionsCentrally>
    <CentralPackageTransitivePinningEnabled>true</CentralPackageTransitivePinningEnabled>
  </PropertyGroup>
  <ItemGroup>
    {item}
  </ItemGroup>
</Project>""",
            encoding="utf-8",
        )

    def create_project(self, name, items=""):
        directory = self.directory / name
        directory.mkdir(exist_ok=True)
        project = directory / f"{name}.csproj"
        project.write_text(
            '<Project Sdk="Microsoft.NET.Sdk">'
            '<PropertyGroup><TargetFramework>net10.0</TargetFramework></PropertyGroup>'
            f"<ItemGroup>{items}</ItemGroup></Project>",
            encoding="utf-8",
        )
        return project

    def evaluate(self, project):
        with tempfile.TemporaryDirectory(dir=self.directory) as directory:
            items_file = Path(directory) / "items.json"
            run = subprocess.run(
                ["dotnet", "msbuild", str(project), "-nologo", "-getItem:PackageReference,PackageVersion",
                 f"-getResultOutputFile:{items_file}"],
                cwd=ROOT,
                text=True,
                encoding="utf-8",
                capture_output=True,
                timeout=45,
            )
            self.assertEqual(0, run.returncode, run.stdout + run.stderr)
            evaluated = json.loads(items_file.read_text(encoding="utf-8-sig"))["Items"]
        return [item["Identity"] for item in evaluated["PackageReference"]], evaluated["PackageVersion"]

    def test_service_lib_upgrades_the_upstream_pin_to_3_55_0(self):
        self.declare_upstream_pin("3.54.1")
        service_lib = self.create_project("ServiceLib", f'<PackageReference Include="{SQLITE}" />')
        packages, versions = self.evaluate(service_lib)
        self.assertEqual([SQLITE], packages)
        self.assertEqual(["3.55.0"], [item["Version"] for item in versions if item["Identity"] == SQLITE])

    def test_leaves_newer_upstream_pins_alone(self):
        for sqlite_version in ("3.55.0", "3.55.1", "3.56.0"):
            with self.subTest(sqlite_version=sqlite_version):
                self.declare_upstream_pin(sqlite_version)
                service_lib = self.create_project("ServiceLib", f'<PackageReference Include="{SQLITE}" />')
                packages, versions = self.evaluate(service_lib)
                self.assertEqual([SQLITE], packages)
                self.assertEqual([sqlite_version], [item["Version"] for item in versions if item["Identity"] == SQLITE])

    def test_does_not_add_a_package_reference_to_unrelated_projects(self):
        self.declare_upstream_pin("3.54.1")
        packages, _ = self.evaluate(self.create_project("Other"))
        self.assertEqual([], packages)

    def test_transitive_consumer_restores_the_new_sqlite_package(self):
        self.declare_upstream_pin("3.54.1")
        self.create_project("ServiceLib", f'<PackageReference Include="{SQLITE}" />')
        consumer = self.create_project("Consumer", '<ProjectReference Include="../ServiceLib/ServiceLib.csproj" />')
        feed = self.directory / "feed"
        feed.mkdir()
        for version in ("3.54.1", "3.55.0"):
            with ZipFile(feed / f"{SQLITE}.{version}.nupkg", "w") as package:
                package.writestr(
                    f"{SQLITE}.nuspec",
                    f"<package><metadata><id>{SQLITE}</id><version>{version}</version>"
                    "<authors>Test</authors><description>Offline test package</description></metadata></package>",
                )
                package.writestr("lib/net10.0/_._", "")
        run = subprocess.run(
            ["dotnet", "restore", str(consumer), "--source", str(feed),
             "--packages", str(self.directory / "packages"), "-p:NuGetAudit=false"],
            cwd=ROOT,
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=90,
        )
        self.assertEqual(0, run.returncode, run.stdout + run.stderr)
        assets = json.loads((consumer.parent / "obj/project.assets.json").read_text(encoding="utf-8"))
        packages = [name for name, details in assets["libraries"].items() if details["type"] == "package"]
        self.assertEqual(["SQLite/3.55.0"], packages)


if __name__ == "__main__":
    unittest.main()
