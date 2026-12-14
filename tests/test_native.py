"""Narrow macOS cleanup and final-only output retention."""

import os
from pathlib import Path
import shutil
from unittest import mock

from helper_support import Fixture, GitFixture, cwd
import native
import repository


class NativePreparationTests(Fixture):
    def test_selective_cleanup_preserves_resources_dependencies_and_default_siblings(self):
        protected = (
            native.BUNDLE / "Contents/QuickLook/Thumbnail.png",
            native.BUNDLE / "Contents/MacOS/runtime.dylib",
            native.BUNDLE / "Contents/Resources/custom.txt",
            native.BASE / "Default/RTF2TEXT.bundle/Contents/Info.plist",
            native.BASE / "Default/keep", native.BASE / "Other.bundle/keep",
            "build/unrelated/keep", "lib/Windows64/rtfconv.lib", "include/rtfconv.h",
        )
        for path in protected:
            self.write(path, b"preserved")
        for path in native.FILES:
            self.write(path, b"stale")
        for path in native.DIRECTORIES:
            self.write(path / "intermediate", b"stale")
        with cwd(self.root):
            native.prepare()
            native.prepare()
        for path in protected:
            self.assertEqual((self.root / path).read_bytes(), b"preserved")
        for path in (*native.FILES, *native.DIRECTORIES):
            self.assertFalse((self.root / path).exists(), path)

    def test_symlink_anywhere_prevalidated_before_first_deletion(self):
        for where in (native.FILES[-1], native.DIRECTORIES[-1], native.BUNDLE,
                      native.DIRECTORIES[0] / "nested/link"):
            with self.subTest(where=where):
                first = self.write(native.FILES[0], b"must remain")
                destination = self.write("outside/keep", b"untouched")
                link = self.root / where
                if link.is_dir():
                    shutil.rmtree(link)
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(destination)
                with cwd(self.root), self.assertRaisesRegex(ValueError, "symlink"):
                    native.prepare()
                if where != native.BUNDLE:
                    self.assertEqual(first.read_bytes(), b"must remain")
                self.assertEqual(destination.read_bytes(), b"untouched")
                link.unlink()

    def test_cleanup_io_error_is_fatal(self):
        self.write(native.FILES[0], b"stale")
        with cwd(self.root), mock.patch("pathlib.Path.unlink", side_effect=PermissionError("denied")):
            with self.assertRaises(PermissionError):
                native.prepare()
        self.write(native.DIRECTORIES[0] / "stale", b"stale")
        with cwd(self.root), mock.patch("shutil.rmtree", side_effect=PermissionError("denied")):
            with self.assertRaises(PermissionError):
                native.prepare()

    def test_resources_must_be_fresh_exact_source_copies(self):
        for name in ("constants.xlf", "manifest.json"):
            self.write(name, b"source")
            self.write(native.BUNDLE / "Contents/Resources" / name, b"source")
        with cwd(self.root):
            native.verify_resources()
            (native.BUNDLE / "Contents/Resources/constants.xlf").write_bytes(b"stale")
            with self.assertRaisesRegex(ValueError, "differs"):
                native.verify_resources()

    def test_xcode_data_is_not_recursively_cleaned(self):
        paths = (
            "build/XCBuildData/build.db",
            "build/XCBuildData/unexpected-source.cpp",
            "build/XCBuildData/evil.xcbuilddata/keep",
        )
        for path in paths:
            self.write(path, b"preserve original bytes")
        with cwd(self.root):
            native.prepare()
        for path in paths:
            self.assertEqual((self.root / path).read_bytes(), b"preserve original bytes")

    def signed_originals(self, data):
        # The signer's unsigned originals, outside the checkout as in the workflow.
        originals = Path(self.root).parent / (Path(self.root).name + "-signed-originals")
        originals.mkdir(exist_ok=True)
        self.addCleanup(shutil.rmtree, originals, True)
        for name in native.WINDOWS_NAMES[1:]:
            (originals / name).write_bytes(data)
        os.environ["SIGNED_ORIGINALS"] = str(originals)
        self.addCleanup(os.environ.pop, "SIGNED_ORIGINALS", None)
        return originals

    def test_exact_windows_artifact_merge_and_final_revalidation(self):
        for path in native.DOWNLOADS:
            self.write(path, b"fresh binary" if path.suffix == ".4DX" else b"signed runtime")
        for name in native.WINDOWS_NAMES[1:]:
            self.write(native.BUNDLE / "Contents/Windows64" / name, b"runtime")
        self.signed_originals(b"runtime")
        with cwd(self.root):
            native.merge_windows()
            native.verify_windows()
            self.assertEqual(native.WINDOWS_BINARY.read_bytes(), b"fresh binary")
            for name in native.WINDOWS_NAMES[1:]:
                self.assertEqual((native.BUNDLE / "Contents/Windows64" / name).read_bytes(),
                                 b"signed runtime")
                self.assertTrue(native.generated(str(native.BUNDLE / "Contents/Windows64" / name)))
            native.WINDOWS_BINARY.write_bytes(b"late substitution")
            with self.assertRaisesRegex(ValueError, "differs"):
                native.verify_windows()

    def test_windows_missing_symlink_or_dependency_change_precedes_any_copy(self):
        for path in native.DOWNLOADS:
            self.write(path, b"fresh")
        for name in native.WINDOWS_NAMES:
            self.write(native.BUNDLE / "Contents/Windows64" / name, b"fresh")
        binary = self.root / native.WINDOWS_BINARY
        binary.write_bytes(b"previous")
        originals = self.signed_originals(b"fresh")
        with cwd(self.root):
            (originals / native.WINDOWS_NAMES[-1]).write_bytes(b"changed runtime")
            with self.assertRaisesRegex(ValueError, "Runtime DLL differs"):
                native.merge_windows()
            self.assertEqual(binary.read_bytes(), b"previous")
            (originals / native.WINDOWS_NAMES[-1]).unlink()
            with self.assertRaisesRegex(ValueError, "Runtime DLL differs"):
                native.merge_windows()
            self.assertEqual(binary.read_bytes(), b"previous")
            (originals / native.WINDOWS_NAMES[-1]).write_bytes(b"fresh")
            native.DOWNLOADS[0].unlink()
            native.DOWNLOADS[0].symlink_to(self.root / native.DOWNLOADS[1])
            with self.assertRaisesRegex(ValueError, "symlink"):
                native.merge_windows()
            self.assertEqual(binary.read_bytes(), b"previous")
            native.DOWNLOADS[0].unlink()
            with self.assertRaisesRegex(ValueError, "Missing or empty"):
                native.merge_windows()
            self.assertEqual(binary.read_bytes(), b"previous")

    def test_final_packaged_output_validation_requires_every_nonempty_regular_leaf(self):
        for path in native.FILES:
            self.write(path, b"fresh output")
        with cwd(self.root):
            native.validate_outputs()
            for path in native.FILES:
                saved = path.read_bytes()
                path.unlink()
                with self.assertRaisesRegex(ValueError, "Missing or empty"):
                    native.validate_outputs()
                path.write_bytes(b"")
                with self.assertRaisesRegex(ValueError, "Missing or empty"):
                    native.validate_outputs()
                path.write_bytes(saved)


