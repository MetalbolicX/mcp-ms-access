"""Tests for VersioningBackend — STRICT TDD fakes only, no real COM."""

from __future__ import annotations

import tempfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from ms_access_mcp.backends.versioning import VersioningBackend


class FakeDispatcher:
    """Fake ComDispatcher for unit testing VersioningBackend without real COM."""

    def __init__(self, started: bool = True) -> None:
        self._started = started
        self.access_app = MagicMock()
        self._temp_files: dict[str, bytes] = {}
        self._module_code: dict[str, str] = {}
        self._save_calls: list[tuple[int, str, str]] = []
        self._load_calls: list[tuple[int, str, str]] = []

    @property
    def started(self) -> bool:
        return self._started

    def call(self, fn, *a, **kw):
        return fn(*a, **kw)


def make_fake_form(name: str) -> MagicMock:
    """Create a fake Access.Form/Report object with a Name."""
    f = MagicMock()
    f.Name = name
    return f


def make_fake_all_forms(names: list[str]):
    """Create a fake AllForms-like collection with working Count and 1-based call indexing."""
    forms = [make_fake_form(n) for n in names]

    class FakeCollection:
        def __init__(self, items):
            self._items = items

        @property
        def Count(self):
            return len(self._items)

        def __call__(self, i: int):
            return self._items[i - 1]

        def __len__(self):
            return len(self._items)

    return FakeCollection(forms)


def make_fake_vb_project(components: list[dict]) -> MagicMock:
    """Create a fake VBProject with a real VBComponents collection.

    components: list of dicts with keys: name, code, type (int)
    """
    comps = []
    for c in components:
        cm = MagicMock()
        cm.CountOfLines = len(c["code"].splitlines())
        code_val = c["code"]

        def make_lines(code=code_val):
            return lambda s, n: code

        cm.Lines = make_lines()
        comp = MagicMock()
        comp.Name = c["name"]
        comp.Type = c.get("type", 1)
        comp.CodeModule = cm
        comps.append(comp)

    class FakeVBComponents:
        def __init__(self, items):
            self._items = items

        @property
        def Count(self) -> int:
            return len(self._items)

        def __call__(self, i: int):
            return self._items[i - 1]

        def __iter__(self):
            return iter(self._items)

    vbp = MagicMock()
    vbp.VBComponents = FakeVBComponents(comps)
    return vbp


def make_fake_vbe(components: list[dict]) -> MagicMock:
    """Create a fully-wired VBE VBProjects collection."""
    vbp = make_fake_vb_project(components)

    class FakeVBProjects:
        Count = 1

        def __getitem__(self, i: int):
            return vbp

        def __call__(self, i: int):
            return vbp

    vbe = MagicMock()
    vbe.VBProjects = FakeVBProjects()
    return vbe


class TestNotConnected:
    """Every method returns its empty/error sentinel when dispatcher._started is False."""

    def setup_method(self):
        self.dispatcher = FakeDispatcher(started=False)
        self.backend = VersioningBackend(self.dispatcher)

    def test_export_form_returns_empty_string(self):
        assert self.backend.export_form_to_text("AnyForm") == ""

    def test_import_form_returns_false(self):
        assert self.backend.import_form_from_text("AnyForm", "data") is False

    def test_export_report_returns_empty_string(self):
        assert self.backend.export_report_to_text("AnyReport") == ""

    def test_import_report_returns_false(self):
        assert self.backend.import_report_from_text("AnyReport", "data") is False

    def test_export_macro_returns_empty_string(self):
        assert self.backend.export_macro_to_text("AnyMacro") == ""

    def test_import_macro_returns_false(self):
        assert self.backend.import_macro_from_text("AnyMacro", "data") is False

    def test_export_query_returns_empty_string(self):
        assert self.backend.export_query_to_text("AnyQuery") == ""

    def test_import_query_returns_false(self):
        assert self.backend.import_query_from_text("AnyQuery", "data") is False

    def test_export_module_returns_empty_string(self):
        assert self.backend.export_module_to_text("AnyModule") == ""

    def test_import_module_returns_false(self):
        assert self.backend.import_module_from_text("AnyModule", "code") is False

    def test_export_all_versioning_returns_error_result(self):
        result = self.backend.export_all_versioning("/tmp/out")
        assert result.success is False
        assert result.error is not None and "Not connected" in result.error

    def test_import_all_versioning_returns_error_result(self):
        result = self.backend.import_all_versioning("/tmp/in")
        assert result.success is False
        assert result.error is not None and "Not connected" in result.error

    def test_compare_versioning_returns_empty_result(self):
        result = self.backend.compare_versioning("/tmp/dir")
        assert result.new == []
        assert result.missing == []
        assert result.changed == []
        assert result.unchanged == []

    def test_export_schema_ddl_returns_error_result(self):
        result = self.backend.export_schema_ddl("/tmp/out")
        assert result.success is False
        assert result.error is not None and "Not connected" in result.error


class TestSafeFilename:
    """safe_filename helper replaces illegal chars."""

    def test_illegal_chars_encoded(self):
        dispatcher = FakeDispatcher(started=True)
        backend = VersioningBackend(dispatcher)
        result = backend._safe_filename('frmMain:Sales*')
        assert result == "frmMain%3ASales%2A"
        assert "/" not in result
        assert ":" not in result
        assert "*" not in result


