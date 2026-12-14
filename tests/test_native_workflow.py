"""Run real workflow Bash behind closed-PATH native/credential stubs."""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import unittest

import yaml

from helper_support import Fixture, ROOT, original, source
import native


WORKFLOW = ROOT / ".github/workflows/release.yml"
PRODUCT = "RTF2TEXT"
CONTENTS = native.BUNDLE / "Contents"

STUB = r'''#!PYTHON
import base64, json, os, pathlib, plistlib, shutil, sys
tool = pathlib.Path(sys.argv[0]).name
args = sys.argv[1:]
with open(os.environ["NATIVE_LOG"], "a") as stream:
    stream.write(json.dumps([tool, *args]) + "\n")
if os.environ.get("FAIL_TOOL") == tool:
    sys.exit(23)
contents = pathlib.Path("RTF2TEXT.4dbase/Plugins/RTF2TEXT.bundle/Contents")
if tool in ("python", "python3"):
    if args and args[0].endswith("release.py"):
        assert os.environ["GH_TOKEN"] == "offline-only"
        assert os.environ["GITHUB_REPOSITORY"] == "miyako/4d-plugin-RTF2TEXT"
        assert args[2:4] == ["--sha", os.environ["GITHUB_SHA"]]
        if args[1] == "publish":
            assert args[4:] == [f"RTF2TEXT-{os.environ['VERSION']}.zip",
                                f"RTF2TEXT-{os.environ['VERSION']}.dmg"]
        if os.environ.get("FAIL_PUBLICATION") or (
                args[1] == "preflight" and os.environ.get("FAIL_PREFLIGHT")):
            sys.exit(9)
    else:
        os.execv(sys.executable, [sys.executable, *args])
elif tool == "xcodebuild":
    assert os.environ["RTF2TEXT_MANUAL_RELEASE"] == "1"
    assert args == ["-project", "RTF2TEXT.xcodeproj", "-target", "RTF2TEXT",
                    "-configuration", "Default", "ARCHS=arm64 x86_64", "ONLY_ACTIVE_ARCH=NO",
                    "MACOSX_DEPLOYMENT_TARGET=11.0", "CODE_SIGNING_ALLOWED=NO",
                    "CONFIGURATION_BUILD_DIR=" + str(pathlib.Path.cwd() / "RTF2TEXT.4dbase/Plugins"), "build"]
    for relative in ("MacOS/RTF2TEXT", "Info.plist", "Resources/manifest.json",
                     "Resources/constants.xlf", "Resources/English.lproj/InfoPlist.strings",
                     "_CodeSignature/CodeResources"):
        assert not (contents / relative).exists(), relative
    if not os.environ.get("STALE_BUILD"):
        (contents / "MacOS").mkdir(parents=True, exist_ok=True)
        (contents / "MacOS/RTF2TEXT").write_bytes(b"fresh-macos")
        (contents / "Info.plist").write_bytes(plistlib.dumps({
            "CFBundleShortVersionString": os.environ["SOURCE_VERSION"]
        }, fmt=plistlib.FMT_BINARY))
        (contents / "Resources/English.lproj").mkdir(parents=True, exist_ok=True)
        (contents / "Resources/English.lproj/InfoPlist.strings").write_bytes(
            pathlib.Path("English.lproj/InfoPlist.strings").read_text().encode("utf-16"))
        for resource in ("manifest.json", "constants.xlf"):
            shutil.copyfile(resource, contents / "Resources" / resource)
        db = pathlib.Path("build/XCBuildData")
        db.mkdir(parents=True, exist_ok=True)
        for name in ("build.db", "build.db-wal", "build.db-shm"):
            (db / name).write_bytes(b"fresh-database")
elif tool == "lipo":
    print(os.environ.get("DYLIB_ARCHES" if args[-1].endswith(".dylib") else "ARCHES",
                         "arm64 x86_64"))
elif tool == "base64":
    pathlib.Path(args[args.index("-o") + 1]).write_bytes(base64.b64decode(sys.stdin.read()))
elif tool == "security":
    if args[0] == "find-identity":
        print("" if os.environ.get("MISSING_IDENTITY") else
              '  1) OFFLINE "Developer ID Application: Fixture"')
elif tool == "codesign":
    if "--verify" in args and os.environ.get("FAIL_VERIFY"):
        sys.exit(7)
    if "--verify" not in args:
        (contents / "_CodeSignature").mkdir(exist_ok=True)
        (contents / "_CodeSignature/CodeResources").write_bytes(b"fresh-signature")
elif tool in ("ditto", "hdiutil"):
    suffix = "zip" if tool == "ditto" else "dmg"
    assert args[-1] == f"RTF2TEXT-{os.environ['VERSION']}.{suffix}"
    pathlib.Path(args[-1]).write_bytes(b"offline-package")
elif tool == "xcrun":
    if args[:2] == ["notarytool", "submit"]:
        response = os.environ.get("NOTARY_JSON")
        print(response if response is not None else json.dumps(
            {"id": "offline-id", "status": os.environ.get("NOTARY_STATUS", "Accepted")}))
        sys.exit(int(os.environ.get("NOTARY_EXIT", "0")))
    elif args[:2] == ["stapler", "staple"]:
        sys.exit(int(os.environ.get("STAPLE_EXIT", "0")))
    else:
        assert args[:2] == ["notarytool", "store-credentials"], args
else:
    sys.exit("Unexpected stub: " + tool)
'''