class GeneratedRetentionTests(GitFixture):
    def test_actual_xcode_database_wal_and_outputs_are_final_only(self):
        for relative in (
            *native.FILES,
            "build/XCBuildData/build.db", "build/XCBuildData/build.db-wal",
            "build/XCBuildData/build.db-shm",
            "build/XCBuildData/0123456789abcdef0123456789abcdef.xcbuilddata/build-request.json",
            "build/RTF2TEXT.build/Default/RTF2TEXT.build/Objects-normal/arm64/main.o",
            "build/Default/RTF2TEXT.build/main.o",
        ):
            target = self.local / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"fresh native output")
        with cwd(self.local):
            with self.assertRaises(ValueError):
                repository.verify_checkout(self.sha, generated=native.generated)
            repository.verify_checkout(self.sha, generated=native.generated, final=True)

    def test_evil_siblings_and_protected_resource_never_gain_final_exemption(self):
        for relative in (
            "build/XCBuildData-evil/build.db",
            "build/XCBuildData/unexpected-source.cpp",
            "build/XCBuildData/build.db-evil",
            "build/XCBuildData/evil.xcbuilddata/build-request.json",
            "build/RTF2TEXT.build-evil/main.o",
            "build/unexpected-source.cpp",
            "Objs/Release-evil/main.obj",
            "Objs/Debug/main.obj",
            "winbuild/nested/RTF2TEXT.4DX",
            "RTF2TEXT.4dbase/Plugins/Default/RTF2TEXT.bundle/Contents/Info.plist",
            str(native.BUNDLE / "Contents/QuickLook/Thumbnail.png"),
            str(native.BUNDLE / "Contents/MacOS/runtime.dylib"),
            str(native.BUNDLE / "Contents/Resources/custom.txt"),
            str(native.BUNDLE / "Contents/_CodeSignature/evil"),
        ):
            with self.subTest(relative=relative):
                target = self.local / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"unexpected")
                with cwd(self.local), self.assertRaises(ValueError):
                    repository.verify_checkout(self.sha, generated=native.generated, final=True)
                target.unlink()
