"""Build a net8.0 source selection and verify its local package restore."""

import json
import shutil
import xml.etree.ElementTree as xml
import zipfile
from pathlib import Path
from typing import TypedDict

from local_tools import run
from release import Target, require


class DotnetSdk(TypedDict):
    """Select the installed .NET 8 feature band for packaging and consumption."""

    version: str
    rollForward: str


class GlobalConfiguration(TypedDict):
    """The global.json file shared by the disposable projects."""

    sdk: DotnetSdk


def project(directory: Path, name: str, version: str, consumer: bool, assembly: str = "") -> None:
    """Generate inert project metadata. Never open an upstream MSBuild project."""
    directory.mkdir()
    root = xml.Element("Project", Sdk="Microsoft.NET.Sdk")
    properties = xml.SubElement(root, "PropertyGroup")
    xml.SubElement(properties, "TargetFramework").text = "net8.0"
    xml.SubElement(properties, "NuGetAudit").text = "false"
    xml.SubElement(properties, "UseSharedCompilation").text = "false"
    if consumer:
        xml.SubElement(properties, "PackageId").text = f"{name}.LocalConsumer"
        xml.SubElement(properties, "OutputType").text = "Exe"
        references = xml.SubElement(root, "ItemGroup")
        xml.SubElement(references, "PackageReference", Include=name, Version=f"[{version}]")
        (directory / "Program.cs").write_text("return 0;\n", encoding="utf-8")
    else:
        xml.SubElement(properties, "PackageId").text = name
        xml.SubElement(properties, "AssemblyName").text = assembly or name
        xml.SubElement(properties, "RootNamespace").text = assembly or name
        xml.SubElement(properties, "Version").text = version
        xml.SubElement(properties, "ImplicitUsings").text = "enable"
        xml.SubElement(properties, "Nullable").text = "enable"
        xml.SubElement(properties, "AllowUnsafeBlocks").text = "true"

    xml.ElementTree(root).write(directory / "Sdk.csproj", encoding="utf-8")


def package(target: Target, version: str, work: Path, output: Path) -> Path:
    """Pack using an empty feed, then build a consumer with only this package."""
    config = work / "NuGet.Config"
    config.write_text("<configuration><packageSources><clear/></packageSources></configuration>",
                      encoding="utf-8")

    for filename in ("Directory.Build.props", "Directory.Build.targets", "Directory.Packages.props"):
        (work / filename).write_text("<Project/>", encoding="utf-8")

    sdk: GlobalConfiguration = {"sdk": {"version": "8.0.100", "rollForward": "latestFeature"}}
    (work / "global.json").write_text(json.dumps(sdk), encoding="utf-8")

    source = work / "library"
    assembly_name = target.scope or target.name
    project(source, target.name, version, consumer=False, assembly=assembly_name)

    for filename in target.files:
        shutil.copyfile(target.source / filename, source / filename)

    feed = work / "feed"
    feed.mkdir()
    run(source, "dotnet", "restore", "--configfile", str(config), "--source", str(feed))
    run(source, "dotnet", "pack", "--no-restore", "-c", "Release", "-o", str(feed))

    archive = feed / f"{target.name}.{version}.nupkg"

    with zipfile.ZipFile(archive) as package_file:
        assembly = package_file.read(f"lib/net8.0/{assembly_name}.dll")
        metadata = xml.fromstring(package_file.read(f"{target.name}.nuspec"))
        require(metadata.findtext(".//{*}id") == target.name, "wrong NuGet package name")
        require(metadata.findtext(".//{*}version") == version, "wrong NuGet package version")

    consumer = work / "consumer"
    project(consumer, target.name, version, consumer=True)
    run(consumer, "dotnet", "restore", "--configfile", str(config), "--source", str(feed))
    run(consumer, "dotnet", "build", "--no-restore", "-c", "Release")
    installed = consumer / "bin" / "Release" / "net8.0" / f"{assembly_name}.dll"
    require(installed.read_bytes() == assembly, "NuGet consumer received different bytes")

    return shutil.copyfile(archive, output / archive.name)