class NativeWorkflowTests(Fixture):
    def setUp(self):
        super().setUp()
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        self.bin = self.root / "tools"
        self.bin.mkdir()
        self.log = self.root / "native.jsonl"
        for tool in ("python", "python3", "xcodebuild", "lipo", "base64",
                     "security", "codesign", "ditto", "hdiutil", "xcrun"):
            path = self.bin / tool
            path.write_text(STUB.replace("PYTHON", sys.executable))
            path.chmod(0o755)
        # No developer/credential tools or shell profiles are inherited.
        for tool in ("bash", "grep", "head", "sed", "mkdir", "cp", "shasum"):
            (self.bin / tool).symlink_to(shutil.which(tool))
        version = source.read(ROOT)
        self.env = {
            "PATH": str(self.bin), "HOME": str(self.checkout), "LC_ALL": "C",
            "RUNNER_TEMP": str(self.checkout), "NATIVE_LOG": str(self.log),
            "SOURCE_VERSION": version, "PRODUCT_NAME": PRODUCT, "BASE_DIR": "RTF2TEXT.4dbase",
            "MACOS_DEPLOYMENT_TARGET": "11.0", "VERSION": version,
            "KEYCHAIN_PATH": str(self.checkout / "offline.keychain"),
            "BUNDLE_PATH": str(native.BUNDLE), "GITHUB_ENV": str(self.checkout / "github-env"),
            "GITHUB_SHA": "a" * 40,
            # verify-signed-windows outputs and the signer's artifact (RUNNER_TEMP is the checkout here)
            "SIGNED_FILES": "\n".join(native.WINDOWS_NAMES),
            "SIGNED_MANIFEST": "\n".join(
                hashlib.sha256(b"fresh-windows" if name.endswith(".4DX") else b"signed-preserved").hexdigest()
                + "  winbuild/" + name for name in native.WINDOWS_NAMES),
            "SIGNED_ORIGINALS": str(self.checkout / "signed-windows/original"), "GH_TOKEN": "offline-only",
            "GITHUB_REPOSITORY": "miyako/4d-plugin-RTF2TEXT",
            "PYTHONDONTWRITEBYTECODE": "1", "POWERSHELL_TELEMETRY_OPTOUT": "1",
            "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
            "CERT_BASE64": "b2ZmbGluZQ==", "CERT_PASSWORD": "offline-only",
            "KEYCHAIN_PASSWORD": "offline-only", "APPLE_ID": "offline@example.invalid",
            "TEAM_ID": "OFFLINEONLY", "APP_PASSWORD": "offline-only",
        }
        shutil.copytree(ROOT / ".github/scripts", self.checkout / ".github/scripts",
                        ignore=shutil.ignore_patterns("__pycache__"))
        self.sources(self.checkout)
        self.assertEqual(source.read(self.checkout), version)
        for relative in ("manifest.json", "constants.xlf"):
            (self.checkout / relative).write_bytes(original(relative))
        self.jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
        for name in native.WINDOWS_NAMES:
            signed = self.checkout / "signed-windows/signed" / name
            signed.parent.mkdir(parents=True, exist_ok=True)
            signed.write_bytes(b"fresh-windows" if name.endswith(".4DX") else b"signed-preserved")
            if name.endswith(".dll"):
                unsigned = self.checkout / "signed-windows/original" / name
                unsigned.parent.mkdir(parents=True, exist_ok=True)
                unsigned.write_bytes(b"preserved")
        self.contents = self.checkout / CONTENTS
        self.protected = {}
        for relative in ("MacOS/runtime.dylib", "QuickLook/Thumbnail.png",
                         "Windows/RTF2TEXT.4DX",
                         "Resources/custom.txt"):
            path = self.contents / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"preserved")
            self.protected[path] = b"preserved"
        for name in native.WINDOWS_NAMES:
            path = self.checkout / "winbuild" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fresh-windows" if name.endswith(".4DX") else b"preserved")
            if name.endswith(".dll"):
                destination = self.contents / "Windows64" / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(b"preserved")
                self.protected[destination] = b"signed-preserved"
        for relative in native.FILES:
            path = self.checkout / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"stale")
        for relative in ("RTF2TEXT.4dbase/Plugins/Default/keep", "build/unrelated/keep",
                         "lib/Windows64/rtfconv.lib", "include/rtfconv.h"):
            path = self.checkout / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"preserved")
            self.protected[path] = b"preserved"

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def run_step(self, job, name, success=True):
        step = next(step for step in self.jobs[job]["steps"] if step.get("name") == name)
        script = step["run"]
        self.assertNotIn("${{", script, "Untrusted contexts must not be spliced into shell programs")
        self.assertEqual(step.get("shell", "bash"), "bash")
        command = ["/bin/bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script]
        result = subprocess.run(command, cwd=self.checkout, env=self.env,
                                capture_output=True, text=True, timeout=30)
        if success is True:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        elif success is False:
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def mac_step(self, name, success=True):
        return self.run_step("build-macos", name, success)

    def build(self):
        self.mac_step("build macOS plugin (universal)")

    def pipeline(self):
        for job in ("version", "build-macos"):
            for step in self.jobs[job]["steps"]:
                if "run" not in step:
                    continue
                result = self.run_step(job, step["name"], success=None)
                if result.returncode:
                    return result
        return result

    def test_complete_real_shell_pipeline_is_fresh_and_publishes_only_after_staple(self):
        result = self.pipeline()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.contents / "MacOS/RTF2TEXT").read_bytes(), b"fresh-macos")
        self.assertEqual((self.contents / "Windows64/RTF2TEXT.4DX").read_bytes(), b"fresh-windows")
        self.assertEqual((self.contents / "_CodeSignature/CodeResources").read_bytes(), b"fresh-signature")
        for path, data in self.protected.items():
            self.assertEqual(path.read_bytes(), data)
        calls = self.calls()
        index = lambda test: next(i for i, call in enumerate(calls) if test(call))
        xcode = index(lambda call: call[0] == "xcodebuild")
        sign = index(lambda call: call[0] == "codesign")
        package = index(lambda call: call[0] == "ditto")
        staple = index(lambda call: call[:3] == ["xcrun", "stapler", "staple"])
        publish = index(lambda call: call[0] == "python3" and "publish" in call)
        self.assertLess(xcode, sign)
        self.assertLess(sign, package)
        self.assertLess(package, staple)
        self.assertLess(staple, publish)
        self.assertEqual(sum(call[:3] == ["xcrun", "notarytool", "submit"] for call in calls), 2)
        self.assertTrue(all("--strict" in call and "--deep" in call for call in calls
                            if call[0] == "codesign" and "--verify" in call))

    def test_pipeline_uses_selected_source_version_not_the_intake_literal(self):
        before, version = self.env["VERSION"], "3.2.1"
        for path in source.SOURCE_PATHS:
            target = self.checkout / path
            target.write_bytes(target.read_bytes().replace(before.encode(), version.encode()))
        self.env.update(SOURCE_VERSION=version, VERSION=version)
        self.assertEqual(source.read(self.checkout), version)
        result = self.pipeline()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for suffix in ("zip", "dmg"):
            self.assertTrue((self.checkout / f"RTF2TEXT-{version}.{suffix}").is_file())

    def test_cleanup_error_never_reaches_xcode(self):
        path = self.contents / "Info.plist"
        path.unlink()
        path.mkdir()
        self.mac_step("build macOS plugin (universal)", success=False)
        self.assertFalse(any(call[0] == "xcodebuild" for call in self.calls()))

    def test_exact_legacy_phase_gate_is_hosted_only_and_never_touches_archives(self):
        project = (ROOT / source.PROJECT).read_text()
        literal = re.search(r'shellScript = ("(?:\\.|[^"\\])*");', project)[1]
        script = json.loads(literal)
        prefix, legacy = script.split("\n", 1)
        original_literal = re.search(
            rb'shellScript = ("(?:\\.|[^"\\])*");', original(source.PROJECT))[1]
        self.assertEqual(legacy, json.loads(original_literal))
        archives = [self.checkout / name for name in ("RTF2TEXT.zip", "RTF2TEXT.dmg")]
        for path in archives:
            path.write_bytes(b"tracked archive retained")
        result = subprocess.run(
            ["/bin/sh", "-eu", "-c", script], cwd=self.checkout,
            env={**self.env, "RTF2TEXT_MANUAL_RELEASE": "1"}, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(), [])
        for path in archives:
            self.assertEqual(path.read_bytes(), b"tracked archive retained")
        for value in ("", "0"):
            result = subprocess.run(
                ["/bin/sh", "-eu", "-c", prefix + "\nprintf legacy-reachable"],
                cwd=self.checkout, env={**self.env, "RTF2TEXT_MANUAL_RELEASE": value},
                capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "legacy-reachable")
        legacy_tools = self.root / "legacy-tools"
        legacy_tools.mkdir()
        legacy_log = self.root / "legacy.jsonl"
        stub = r'''#!PYTHON
import json, os, pathlib, sys
tool, args = pathlib.Path(sys.argv[0]).name, sys.argv[1:]
with open(os.environ["LEGACY_LOG"], "a") as out:
    out.write(json.dumps([tool, *args]) + "\n")
if tool == "uuidgen":
    print("OFFLINE-UUID")
elif tool == "security":
    assert args == ["find-identity", "-p", "codesigning", "-v"]
    print('  1) OFFLINE "Developer ID Application: Fixture"')
elif tool == "rm":
    for arg in args:
        if arg == "-f":
            continue
        path = pathlib.Path(arg)
        assert path in (pathlib.Path.cwd() / "RTF2TEXT.zip",
                        pathlib.Path.cwd() / "RTF2TEXT.dmg"), arg
        path.unlink(missing_ok="-f" in args)
elif tool == "hdiutil":
    assert args[:4] == ["create", "-format", "UDBZ", "-plist"]
    pathlib.Path(args[-1]).write_bytes(b"offline legacy image")
elif tool == "xcrun":
    assert args[:2] == ["altool", "--notarize-app"]
elif tool not in ("codesign", "xattr"):
    sys.exit("Unstubbed legacy tool: " + tool)
'''
        for tool in ("uuidgen", "security", "rm", "hdiutil", "xcrun", "codesign", "xattr"):
            path = legacy_tools / tool
            path.write_text(stub.replace("PYTHON", sys.executable))
            path.chmod(0o755)
        for tool in ("tr", "egrep"):
            (legacy_tools / tool).symlink_to(shutil.which(tool))
        env = {
            **self.env, "PATH": str(legacy_tools), "LEGACY_LOG": str(legacy_log),
            "CODESIGNING_FOLDER_PATH": str(self.contents.parent),
            "PROJECT_DIR": str(self.checkout), "PRODUCT_BUNDLE_IDENTIFIER": "offline.fixture",
        }
        env.pop("RTF2TEXT_MANUAL_RELEASE", None)
        result = subprocess.run(
            ["/bin/sh", "-eu", "-c", script], cwd=self.checkout,
            env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = [json.loads(row) for row in legacy_log.read_text().splitlines()]
        self.assertEqual([row[0] for row in calls], [
            "uuidgen", "security", "xattr", "codesign", "codesign",
            "rm", "hdiutil", "xcrun", "rm", "rm",
        ])
        self.assertEqual(calls[3][1], "--remove-signature")
        self.assertEqual(calls[7][1:3], ["altool", "--notarize-app"])
        self.assertTrue(all(not path.exists() for path in archives))

    def test_missing_empty_stale_binary_and_exact_architecture_tokens(self):
        self.env["STALE_BUILD"] = "1"
        self.build()
        self.mac_step("verify universal binary", success=False)
        self.env.pop("STALE_BUILD")
        self.build()
        binary = self.contents / "MacOS/RTF2TEXT"
        binary.write_bytes(b"")
        self.mac_step("verify universal binary", success=False)
        binary.write_bytes(b"fresh")
        for arches in ("arm64e x86_64", "arm64 x86_64h", ""):
            self.env["ARCHES"] = arches
            self.mac_step("verify universal binary", success=False)
        self.env["ARCHES"] = "arm64 x86_64 arm64e i386"
        self.mac_step("verify universal binary")
        # The original workflow did not inspect packaged runtime libraries.
        self.env["DYLIB_ARCHES"] = "arm64e x86_64"
        self.mac_step("verify universal binary")

    def test_missing_and_drifted_fresh_metadata_or_resources_rejected(self):
        self.build()
        for relative in ("Info.plist", "Resources/English.lproj/InfoPlist.strings",
                         "Resources/constants.xlf", "Resources/manifest.json"):
            path = self.contents / relative
            saved = path.read_bytes()
            for raw in (None, b"", b"drift"):
                with self.subTest(relative=relative, raw=raw):
                    if raw is None:
                        path.unlink()
                    else:
                        path.write_bytes(raw)
                    self.mac_step("verify universal binary", success=False)
                    path.write_bytes(saved)

    def test_all_credential_native_arch_sign_notary_and_staple_failures_never_publish(self):
        cases = [
            {"FAIL_TOOL": tool} for tool in ("python3", "base64", "security",
                                           "xcrun", "xcodebuild", "lipo", "codesign",
                                           "ditto", "hdiutil")
        ] + [
            {"FAIL_PREFLIGHT": "1"}, {"MISSING_IDENTITY": "1"}, {"FAIL_VERIFY": "1"},
            {"STALE_BUILD": "1"},
            {"ARCHES": "arm64e x86_64"},
            {"NOTARY_EXIT": "5", "NOTARY_STATUS": "Accepted"},
            {"NOTARY_STATUS": "Invalid"}, {"NOTARY_STATUS": ""},
            {"NOTARY_JSON": "not json"}, {"NOTARY_JSON": "[]"},
            {"NOTARY_JSON": "{}"}, {"STAPLE_EXIT": "8"},
            {"NOTARY_JSON": '{"status":"Invalid","status":"Accepted"}'},
            {"NOTARY_JSON": '{"status":"Accepted","extra":{"id":1,"id":2}}'},
            {"NOTARY_JSON": '{"status":"Accepted","extra":NaN}'},
            {"NOTARY_JSON": '{"status":"Accepted","extra":Infinity}'},
            {"NOTARY_JSON": '{"status":"Accepted","extra":-Infinity}'},
            {"NOTARY_JSON": '{"status":"Accepted","extra":1e999}'},
        ]
        original_env = dict(self.env)
        for case in cases:
            with self.subTest(case=case):
                self.env = {**original_env, **case}
                self.log.unlink(missing_ok=True)
                for suffix in ("zip", "dmg"):
                    (self.checkout / f"RTF2TEXT-{self.env['VERSION']}.{suffix}").unlink(missing_ok=True)
                result = self.pipeline()
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertFalse(any(call[0] == "python3" and "publish" in call
                                     for call in self.calls()))


SIGNER = ("miyako/4d-windows-signing/.github/workflows/sign-windows.yml"
          "@64b109de5473650452815bffe045dc2006abfaf4")


class NativeWorkflowContractTests(unittest.TestCase):
    def test_both_manual_workflows_have_exact_inputs_immutable_checkouts_and_no_linkage(self):
        workflows = {
            path.name: yaml.load(path.read_text(), Loader=yaml.BaseLoader)
            for path in WORKFLOW.parent.glob("*.yml")
            if path.name != "windows-signing-subject-probe.yml"
        }
        self.assertEqual(set(workflows), {"release.yml", "bump-version.yml"})
        build, bump = workflows["release.yml"], workflows["bump-version.yml"]
        self.assertEqual(build["name"], "Build")
        self.assertEqual(build["on"], {"workflow_dispatch": ""})
        self.assertEqual(bump["name"], "Bump version")
        self.assertEqual(set(bump["on"]), {"workflow_dispatch"})
        inputs = bump["on"]["workflow_dispatch"]["inputs"]
        self.assertEqual(set(inputs), {"mode"})
        self.assertEqual(inputs["mode"]["type"], "choice")
        self.assertEqual(inputs["mode"]["options"], ["patch", "minor", "major"])
        self.assertEqual(inputs["mode"]["default"], "patch")
        self.assertEqual(inputs["mode"]["required"], "true")
        self.assertEqual(build["concurrency"],
                         {"group": "release-publication", "cancel-in-progress": "false"})
        self.assertNotEqual(bump["concurrency"]["group"], build["concurrency"]["group"])
        self.assertEqual(bump["concurrency"]["cancel-in-progress"], "false")
        for workflow in workflows.values():
            for name, job in workflow["jobs"].items():
                if name in ("sign-windows", "verify-signed-windows"):
                    continue
                self.assertNotIn("if", job)
                checkouts = [step for step in job["steps"]
                             if step.get("uses", "").startswith("actions/checkout@")]
                self.assertEqual(len(checkouts), 1)
                self.assertEqual(checkouts[0]["with"]["ref"], "${{ github.sha }}")
                for step in job["steps"]:
                    self.assertNotIn("${{", step.get("run", ""))
        bump_runs = [step["run"] for job in bump["jobs"].values()
                     for step in job["steps"] if "run" in step]
        self.assertEqual(bump_runs, [
            'python3 .github/scripts/bump.py "$MODE" --sha "$EVENT_SHA" --ref "$EVENT_REF"'
        ])
        for workflow in workflows.values():
            for name, job in workflow["jobs"].items():
                if name in ("sign-windows", "verify-signed-windows"):
                    continue  # reusable signer call and its evidence check (expects workflow_dispatch)
                for step in job["steps"]:
                    self.assertNotIn("workflow run", step.get("run", ""))
                    if step.get("name") == "Require manual dispatch on main":
                        self.assertIn('"$GITHUB_EVENT_NAME" != "workflow_dispatch"', step["run"])
                        continue
                    self.assertNotIn("repository_dispatch", str(step))
                    self.assertNotIn("workflow_dispatch", str(step))

    def test_manual_immutable_cross_branch_workflow_and_topology(self):
        workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(workflow["name"], "Build")
        self.assertEqual(workflow["on"], {"workflow_dispatch": ""})
        self.assertEqual(workflow["concurrency"],
                         {"group": "release-publication", "cancel-in-progress": "false"})
        self.assertEqual(workflow["env"]["PRODUCT_NAME"], PRODUCT)
        self.assertEqual(workflow["env"]["BASE_DIR"], "RTF2TEXT.4dbase")
        self.assertEqual(workflow["env"]["MACOS_DEPLOYMENT_TARGET"], "11.0")
        before = yaml.load(original(".github/workflows/release.yml"), Loader=yaml.BaseLoader)
        signing = ["sign-windows", "verify-signed-windows"]
        self.assertEqual(list(workflow["jobs"]), [*list(before["jobs"])[:-1], *signing, "build-macos"])
        self.assertEqual(workflow["jobs"]["sign-windows"]["uses"], SIGNER)
        for name, job in ((k, v) for k, v in workflow["jobs"].items() if k not in signing):
            self.assertEqual(job["runs-on"], before["jobs"][name]["runs-on"])
            self.assertEqual(job.get("needs"), [*before["jobs"][name]["needs"], *signing]
                             if name == "build-macos" else before["jobs"][name].get("needs"))
            self.assertNotIn("if", job)
            for step in job["steps"]:
                self.assertNotIn("if", step)
                if step.get("uses", "").startswith("actions/checkout@"):
                    self.assertEqual(step["with"]["ref"], "${{ github.sha }}")
        version = workflow["jobs"]["version"]["steps"][-1]
        self.assertEqual(version["env"]["GH_TOKEN"], "${{ github.token }}")
        self.assertEqual(version["run"],
                         'python3 .github/scripts/release.py preflight --sha "$GITHUB_SHA"')
        mac = workflow["jobs"]["build-macos"]["steps"]
        self.assertIn("release.py preflight", mac[1]["run"])
        self.assertIn("release.py publish", mac[-1]["run"])
        self.assertEqual(mac[-1]["env"]["GH_TOKEN"], "${{ github.token }}")
        combined = WORKFLOW.read_text()
        for forbidden in ("inputs.", "github.ref", "softprops", "dispatches", "bump.py"):
            self.assertNotIn(forbidden, combined)

    def test_native_projects_dependencies_and_committed_package_preserved(self):
        path = "RTF2TEXT.xcodeproj/project.pbxproj"
        normalize = lambda data: re.sub(
            rb"((?:MARKETING_VERSION|CURRENT_PROJECT_VERSION)\s*=\s*)[0-9.]+;",
            rb"\g<1>VERSION;", data)
        gate = b'if [ \\"${RTF2TEXT_MANUAL_RELEASE:-}\\" = 1 ]; then exit 0; fi\\n'
        actual = (ROOT / path).read_bytes()
        self.assertEqual(actual.count(gate), 1)
        self.assertEqual(normalize(actual.replace(gate, b"")), normalize(original(path)))
        for path in ("RTF2TEXT.vcxproj", "RTF2TEXT.sln", "constants.xlf", "manifest.json",
                     str(CONTENTS / "Windows/RTF2TEXT.4DX"),
                     str(CONTENTS / "Windows64/RTF2TEXT.4DX"),
                     *(str(path) for path in native.FILES
                       if path.name != "manifest.json"),
                     str(CONTENTS / "QuickLook/Thumbnail.png")):
            with self.subTest(path=path):
                self.assertEqual((ROOT / path).read_bytes(), original(path))
