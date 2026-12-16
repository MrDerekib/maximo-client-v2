"""T0. No se abre ningún navegador ni se accede al almacén de Windows."""
import tests  # Aislar antes de importar MD.
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from io import StringIO
import inspect
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import unittest
from unittest.mock import Mock, patch

import app_paths
import config
from credential_store import CredentialStoreError
import login_guard
import maximo_client as md
from tests.test_support import temporary_directory
from tools import md_t1_runner as runner


USER = "FICT-USER"
PASSWORD = "FICT-PASS-123"
OT = "FICT-OT-456"
STATUS = "FICT-STATUS"
PRIVATE = f"{USER} {PASSWORD} {OT} {STATUS} https://fict.invalid/"


class RunnerTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(temporary_directory()))
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=str(root)))
        self.addCleanup(logging.disable, logging.root.manager.disable)
        # Evitar que logging.basicConfig conserve el stderr temporal del runner.
        self.enterContext(patch.object(logging.root, "handlers", [logging.NullHandler()]))
        self.cases = root / "MaximoDesktop-t1" / "cases.json"
        self.cases.parent.mkdir()
        self.profile = root / "fake-profile"
        self.config_path = root / "initialized.json"
        self.config_path.touch()
        self.legacy = root / "config.json"
        self.profiles = root / "profiles"
        self.store = Mock(spec_set=["exists"])
        self.store.exists.return_value = True
        self.enterContext(patch.multiple(app_paths, BASE_DIR=root, CONFIG_PATH=self.config_path,
                                         CREDENTIAL_PATH=self.store, EDGE_PROFILE_DIR=self.profiles))
        self.write_case()
        self.driver = Mock(spec_set=["execute_script", "window_handles", "quit"])
        self.create = self.enterContext(patch.object(md, "create_edge_profile", return_value=str(self.profile)))
        self.cleanup = self.enterContext(patch.object(md, "cleanup_edge_profile", return_value=True))
        self.setup = self.enterContext(patch.object(md, "setup_driver", return_value=self.driver))
        self.login = self.enterContext(patch.object(md, "login"))
        self.open = self.enterContext(patch.object(md, "open_workorders_app"))
        self.read = self.enterContext(patch.object(md, "read_workorder_status", return_value=STATUS))
        self.credentials = self.enterContext(patch.object(config, "get_credentials", return_value=(USER, PASSWORD)))
        self.enterContext(patch.object(md, "get_credentials", self.credentials))
        # Ejecutar el mismo worker con los mocks locales. CLI y spawn reales se
        # prueban aparte con un módulo ficticio en un directorio desechable.
        ctx = runner.multiprocessing.get_context("spawn")
        self.enterContext(patch.object(ctx, "Process", side_effect=self.inline_process))
        self.enterContext(patch.object(runner, "_worker_job", return_value=nullcontext()))
        self.enterContext(patch.object(os, "dup2"))

    @staticmethod
    def inline_process(target, args):
        process = Mock(exitcode=0)
        process.join.side_effect = lambda timeout: target(*args)
        process.is_alive.return_value = False
        return process

    def write_case(self, **overrides):
        entry = dict(authorized=True, scenario="wo_status_match", ot=OT, expected_status=STATUS)
        entry.update(overrides)
        self.cases.write_text(json.dumps({"demo": entry}), encoding="utf-8")

    def check_run(self, code, stage, args=("run", "demo"), case="demo"):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            exit_code = runner.main(args)
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(len(out.getvalue().splitlines()), 1)
        for secret in PRIVATE.split():
            self.assertNotIn(secret, out.getvalue())
        result = json.loads(out.getvalue())
        ms = result.pop("ms")
        self.assertIsInstance(ms, int)
        self.assertGreaterEqual(ms, 0)
        verdict = {"OK": "pass", "E_MISMATCH": "fail"}.get(code, "error")
        self.assertEqual(result, dict(case="" if stage == "case" else case, verdict=verdict, stage=stage, code=code))
        self.assertEqual(exit_code, 0 if code == "OK" else 1)
        if self.create.called:
            self.cleanup.assert_called_once_with(str(self.profile))
            if self.setup.called and not self.setup.side_effect:
                self.driver.quit.assert_called_once_with()
        else:
            self.setup.assert_not_called()
            self.cleanup.assert_not_called()

    def test_login_only(self):
        self.write_case(scenario="login")
        self.check_run("OK", "login")
        self.login.assert_called_once_with(self.driver)
        self.credentials.assert_not_called()
        self.open.assert_not_called()
        self.read.assert_not_called()

    def test_open_only(self):
        self.write_case(scenario="open_workorders")
        self.check_run("OK", "open_workorders")
        self.login.assert_called_once_with(self.driver)
        self.open.assert_called_once_with(self.driver)
        self.read.assert_not_called()

    def test_status(self):
        self.check_run("OK", "wo_status_match")
        self.setup.assert_called_once_with(headless=True, profile_dir=str(self.profile), download_dir=str(self.profile))
        self.login.assert_called_once_with(self.driver)
        self.open.assert_called_once_with(self.driver)
        self.read.assert_called_once_with(self.driver, OT)

    def test_mismatch(self):
        self.write_case(expected_status="FICT-OTHER")
        self.check_run("E_MISMATCH", "wo_status_match")

    def test_missing_case_or_file(self):
        self.check_run("E_NOCASE", "case", ("run", OT))
        self.cases.unlink()
        self.check_run("E_NOCASE", "case")
        self.assertFalse(self.cases.exists())
        self.create.assert_not_called()

    def test_no_authorization_or_invalid_scenario(self):
        for changes in ({"authorized": False}, {"authorized": 1}, {"authorized": "true"},
                        {"scenario": "close"}, {"ot": ""}, {"ot": OT + "\ue007"},
                        {"ot": OT + "\n"}, {"expected_status": None}):
            with self.subTest(changes=changes):
                self.write_case(**changes)
                self.check_run("E_NOCASE", "case")
        self.create.assert_not_called()

    def test_reject_arbitrary_arguments_without_echo(self):
        for args in ((), ("eval", "demo"), ("run", "demo", "--ot", OT),
                     ("run", "demo", "--target", PASSWORD), ("run", PRIVATE)):
            self.check_run("E_NOCASE", "case", args, "")
        self.create.assert_not_called()

    def test_help_without_case(self):
        out, err = StringIO(), StringIO()
        with patch.object(runner, "_case") as lookup, redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(runner.main(["--help"]), 0)
        lookup.assert_not_called()
        self.create.assert_not_called()
        self.assertEqual(err.getvalue(), "")
        for token in ("run", "diagnose", "--target", "200", *runner.CODES):
            self.assertIn(token, out.getvalue())

    def test_uninitialized_or_legacy_destination_is_untouched(self):
        with patch.object(runner, "_supervise") as supervise, patch.object(runner, "_sweep_profiles") as sweep:
            for target in ("dev", "md"):
                with self.subTest(target=target):
                    self.config_path.unlink()
                    args = ("run", "login", "--target", target)
                    self.check_run("E_NOINIT", "case", args)
                    self.assertFalse(self.config_path.exists())
                    self.config_path.touch()
                    self.legacy.touch()
                    self.check_run("E_NOINIT", "case", args)
                    self.assertTrue(self.legacy.exists())
                    self.legacy.unlink()
            sweep.assert_not_called()
            supervise.assert_not_called()
        self.create.assert_not_called()
        self.store.exists.assert_not_called()

    def test_only_old_t1_profile_directories_are_swept(self):
        self.profiles.mkdir()
        old = self.profiles / "maximo-t1-old"
        other = self.profiles / "maximo-edge-old"
        recent = self.profiles / "maximo-t1-new"
        file = self.profiles / "maximo-t1-file"
        for path in (old, other, recent):
            path.mkdir()
        file.touch()
        stale = time.time() - 3700
        for path in (old, other, file):
            os.utime(path, (stale, stale))
        with patch.object(runner, "_sweep_profiles", wraps=runner._sweep_profiles) as sweep:
            self.assertEqual(runner._run("login", "dev", False, time.monotonic() + 10)["code"], "OK")
            sweep.assert_called_once_with(self.profiles, self.cleanup)
        self.assertEqual([call.args[0] for call in self.cleanup.call_args_list], [old, str(self.profile)])

    def test_read_only_surface(self):
        source = Path(runner.__file__).read_text(encoding="utf-8")
        self.assertEqual(source.count(".click("), 1)
        self.assertIn('info["next"].click()', source)
        for forbidden in ("send_keys", "sendEvent", "Keys", ".submit(", "find_element("):
            self.assertNotIn(forbidden, source)
        compact = "".join((runner._TABLE + inspect.getsource(runner._inspect)).split())
        for forbidden in (".value=", "setAttribute", "dispatchEvent", ".remove(", "appendChild",
                          ".checked", ".innerHTML="):
            self.assertNotIn(forbidden, compact)

    @unittest.skipUnless(shutil.which("node"), "Node no disponible")
    def test_table_javascript_with_synthetic_dom(self):
        script = r"""
const assert = require('node:assert/strict');
const table = new Function('document', 'getComputedStyle', require('node:fs').readFileSync(0, 'utf8'));
const visible = {getClientRects: () => [{}]};
let anchors = [];
const document = {
  querySelectorAll(selector) {
    if (selector === '[id="mx38-lb4"]') return anchors;
    if (selector === 'tr.tablerow') return rows;
    return [];
  }
};
const read = () => table(document, () => ({visibility: 'visible'}));
assert.deepEqual(read(), {anchors: 0, reason: 'no_anchor'});
anchors = [visible, visible];
assert.deepEqual(read(), {anchors: 2, reason: 'many_anchors'});
anchors = [visible];
assert.deepEqual(read(), {anchors: 1, reason: 'no_container'});

const head = {...visible, matches: () => true,
  cells: [1, 2].map(colSpan => ({localName:'th', innerText:'FICT-HEADER', colSpan}))};
function row(index, spans, nested) {
  const cells = spans.map(colSpan => ({
    colSpan, matches: () => false,
    get innerText() { throw Error('cell text'); }, get value() { throw Error('cell value'); }
  }));
  return {...visible, id:'mx38_tbod_tdrow-[R:' + index + ']', classList:['tablerow'], cells,
    matches: () => false, querySelector: () => null,
    querySelectorAll: selector => selector === 'td' ? cells.concat(nested) : []};
}
const rows = [row(0, [3], []), row(1, [1, 1, 1], [{}])];
const root = {
  querySelector: () => rows[0],
  querySelectorAll(selector) {
    if (selector === 'tr') return [head, ...rows];
    if (selector === 'tr.tablerow') return rows;
    if (selector === 'label') return [{...visible, innerText:'1 - 1 de 1'}];
    return [];
  }
};
anchors = [{...visible, parentElement:root}];
const result = read();
assert.equal(result.anchors, 1);
assert.equal(result.header_cells, 2);
assert.equal(result.header_width, 3);
assert.equal(result.scope_matches, true);
assert.deepEqual(result.rows.map(r => [r.cells, r.span]), [[1, 3], [3, 3]]);
assert.deepEqual(result.snapshot_sizes, [1, 4]);
assert.deepEqual(result.range, [1, 1, 1]);
"""
        result = subprocess.run(["node", "-e", script], input=runner._TABLE,
                                capture_output=True, encoding="utf-8", timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_corrupt_json(self):
        self.cases.write_text(PRIVATE, encoding="utf-8")
        self.check_run("E_UNKNOWN", "case")
        self.create.assert_not_called()

    def test_missing_credentials(self):
        self.store.exists.return_value = False
        self.login.side_effect = md.MaximoCredentialsError(PRIVATE)
        self.check_run("E_NOCRED", "login")
        self.store.exists.assert_called_once_with()
        self.credentials.assert_not_called()
        self.open.assert_not_called()

    def test_setup_error(self):
        self.setup.side_effect = CredentialStoreError(PRIVATE)
        self.check_run("E_NOCRED", "driver")
        self.driver.quit.assert_not_called()
        self.login.assert_not_called()

    def test_login_errors(self):
        for error, code in ((md.MaximoCredentialsError, "E_AUTH"),
                            (login_guard.MaximoAccessBlockedError, "E_AUTH"),
                            (md.MaximoLoginError, "E_LOGIN"),
                            (login_guard.MaximoNetworkError, "E_NET"),
                            (login_guard.MaximoServiceError, "E_NET")):
            with self.subTest(error=error):
                self.login.side_effect = error(PRIVATE)
                self.driver.reset_mock()
                self.cleanup.reset_mock()
                self.check_run(code, "login")
                self.open.assert_not_called()
        self.store.exists.assert_called_once_with()
        self.credentials.assert_not_called()

    def test_raw_network_error(self):
        self.open.side_effect = md.WebDriverException("net::ERR_CONNECTION_RESET " + PRIVATE)
        self.check_run("E_NET", "open_workorders")
        self.read.assert_not_called()

    def test_selenium_timeout(self):
        self.read.side_effect = md.TimeoutException(PRIVATE)
        self.check_run("E_TIMEOUT", "wo_status_match")

    def test_idle_runtime_timeout(self):
        with patch("workorder_start.WorkorderStarter.idle", side_effect=RuntimeError("Tiempo agotado: " + PRIVATE)):
            self.check_run("E_TIMEOUT", "list_structure", ("run", "list_structure"), "list_structure")

    def test_unknown_error_and_noise(self):
        def noisy_login(driver):
            logging.critical(PRIVATE)
            print(PRIVATE)
            print(PRIVATE, file=sys.stderr)
            raise RuntimeError(PRIVATE)

        self.login.side_effect = noisy_login
        with patch.object(logging.root, "handle") as handle:
            self.check_run("E_UNKNOWN", "login")
            handle.assert_not_called()

    def test_quit_error_still_cleans_profile(self):
        self.driver.quit.side_effect = RuntimeError(PRIVATE)
        self.check_run("E_UNKNOWN", "cleanup")

    def test_cleanup_error_cannot_pass(self):
        self.cleanup.return_value = False
        self.check_run("E_UNKNOWN", "cleanup")

    def hung_worker(self, stage, failure=None):
        process = Mock(pid=123)
        process.is_alive.return_value = True
        ctx = runner.multiprocessing.get_context("spawn")
        with patch.object(ctx, "Process", return_value=process), patch.object(subprocess, "run", side_effect=failure) as stop:
            self.check_run("E_TIMEOUT", stage)
        process.kill.assert_called_once_with()
        if os.name == "nt":
            self.assertEqual(stop.call_args.args[0][1:], ["/PID", "123", "/T", "/F"])
            if "SystemRoot" not in os.environ:
                self.assertEqual(stop.call_args.args[0][0], Path(r"C:\Windows\System32\taskkill.exe"))

    def test_hung_worker(self):
        self.hung_worker("driver")

    def test_taskkill_failure_still_kills_worker(self):
        os.environ.pop("SystemRoot", None)
        self.hung_worker("driver", OSError(PRIVATE))

    def test_timeout_and_cleanup_failure(self):
        self.cleanup.return_value = False
        self.hung_worker("cleanup")

    def fake_list(self):
        self.page = 1
        self.next_link = Mock(spec_set=["is_enabled", "is_displayed", "click"])
        self.next_link.click.side_effect = lambda: setattr(self, "page", self.page + 1)
        self.headers = ["Orden de trabajo", "Estado", "Cliente"]
        self.header_rows = 1
        self.header_cells = None
        self.rows = [[OT, STATUS, "FICT-ROW-TEXT"], ["", "", ""]]
        self.row_ids = ["mx38_row_0", "mx38_row_1"]
        self.classes = {}
        self.spans = {}
        self.table_error = None
        self.ranges = None
        self.snapshot = Mock()
        self.dialogs = []
        self.date_elements = []
        self.driver.window_handles = [PRIVATE]

        def execute(script, *args):
            if script == runner._TABLE:
                if self.table_error:
                    return self.table_error
                ranges = self.ranges if self.ranges is not None else [[2*self.page-1, 2*self.page, 10]]
                rows = [dict(id=self.row_ids[i], classes=self.classes.get(i, ["tablerow"]),
                             cells=len(row), span=self.spans.get(i, len(row)), empty=not any(row), filter=False)
                        for i, row in enumerate(self.rows)]
                return {"anchors": 1, "headers": self.headers, "rows": rows, "header_rows": self.header_rows,
                        "snapshot_sizes": [len(row) for row in self.rows], "header_width": len(self.headers),
                        "header_cells": len(self.headers) if self.header_cells is None else self.header_cells,
                        "th_count": len(self.headers),
                        "scope_matches": all(self.row_ids), "range_candidates": len(ranges),
                        "range": ranges[0] if len(ranges) == 1 else [],
                        "next": self.next_link, "previous": self.page > 1}
            if "worklog" in script or "return {rows,totals}" in script:
                self.snapshot()
                return {"rows": [dict(id=self.row_ids[i], cells=row) for i, row in enumerate(self.rows)]}
            if "location.pathname" in script:
                return dict(ready="complete", path="/maximo/" + OT, frames=1, selectors=[
                    {"selector": name, "found": True, "count": 1, "visible": True, "clickable": True,
                     "tag": "input", "id": name, "class": PASSWORD, "value": PRIVATE}
                    for name in args[0]])
            if "loading-overlay" in script:
                return True
            if "return visibleDialogs;" in script:
                return self.dialogs
            if script == runner._STATUS_DATE:
                return self.date_elements
            raise RuntimeError(PRIVATE)

        self.driver.execute_script.side_effect = execute

    def diagnose(self, case, code="OK"):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = runner.main(["diagnose", case])
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(len(out.getvalue().splitlines()), 1)
        self.assertLessEqual(len(out.getvalue().encode()), runner.LIMIT + 2)
        for secret in [*PRIVATE.split(), "FICT-ROW-TEXT", "FICT-OTHER", "FICT-HEADER", "FICT-ID", "FICT-CLASS"]:
            self.assertNotIn(secret, out.getvalue())
        data = json.loads(out.getvalue())
        self.assertEqual(data["case"], case)
        self.assertEqual(data["code"], code)
        self.assertEqual(result, int(code != "OK"))
        self.driver.quit.assert_called_once()
        self.cleanup.assert_called_once_with(str(self.profile))
        for step in data["steps"]:
            self.assertGreaterEqual(step["ms"], 0)
            self.assertIn(step["result"], ("pass", "fail", "error"))
            self.assertEqual(step["ready"], "complete")
            self.assertEqual(step["frames"], 1)
            self.assertEqual(step["tabs"], 1)
        return data

    def test_diagnose_builtins_without_file(self):
        self.cases.unlink()
        self.fake_list()
        for name in ("login", "open_workorders", "list_structure", "list_pagination", "detail_first_row"):
            with self.subTest(name=name):
                self.page = 1
                self.driver.reset_mock()
                self.cleanup.reset_mock()
                self.next_link.reset_mock()
                with patch.object(Path, "read_text", side_effect=AssertionError("unexpected file access")):
                    data = self.diagnose(name)
                self.assertEqual(data["stage"], name)
                steps = {step["stage"]: step for step in data["steps"]}
                self.assertTrue(steps["login"]["selectors"][0]["found"])
                if name != "login":
                    self.assertEqual(steps["open_workorders"]["selectors"][1]["id"], "quicksearch")
                if name.startswith("list_") or name == "detail_first_row":
                    table = data["tables"][0]
                    self.assertEqual(table["headers"], ["Orden de trabajo", "Estado", "Cliente"])
                    self.assertEqual((table["rows"], table["columns"], table["empty_rows"]), (2, 3, 1))
                    self.assertEqual((table["page"], table["pages"]), (1, 5))
                    self.assertTrue(table["next"])
                    self.assertFalse(table["previous"])
                if name == "list_pagination":
                    self.assertEqual([t["page"] for t in data["tables"]], [1, 2, 3])
                    self.assertEqual(self.next_link.click.call_count, 2)
                else:
                    self.next_link.click.assert_not_called()
                if name == "detail_first_row":
                    self.read.assert_called_once_with(self.driver, OT)
                    self.assertEqual([f["field"] for f in data["fields"]], ["ot", "list_status", "detail_status"])
                    self.assertEqual(data["fields"][0]["length"], len(OT))
                    self.assertEqual(data["fields"][0]["kind"], "mixed")
                    self.assertFalse(data["fields"][0]["matches"])

    def test_run_builtin_is_compact(self):
        self.cases.unlink()
        self.fake_list()
        self.check_run("OK", "detail_first_row", ("run", "detail_first_row"), "detail_first_row")

    def test_diagnose_local_case_mismatch(self):
        self.fake_list()
        self.write_case(expected_status="FICT-OTHER")
        data = self.diagnose("demo", "E_MISMATCH")
        self.assertEqual(data["verdict"], "fail")
        self.assertEqual(data["steps"][-1]["result"], "fail")
        self.assertEqual(data["fields"][-1]["length"], len(STATUS))

    def test_diagnose_exception_no_message(self):
        self.fake_list()
        self.open.side_effect = RuntimeError(PRIVATE)
        data = self.diagnose("open_workorders", "E_UNKNOWN")
        self.assertEqual(data["stage"], "open_workorders")
        self.assertEqual(data["exception"], "RuntimeError")
        self.assertEqual(data["steps"][-1]["result"], "error")
        self.assertTrue(1 <= len(data["trace"]) <= 3)
        for frame in data["trace"]:
            self.assertEqual(set(frame), {"file", "line", "function"})
            self.assertEqual(frame["file"], "md_t1_runner.py")

    def test_ambiguous_column_stops_before_search(self):
        self.fake_list()
        self.headers[-1] = "Estado"
        self.diagnose("detail_first_row", "E_STRUCTURE")
        self.snapshot.assert_not_called()
        self.read.assert_not_called()

    def test_filter_row_and_twenty_data_rows(self):
        self.fake_list()
        self.ranges = [[1, 20, 57]]
        self.rows = [["FICT-ROW-TEXT"]] + [self.rows[0]] * 20
        self.row_ids = ["mx38_tfrow"] + [f"mx38-tbod-{i}" for i in range(20)]
        self.classes = {0: ["tablerow", "filterrow", "FICT-CLASS"], 20: ["tablerow", "even"]}
        table = self.diagnose("list_structure")["tables"][0]
        self.assertEqual(table["range"], [1, 20, 57])
        self.assertEqual((table["range_candidates"], table["pages"]), (1, 3))
        self.assertEqual((table["visible_rows"], table["rows"], table["excluded_rows"]), (21, 20, 1))
        self.assertEqual(table["excluded_by_reason"], {"filter": [0]})
        self.assertEqual(table["id_shapes"], {"other": 1, "mx38-tbod-n": 20})
        self.assertEqual(table["classes_unknown"], 1)
        self.assertEqual(table["cell_counts"], {"1": 1, "3": 20})
        self.assertEqual(table["first_classes"], ["tablerow", "filterrow"])
        self.assertEqual(table["last_classes"], ["tablerow", "even"])
        self.assertEqual((table["header_rows"], table["header_cells"], table["th_count"]), (1, 3, 3))
        self.assertNotIn("mx38-tbod-0", json.dumps(table))
        self.snapshot.assert_not_called()
        self.next_link.click.assert_not_called()

    def test_unexplained_extra_row_is_not_discarded(self):
        self.fake_list()
        self.ranges = [[1, 20, 57]]
        self.rows = [self.rows[0]] * 20 + [["", "", ""]]
        self.row_ids = [f"mx38_tbod_{i}" for i in range(20)] + ["mx38_FICT-ID"]
        data = self.diagnose("list_structure", "E_STRUCTURE")
        table = data["tables"][0]
        self.assertEqual(data["verdict"], "error")
        self.assertEqual(data["steps"][-1]["result"], "error")
        self.assertEqual(table["range"], [1, 20, 57])
        self.assertEqual((table["rows"], table["empty_rows"], table["excluded_rows"]), (21, 1, 0))
        self.assertEqual(table["id_shapes"], {"mx38_tbod_n": 20, "other": 1})
        self.assertEqual(table["cell_counts"], {"3": 21})
        self.snapshot.assert_not_called()

    def test_detail_skips_only_the_identified_filter(self):
        self.fake_list()
        self.row_ids.insert(0, "mx38-tfrow")
        self.rows.insert(0, ["FICT-OTHER", "FICT-OTHER", "FICT-ROW-TEXT"])
        self.diagnose("detail_first_row")
        self.read.assert_called_once_with(self.driver, OT)

    def single_cell_table(self, index):
        self.fake_list()
        self.ranges = [[1, 20, 1683]]
        self.headers += ["Descripción"] * 8 + ["FICT-HEADER"] * 18
        self.rows = [self.rows[0] + ["FICT-ROW-TEXT"] * 26] * 20
        self.rows.insert(index, ["FICT-OTHER"])
        self.spans[index] = 29
        self.row_ids = [f"mx38_tdrow_{i}" for i in range(21)]
        self.classes[index] = ["tablerow", "FICT-CLASS"]

    def test_single_cell_first_middle_last(self):
        for index in (0, 10, 20):
            with self.subTest(index=index):
                self.cleanup.reset_mock()
                self.driver.reset_mock()
                self.single_cell_table(index)
                table = self.diagnose("list_structure")["tables"][0]
                self.assertEqual(table["range"], [1, 20, 1683])
                self.assertEqual((table["visible_rows"], table["rows"], table["excluded_rows"]), (21, 20, 1))
                self.assertEqual(table["excluded_by_reason"], {"single_cell": [index]})
                self.assertEqual(table["cell_counts"], {"29": 20, "1": 1})
                self.assertEqual(table["snapshot_cells"], {"29": 20, "1": 1})
                self.assertEqual(table["id_shapes"], {"mx38_tdrow_n": 21})
                self.assertEqual((table["anchors"], table["classes_unknown"]), (1, 1))
                self.assertEqual(table["headers_unknown"], 18)
                self.assertEqual(table["missing_headers"], list(range(11, 29)))
                self.snapshot.assert_not_called()
                self.next_link.click.assert_not_called()

    def test_run_structure_also_excludes_single_cell(self):
        self.single_cell_table(10)
        self.check_run("OK", "list_structure", ("run", "list_structure"), "list_structure")

    def test_run_fails_if_range_still_wrong_after_exclusion(self):
        self.single_cell_table(20)
        self.ranges = [[1, 21, 1683]]
        self.check_run("E_STRUCTURE", "list_structure", ("run", "list_structure"), "list_structure")
        self.next_link.click.assert_not_called()

    def test_detail_must_not_guess_columns_after_exclusion(self):
        self.single_cell_table(0)
        self.headers[0] = "FICT-HEADER"
        table = self.diagnose("detail_first_row", "E_STRUCTURE")["tables"][0]
        self.assertEqual(table["excluded_by_reason"], {"single_cell": [0]})
        self.assertEqual(table["missing_headers"], [0, *range(11, 29)])
        self.snapshot.assert_not_called()
        self.read.assert_not_called()

    def test_detail_uses_first_data_row_after_exclusion(self):
        self.single_cell_table(0)
        self.headers[11:] = ["Descripción"] * 18
        table = self.diagnose("detail_first_row")["tables"][0]
        self.assertEqual(table["snapshot_cells"], {"29": 20, "1": 1})
        self.snapshot.assert_called_once()
        self.read.assert_called_once_with(self.driver, OT)

    def test_detail_reports_actual_snapshot_width_before_failing(self):
        self.fake_list()
        self.snapshot.side_effect = lambda: self.rows[0].append("FICT-ROW-TEXT")
        table = self.diagnose("detail_first_row", "E_STRUCTURE")["tables"][0]
        self.assertEqual(table["cell_counts"], {"3": 2})
        self.assertEqual(table["snapshot_cells"], {"4": 1, "3": 1})
        self.read.assert_not_called()

    def test_inconsistent_span_and_filter_have_separate_positions(self):
        self.fake_list()
        self.rows.insert(0, ["FICT-OTHER"])
        self.row_ids.insert(0, "mx38_tfrow")
        self.rows.insert(2, ["FICT-OTHER"] * 3)
        self.row_ids.insert(2, "mx38_row_3")
        self.spans[2] = 4
        table = self.diagnose("list_structure")["tables"][0]
        self.assertEqual(table["excluded_by_reason"], {"filter": [0], "colspan": [2]})
        self.assertEqual((table["rows"], table["excluded_rows"]), (2, 2))

    def test_one_column_table_keeps_single_cells(self):
        self.fake_list()
        self.headers = ["Estado"]
        self.rows = [[STATUS], [STATUS]]
        table = self.diagnose("list_structure")["tables"][0]
        self.assertEqual((table["columns"], table["rows"], table["excluded_rows"]), (1, 2, 0))
        self.assertEqual(table["excluded_by_reason"], {})

    def test_valid_colspan_does_not_hide_range_mismatch(self):
        self.fake_list()
        # Dos celdas que ocupan tres columnas no permiten identificar tres campos.
        self.rows[0] = [OT, STATUS]
        self.spans[0] = 3
        table = self.diagnose("detail_first_row", "E_STRUCTURE")["tables"][0]
        self.assertEqual(table["range"], [1, 2, 10])
        self.assertEqual(table["cell_counts"], {"2": 1, "3": 1})
        self.assertEqual((table["visible_rows"], table["rows"]), (2, 1))
        self.assertEqual(table["excluded_by_reason"], {"colspan": [0]})
        self.snapshot.assert_not_called()
        self.read.assert_not_called()

    def test_reason_when_table_cannot_be_located(self):
        for reason, anchors in (("no_anchor", 0), ("many_anchors", 2), ("no_container", 1)):
            with self.subTest(reason=reason):
                self.cleanup.reset_mock()
                self.driver.reset_mock()
                self.fake_list()
                self.table_error = {"reason": reason, "anchors": anchors}
                data = self.diagnose("list_structure", "E_STRUCTURE")
                self.assertEqual(data["tables"], [{"page": 1, "reason": reason, "anchors": anchors}])
                self.snapshot.assert_not_called()
                self.next_link.click.assert_not_called()

    def test_id_shapes_are_bounded_and_never_complete_ids(self):
        self.assertEqual(runner._row_shape("mx38_tdrow_123"), "mx38_tdrow_n")
        self.assertEqual(runner._row_shape("mx38_tbod_tdrow-[R:0]"), "mx38_tbod_tdrow-[R:n]")
        self.assertEqual(runner._row_shape("mx38_tdrow-[C:3]-c[R:2]"), "mx38_tdrow-[C:n]-c[R:n]")
        for identifier in ("FICT-ID-123", "mx38_FICT-ID-123", "mx38_tdrow_n", "mx38_123?a", "mx38_" + "x"*50 + "_1"):
            self.assertEqual(runner._row_shape(identifier), "other")
        self.single_cell_table(10)
        tokens = ("tbod", "tdrow", "tbod_row", "row", "lb", "tb", "c", "r", "tbod_tdrow", "tdrow_lb")
        self.row_ids = [f"mx38_{token}{sep}123" for token in tokens for sep in ("_", "-")] + ["mx38_FICT-ID-123"]
        shapes = self.diagnose("list_structure")["tables"][0]["id_shapes"]
        self.assertEqual(len(shapes), 9)
        self.assertEqual(shapes["other"], 13)
        self.assertEqual(sum(shapes.values()), 21)
        self.assertNotIn("123", json.dumps(shapes))

    def test_id_shapes_reject_text_long_segments_and_unexpected_capitals(self):
        rejected = ("mx38_john_perez_7", "mx38_pump_station_a_12", "mx38_fictitious_7",
                    "mx38_abcdefg_123", "mx38_Tbod-[R:1]", "mx38_tdrow-[X:1]",
                    "mx38_tdrow-C_2", "mx38_tdrow-R_2", "mx38_tdrow-[RC:2]",
                    "mx38_tbod_tdrow-[C:1]-c[R:2]-c[R:3]")
        for identifier in rejected:
            with self.subTest(identifier=identifier):
                self.assertEqual(runner._row_shape(identifier), "other")
        self.assertEqual(runner._row_shape("mx38_abcdef_7"), "other")
        shapes = {"mx38_john_perez_n": 1, "mx38_fictitious_n": 1, "mx38_tdrow-[X:n]": 1,
                  "mx38_tbod_tdrow-[R:n]": 2, "mx38_tdrow-[C:n]-c[R:n]": 3}
        table = json.loads(runner.emit({"tables": [{"id_shapes": shapes}]}))["tables"][0]
        self.assertEqual(table["id_shapes"], {"mx38_tbod_tdrow-[R:n]": 2, "mx38_tdrow-[C:n]-c[R:n]": 3})

    def test_short_names_never_reach_id_shapes(self):
        self.fake_list()
        self.row_ids = ["mx38_juan_7", "mx38_pedro_7", "mx38_garcia_4"]
        self.rows.append([OT, STATUS, "FICT-ROW-TEXT"])
        self.ranges = [[1, 3, 10]]
        table = self.diagnose("list_structure")["tables"][0]
        self.assertEqual(table["id_shapes"], {"other": 3})
        for name in ("juan", "pedro", "garcia"):
            self.assertNotIn(name, json.dumps(table))
            self.assertEqual(runner._row_shape(f"mx38_tdrow_{name}_7"), "other")
            line = runner.emit({"tables": [{"id_shapes": {f"mx38_{name}_n": 1}}]})
            self.assertNotIn(name, line)

    def test_missing_range_preserves_structure(self):
        self.fake_list()
        self.ranges = []
        table = self.diagnose("list_structure", "E_STRUCTURE")["tables"][0]
        self.assertEqual((table["range"], table["range_candidates"]), ([], 0))
        self.assertEqual((table["rows"], table["columns"], table["empty_rows"]), (2, 3, 1))
        self.assertEqual(table["cell_counts"], {"3": 2})
        self.snapshot.assert_not_called()

    def test_run_requires_range(self):
        self.fake_list()
        self.ranges = []
        self.check_run("E_STRUCTURE", "list_structure", ("run", "list_structure"), "list_structure")

    def test_multiple_candidates_do_not_select_a_label(self):
        self.fake_list()
        self.ranges = [[1, 2, 10], [4, 6, 12]]
        table = self.diagnose("list_pagination", "E_STRUCTURE")["tables"][0]
        self.assertEqual((table["range"], table["range_candidates"]), ([], 2))
        self.next_link.click.assert_not_called()

    def test_missing_row_id_reported_before_failure(self):
        self.fake_list()
        self.row_ids[-1] = ""
        table = self.diagnose("list_structure", "E_STRUCTURE")["tables"][0]
        self.assertEqual((table["rows_without_id"], table["id_shapes"]["other"]), (1, 1))
        self.assertEqual(table["range"], [1, 2, 10])

    def test_29_cells_and_only_11_header_cells(self):
        self.fake_list()
        self.headers += ["Descripción"] * 8
        self.rows = [self.rows[0] + ["FICT-ROW-TEXT"] * 26] * 2
        table = self.diagnose("detail_first_row", "E_STRUCTURE")["tables"][0]
        self.assertEqual((table["columns"], table["header_cells"], table["headers_unknown"]), (29, 11, 0))
        self.assertEqual(table["missing_headers"], list(range(11, 29)))
        self.assertEqual(table["excluded_by_reason"], {"colspan": [0, 1]})
        self.snapshot.assert_not_called()
        self.read.assert_not_called()

    def partially_recognized_table(self):
        self.single_cell_table(0)
        self.headers = ["FICT-HEADER"] * 29
        for index in (2, 3, 5, 6, 7, 11, 14, 16, 17, 26, 27):
            self.headers[index] = "Descripción"
        self.headers[5], self.headers[16] = "Orden de trabajo", "Estado"
        for i in range(1, 21):
            self.rows[i] = ["FICT-ROW-TEXT"] * 29
            self.rows[i][5], self.rows[i][16] = OT, STATUS

    def test_29_header_cells_and_only_11_recognized(self):
        self.partially_recognized_table()
        table = self.diagnose("detail_first_row")["tables"][0]
        self.assertEqual((len(table["headers"]), table["header_cells"], table["headers_unknown"]), (11, 29, 18))
        self.assertEqual(table["missing_headers"], [0, 1, 4, 8, 9, 10, 12, 13, 15, *range(18, 26), 28])
        self.snapshot.assert_called_once()
        self.read.assert_called_once_with(self.driver, OT)

    def test_run_detail_with_partial_headers_uses_original_positions(self):
        self.partially_recognized_table()
        self.check_run("OK", "detail_first_row", ("run", "detail_first_row"), "detail_first_row")
        self.read.assert_called_once_with(self.driver, OT)

    def test_detail_rejects_misaligned_or_ambiguous_partial_headers(self):
        for mode in ("run", "diagnose"):
            for problem in ("missing_ot", "duplicate_ot", "missing_status", "duplicate_status",
                            "header_cells", "header_rows", "snapshot_cells", "snapshot_ids"):
                with self.subTest(mode=mode, problem=problem):
                    self.driver.reset_mock()
                    self.cleanup.reset_mock()
                    self.partially_recognized_table()
                    if problem == "missing_ot":
                        self.headers[5] = "FICT-HEADER"
                    elif problem == "duplicate_ot":
                        self.headers[2] = "OT"
                    elif problem == "missing_status":
                        self.headers[16] = "FICT-HEADER"
                    elif problem == "duplicate_status":
                        self.headers[2] = "Estado"
                    elif problem == "header_cells":
                        self.header_cells = 28
                    elif problem == "header_rows":
                        self.header_rows = 2
                    elif problem == "snapshot_cells":
                        self.snapshot.side_effect = lambda: self.rows[1].pop()
                    elif problem == "snapshot_ids":
                        self.snapshot.side_effect = self.row_ids.reverse
                    if mode == "diagnose":
                        self.diagnose("detail_first_row", "E_STRUCTURE")
                    else:
                        self.check_run("E_STRUCTURE", "list_structure", ("run", "detail_first_row"), "detail_first_row")
                    self.read.assert_not_called()

    def test_emit_bounds_exclusions_per_reason_and_retains_tables(self):
        exclusions = {reason: list(range(9000)) for reason in ("filter", "single_cell", "colspan")}
        line = runner.emit({"tables": [{"excluded_by_reason": exclusions, "excluded_rows": 27000}]})
        table = json.loads(line)["tables"][0]
        self.assertEqual(table["excluded_rows"], 27000)
        self.assertEqual(table["excluded_by_reason"], {reason: list(range(64)) for reason in exclusions})

    def test_emit_rejects_nonstructural_row_metadata(self):
        line = runner.emit({"tables": [{"range": [1, OT, 57], "range_candidates": True,
            "first_classes": [OT, "tablerow"], "last_classes": ["FICT-CLASS", PASSWORD],
            "anchors": OT, "classes_unknown": False, "reason": "FICT-OTHER",
            "snapshot_cells": {"29": 20, OT: 1}, "excluded_by_reason": {"filter": [0, -1, OT], OT: [1]},
            "cell_counts": {OT: 1, "29": STATUS, "1": 3}, "id_shapes": {USER: 1, "other": 2},
            "missing_headers": [True, -1, PASSWORD, 3], "headers_unknown": "FICT-HEADER"}]})
        self.assertEqual(json.loads(line)["tables"][0], {
            "range": [], "first_classes": ["tablerow"], "last_classes": [], "cell_counts": {"1": 3},
            "snapshot_cells": {"29": 20}, "excluded_by_reason": {"filter": [0]},
            "id_shapes": {"other": 2}, "missing_headers": [3]})

    def test_detail_compares_actual_list_status(self):
        self.fake_list()
        self.rows[0][1] = "FICT-OTHER"
        self.diagnose("detail_first_row", "E_MISMATCH")

    def test_no_pagination_or_click_with_dialog(self):
        self.fake_list()
        self.dialogs.append(Mock())
        self.diagnose("list_pagination", "E_UNKNOWN")
        self.next_link.click.assert_not_called()
        self.read.assert_not_called()

    def test_disabled_pager_is_not_clicked(self):
        self.fake_list()
        self.next_link.is_enabled.return_value = False
        self.diagnose("list_pagination", "E_UNKNOWN")
        self.next_link.click.assert_not_called()

    def test_reject_selenium_key_from_list(self):
        self.fake_list()
        self.rows[0][0] = OT + "\ue007"
        self.diagnose("detail_first_row", "E_UNKNOWN")
        self.read.assert_not_called()

    def test_expired_budget_never_starts_automation(self):
        with patch.object(runner, "TIMEOUT_SECONDS", 0):
            self.check_run("E_TIMEOUT", "driver")
        self.setup.assert_not_called()
        self.login.assert_not_called()

    def test_emit_rejects_unknown_keys_types_and_dom_strings(self):
        line = runner.emit({"stage": "login", "code": PASSWORD, "user": USER, "count": True,
                            "case": OT, "value": PRIVATE, "exception": PASSWORD,
                            "steps": [{"ms": OT, "stage": "driver", "url": PRIVATE,
                                       "selectors": [{"selector": "username", "id": OT, "class": PASSWORD,
                                                      "visible": 1, "count": 1, "tag": USER}]}],
                            "tables": [{"headers": ["Estado", "FICT-ROW-TEXT"]}]})
        self.assertEqual(json.loads(line), {"stage": "login",
            "steps": [{"stage": "driver", "selectors": [{"selector": "username", "count": 1}]}],
            "tables": [{"headers": ["Estado"]}]})
        huge = {"stage": "driver", "code": "OK", "steps": [{"selectors": [
            {"id": "username", "selector": "username", "found": True, "clickable": True,
             "visible": True, "tag": "input"}] * 16}] * 16}
        self.assertLessEqual(len(runner.emit(huge)), runner.LIMIT)
        self.assertEqual(json.loads(runner.emit(huge))["code"], "OK")


    # --- wo_status_date: only metadata about the mx74-tb field, never its values -------------------

    def status_date(self, elements, iso, **case):
        """Run the diagnostic with a fake form. `case` lines replace the default authorized entry."""
        self.fake_list()
        self.date_elements = elements
        entry = dict(authorized=True, scenario="wo_status_date")
        entry.update(case)
        self.cases.write_text(json.dumps({"demo": entry}), encoding="utf-8")
        with patch.object(md, "open_information_record") as open_record, \
             patch.object(md, "read_status_change_time", return_value=iso) as read_date:
            data = self.diagnose("demo")
        read_date.assert_called_once_with(self.driver)
        return data, open_record

    def test_status_date_reports_only_shapes_from_the_first_listing_row(self):
        from datetime import datetime, timezone
        recent = datetime.now(timezone.utc).isoformat()
        elements = [{"dojovalue": "1700000000000", "title": "07/02/2025 11:12:13", "prekeyvalue": None,
                     "value": ""}, {"dojovalue": "SECOND-ELEMENT"}]
        data, open_record = self.status_date(elements, recent)
        open_record.assert_called_once_with(self.driver, OT)             # first row of the list
        report = data["status_date"]
        self.assertEqual((report["elements"], report["parsed"], report["age"]), (2, True, "lt_1h"))
        attributes = {a["name"]: a for a in report["attributes"]}
        self.assertEqual(attributes["dojovalue"], dict(name="dojovalue", present=True, empty=False,
                                                       length=13, shape="9999999999999"))
        self.assertEqual(attributes["title"]["shape"], "99/99/9999 99:99:99")
        self.assertEqual(attributes["prekeyvalue"], dict(name="prekeyvalue", present=False, empty=True))
        self.assertEqual(attributes["value"], dict(name="value", present=True, empty=True))
        self.assertEqual([f["field"] for f in data["fields"]], ["ot", "list_status"])
        self.assertNotIn("SECOND-ELEMENT", json.dumps(data))

    def test_status_date_uses_the_authorized_case_ot_without_listing(self):
        data, open_record = self.status_date([{"title": "FICT-DATE 11:12", "value": "12/12/12 1:2"}], None,
                                             ot="FICT-OT-777")
        open_record.assert_called_once_with(self.driver, "FICT-OT-777")
        attributes = {a["name"]: a for a in data["status_date"]["attributes"]}
        self.assertEqual(attributes["title"]["shape"], "XXXX-XXXX 99:99")        # letters never survive
        self.assertEqual(attributes["value"]["shape"], "99/99/99 9:9")
        self.assertFalse(data["status_date"]["parsed"])
        self.assertNotIn("age", data["status_date"])
        self.assertNotIn("tables", data)                                           # no listing was read
        self.assertEqual([f["field"] for f in data["fields"]], ["ot"])

    def test_status_date_without_the_field_and_with_future_dates(self):
        from datetime import datetime, timedelta, timezone
        data, _ = self.status_date([], None)
        self.assertEqual(data["status_date"]["elements"], 0)
        self.assertTrue(all(not a["present"] for a in data["status_date"]["attributes"]))
        for delta, age in ((timedelta(minutes=30), "lt_1h"), (timedelta(hours=5), "lt_24h"),
                           (timedelta(days=3), "lt_7d"), (timedelta(days=30), "gt_7d"),
                           (-timedelta(hours=2), "future")):
            with self.subTest(age=age):
                self.driver.reset_mock()
                self.cleanup.reset_mock()
                data, _ = self.status_date([{"dojovalue": "1"}], (datetime.now(timezone.utc) - delta).isoformat())
                self.assertEqual(data["status_date"]["age"], age)

    def test_status_date_case_validation(self):
        for bad in ({"ot": 5}, {"ot": "bad ot"}, {"ot": ""}):
            with self.subTest(bad=bad):
                self.write_case(scenario="wo_status_date", **bad)
                self.create.reset_mock()
                self.check_run("E_NOCASE", "case")
                self.create.assert_not_called()
        self.assertEqual(runner._case.__name__, "_case")
        self.assertIn("wo_status_date", runner.SCENARIOS)
        self.assertIn("wo_status_date", runner.STAGES)

    def test_status_date_output_filters_anything_that_is_not_a_shape(self):
        report = {"status_date": {"elements": 1, "parsed": True, "age": "lt_1h", "value": PRIVATE, "attributes": [
            {"name": "title", "present": True, "empty": False, "length": 5, "shape": "FICT-DATE"},
            {"name": "other", "present": True, "shape": "99"},
            {"name": "value", "present": True, "empty": False, "length": 5, "shape": "99/99", "text": PRIVATE}]}}
        line = runner.emit(report)
        for secret in PRIVATE.split():
            self.assertNotIn(secret, line)
        data = json.loads(line)["status_date"]
        self.assertEqual(data["attributes"], [{"name": "title", "present": True, "empty": False, "length": 5},
                                              {"present": True, "shape": "99"}, {"name": "value", "present": True, "empty": False,
                                                                  "length": 5, "shape": "99/99"}])
        self.assertEqual(runner._value_shape("07/02/2025 11:12:13 FICT é\n"), "99/99/9999 99:99:99 XXXX X?")
        self.assertEqual(runner._value_shape("x" * 100), "X" * 32)

    def test_status_date_offset_hours_between_epoch_and_local_text(self):
        from datetime import datetime, timedelta
        local = datetime(2025, 2, 7, 11, 12, 13)
        as_ms = lambda moment: str(int(moment.astimezone().timestamp() * 1000))
        cases = (({"dojovalue": as_ms(local), "value": "07/02/2025 11:12:13"}, 0),
                 ({"dojovalue": as_ms(local - timedelta(hours=1)), "value": "07/02/2025 11:12:13"}, 1),
                 ({"dojovalue": as_ms(local + timedelta(hours=2)), "value": "07/02/2025 11:12"}, -2),
                 ({"dojovalue": as_ms(local), "value": ""}, "n/a"),
                 ({"dojovalue": as_ms(local)}, "n/a"),
                 ({"dojovalue": "12345", "value": "07/02/2025 11:12:13"}, "n/a"),
                 ({"dojovalue": as_ms(local), "value": "FICT-GARBAGE"}, "n/a"))
        for element, expected in cases:
            with self.subTest(element=element):
                self.driver.reset_mock()
                self.cleanup.reset_mock()
                data, _ = self.status_date([element], None)
                self.assertEqual(data["status_date"]["offset_hours"], expected)
        self.driver.reset_mock()
        self.cleanup.reset_mock()
        data, _ = self.status_date([], None)
        self.assertEqual(data["status_date"]["offset_hours"], "n/a")

    def test_status_date_offset_hours_is_a_closed_value(self):
        for value, kept in ((0, True), (-3, True), (48, True), (49, False), ("n/a", True), ("FICT-OT-456", False),
                            (1.5, False), (True, False), (None, False)):
            with self.subTest(value=value):
                data = json.loads(runner.emit({"status_date": {"elements": 1, "offset_hours": value}}))["status_date"]
                self.assertEqual("offset_hours" in data, kept)
                if kept:
                    self.assertEqual(data["offset_hours"], value)

    def test_run_of_status_date_is_compact(self):
        self.fake_list()
        self.date_elements = [{"dojovalue": "1700000000000"}]
        self.cases.write_text(json.dumps({"demo": dict(authorized=True, scenario="wo_status_date")}), encoding="utf-8")
        with patch.object(md, "open_information_record"), patch.object(md, "read_status_change_time", return_value=None):
            self.check_run("OK", "wo_status_date")


class RunnerCliTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Job Object de Windows")
    def test_close_job_stops_disposable_worker(self):
        process = runner.multiprocessing.get_context("spawn").Process(target=time.sleep, args=(30,))
        process.start()
        started = time.monotonic()
        try:
            with runner._worker_job(process):
                process.join(0.1)
                self.assertTrue(process.is_alive())
            process.join(5)
            self.assertFalse(process.is_alive())
            # Windows puede devolver 0 al cerrar el último HANDLE del Job.
            self.assertLess(time.monotonic() - started, 30)
        finally:
            if process.is_alive():
                process.kill()
            process.join()

    def test_fresh_import_and_spawn_with_fake_md(self):
        root = Path(self.enterContext(temporary_directory()))
        tools = root / "tools"
        tools.mkdir()
        script = tools / "md_t1_runner.py"
        shutil.copyfile(runner.__file__, script)
        shutil.copyfile(Path(runner.__file__).parents[1] / "desktop_edge.py", root / "desktop_edge.py")
        (root / "app_paths.py").write_text("""
import os
from pathlib import Path
assert os.environ["MAXIMO_DESKTOP_DEV"] == os.environ["EXPECTED"]
assert "MAXIMO_DESKTOP_WAREHOUSE_DEV" not in os.environ
BASE_DIR = Path.cwd()
CONFIG_PATH = BASE_DIR / "initialized.json"
EDGE_PROFILE_DIR = BASE_DIR / "profiles"
""", encoding="utf-8")
        (root / "initialized.json").touch()
        cases = root / "MaximoDesktop-t1"
        cases.mkdir()
        (cases / "cases.json").write_text(json.dumps({"demo": {"scenario": "login", "authorized": True}}))
        (root / "maximo_client.py").write_text("""
import logging, os, sys
from pathlib import Path
assert os.environ["MAXIMO_DESKTOP_DEV"] == os.environ["EXPECTED"]
assert "MAXIMO_DESKTOP_WAREHOUSE_DEV" not in os.environ
logging.critical("FICT-PASS-123")
print("FICT-USER", file=sys.stderr)
os.write(1, b'FICT-PASS-123')
os.write(2, b'FICT-USER')
def create_edge_profile(prefix):
    Path("profile").mkdir()
    return "profile"
def cleanup_edge_profile(profile):
    Path(profile).rmdir()
    return True
class Driver:
    def quit(self):
        Path("quit").touch()
def setup_driver(**kwargs):
    return Driver()
def login(driver):
    os.write(1, b'FICT-PASS-123')
    os.write(2, b'FICT-USER')
""", encoding="utf-8")
        for name, symbols in (("credential_store", ["CredentialStoreError"]),
                              ("login_guard", ["MaximoAccessBlockedError", "MaximoNetworkError", "MaximoServiceError"])):
            (root / f"{name}.py").write_text(" = ".join(symbols) + " = RuntimeError")
        for args, expected in (([], "1"), (["--target", "dev"], "1"), (["--target", "md"], "0")):
            with self.subTest(args=args):
                env = dict(os.environ, LOCALAPPDATA=str(root), EXPECTED=expected,
                           MAXIMO_DESKTOP_DEV="0" if expected == "1" else "1", MAXIMO_DESKTOP_WAREHOUSE_DEV="1")
                result = subprocess.run([sys.executable, "-B", str(script), "run", "demo", *args],
                                        cwd=root, env=env, capture_output=True, timeout=20)
                self.assertEqual(result.returncode, 0)
                self.assertEqual(result.stderr, b"")
                self.assertEqual(len(result.stdout.splitlines()), 1)
                self.assertEqual(json.loads(result.stdout)["code"], "OK")
                self.assertFalse((root / "profile").exists())
                (root / "quit").unlink()