class TestExportImportRoundTrip:
    """SaveAsText/LoadFromText UTF-16-LE BOM round-trip via real temp files."""

    def setup_method(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.dispatcher = FakeDispatcher(started=True)
        self.backend = VersioningBackend(self.dispatcher)
        self._register_fake_dispatcher()

    def _register_fake_dispatcher(self):
        """Wire the fake to write/read real BOM-encoded files."""
        disp = self.dispatcher

        def fake_save(kind: int, name: str, path: str) -> None:
            disp._save_calls.append((kind, name, path))

        def fake_load(kind: int, name: str, path: str) -> None:
            disp._load_calls.append((kind, name, path))
            if Path(path).exists():
                with Path(path).open("rb") as f:
                    disp._temp_files[path] = f.read()

        self.dispatcher.access_app.SaveAsText = fake_save
        self.dispatcher.access_app.LoadFromText = fake_load

    def _write_bom_text(self, path: str, content: str) -> None:
        with Path(path).open("wb") as f:
            f.write(b"\xff\xfe")
            f.write(content.encode("utf-16-le"))

    def _read_bom_text(self, path: str) -> str:
        with Path(path).open("rb") as f:
            raw = f.read()
        if raw.startswith(b"\xff\xfe"):
            return raw[2:].decode("utf-16-le")
        return raw.decode("utf-8")

    def test_form_round_trip(self):
        """Export writes BOM file; import reads it back via the dispatcher."""
        orig_content = "FormContent here"

        def save_side_effect(kind, name, path):
            self._write_bom_text(path, orig_content)

        def load_side_effect(kind, name, path):
            self._write_bom_text(path, orig_content)

        self.dispatcher.access_app.SaveAsText = save_side_effect
        self.dispatcher.access_app.LoadFromText = load_side_effect

        exported = self.backend.export_form_to_text("TestForm")
        assert exported == orig_content

        result = self.backend.import_form_from_text("TestForm", "NewContent")
        assert result is True

    def test_report_round_trip(self):
        orig_content = "ReportContent"

        def save_side_effect(kind, name, path):
            self._write_bom_text(path, orig_content)

        def load_side_effect(kind, name, path):
            self._write_bom_text(path, orig_content)

        self.dispatcher.access_app.SaveAsText = save_side_effect
        self.dispatcher.access_app.LoadFromText = load_side_effect

        exported = self.backend.export_report_to_text("TestReport")
        assert exported == orig_content

        result = self.backend.import_report_from_text("TestReport", "NewContent")
        assert result is True

    def test_macro_round_trip(self):
        orig_content = "MacroXmlContent"

        def save_side_effect(kind, name, path):
            self._write_bom_text(path, orig_content)

        def load_side_effect(kind, name, path):
            self._write_bom_text(path, orig_content)

        self.dispatcher.access_app.SaveAsText = save_side_effect
        self.dispatcher.access_app.LoadFromText = load_side_effect

        exported = self.backend.export_macro_to_text("TestMacro")
        assert exported == orig_content

        result = self.backend.import_macro_from_text("TestMacro", "NewMacro")
        assert result is True

    def test_query_round_trip(self):
        orig_content = "QueryContent"

        def save_side_effect(kind, name, path):
            self._write_bom_text(path, orig_content)

        def load_side_effect(kind, name, path):
            self._write_bom_text(path, orig_content)

        self.dispatcher.access_app.SaveAsText = save_side_effect
        self.dispatcher.access_app.LoadFromText = load_side_effect

        exported = self.backend.export_query_to_text("TestQuery")
        assert exported == orig_content

        result = self.backend.import_query_from_text("TestQuery", "NewQuery")
        assert result is True


class TestExportImportModule:
    """Module export uses VBE.CodeModule.Lines; import uses LoadFromText."""

    def setup_method(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.dispatcher = FakeDispatcher(started=True)
        self.backend = VersioningBackend(self.dispatcher)
        self._module_code = {}

    def _fake_vbe_components(self):
        fake_comp = MagicMock()
        fake_comp.Name = "modTest"
        fake_comp.Type = 1
        fake_code_module = MagicMock()
        fake_code_module.CountOfLines = 3
        fake_code_module.Lines = lambda start, count: "\n".join(
            self._module_code.get(i, f"Line {i}") for i in range(start, start + count)
        )
        fake_comp.CodeModule = fake_code_module
        return fake_comp

    def test_module_round_trip(self):
        self._module_code = {1: "Sub Test()", 2: "    Debug.Print 42", 3: "End Sub"}

        fake_vbe = make_fake_vbe([
            {"name": "modTest", "code": "Sub Test()\n    Debug.Print 42\nEnd Sub"}
        ])
        self.dispatcher.access_app.VBE = fake_vbe

        exported = self.backend.export_module_to_text("modTest")
        assert "Sub Test()" in exported

        result = self.backend.import_module_from_text("modTest", "Sub New()\nEnd Sub")
        assert result is True


class TestExportAllDedup:
    """SHA-256 dedup: second call with same content skips write; file_count unchanged."""

    def setup_method(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.dispatcher = FakeDispatcher(started=True)
        self.backend = VersioningBackend(self.dispatcher)
        self._written_files: dict[str, bytes] = {}

    def _write_bom_text(self, path: str, content: str) -> None:
        with Path(path).open("wb") as f:
            f.write(b"\xff\xfe")
            f.write(content.encode("utf-16-le"))
        with Path(path).open("rb") as f:
            self._written_files[path] = f.read()

    def _install_save_mock(self, content: str):
        def save_side_effect(kind, name, path):
            self._write_bom_text(path, content)

        self.dispatcher.access_app.SaveAsText = save_side_effect

    def test_dedup_skips_second_write(self):
        forms = ["FormA", "FormB"]

        def list_forms():
            return forms

        self._install_save_mock("FormContent")

        result1 = self.backend.export_all_versioning(
            self.tmpdir,
            list_forms=list_forms,
        )
        assert result1.success is True

        result2 = self.backend.export_all_versioning(
            self.tmpdir,
            list_forms=list_forms,
        )
        assert result2.success is True
        # Dedup means second call writes nothing new — per-kind lists don't grow
        assert result2.exported["forms"] == []


class TestExportAllModuleExt:
    """.bas vs .txt extension for modules controlled by module_ext param."""

    def setup_method(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.dispatcher = FakeDispatcher(started=True)
        self.backend = VersioningBackend(self.dispatcher)
        self._module_code = {}

    def _fake_vbe_components(self, names):
        comps = []
        for name in names:
            fake_comp = MagicMock()
            fake_comp.Name = name
            fake_comp.Type = 1
            fake_cm = MagicMock()
            fake_cm.CountOfLines = 1
            fake_cm.Lines = lambda s, c, nm=name: f"' {nm}"
            fake_comp.CodeModule = fake_cm
            comps.append(fake_comp)
        return comps

    def _install_vbe_mock(self, names):
        components = [{"name": n, "code": f"' {n}"} for n in names]
        self.dispatcher.access_app.VBE = make_fake_vbe(components)

    def test_module_ext_bas(self):
        self._install_vbe_mock(["modFoo"])

        self.backend.export_all_versioning(
            self.tmpdir,
            list_modules=lambda: ["modFoo"],
            module_ext=".bas",
        )
        mod_file = self.tmpdir / "modules" / "modules_modFoo.bas"
        assert mod_file.exists(), f"Expected {mod_file}"

    def test_module_ext_txt(self):
        self._install_vbe_mock(["modFoo"])

        self.backend.export_all_versioning(
            self.tmpdir,
            list_modules=lambda: ["modFoo"],
            module_ext=".txt",
        )
        mod_file = self.tmpdir / "modules" / "modules_modFoo.txt"
        assert mod_file.exists(), f"Expected {mod_file}"


class TestExportAllQueriesSubdir:
    """Queries land under out_dir/queries/ with acQuery=5."""

    def setup_method(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.dispatcher = FakeDispatcher(started=True)
        self.backend = VersioningBackend(self.dispatcher)

    def _write_bom_text(self, path: str, content: str) -> None:
        with Path(path).open("wb") as f:
            f.write(b"\xff\xfe")
            f.write(content.encode("utf-16-le"))

    def _install_save_mock(self):
        def save_side_effect(kind, name, path):
            self._write_bom_text(path, f"Content_{name}")

        self.dispatcher.access_app.SaveAsText = save_side_effect

    def test_queries_subdir_and_code(self):
        self._install_save_mock()

        result = self.backend.export_all_versioning(
            self.tmpdir,
            list_queries=lambda: ["QryOne", "QryTwo"],
        )
        assert result.success is True
        qdir = self.tmpdir / "queries"
        assert qdir.exists()
        assert (qdir / "queries_QryOne.txt").exists()
        assert (qdir / "queries_QryTwo.txt").exists()


class TestImportAllOrder:
    """Modules processed before forms/reports/macros/queries."""

    def setup_method(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.dispatcher = FakeDispatcher(started=True)
        self.backend = VersioningBackend(self.dispatcher)
        self._call_order: list[str] = []
        self._written_files: dict[str, bytes] = {}

    def _write_bom_text(self, path: str, content: str) -> None:
        with Path(path).open("wb") as f:
            f.write(b"\xff\xfe")
            f.write(content.encode("utf-16-le"))
        with Path(path).open("rb") as f:
            self._written_files[path] = f.read()

    def _install_mocks(self):
        def save_side_effect(kind, name, path):
            self._write_bom_text(path, f"Content_{name}")

        def load_side_effect(kind, name, path):
            self._call_order.append(f"load_{kind}_{name}")

        def fake_vbe_components():
            fake_comp = MagicMock()
            fake_comp.Name = "modTest"
            fake_comp.Type = 1
            fake_cm = MagicMock()
            fake_cm.CountOfLines = 1
            fake_cm.Lines = lambda s, c: "Sub Test()\nEnd Sub"
            fake_comp.CodeModule = fake_cm
            return [fake_comp]

        self.dispatcher.access_app.SaveAsText = save_side_effect
        self.dispatcher.access_app.LoadFromText = load_side_effect
        fake_vbp = MagicMock()
        fake_vbp.VBComponents = fake_vbe_components()
        vbe_mock = MagicMock()
        vbe_mock.VBProjects = MagicMock()
        vbe_mock.VBProjects.__getitem__ = lambda s, i: fake_vbp
        vbe_mock.VBProjects.Count = 1
        self.dispatcher.access_app.VBE = vbe_mock

    def _make_files(self):
        for kind, name in [
            ("modules", "modTest"),
            ("forms", "frmTest"),
            ("reports", "rptTest"),
            ("macros", "mcrTest"),
            ("queries", "qryTest"),
        ]:
            sub = self.tmpdir / kind
            sub.mkdir(parents=True, exist_ok=True)
            path = sub / f"{kind}_{name}.txt"
            with Path(path).open("wb") as f:
                f.write(b"\xff\xfe")
                f.write(f"Content_{name}".encode("utf-16-le"))

    def test_bas_module_files_are_imported(self):
        modules = self.tmpdir / "modules"
        modules.mkdir()
        (modules / "modules_modBas.bas").write_text("Sub Test()\nEnd Sub", encoding="utf-8")
        imported = []
        self.backend.import_module_from_text = lambda name, code: imported.append(name) or True

        result = self.backend.import_all_versioning(self.tmpdir)

        assert result.imported["modules"] == ["modBas"]
        assert imported == ["modBas"]

    def test_modules_loaded_first(self):
        self._install_mocks()
        self._make_files()

        import_order = []

        def tracking_load(kind, name, path):
            import_order.append(kind)

        self.dispatcher.access_app.LoadFromText = tracking_load

        self.backend.import_all_versioning(self.tmpdir)

        module_idx = import_order.index(5) if 5 in import_order else -1
        form_idx = import_order.index(2) if 2 in import_order else -1
        assert module_idx < form_idx, f"Modules must load before forms: {import_order}"


class TestImportAllBomDetection:
    """BOM detection: \\xff\\xfe = UTF-16-LE; plain bytes = UTF-8."""

    def setup_method(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.dispatcher = FakeDispatcher(started=True)
        self.backend = VersioningBackend(self.dispatcher)

    def _install_save_mock(self):
        def save_side_effect(kind, name, path):
            with Path(path).open("wb") as f:
                f.write(b"\xff\xfe")
                f.write(f"Content_{name}".encode("utf-16-le"))

        self.dispatcher.access_app.SaveAsText = save_side_effect

    def test_utf16_le_bom_decoded(self):
        self._install_save_mock()

        sub = self.tmpdir / "forms"
        sub.mkdir()
        path = sub / "forms_frmUTF16.txt"
        content = "UTF-16 content with BOM"
        with Path(path).open("wb") as f:
            f.write(b"\xff\xfe")
            f.write(content.encode("utf-16-le"))

        result = self.backend.import_all_versioning(self.tmpdir)
        assert result.success is True

    def test_plain_utf8_decoded(self):
        sub = self.tmpdir / "forms"
        sub.mkdir()
        path = sub / "forms_frmUTF8.txt"
        content = "Plain UTF-8 content"
        path.write_text(content, encoding="utf-8")

        result = self.backend.import_all_versioning(self.tmpdir)
        assert result.success is True


class TestCompareVersioning:
    """4 cases: new, missing, changed, unchanged."""

    def setup_method(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.dispatcher = FakeDispatcher(started=True)
        self.backend = VersioningBackend(self.dispatcher)

    def _write_bom_text(self, path: str, content: str) -> None:
        with Path(path).open("wb") as f:
            f.write(b"\xff\xfe")
            f.write(content.encode("utf-16-le"))

    def _make_form_files(self, names_and_content: list[tuple[str, str]]):
        sub = self.tmpdir / "forms"
        sub.mkdir(parents=True, exist_ok=True)
        for name, content in names_and_content:
            self._write_bom_text(str(sub / f"forms_{name}.txt"), content)

    def test_new_in_db_not_in_export(self):
        self._make_form_files([("frmOld", "old")])
        self.dispatcher.access_app.CurrentProject.AllForms = make_fake_all_forms(["frmOld", "frmNew"])
        self.dispatcher.access_app.CurrentProject.AllReports = make_fake_all_forms([])
        self.dispatcher.access_app.CurrentProject.AllMacros = make_fake_all_forms([])
        self.dispatcher.access_app.CurrentProject.AllQueries = make_fake_all_forms([])

        def save_side_effect(kind, name, path):
            content = {"frmOld": "old", "frmNew": "newcontent"}.get(name, "")
            self._write_bom_text(path, content)

        self.dispatcher.access_app.SaveAsText = save_side_effect

        result = self.backend.compare_versioning(self.tmpdir)
        new_items = [x.name for x in result.new]
        assert "frmNew" in new_items

    def test_missing_from_db_in_export(self):
        self._make_form_files([("frmOld", "old"), ("frmDeleted", "del")])
        self.dispatcher.access_app.CurrentProject.AllForms = make_fake_all_forms(["frmOld"])
        self.dispatcher.access_app.CurrentProject.AllReports = make_fake_all_forms([])
        self.dispatcher.access_app.CurrentProject.AllMacros = make_fake_all_forms([])
        self.dispatcher.access_app.CurrentProject.AllQueries = make_fake_all_forms([])

        def save_side_effect(kind, name, path):
            content = {"frmOld": "old"}.get(name, "")
            self._write_bom_text(path, content)

        self.dispatcher.access_app.SaveAsText = save_side_effect

        result = self.backend.compare_versioning(self.tmpdir)
        missing_names = [x.name for x in result.missing]
        assert "frmDeleted" in missing_names

    def test_changed_content(self):
        self._make_form_files([("frmChanged", "oldcontent")])
        self.dispatcher.access_app.CurrentProject.AllForms = make_fake_all_forms(["frmChanged"])
        self.dispatcher.access_app.CurrentProject.AllReports = make_fake_all_forms([])
        self.dispatcher.access_app.CurrentProject.AllMacros = make_fake_all_forms([])
        self.dispatcher.access_app.CurrentProject.AllQueries = make_fake_all_forms([])

        def save_side_effect(kind, name, path):
            content = {"frmChanged": "newcontent"}.get(name, "")
            self._write_bom_text(path, content)

        self.dispatcher.access_app.SaveAsText = save_side_effect

        result = self.backend.compare_versioning(self.tmpdir)
        changed_names = [x.name for x in result.changed]
        assert "frmChanged" in changed_names

    def test_bas_module_files_are_compared(self):
        modules = self.tmpdir / "modules"
        modules.mkdir()
        module_file = modules / "modules_modTest.bas"
        self._write_bom_text(str(module_file), "module contents")
        self.backend._list_db_modules = lambda: ["modTest"]
        self.backend.export_module_to_text = lambda name: "module contents"

        result = self.backend.compare_versioning(self.tmpdir)

        assert [(item.kind, item.name) for item in result.unchanged] == [("module", "modTest")]

    def test_unchanged(self):
        same_content = "samecontent"
        self._make_form_files([("frmSame", same_content)])
        self.dispatcher.access_app.CurrentProject.AllForms = make_fake_all_forms(["frmSame"])
        self.dispatcher.access_app.CurrentProject.AllReports = make_fake_all_forms([])
        self.dispatcher.access_app.CurrentProject.AllMacros = make_fake_all_forms([])
        self.dispatcher.access_app.CurrentProject.AllQueries = make_fake_all_forms([])

        def save_side_effect(kind, name, path):
            c = {"frmSame": same_content}.get(name, "")
            self._write_bom_text(path, c)

        self.dispatcher.access_app.SaveAsText = save_side_effect

        result = self.backend.compare_versioning(self.tmpdir)
        unchanged_names = [x.name for x in result.unchanged]
        assert "frmSame" in unchanged_names


    def test_removed_duplicate_consecutive_line_is_changed(self):
        db_content = (
            "Version =21\r\nBegin Form\r\n"
            "    Width =100\r\n    Width =100\r\nEnd\r\n"
        )
        file_content = "Version =21\r\nBegin Form\r\n    Width =100\r\nEnd\r\n"
        self._make_form_files([("frmDup", file_content)])
        self.dispatcher.access_app.CurrentProject.AllForms = make_fake_all_forms(["frmDup"])
        self.dispatcher.access_app.CurrentProject.AllReports = make_fake_all_forms([])
        self.dispatcher.access_app.CurrentProject.AllMacros = make_fake_all_forms([])
        self.dispatcher.access_app.CurrentProject.AllQueries = make_fake_all_forms([])

        def save_side_effect(kind, name, path):
            self._write_bom_text(path, db_content)

        self.dispatcher.access_app.SaveAsText = save_side_effect

        result = self.backend.compare_versioning(self.tmpdir)
        assert [item.name for item in result.changed] == ["frmDup"]
        assert [item.name for item in result.unchanged] == []


class TestExportSchemaDdl:
    """Schema DDL: CREATE TABLE and ALTER TABLE files."""

    def setup_method(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.dispatcher = FakeDispatcher(started=True)
        self.backend = VersioningBackend(self.dispatcher)

    def test_tables_and_relationships(self):
        fake_tables = [
            {
                "name": "tblA",
                "columns": [
                    {"name": "ID", "type": "Long", "is_primary": True},
                    {"name": "Name", "type": "Text", "size": 255},
                ],
            },
            {
                "name": "tblB",
                "columns": [
                    {"name": "ID", "type": "Long", "is_primary": True},
                    {"name": "tblA_ID", "type": "Long", "is_primary": False},
                ],
            },
        ]
        fake_rels = [
            {
                "name": "relAB",
                "table": "tblB",
                "foreign_table": "tblA",
                "columns": ["tblA_ID"],
                "foreign_columns": ["ID"],
            },
        ]

        result = self.backend.export_schema_ddl(
            self.tmpdir,
            list_tables=lambda: fake_tables,
            list_relationships=lambda: fake_rels,
        )

        assert result.success is True
        schema_dir = self.tmpdir / "schema"
        assert result.ddl_tables == str(schema_dir / "ddl_tables.sql")
        assert result.ddl_relationships == str(schema_dir / "ddl_relationships.sql")
        assert (schema_dir / "ddl_tables.sql").exists()
        assert (schema_dir / "ddl_relationships.sql").exists()
        content = (schema_dir / "ddl_tables.sql").read_text()
        assert "CREATE TABLE" in content
        rel_content = (schema_dir / "ddl_relationships.sql").read_text()
        assert "ALTER TABLE" in rel_content
        assert "REFERENCES" in rel_content


class TestOdBcAdapterVersioningStub:
    """OdbcAdapter raises NotImplementedError for every versioning method."""

    def test_compile_vba_raises(self):
        from ms_access_mcp.backends.odbc import OdbcAdapter
        adapter = OdbcAdapter("")
        with pytest.raises(NotImplementedError, match="COM automation"):
            adapter.compile_vba()

    def test_export_form_raises(self):
        from ms_access_mcp.backends.odbc import OdbcAdapter
        adapter = OdbcAdapter("")
        with pytest.raises(NotImplementedError, match="COM automation"):
            adapter.export_form_to_text("x")

    def test_import_form_raises(self):
        from ms_access_mcp.backends.odbc import OdbcAdapter
        adapter = OdbcAdapter("")
        with pytest.raises(NotImplementedError, match="COM automation"):
            adapter.import_form_from_text("x", "y")

    def test_export_report_raises(self):
        from ms_access_mcp.backends.odbc import OdbcAdapter
        adapter = OdbcAdapter("")
        with pytest.raises(NotImplementedError, match="COM automation"):
            adapter.export_report_to_text("x")

    def test_import_report_raises(self):
        from ms_access_mcp.backends.odbc import OdbcAdapter
        adapter = OdbcAdapter("")
        with pytest.raises(NotImplementedError, match="COM automation"):
            adapter.import_report_from_text("x", "y")

    def test_export_macro_raises(self):
        from ms_access_mcp.backends.odbc import OdbcAdapter
        adapter = OdbcAdapter("")
        with pytest.raises(NotImplementedError, match="COM automation"):
            adapter.export_macro_to_text("x")

    def test_import_macro_raises(self):
        from ms_access_mcp.backends.odbc import OdbcAdapter
        adapter = OdbcAdapter("")
        with pytest.raises(NotImplementedError, match="COM automation"):
            adapter.import_macro_from_text("x", "y")

    def test_export_query_raises(self):
        from ms_access_mcp.backends.odbc import OdbcAdapter
        adapter = OdbcAdapter("")
        with pytest.raises(NotImplementedError, match="COM automation"):
            adapter.export_query_to_text("x")

    def test_import_query_raises(self):
        from ms_access_mcp.backends.odbc import OdbcAdapter
        adapter = OdbcAdapter("")
        with pytest.raises(NotImplementedError, match="COM automation"):
            adapter.import_query_from_text("x", "y")

    def test_export_module_raises(self):
        from ms_access_mcp.backends.odbc import OdbcAdapter
        adapter = OdbcAdapter("")
        with pytest.raises(NotImplementedError, match="COM automation"):
            adapter.export_module_to_text("x")

    def test_import_module_raises(self):
        from ms_access_mcp.backends.odbc import OdbcAdapter
        adapter = OdbcAdapter("")
        with pytest.raises(NotImplementedError, match="COM automation"):
            adapter.import_module_from_text("x", "y")


class TestAdapterExportAllListingWiring:
    """Plan-085 operator-gate defect: production export_all must pass listers.

    The live gate found export-all returned file_count=0 with the module
    present because the adapter called the backend without any
    list_* callables, and every backend export branch is gated on
    ``if callable(list_*)`` — a silent no-op success in production.
    """

    def test_export_all_passes_all_listing_callables(self, monkeypatch, tmp_path):
        from ms_access_mcp.backends.access import AccessAdapter
        from ms_access_mcp.models import ExportAllResult

        adapter = AccessAdapter(str(tmp_path / "db.accdb"))
        recorded: dict = {}

        class RecordingVersioning:
            def export_all_versioning(self, out_dir, **kwargs):
                recorded.update(kwargs)
                return ExportAllResult(
                    success=True, exported={}, output_dir=str(out_dir), file_count=0
                )

        monkeypatch.setattr(adapter, "_versioning", RecordingVersioning())
        monkeypatch.setattr(adapter, "_versioning_form_names", lambda: ["Form1"])
        monkeypatch.setattr(adapter, "_versioning_report_names", lambda: ["Report2"])
        monkeypatch.setattr(adapter, "_versioning_macro_names", lambda: ["Mac3"])
        monkeypatch.setattr(adapter, "_standard_module_names", lambda: ["Mod4"])
        monkeypatch.setattr(adapter, "_list_query_names", lambda: ["Qry5"])

        result = adapter.export_all_versioning(str(tmp_path / "out"))

        assert result.success
        for key in (
            "list_forms",
            "list_reports",
            "list_macros",
            "list_modules",
            "list_queries",
        ):
            assert callable(recorded.get(key)), f"{key} not passed to backend"
        assert recorded["list_forms"]() == ["Form1"]
        assert recorded["list_reports"]() == ["Report2"]
        assert recorded["list_macros"]() == ["Mac3"]
        assert recorded["list_modules"]() == ["Mod4"]
        assert recorded["list_queries"]() == ["Qry5"]

    def test_list_query_names_empty_when_disconnected(self):
        from ms_access_mcp.backends.access import AccessAdapter

        adapter = AccessAdapter("db.accdb")
        assert adapter._list_query_names() == []

    def test_list_query_names_filters_hidden_and_system_queries(self, monkeypatch):
        from ms_access_mcp.backends.access import AccessAdapter

        adapter = AccessAdapter("db.accdb")

        class FakeQDef:
            def __init__(self, name: str) -> None:
                self.Name = name

        class FakeQueryDefs:
            def __init__(self, names: list[str]) -> None:
                self._defs = [FakeQDef(n) for n in names]

            def __iter__(self):
                return iter(self._defs)

        class FakeDB:
            QueryDefs = FakeQueryDefs(["Qry5", "~wsTemp", "MSysObjects"])

        monkeypatch.setattr(adapter._dispatcher, "_started", True)
        monkeypatch.setattr(adapter._dispatcher, "_current_db", FakeDB(), raising=False)
        monkeypatch.setattr(adapter._dispatcher, "call", lambda fn: fn())

        assert adapter._list_query_names() == ["Qry5"]


class TestModuleImportEncodingContract:
    """Plan-085 operator gate: module LoadFromText needs byte-exact ANSI, no leak.

    Live ground truth (2026-10-05): LoadFromText for acModule reads the temp
    file as system-ANSI without a BOM; UTF-16 content truncates to the single
    character "A", and text-mode writes inject ``\r\r\n`` drift. The temp
    file must be removed after the call.
    """

    def test_new_module_branch_writes_ansi_bytes_and_unlinks(self):
        import locale

        dispatcher = FakeDispatcher(started=True)
        backend = VersioningBackend(dispatcher)
        captured: dict = {}

        def fake_load(kind, name, path):
            captured["kind"] = kind
            captured["name"] = name
            captured["path"] = path
            captured["bytes"] = Path(path).read_bytes()

        dispatcher.access_app.VBE = make_fake_vbe([])
        dispatcher.access_app.LoadFromText = fake_load

        code = "Sub New()\r\nEnd Sub"
        ok = backend.import_module_from_text("modTest", code)

        assert ok is True
        enc = locale.getpreferredencoding(False) or "cp1252"
        expected = f'Attribute VB_Name = "modTest"\r\n{code}'.encode(enc, errors="replace")
        assert captured["bytes"] == expected, (
            "module LoadFromText temp must be byte-exact system-ANSI (no BOM, no CRLF drift)"
        )
        assert not Path(captured["path"]).exists(), "versioning module temp file leaked"

    def test_vba_module_writer_is_byte_exact(self):
        import locale

        from ms_access_mcp.backends.access import vba

        captured: dict = {}

        class FakeApp:
            def LoadFromText(self, kind, name, path):  # noqa: N802 - COM name
                captured["path"] = path
                captured["bytes"] = Path(path).read_bytes()

        text = 'Attribute VB_Name = "GateMod"\r\nSub X()\r\nEnd Sub'
        ok = vba.load_object_from_text(FakeApp(), 5, "GateMod", text)

        assert ok is True
        enc = locale.getpreferredencoding(False) or "cp1252"
        assert captured["bytes"] == text.encode(enc, errors="replace")
        assert not Path(captured["path"]).exists(), "vba module temp file leaked"


class TestModuleImportFailureRollback:
    """An existing module keeps its code when replacing the code fails."""

    def test_existing_module_restored_when_add_from_string_fails(self):
        dispatcher = FakeDispatcher(started=True)
        backend = VersioningBackend(dispatcher)
        calls: list[str] = []

        class FakeCodeModule:
            def __init__(self) -> None:
                self.lines = "Old code line"

            @property
            def CountOfLines(self) -> int:
                return 1 if self.lines else 0

            def Lines(self, start: int, count: int) -> str:
                return self.lines

            def DeleteLines(self, start: int, count: int) -> None:
                self.lines = ""

            def AddFromString(self, code: str) -> None:
                calls.append(code)
                if len(calls) == 1:
                    raise RuntimeError("rejected")
                self.lines = code

        comp = MagicMock()
        comp.Name = "modExisting"
        comp.Type = 1
        cm = FakeCodeModule()
        comp.CodeModule = cm

        class Components:
            Count = 1

            def __call__(self, index: int):
                return comp

            def __getitem__(self, index: int):
                return comp

        class Project:
            VBComponents = Components()

        class Projects:
            Count = 1

            def __call__(self, index: int):
                return Project()

            def __getitem__(self, index: int):
                return Project()

        vbe = MagicMock()
        vbe.VBProjects = Projects()
        dispatcher.access_app.VBE = vbe

        assert backend.import_module_from_text("modExisting", "New code") is False
        assert calls == ["New code", "Old code line"]
        assert cm.CountOfLines == 1


class TestWindowsFilenameEncoding:
    def test_encoding_round_trips_and_avoids_collisions(self):
        from ms_access_mcp.backends.versioning import (
            decode_filename_component,
            encode_filename_component,
        )

        names = ["A/B", "A_B", "A B", "50% off?", "CON", "CON.txt", "Trailing.", "Trailing "]
        encoded = [encode_filename_component(name) for name in names]
        assert len(set(encoded)) == len(names)
        assert encoded[0] == "A%2FB"
        assert encoded[1] == "A_B"
        assert encoded[2] == "A B"
        assert encoded[3] == "50%25 off%3F"
        assert encoded[4] == "%43ON"
        assert encoded[5] == "%43ON.txt"
        assert encoded[6] == "Trailing%2E"
        assert encoded[7] == "Trailing%20"
        for name, value in zip(names, encoded):
            assert decode_filename_component(value) == name

    def test_legacy_filenames_decode_literally_without_percent_sequence(self):
        from ms_access_mcp.backends.versioning import decode_filename_component

        assert decode_filename_component("A_B") == "A_B"
        assert decode_filename_component("50% off_") == "50% off_"
        assert decode_filename_component("A%20B") == "A B"


class TestExportAllEncodedNames:
    def test_export_all_and_import_all_keep_name_collisions_distinct(self):
        tmpdir = Path(tempfile.mkdtemp())
        dispatcher = FakeDispatcher(started=True)
        backend = VersioningBackend(dispatcher)
        names = ["A/B", "A_B", "A B", "50% off?", "CON"]

        def save_side_effect(kind, name, path):
            with Path(path).open("wb") as f:
                f.write(b"\xff\xfe")
                f.write(f"query:{name}".encode("utf-16-le"))

        dispatcher.access_app.SaveAsText = save_side_effect
        result = backend.export_all_versioning(tmpdir, list_queries=lambda: names)

        assert result.success is True
        files = sorted(path.name for path in (tmpdir / "queries").iterdir())
        assert files == sorted(
            [
                "queries_A%2FB.txt",
                "queries_A_B.txt",
                "queries_A B.txt",
                "queries_50%25 off%3F.txt",
                "queries_%43ON.txt",
            ]
        )

        imported = []

        def fake_import_query(name, content):
            imported.append((name, content))
            return True

        monkeypatch_backend = backend
        monkeypatch_backend.import_query_from_text = fake_import_query
        import_result = backend.import_all_versioning(tmpdir)
        assert import_result.errors is None
        imported_by_name = dict(imported)
        assert set(imported_by_name) == set(names)
        for name in names:
            assert imported_by_name[name] == f"query:{name}"


class TestAtomicWrite:
    def test_atomic_write_leaves_no_temp_and_preserves_target_on_failure(self, monkeypatch):
        from ms_access_mcp.backends.versioning import atomic_write_bytes

        tmpdir = Path(tempfile.mkdtemp())
        target = tmpdir / "out.txt"
        atomic_write_bytes(target, b"one")
        assert target.read_bytes() == b"one"
        assert list(tmpdir.iterdir()) == [target]

        def fail_replace(self, other):
            raise OSError("replace failed")

        monkeypatch.setattr(Path, "replace", fail_replace)
        with pytest.raises(OSError, match="replace failed"):
            atomic_write_bytes(target, b"two")
        assert target.read_bytes() == b"one"
        assert list(tmpdir.iterdir()) == [target]

    def test_export_all_and_schema_ddl_use_shared_atomic_write(self, monkeypatch):
        import ms_access_mcp.backends.versioning as versioning_module

        tmpdir = Path(tempfile.mkdtemp())
        dispatcher = FakeDispatcher(started=True)
        backend = VersioningBackend(dispatcher)
        calls = []
        original = versioning_module.atomic_write_bytes

        def recording(path, data):
            calls.append(Path(path).name)
            original(path, data)

        def fake_save(kind, name, path):
            with Path(path).open("wb") as f:
                f.write(b"\xff\xfe")
                f.write("Content".encode("utf-16-le"))

        dispatcher.access_app.SaveAsText = fake_save
        monkeypatch.setattr(versioning_module, "atomic_write_bytes", recording)
        backend.export_all_versioning(tmpdir, list_queries=lambda: ["QryOne"])
        backend.export_schema_ddl(
            tmpdir,
            list_tables=lambda: [{"name": "T", "columns": [{"name": "ID", "type": "Long", "size": 4}]}],
            list_relationships=lambda: [],
        )
        assert "queries_QryOne.txt" in calls
        assert "ddl_tables.sql" in calls
        assert "ddl_relationships.sql" in calls


class TestListingFailures:
    def test_export_all_listing_failures_name_kind_and_keep_earlier_files(self):
        tmpdir = Path(tempfile.mkdtemp())
        dispatcher = FakeDispatcher(started=True)
        backend = VersioningBackend(dispatcher)
        queries_dir = tmpdir / "queries"
        queries_dir.mkdir()
        earlier = queries_dir / "queries_QryExisting.txt"
        earlier.write_bytes(b"earlier bytes")

        def failing_lister():
            raise RuntimeError("list boom")

        for keyword, expected in [
            ("list_forms", "form"),
            ("list_reports", "report"),
            ("list_macros", "macro"),
            ("list_queries", "query"),
            ("list_modules", "module"),
        ]:
            result = backend.export_all_versioning(tmpdir, **{keyword: failing_lister})
            assert result.success is False, keyword
            assert expected in (result.error or "").lower(), (keyword, result.error)
            assert earlier.read_bytes() == b"earlier bytes"
            assert sorted(p.name for p in queries_dir.iterdir()) == [earlier.name]

    def test_export_schema_ddl_listing_failures_name_kind_and_keep_files(self):
        tmpdir = Path(tempfile.mkdtemp())
        dispatcher = FakeDispatcher(started=True)
        backend = VersioningBackend(dispatcher)
        schema_dir = tmpdir / "schema"
        schema_dir.mkdir()
        tables_file = schema_dir / "ddl_tables.sql"
        rels_file = schema_dir / "ddl_relationships.sql"
        tables_file.write_text("OLD TABLES", encoding="utf-8")
        rels_file.write_text("OLD RELS", encoding="utf-8")
        tables = [{"name": "T", "columns": [{"name": "ID", "type": "Long", "size": 4}]}]
        rels = [{"name": "R", "table": "T", "foreign_table": "T", "columns": ["ID"], "foreign_columns": ["ID"]}]

        def failing_tables():
            raise RuntimeError("table boom")

        result = backend.export_schema_ddl(
            tmpdir, list_tables=failing_tables, list_relationships=lambda: rels
        )
        assert result.success is False
        assert "table" in (result.error or "").lower()
        assert tables_file.read_text(encoding="utf-8") == "OLD TABLES"
        assert rels_file.read_text(encoding="utf-8") == "OLD RELS"

        def failing_rels():
            raise RuntimeError("relationship boom")

        result = backend.export_schema_ddl(
            tmpdir, list_tables=lambda: tables, list_relationships=failing_rels
        )
        assert result.success is False
        assert "relationship" in (result.error or "").lower()
        assert tables_file.read_text(encoding="utf-8") == "OLD TABLES"
        assert rels_file.read_text(encoding="utf-8") == "OLD RELS"

    def test_export_schema_ddl_empty_relationships_is_success(self):
        tmpdir = Path(tempfile.mkdtemp())
        dispatcher = FakeDispatcher(started=True)
        backend = VersioningBackend(dispatcher)
        result = backend.export_schema_ddl(
            tmpdir,
            list_tables=lambda: [{"name": "T", "columns": [{"name": "ID", "type": "Long", "size": 4}]}],
            list_relationships=lambda: [],
        )
        assert result.success is True
        assert result.relationships_exported == 0
        assert Path(result.ddl_relationships or "").read_bytes() == b""

    def test_access_list_query_names_propagates_failure(self, monkeypatch):
        from ms_access_mcp.backends.access import AccessAdapter

        adapter = AccessAdapter("db.accdb")

        class BadQueryDefs:
            def __iter__(self):
                raise RuntimeError("QueryDefs failed")

        class FakeDB:
            QueryDefs = BadQueryDefs()

        monkeypatch.setattr(adapter._dispatcher, "_started", True)
        monkeypatch.setattr(adapter._dispatcher, "_current_db", FakeDB(), raising=False)
        monkeypatch.setattr(adapter._dispatcher, "call", lambda fn: fn())
        with pytest.raises(RuntimeError, match="QueryDefs failed"):
            adapter._list_query_names()

    def test_access_schema_ddl_listers_propagate_failure(self, monkeypatch):
        from ms_access_mcp.backends.access import AccessAdapter
        from ms_access_mcp.backends.schema_inspector import SchemaInspector

        adapter = AccessAdapter("db.accdb")
        monkeypatch.setattr(adapter._dispatcher, "_started", True)

        def fail_tables(self):
            raise RuntimeError("tables failed")

        monkeypatch.setattr(SchemaInspector, "get_tables", fail_tables)
        with pytest.raises(RuntimeError, match="tables failed"):
            adapter._schema_ddl_tables()

        def fail_rels(self):
            raise RuntimeError("relationships failed")

        monkeypatch.setattr(SchemaInspector, "get_relationships", fail_rels)
        with pytest.raises(RuntimeError, match="relationships failed"):
            adapter._schema_ddl_relationships()


class TestImportDoubleFailure:
    """A failed import whose rollback also fails must name the damage and save the old text."""

    def _text_double_failure(self, monkeypatch, tmp_path):
        dispatcher = FakeDispatcher(started=True)
        backend = VersioningBackend(dispatcher)
        monkeypatch.setenv("ACCESS_MCP_ALLOWED_DIRS", str(tmp_path))
        state = ["OLD FORM TEXT"]

        def fake_save(kind, name):
            return state[0]

        load_calls: list[tuple[int, str, str]] = []

        def fake_load(kind, name, path):
            if len(load_calls) == 0:
                state[0] = "DAMAGED TEXT"
            load_calls.append((kind, name, path))
            raise RuntimeError("Access rejected the import")

        monkeypatch.setattr(backend, "_save_as_text", fake_save)
        dispatcher.access_app.LoadFromText = fake_load
        return backend, tmp_path

    def test_load_from_text_double_failure_names_backup_and_damage(self, monkeypatch, tmp_path):
        backend, allowed = self._text_double_failure(monkeypatch, tmp_path)

        with pytest.raises(Exception) as excinfo:
            backend.import_query_from_text("OddQuery", "new text")

        message = str(excinfo.value)
        assert "import failed" in message.lower(), message
        assert "previous version could not be restored" in message.lower(), message
        assert "object may be damaged" in message.lower(), message
        files = [path for path in allowed.iterdir() if path.is_file()]
        assert len(files) == 1, files
        assert files[0].read_text(encoding="utf-8") == "OLD FORM TEXT"
        assert str(files[0]) in message

    def test_load_from_text_double_failure_without_allowed_place_says_backup_not_saved(
        self, monkeypatch, tmp_path
    ):
        backend, allowed = self._text_double_failure(monkeypatch, tmp_path)
        monkeypatch.setenv("ACCESS_MCP_ALLOWED_DIRS", "")

        with pytest.raises(Exception) as excinfo:
            backend.import_query_from_text("OddQuery", "new text")

        message = str(excinfo.value)
        assert "previous version could not be restored" in message.lower(), message
        assert "object may be damaged" in message.lower(), message
        assert "backup could not be saved" in message.lower(), message
        assert [path for path in allowed.iterdir() if path.is_file()] == []

    def test_successful_restore_still_returns_false_and_saves_no_backup(
        self, monkeypatch, tmp_path
    ):
        dispatcher = FakeDispatcher(started=True)
        backend = VersioningBackend(dispatcher)
        monkeypatch.setenv("ACCESS_MCP_ALLOWED_DIRS", str(tmp_path))
        state = ["OLD FORM TEXT"]

        def fake_save(kind, name):
            return state[0]

        calls = []

        def fake_load(kind, name, path):
            calls.append(path)
            if len(calls) == 1:
                state[0] = "DAMAGED TEXT"
                raise RuntimeError("Access rejected the import")
            state[0] = "OLD FORM TEXT"

        monkeypatch.setattr(backend, "_save_as_text", fake_save)
        dispatcher.access_app.LoadFromText = fake_load

        assert backend.import_query_from_text("OddQuery", "new text") is False
        assert len(calls) == 2
        assert [path for path in tmp_path.iterdir() if path.is_file()] == []

    def test_module_double_failure_saves_old_code_and_names_damage(
        self, monkeypatch, tmp_path
    ):
        dispatcher = FakeDispatcher(started=True)
        backend = VersioningBackend(dispatcher)
        monkeypatch.setenv("ACCESS_MCP_ALLOWED_DIRS", str(tmp_path))
        calls: list[str] = []

        class FakeCodeModule:
            def __init__(self) -> None:
                self.lines = "Old module code"

            @property
            def CountOfLines(self) -> int:
                return 1 if self.lines else 0

            def Lines(self, start: int, count: int) -> str:
                return self.lines

            def DeleteLines(self, start: int, count: int) -> None:
                self.lines = ""

            def AddFromString(self, code: str) -> None:
                calls.append(code)
                if len(calls) <= 2:
                    raise RuntimeError("module write rejected")
                self.lines = code

        comp = MagicMock()
        comp.Name = "modExisting"
        comp.Type = 1
        comp.CodeModule = FakeCodeModule()

        class Components:
            Count = 1

            def __call__(self, index: int):
                return comp

            def __getitem__(self, index: int):
                return comp

        class Project:
            VBComponents = Components()

        class Projects:
            Count = 1

            def __call__(self, index: int):
                return Project()

            def __getitem__(self, index: int):
                return Project()

        vbe = MagicMock()
        vbe.VBProjects = Projects()
        dispatcher.access_app.VBE = vbe

        with pytest.raises(Exception) as excinfo:
            backend.import_module_from_text("modExisting", "New code")

        message = str(excinfo.value)
        assert "import failed" in message.lower(), message
        assert "previous version could not be restored" in message.lower(), message
        assert "object may be damaged" in message.lower(), message
        files = [path for path in tmp_path.iterdir() if path.is_file()]
        assert len(files) == 1, files
        assert files[0].read_text(encoding="utf-8") == "Old module code"
        assert str(files[0]) in message
