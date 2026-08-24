import contextlib
import unittest
from unittest.mock import patch, MagicMock
import json
import tempfile
from pathlib import Path
from datetime import date

# Import the module to test
import sys
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
import assistant


def walmart_stdout(results):
    """Builds AppleScript-shaped stdout carrying one RESULT|STATUS|detail line per item,
    matching what add_to_cart()'s WALMART_RESULT_LINE_PATTERN parses. `results` is a list
    of (status, detail) tuples in item order, e.g. [("OK", "Add to cart Milk")]."""
    return "".join(f"RESULT|{status}|{detail}\n" for status, detail in results)


class TestAssistant(unittest.TestCase):

    def setUp(self):
        # Create a temporary directory for test environment
        self.test_dir = tempfile.TemporaryDirectory()
        self.state_file_path = Path(self.test_dir.name) / "state.json"

        # Patch STATE_FILE in the assistant module
        self.state_file_patcher = patch("assistant.STATE_FILE", self.state_file_path)
        self.state_file_patcher.start()

        # Patch logs directory to use a temp directory to avoid polluting actual logs
        self.logs_patcher = patch("assistant.setup_logging")
        self.mock_setup_logging = self.logs_patcher.start()

        # Mock the logger
        self.logger_patcher = patch("assistant.logger")
        self.mock_logger = self.logger_patcher.start()

        # sync() checks gws auth up front; default to "already verified" so the rest of
        # the sync tests don't need to know about it. Tests exercising _check_gws_auth
        # itself stop this patcher first.
        self.gws_auth_patcher = patch("assistant._check_gws_auth")
        self.mock_check_gws_auth = self.gws_auth_patcher.start()

    def tearDown(self):
        self.state_file_patcher.stop()
        self.logs_patcher.stop()
        self.logger_patcher.stop()
        # Tests exercising the real _check_gws_auth stop this patcher themselves first.
        with contextlib.suppress(RuntimeError):
            self.gws_auth_patcher.stop()
        self.test_dir.cleanup()

    def test_load_seen_missing_file(self):
        # If the file does not exist, it should return an empty set
        if self.state_file_path.exists():
            self.state_file_path.unlink()
        seen = assistant.load_seen()
        self.assertEqual(seen, set())
        self.mock_logger.info.assert_called_with("No existing state file found; starting with empty seen set.")

    def test_load_seen_existing_file(self):
        # If the file exists, it should load the dict and return keys as a set
        today_str = date.today().isoformat()
        data = {"seen": {"task1": today_str, "task2": today_str}}
        self.state_file_path.write_text(json.dumps(data))
        seen = assistant.load_seen()
        self.assertEqual(seen, {"task1", "task2"})

    def test_load_seen_invalid_file(self):
        # If the file is invalid JSON, it should log error and return empty set
        self.state_file_path.write_text("invalid json")
        seen = assistant.load_seen()
        self.assertEqual(seen, set())
        self.mock_logger.error.assert_called()

    def test_save_seen(self):
        assistant.save_seen({"task2", "task1"})
        data = json.loads(self.state_file_path.read_text())
        today_str = date.today().isoformat()
        self.assertEqual(data, {"seen": {"task1": today_str, "task2": today_str}})

    def test_load_seen_list_migration(self):
        # If the file contains a list, it should migrate it to a dict and save it
        data = {"seen": ["task1", "task2"]}
        self.state_file_path.write_text(json.dumps(data))
        seen = assistant.load_seen()
        self.assertEqual(seen, {"task1", "task2"})
        
        # Verify it was migrated in state.json
        saved_data = json.loads(self.state_file_path.read_text())
        today_str = date.today().isoformat()
        self.assertEqual(saved_data, {"seen": {"task1": today_str, "task2": today_str}})

    def test_load_seen_pruning(self):
        # Items older than 30 days should be pruned, newer items should be kept
        from datetime import timedelta
        today = date.today()
        old_date = (today - timedelta(days=31)).isoformat()
        new_date = (today - timedelta(days=15)).isoformat()
        
        data = {
            "seen": {
                "old_task": old_date,
                "new_task": new_date,
                "today_task": today.isoformat()
            }
        }
        self.state_file_path.write_text(json.dumps(data))
        seen = assistant.load_seen()
        
        # Only new tasks should be in the returned set
        self.assertEqual(seen, {"new_task", "today_task"})
        
        # Verify it was written back to the file with only the non-pruned tasks
        saved_data = json.loads(self.state_file_path.read_text())
        self.assertEqual(saved_data, {
            "seen": {
                "new_task": new_date,
                "today_task": today.isoformat()
            }
        })

    def test_load_seen_prune_write_is_atomic(self):
        # The prune/migrate write-back goes through the same atomic writer as save_seen;
        # a torn state.json here would make the next load return an empty seen set.
        import os as os_mod
        from datetime import timedelta
        old_date = (date.today() - timedelta(days=31)).isoformat()
        self.state_file_path.write_text(json.dumps({
            "seen": {"old_task": old_date, "kept_task": date.today().isoformat()}
        }))

        with patch("assistant.os.replace", wraps=os_mod.replace) as mock_replace:
            seen = assistant.load_seen()

        self.assertEqual(seen, {"kept_task"})
        mock_replace.assert_called_once()
        src, dst = mock_replace.call_args[0]
        self.assertEqual(Path(dst), self.state_file_path)
        self.assertEqual(Path(src).parent, self.state_file_path.parent)

    def test_normalize_seen_list_to_dict(self):
        today_str = date.today().isoformat()
        self.assertEqual(
            assistant._normalize_seen(["task1", "task2"]),
            {"task1": today_str, "task2": today_str},
        )

    def test_normalize_seen_dict_passthrough(self):
        raw = {"task1": "2026-01-15", "task2": "2026-02-01"}
        self.assertEqual(assistant._normalize_seen(raw), raw)

    def test_normalize_seen_invalid_returns_empty(self):
        self.assertEqual(assistant._normalize_seen(None), {})
        self.assertEqual(assistant._normalize_seen("not-a-container"), {})
        self.assertEqual(assistant._normalize_seen(42), {})

    def test_save_seen_preserves_existing_dates(self):
        # save_seen must keep original dateAdded for IDs already on disk
        old_date = "2026-06-01"
        self.state_file_path.write_text(json.dumps({
            "seen": {"task1": old_date}
        }))
        assistant.save_seen({"task1", "task2"})
        data = json.loads(self.state_file_path.read_text())
        today_str = date.today().isoformat()
        self.assertEqual(data["seen"]["task1"], old_date)
        self.assertEqual(data["seen"]["task2"], today_str)

    def test_save_seen_uses_atomic_replace(self):
        # Writes go to a same-dir temp file, then os.replace onto state.json
        import os as os_mod

        replace_calls = []
        real_replace = os_mod.replace

        def tracking_replace(src, dst):
            replace_calls.append((Path(src), Path(dst)))
            return real_replace(src, dst)

        with patch("assistant.os.replace", side_effect=tracking_replace) as mock_replace:
            assistant.save_seen({"task1"})

        mock_replace.assert_called_once()
        src, dst = replace_calls[0]
        self.assertEqual(dst, self.state_file_path)
        self.assertEqual(src.parent, self.state_file_path.parent)
        self.assertNotEqual(src, self.state_file_path)
        # Final state is valid JSON (not a partial write to state.json)
        data = json.loads(self.state_file_path.read_text())
        today_str = date.today().isoformat()
        self.assertEqual(data, {"seen": {"task1": today_str}})

    def test_save_seen_leaves_existing_state_when_replace_fails(self):
        # A failed atomic publish must not truncate or corrupt the prior state.json
        today_str = date.today().isoformat()
        original = {"seen": {"task1": today_str}}
        self.state_file_path.write_text(json.dumps(original, indent=2))
        original_text = self.state_file_path.read_text()

        with patch("assistant.os.replace", side_effect=OSError("simulated disk failure")):
            with self.assertRaises(OSError):
                assistant.save_seen({"task1", "task2"})

        self.assertEqual(self.state_file_path.read_text(), original_text)
        self.assertEqual(json.loads(self.state_file_path.read_text()), original)
        # Temp file from the failed write must be cleaned up
        leftover_tmps = list(self.state_file_path.parent.glob(".state.*.tmp"))
        self.assertEqual(leftover_tmps, [])
        self.mock_logger.error.assert_called()

    def test_save_seen_leaves_existing_state_when_temp_write_fails(self):
        today_str = date.today().isoformat()
        original = {"seen": {"task1": today_str}}
        self.state_file_path.write_text(json.dumps(original, indent=2))
        original_text = self.state_file_path.read_text()

        with patch("assistant.os.fdopen", side_effect=OSError("simulated write failure")):
            with self.assertRaises(OSError):
                assistant.save_seen({"task2"})

        self.assertEqual(self.state_file_path.read_text(), original_text)
        leftover_tmps = list(self.state_file_path.parent.glob(".state.*.tmp"))
        self.assertEqual(leftover_tmps, [])

    def test_get_error_reason(self):
        # Create a mock CompletedProcess/CalledProcessError
        import subprocess
        err_json = json.dumps({"error": {"reason": "authError", "message": "Access denied"}})

        e = subprocess.CalledProcessError(1, "cmd", output=err_json, stderr="")
        self.assertEqual(assistant._get_error_reason(e), "authError")
        self.assertEqual(assistant._parse_error_message(e), "Access denied")

        e2 = subprocess.CalledProcessError(1, "cmd", output="", stderr="Plain text error")
        self.assertEqual(assistant._get_error_reason(e2), None)
        self.assertEqual(assistant._parse_error_message(e2), "Plain text error")

    def test_error_payload_edge_cases(self):
        import subprocess

        # JSON wrapped in CLI noise: the outermost braces are what get parsed
        noisy = subprocess.CalledProcessError(
            1, "cmd", output='Request failed:\n{"error": {"reason": "authError"}}\nbye', stderr="")
        self.assertEqual(assistant._error_payload(noisy), {"reason": "authError"})

        # Malformed JSON must not raise, and the message falls back to the raw text
        broken = subprocess.CalledProcessError(1, "cmd", output="", stderr='{"error": {oops}')
        self.assertEqual(assistant._error_payload(broken), {})
        self.assertEqual(assistant._parse_error_message(broken), '{"error": {oops}')

        # Valid JSON with no "error" key
        no_error = subprocess.CalledProcessError(1, "cmd", output='{"items": []}', stderr="")
        self.assertEqual(assistant._error_payload(no_error), {})
        self.assertIsNone(assistant._get_error_reason(no_error))

    @patch("subprocess.run")
    def test_fetch_tasks_success(self, mock_run):
        mock_result = MagicMock()
        mock_result.stdout = json.dumps({"items": [{"id": "t1", "title": "Task 1"}]})
        mock_run.return_value = mock_result

        tasks = assistant.fetch_tasks("test_list")
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["id"], "t1")
        mock_run.assert_called_once()
        
        # Verify test_list is inside --params json argument
        params_arg = json.loads(mock_run.call_args[0][0][5])
        self.assertEqual(params_arg["tasklist"], "test_list")

    @patch("subprocess.run")
    def test_fetch_tasks_auth_failure_fails_fast(self, mock_run):
        import subprocess

        # No interactive `gws auth login` attempt: fails fast on the first auth error,
        # regardless of TTY - a launchd run has no TTY for the OAuth consent flow.
        err_json = json.dumps({"error": {"reason": "authError", "message": "Auth fail"}})
        e = subprocess.CalledProcessError(1, "gws tasks list", output=err_json)
        mock_run.side_effect = e

        with self.assertRaises(SystemExit) as cm:
            assistant.fetch_tasks()

        self.assertIn("GWS auth needed. Run `gws auth login --services tasks` manually", str(cm.exception))
        mock_run.assert_called_once()

    @patch("subprocess.run")
    def test_fetch_tasks_single_page(self, mock_run):
        mock_result = MagicMock()
        mock_result.stdout = json.dumps({"items": [{"id": "t1", "title": "Task 1"}]})
        mock_run.return_value = mock_result

        tasks = assistant.fetch_tasks("test_list")
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["id"], "t1")
        mock_run.assert_called_once()
        params_arg = json.loads(mock_run.call_args[0][0][5])
        self.assertEqual(params_arg["tasklist"], "test_list")
        self.assertEqual(params_arg["maxResults"], 100)
        self.assertNotIn("pageToken", params_arg)

    @patch("subprocess.run")
    def test_fetch_tasks_two_pages(self, mock_run):
        res1 = MagicMock()
        res1.stdout = json.dumps({
            "items": [{"id": "t1", "title": "Task 1"}],
            "nextPageToken": "page2_token"
        })
        res2 = MagicMock()
        res2.stdout = json.dumps({
            "items": [{"id": "t2", "title": "Task 2"}]
        })
        mock_run.side_effect = [res1, res2]

        tasks = assistant.fetch_tasks("test_list")
        self.assertEqual(len(tasks), 2)
        self.assertEqual(tasks[0]["id"], "t1")
        self.assertEqual(tasks[1]["id"], "t2")
        self.assertEqual(mock_run.call_count, 2)

        params_call1 = json.loads(mock_run.call_args_list[0][0][0][5])
        self.assertEqual(params_call1["tasklist"], "test_list")
        self.assertEqual(params_call1["maxResults"], 100)
        self.assertNotIn("pageToken", params_call1)

        params_call2 = json.loads(mock_run.call_args_list[1][0][0][5])
        self.assertEqual(params_call2["tasklist"], "test_list")
        self.assertEqual(params_call2["maxResults"], 100)
        self.assertEqual(params_call2["pageToken"], "page2_token")

    @patch("subprocess.run")
    def test_fetch_tasks_auth_failure_mid_pagination_aborts(self, mock_run):
        # A token expiring between pages must abort the whole run, not attempt a
        # re-login or resume: no TTY exists to complete OAuth consent under launchd.
        import subprocess

        page1 = MagicMock(stdout=json.dumps({
            "items": [{"id": "t1", "title": "Task 1"}],
            "nextPageToken": "page2_token",
        }))
        err_json = json.dumps({"error": {"reason": "authError", "message": "Token expired"}})
        auth_err = subprocess.CalledProcessError(1, "gws tasks list", output=err_json)

        mock_run.side_effect = [page1, auth_err]

        with self.assertRaises(SystemExit) as cm:
            assistant.fetch_tasks("test_list")

        self.assertIn("GWS auth needed. Run `gws auth login --services tasks` manually", str(cm.exception))
        self.assertEqual(mock_run.call_count, 2)

    @patch("subprocess.run")
    def test_check_gws_auth_valid_token_passes(self, mock_run):
        self.gws_auth_patcher.stop()
        mock_result = MagicMock()
        mock_result.stdout = json.dumps({"token_valid": True, "user": "user@example.com", "scope_count": 13})
        mock_run.return_value = mock_result

        assistant._check_gws_auth()  # must not raise

        mock_run.assert_called_once()
        self.assertEqual(mock_run.call_args[0][0], ["gws", "auth", "status"])

    @patch("subprocess.run")
    def test_check_gws_auth_invalid_token_fails_fast(self, mock_run):
        self.gws_auth_patcher.stop()
        mock_result = MagicMock()
        mock_result.stdout = json.dumps({"token_valid": False, "user": "user@example.com"})
        mock_run.return_value = mock_result

        with self.assertRaises(SystemExit) as cm:
            assistant._check_gws_auth()

        self.assertIn("GWS auth needed. Run `gws auth login --services tasks` manually", str(cm.exception))

    @patch("subprocess.run")
    def test_check_gws_auth_command_failure_fails_fast(self, mock_run):
        import subprocess

        self.gws_auth_patcher.stop()
        err_json = json.dumps({"error": {"reason": "authError", "message": "No credentials"}})
        mock_run.side_effect = subprocess.CalledProcessError(1, "gws auth status", output=err_json)

        with self.assertRaises(SystemExit) as cm:
            assistant._check_gws_auth()

        self.assertIn("GWS auth needed. Run `gws auth login --services tasks` manually", str(cm.exception))

    @patch("assistant.fetch_tasks")
    def test_sync_aborts_before_fetching_tasks_when_auth_invalid(self, mock_fetch):
        # sync() must verify auth before it does anything else - fetch_tasks() must
        # never even be called once _check_gws_auth decides the token is dead.
        self.mock_check_gws_auth.side_effect = SystemExit("GWS auth needed.")

        with self.assertRaises(SystemExit):
            assistant.sync()

        mock_fetch.assert_not_called()

    @patch("subprocess.run")
    def test_send_to_todoist_no_cache_creates(self, mock_run):
        # A None cache means "no existing task known" - it must not fall back to a
        # per-task `td task list` lookup
        assistant.send_to_todoist("New Task", due=None, notes=None)
        self.assertEqual(mock_run.call_args[0][0][:3], ["td", "task", "add"])
        self.assertEqual(mock_run.call_count, 1)

    @patch("subprocess.run")
    def test_send_to_todoist_cache_miss_creates(self, mock_run):
        assistant.send_to_todoist("New Task", due=None, notes=None,
                                  todoist_cache={"other task": {"id": "td9"}})
        self.assertEqual(mock_run.call_args[0][0][:3], ["td", "task", "add"])

    @patch("subprocess.run")
    def test_send_to_todoist_create(self, mock_run):
        assistant.send_to_todoist("New Task", due=None, notes="Some notes")

        # Verify subprocess was called to add task
        added_args = mock_run.call_args[0][0]
        self.assertEqual(added_args[:3], ["td", "task", "add"])
        self.assertIn("New Task", added_args)
        self.assertIn("--description", added_args)
        self.assertIn("Some notes", added_args)

    @patch("subprocess.run")
    def test_send_to_todoist_update_notes(self, mock_run):
        cache = {"existing task": {
            "id": "td123",
            "content": "Existing Task",
            "description": "Old notes",
            "due": {"date": "2026-07-03"}
        }}
        assistant.send_to_todoist("Existing Task", due=None, notes="New notes", todoist_cache=cache)

        # Verify subprocess was called to update task description
        updated_args = mock_run.call_args[0][0]
        self.assertEqual(updated_args[:4], ["td", "task", "update", "td123"])
        self.assertIn("--description", updated_args)
        self.assertIn("Old notes\n\nNew notes", updated_args)

    @patch("subprocess.run")
    def test_add_to_cart_success_first_try(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout=walmart_stdout([("OK", "Add to cart Apples"), ("OK", "Add to cart Bananas")]),
            stderr="",
        )
        result = assistant.add_to_cart(["apples", "bananas"])
        self.assertEqual(result, [])
        mock_run.assert_called_once_with(
            ["osascript", assistant.WALMART_SCRIPT, "apples", "bananas"],
            capture_output=True,
            text=True,
            timeout=assistant.WALMART_TIMEOUT_SECONDS,
        )

    @patch("subprocess.run")
    def test_add_to_cart_retries_after_timeout_then_succeeds(self, mock_run):
        import subprocess
        mock_run.side_effect = [
            subprocess.TimeoutExpired(cmd="osascript", timeout=assistant.WALMART_TIMEOUT_SECONDS),
            MagicMock(returncode=0, stdout=walmart_stdout([("OK", "Add to cart Milk")]), stderr=""),
        ]
        result = assistant.add_to_cart(["milk"])
        self.assertEqual(result, [])
        self.assertEqual(mock_run.call_count, 2)

    @patch("subprocess.run")
    def test_add_to_cart_no_action_on_out_of_stock_item_does_not_retry(self, mock_run):
        # A NOMATCH item (e.g. out of stock, no confident match on the search results
        # page) is a terminal outcome, not a transient failure - the picker deliberately
        # took no action rather than clicking an unrelated product, and retrying won't
        # restock a shelf, so the batch must not be retried.
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout=walmart_stdout([
                ("OK", "Add to cart Milk"),
                ("NOMATCH", "no matching item found in search results"),
            ]),
            stderr="",
        )
        result = assistant.add_to_cart(["milk", "yogurt"])
        self.assertEqual(result, [("yogurt", "no matching item found in search results")])
        self.assertEqual(mock_run.call_count, 1)

    @patch("subprocess.run")
    def test_add_to_cart_retries_on_genuine_failure_then_gives_up(self, mock_run):
        # A genuine per-item failure (CAPTCHA, sign-in wall, script error) alongside a
        # NOMATCH must still retry the whole batch and eventually raise - only NOMATCH
        # on its own is terminal.
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout=walmart_stdout([
                ("OK", "Add to cart A"),
                ("FAIL", "no add-to-cart button found"),
                ("NOMATCH", "no matching item found in search results"),
            ]),
            stderr="",
        )
        with self.assertRaises(RuntimeError):
            assistant.add_to_cart(["a", "b", "c"])
        self.assertEqual(mock_run.call_count, assistant.WALMART_MAX_ATTEMPTS)

    @patch("subprocess.run")
    def test_add_to_cart_retries_on_unparseable_output_then_gives_up(self, mock_run):
        # A zero exit with output that doesn't match WALMART_RESULT_LINE_PATTERN (e.g. the
        # AppleScript's output format drifted, or stdout was empty) must be treated as
        # a failed attempt, not silently accepted as success.
        mock_run.return_value = MagicMock(returncode=0, stdout="unexpected output format\n", stderr="")
        with self.assertRaises(RuntimeError):
            assistant.add_to_cart(["milk"])
        self.assertEqual(mock_run.call_count, assistant.WALMART_MAX_ATTEMPTS)

    @patch("subprocess.run")
    def test_add_to_cart_retries_on_empty_stdout_then_gives_up(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        with self.assertRaises(RuntimeError):
            assistant.add_to_cart(["milk"])
        self.assertEqual(mock_run.call_count, assistant.WALMART_MAX_ATTEMPTS)

    @patch("subprocess.run")
    def test_add_to_cart_gives_up_after_repeated_timeouts(self, mock_run):
        import subprocess
        mock_run.side_effect = subprocess.TimeoutExpired(cmd="osascript", timeout=assistant.WALMART_TIMEOUT_SECONDS)
        with self.assertRaises(RuntimeError):
            assistant.add_to_cart(["milk"])
        self.assertEqual(mock_run.call_count, assistant.WALMART_MAX_ATTEMPTS)

    @patch("subprocess.run")
    @patch("assistant.time.time")
    def test_add_to_cart_retries_when_wall_clock_far_exceeds_timeout(self, mock_time, mock_run):
        # Simulates the machine sleeping mid-run: subprocess.run returns a clean
        # success (no TimeoutExpired, matching X/Y count), but real wall-clock time
        # elapsed is way beyond the timeout budget, so the result must be distrusted
        # and retried. Second attempt has normal elapsed time and succeeds.
        mock_time.side_effect = [0, 20000, 20000, 20005]
        mock_run.return_value = MagicMock(returncode=0, stdout=walmart_stdout([("OK", "Add to cart Milk")]), stderr="")
        assistant.add_to_cart(["milk"])
        self.assertEqual(mock_run.call_count, 2)

    @patch("subprocess.run")
    @patch("assistant.time.time")
    def test_add_to_cart_gives_up_if_wall_clock_exceeded_every_attempt(self, mock_time, mock_run):
        mock_time.side_effect = [0, 20000] * assistant.WALMART_MAX_ATTEMPTS
        mock_run.return_value = MagicMock(returncode=0, stdout=walmart_stdout([("OK", "Add to cart Milk")]), stderr="")
        with self.assertRaises(RuntimeError):
            assistant.add_to_cart(["milk"])
        self.assertEqual(mock_run.call_count, assistant.WALMART_MAX_ATTEMPTS)

    @patch("subprocess.run")
    def test_mark_task_title_done_success(self, mock_run):
        assistant.mark_task_title_done("list123", "task456", "Walmart.")

        args = mock_run.call_args[0][0]
        self.assertEqual(args[:4], ["gws", "tasks", "tasks", "patch"])
        params = json.loads(args[args.index("--params") + 1])
        self.assertEqual(params, {"tasklist": "list123", "task": "task456"})
        body = json.loads(args[args.index("--json") + 1])
        self.assertEqual(body, {"title": "Walmart. DONE"})

    @patch("subprocess.run")
    def test_mark_task_title_done_swallows_failure(self, mock_run):
        import subprocess
        mock_run.side_effect = subprocess.CalledProcessError(1, "gws", stderr="boom")

        # Should not raise - rename is best-effort and shouldn't fail an otherwise-successful sync
        assistant.mark_task_title_done("list123", "task456", "Walmart.")
        self.mock_logger.warning.assert_called()

    @patch("subprocess.run")
    def test_mark_task_title_done_raises_gws_auth_error_on_auth_failure(self, mock_run):
        import subprocess
        err_json = json.dumps({"error": {"reason": "authError", "message": "Token expired"}})
        auth_err = subprocess.CalledProcessError(1, "gws", stderr=err_json)
        marker_res = MagicMock(returncode=0)
        mock_run.side_effect = [auth_err, marker_res]

        with self.assertRaises(assistant.GwsAuthError):
            assistant.mark_task_title_done("list123", "task456", "Walmart.")

        # A best-effort marker patch is attempted, separate from the failed call
        self.assertEqual(mock_run.call_count, 2)
        marker_args = mock_run.call_args_list[1][0][0]
        marker_body = json.loads(marker_args[marker_args.index("--json") + 1])
        self.assertEqual(marker_body, {"title": "Walmart. - gws auth needed"})

    @patch("subprocess.run")
    def test_mark_task_title_done_auth_error_marker_failure_is_swallowed(self, mock_run):
        import subprocess
        err_json = json.dumps({"error": {"reason": "authError", "message": "Token expired"}})
        auth_err = subprocess.CalledProcessError(1, "gws", stderr=err_json)
        marker_err = subprocess.CalledProcessError(1, "gws", stderr="also broken")
        mock_run.side_effect = [auth_err, marker_err]

        # The best-effort marker attempt failing too must not mask GwsAuthError
        with self.assertRaises(assistant.GwsAuthError):
            assistant.mark_task_title_done("list123", "task456", "Walmart.")

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.add_to_cart")
    def test_sync_does_not_mark_task_seen_when_walmart_action_fails(self, mock_add, mock_fetch, mock_fetch_td, mock_mark_done):
        mock_fetch.return_value = [{"id": "task_fail", "title": "Buy walmart milk"}]
        mock_fetch_td.return_value = {}
        mock_add.side_effect = RuntimeError("Failed to add ['milk'] to Walmart cart after 3 attempts.")

        # A failing task is logged and skipped, not re-raised out of sync()
        assistant.sync()

        # mark_task_title_done must not run for a task whose Walmart action failed
        mock_mark_done.assert_not_called()

        self.assertNotIn("task_fail", assistant.load_seen())

    @patch("subprocess.run")
    def test_fetch_todoist_tasks_success(self, mock_run):
        mock_result = MagicMock()
        mock_result.stdout = json.dumps([
            {"id": "td1", "content": "Buy bread"},
            {"id": "td2", "content": "Clean room"}
        ])
        mock_run.return_value = mock_result

        cache = assistant.fetch_todoist_tasks()
        self.assertEqual(len(cache), 2)
        self.assertIn("buy bread", cache)
        self.assertIn("clean room", cache)

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.send_to_todoist")
    @patch("assistant.add_to_cart")
    def test_sync_flow(self, mock_add, mock_send, mock_fetch, mock_fetch_td, mock_mark_done):
        # Set up 4 tasks: one already seen, two Walmart, one Todoist
        mock_fetch.return_value = [
            {"id": "task_seen", "title": "Already done task"},
            {"id": "task_walmart", "title": "Buy walmart milk"},
            {"id": "task_walmart_list", "title": "add milk and bread to the cart"},
            {"id": "task_todoist", "title": "Call Bob", "due": "2026-07-04T00:00:00Z", "notes": "Urgent"}
        ]

        # Configure mocked pre-fetch to return empty dict
        mock_fetch_td.return_value = {}
        mock_add.return_value = []

        # Seed the seen set
        assistant.save_seen({"task_seen"})

        # Run sync
        assistant.sync()

        # Verify Walmart routing calls
        self.assertEqual(mock_add.call_count, 2)
        mock_add.assert_any_call(["milk"])
        mock_add.assert_any_call(["milk", "bread"])

        # Verify Todoist routing (and passing of pre-fetched cache)
        mock_send.assert_called_once_with("Call Bob", "2026-07-04T00:00:00Z", "Urgent", {})

        # Verify title gets marked done for every newly-processed task (not the already-seen one)
        self.assertEqual(mock_mark_done.call_count, 3)
        mock_mark_done.assert_any_call(assistant.TASKLIST, "task_walmart", "Buy walmart milk")
        mock_mark_done.assert_any_call(assistant.TASKLIST, "task_walmart_list", "add milk and bread to the cart")
        mock_mark_done.assert_any_call(assistant.TASKLIST, "task_todoist", "Call Bob")

        # Verify state is updated with newly processed tasks
        seen = assistant.load_seen()
        self.assertEqual(seen, {"task_seen", "task_walmart", "task_walmart_list", "task_todoist"})

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.add_to_cart")
    def test_sync_walmart_reads_items_from_notes(self, mock_add, mock_fetch, mock_fetch_td, mock_mark_done):
        # Bare "Walmart." title carries no item; items live in notes, one per line.
        mock_fetch.return_value = [
            {"id": "task_notes", "title": "Walmart.", "notes": "milk\nbread"},
        ]
        mock_fetch_td.return_value = {}
        mock_add.return_value = []

        assistant.sync()

        mock_add.assert_called_once_with(["milk", "bread"])

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.add_to_cart")
    def test_sync_walmart_combines_title_and_notes_items(self, mock_add, mock_fetch, mock_fetch_td, mock_mark_done):
        # Title has real items too; notes items are appended, not a replacement.
        mock_fetch.return_value = [
            {"id": "task_both", "title": "Walmart Cart. Activia, gogurt", "notes": "cornflakes"},
        ]
        mock_fetch_td.return_value = {}
        mock_add.return_value = []

        assistant.sync()

        mock_add.assert_called_once_with(["Activia", "gogurt", "cornflakes"])

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.add_to_cart")
    def test_sync_walmart_quantity(self, mock_add, mock_fetch, mock_fetch_td, mock_mark_done):
        mock_fetch.return_value = [
            {"id": "task_qty", "title": "Walmart: 5 yogurts and 2 milk", "notes": ""},
        ]
        mock_fetch_td.return_value = {}
        mock_add.return_value = []

        assistant.sync()

        mock_add.assert_called_once_with(["yogurts"] * 5 + ["milk"] * 2)

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.add_to_cart")
    def test_sync_walmart_quantity_clamped(self, mock_add, mock_fetch, mock_fetch_td, mock_mark_done):
        mock_fetch.return_value = [
            {"id": "task_qty_high", "title": "Walmart: 12 yogurts", "notes": ""},
        ]
        mock_fetch_td.return_value = {}
        mock_add.return_value = []

        assistant.sync()

        mock_add.assert_called_once_with(["yogurts"] * assistant.WALMART_MAX_QUANTITY)

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.add_to_cart")
    def test_sync_walmart_out_of_stock_writes_no_action_note_and_marks_done(
        self, mock_add, mock_fetch, mock_fetch_td, mock_mark_done
    ):
        # The item was out of stock, so add_to_cart() reports it as a no-action item
        # instead of clicking an unrelated substitute. The task must still be marked
        # done (nothing left to retry), with a note explaining why nothing was added -
        # not silently dropped and not routed through the load-bearing notes_for_done
        # path (that would risk double-carting a mixed batch on a rare patch failure).
        mock_fetch.return_value = [
            {"id": "task_oos", "title": "walmart. yoplait yogurt 15g protein"},
        ]
        mock_fetch_td.return_value = {}
        mock_add.return_value = [("yoplait yogurt 15g protein", "no matching item found in search results")]

        assistant.sync()

        mock_mark_done.assert_called_once_with(
            assistant.TASKLIST,
            "task_oos",
            "walmart. yoplait yogurt 15g protein",
            notes=assistant.WALMART_NO_ACTION_HEADER_BARE
            + "- yoplait yogurt 15g protein: no matching item found in search results",
        )
        self.assertIn("task_oos", assistant.load_seen())

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.add_to_cart")
    def test_sync_walmart_partial_no_action_still_marks_seen_on_notes_failure(
        self, mock_add, mock_fetch, mock_fetch_td, mock_mark_done
    ):
        # Unlike Help/Obsidian, a failed notes patch here must NOT leave the task unseen:
        # milk was already added to the real cart, and re-running add_to_cart() on a
        # later poll would add it a second time.
        mock_fetch.return_value = [
            {"id": "task_mixed", "title": "Walmart: milk and yogurt"},
        ]
        mock_fetch_td.return_value = {}
        mock_add.return_value = [("yogurt", "no matching item found in search results")]
        mock_mark_done.return_value = False

        assistant.sync()

        self.assertIn("task_mixed", assistant.load_seen())

    def test_parse_item_quantity(self):
        cases = [
            ("yogurt", ("yogurt", 1)),
            ("5 yogurts", ("yogurts", 5)),
            ("2 milk", ("milk", 2)),
            ("1 milk", ("milk", 1)),
            ("10 yogurts", ("yogurts", assistant.WALMART_MAX_QUANTITY)),
            ("0 yogurts", ("yogurts", 1)),
            ("2 lb ground beef", ("2 lb ground beef", 1)),
            ("5 oz cheese", ("5 oz cheese", 1)),
            ("1 gallon milk", ("1 gallon milk", 1)),
            ("5", ("5", 1)),
            ("5lb bag of dog food", ("5lb bag of dog food", 1)),
            ("2% milk", ("2% milk", 1)),
            ("2 dozen eggs", ("dozen eggs", 2)),
        ]
        for item, expected in cases:
            with self.subTest(item=item):
                self.assertEqual(assistant.parse_item_quantity(item), expected)

    def test_extract_walmart_item(self):
        cases = [
            ("Add pretzels to Walmart cart", "pretzels"),
            ("Add pretzels to cart", "pretzels"),
            ("Buy pretzels on Walmart", "pretzels"),
            ("Buy pretzels at Walmart", "pretzels"),
            ("Walmart: pretzels", "pretzels"),
            ("walmart - organic pretzels", "organic pretzels"),
            ("pretzels Walmart", "pretzels"),
            ("pretzels on walmart", "pretzels"),
            ("pretzels from walmart", "pretzels"),
            ("Add chocolate chip cookies to Walmart cart", "chocolate chip cookies"),
            ("Buy walmart milk", "milk"),
            ("walmart milk", "milk"),
            ("add to cart: pretzels", "pretzels"),
            ("Walmart Cart. Activia, gogurt, cornflakes", "Activia, gogurt, cornflakes"),
            ("Walmart Cart: milk, eggs", "milk, eggs"),
            ("Walmart Cart - bread and butter", "bread and butter"),
            ("Walmart", "Walmart"),
        ]
        for title, expected in cases:
            with self.subTest(title=title):
                self.assertEqual(assistant.extract_walmart_item(title), expected)

    def test_classify_route(self):
        cases = [
            # Walmart: leading, buying verb + walmart, trailing at/on/from, cart phrasing.
            ("Walmart: pretzels", "walmart"),
            ("Walmart", "walmart"),
            ("Walmart.", "walmart"),
            ("Walmart Cart", "walmart"),
            ("Walmart Cart. Activia, gogurt", "walmart"),
            ("Buy walmart milk", "walmart"),
            ("Buy pretzels at Walmart", "walmart"),
            ("pretzels on walmart", "walmart"),
            ("Add pretzels to Walmart cart", "walmart"),
            ("add milk and bread to the cart", "walmart"),
            ("add to cart: pretzels", "walmart"),
            # Walmart false positives that used to route to Chrome.
            ("Read Walmart earnings report", "todoist"),
            ("Call Walmart", "todoist"),
            ("Compare Walmart and Target prices", "todoist"),
            ("pretzels Walmart", "todoist"),  # bare trailing form dropped with the on/at/from rule
            # Obsidian: leading trigger, or an explicit vault/notes mention.
            ("Obsidian: what did I write about X?", "obsidian"),
            ("Ask Obsidian: summarize this week", "obsidian"),
            ("Obsidian Vault", "obsidian"),
            ("what's in my obsidian vault about taxes", "obsidian"),
            # Obsidian false positives - these used to bill a claude -p call.
            ("buy obsidian polish stone", "todoist"),
            ("what's the deal with obsidian sync conflicts", "todoist"),
            # Agent / Automation: prefixes and bare keywords
            ("do: open Spotify and play jazz", "agent"),
            ("do - open Notes", "agent"),
            ("do. launch Safari", "agent"),
            ("do, click button", "agent"),
            ("agent: open Notes and create note", "agent"),
            ("agent - check status", "agent"),
            ("claude: export calendar", "agent"),
            ("gemini: run report", "agent"),
            ("agy: automate workflow", "agent"),
            ("Agent", "agent"),
            ("Agent.", "agent"),
            ("Do", "agent"),
            ("Do.", "agent"),
            ("Claude", "agent"),
            ("Gemini", "agent"),
            ("Agy", "agent"),
            # Agent false positives - these must route to Todoist.
            ("Do the laundry", "todoist"),
            ("Do taxes tomorrow", "todoist"),
            ("Do grocery shopping", "todoist"),
            # Terminal / Shell: prefixes and bare keywords
            ("sh: git status", "terminal"),
            ("sh - ls -la", "terminal"),
            ("bash: echo hello", "terminal"),
            ("terminal: uptime", "terminal"),
            ("cmd: df -h", "terminal"),
            ("run: uv run pytest", "terminal"),
            ("Terminal", "terminal"),
            ("Terminal.", "terminal"),
            ("sh", "terminal"),
            ("bash", "terminal"),
            ("cmd", "terminal"),
            ("run", "terminal"),
            ("run:", "terminal"),
            # Terminal false positives - these must route to Todoist.
            ("Run 5 miles tomorrow", "todoist"),
            ("Airport terminal 2", "todoist"),
            # Help, and the escape hatch.
            ("help", "help"),
            ("Todoist: do: open Spotify", "todoist"),
            ("Todoist: agent: check status", "todoist"),
            ("Todoist: sh: git status", "todoist"),
            ("Todoist: read Walmart earnings report", "todoist"),
            ("Todoist: ask obsidian about X", "todoist"),
            ("Call Bob", "todoist"),
        ]
        for title, expected in cases:
            with self.subTest(title=title):
                self.assertEqual(assistant.classify_route(title), expected)

    def test_strip_todoist_prefix(self):
        self.assertEqual(assistant.strip_todoist_prefix("Todoist: buy milk at walmart"), "buy milk at walmart")
        self.assertEqual(assistant.strip_todoist_prefix("todoist - call Bob"), "call Bob")
        self.assertEqual(assistant.strip_todoist_prefix("Call Bob"), "Call Bob")
        # No separator: not an escape prefix, so the title is left alone
        self.assertEqual(assistant.strip_todoist_prefix("Todoist backlog grooming"), "Todoist backlog grooming")

    def test_clean_task_title_strips_gws_auth_marker(self):
        # A trailing marker from a prior best-effort _mark_gws_auth_needed() patch must not
        # survive into routing/extraction on a later poll.
        self.assertEqual(
            assistant._clean_task_title({"title": "help - gws auth needed"}), "help"
        )
        self.assertEqual(
            assistant._clean_task_title({"title": "Obsidian: what's up? - gws auth needed"}),
            "Obsidian: what's up?",
        )
        # Only a single trailing occurrence is stripped, so a flapping-auth run doesn't
        # need the marker to pile up to be handled - one strip per poll is enough.
        self.assertEqual(
            assistant._clean_task_title({"title": "Call Bob - gws auth needed - gws auth needed"}),
            "Call Bob - gws auth needed",
        )
        # No marker present: title passes through unchanged (besides normal trimming)
        self.assertEqual(assistant._clean_task_title({"title": "  Call Bob  "}), "Call Bob")
        self.assertEqual(assistant._clean_task_title({}), "")

    def test_clean_task_title_marker_does_not_break_help_or_obsidian_routing(self):
        # Regression: a marked Help title used to fail HELP_TRIGGER's whole-title match and
        # silently fall through to Todoist; a marked Obsidian title carried the junk into a
        # billed claude -p call. Both must route/extract exactly as if unmarked.
        marked_help = assistant._clean_task_title({"title": "help - gws auth needed"})
        self.assertEqual(assistant.classify_route(marked_help), "help")

        marked_obsidian_title = assistant._clean_task_title(
            {"title": "Obsidian: what did I write about X? - gws auth needed"}
        )
        self.assertEqual(assistant.classify_route(marked_obsidian_title), "obsidian")
        self.assertEqual(
            assistant.extract_obsidian_question(marked_obsidian_title),
            "what did I write about X?",
        )

    def test_split_items(self):
        cases = [
            ("pretzels, apples, and bananas", ["pretzels", "apples", "bananas"]),
            ("pretzels & bananas", ["pretzels", "bananas"]),
            ("mac and cheese, milk, and bread", ["mac and cheese", "milk", "bread"]),
            ("mac and cheese", ["mac and cheese"]),
            ("cookies & cream", ["cookies & cream"]),
            ("peanut butter and jelly", ["peanut butter and jelly"]),
            ("pretzels; bananas; chocolate", ["pretzels", "bananas", "chocolate"]),
            ("milk and bread", ["milk", "bread"]),
            ("bread", ["bread"]),
            ("milk\nbread", ["milk", "bread"]),
            ("milk, eggs\nbread and butter", ["milk", "eggs", "bread", "butter"]),
            ("mac and cheese\ncookies & cream", ["mac and cheese", "cookies & cream"]),
        ]
        for query, expected in cases:
            with self.subTest(query=query):
                self.assertEqual(assistant.split_items(query), expected)

    def test_split_items_conjunctions_inside_comma_parts(self):
        cases = [
            # Non-Oxford form: the conjunction has to be split inside a comma part too
            ("milk, bread and eggs", ["milk", "bread", "eggs"]),
            ("milk, bread, and eggs", ["milk", "bread", "eggs"]),
            ("milk; bread and eggs", ["milk", "bread", "eggs"]),
            # A compound survives the split wherever it sits, not just as the whole string
            ("mac and cheese and ham", ["mac and cheese", "ham"]),
            ("ham and mac and cheese", ["ham", "mac and cheese"]),
            ("mac & cheese and ham", ["mac & cheese", "ham"]),
            # Several compounds in one string: each sentinel must restore to its own phrase
            ("mac and cheese and peanut butter and jelly and ham",
             ["mac and cheese", "peanut butter and jelly", "ham"]),
            # One entry covers both spellings, so the "&" twins come free
            ("peanut butter & jelly", ["peanut butter & jelly"]),
            ("strawberries & cream", ["strawberries & cream"]),
            ("sweet and sour sauce and rice", ["sweet and sour sauce", "rice"]),
            # Trailing punctuation
            ("milk and bread.", ["milk", "bread"]),
            ("milk, bread and eggs!", ["milk", "bread", "eggs"]),
            # "or" is not a split point
            ("bread or rolls", ["bread or rolls"]),
            # Compounds are matched on word boundaries, not substrings
            ("cheeseburger and fries", ["cheeseburger", "fries"]),
        ]
        for query, expected in cases:
            with self.subTest(query=query):
                self.assertEqual(assistant.split_items(query), expected)

    def test_extract_obsidian_question(self):
        cases = [
            ("Obsidian: what folders are in my vault?", "what folders are in my vault?"),
            ("Ask Obsidian: summarize this week's notes", "summarize this week's notes"),
            ("Ask obsidian what's my project structure", "what's my project structure"),
            ("obsidian - what's for dinner tonight", "what's for dinner tonight"),
            ("Obsidian", ""),
            ("Obsidian?", ""),
            ("Obsidian Vault", "Vault"),
            # Only a *leading* trigger is stripped: a question that legitimately mentions
            # the vault must survive intact (it reaches here via the vault/notes rule).
            ("what's in my obsidian vault about taxes", "what's in my obsidian vault about taxes"),
        ]
        for title, expected in cases:
            with self.subTest(title=title):
                self.assertEqual(assistant.extract_obsidian_question(title), expected)

    def test_extract_agent_prompt(self):
        cases = [
            ("do: open Spotify and play jazz", "open Spotify and play jazz"),
            ("do - open Notes", "open Notes"),
            ("do. launch Safari", "launch Safari"),
            ("do, click button", "click button"),
            ("agent: open Notes and create note", "open Notes and create note"),
            ("agent - check status", "check status"),
            ("agent. run report", "run report"),
            ("agent, click OK", "click OK"),
            ("agent open Spotify", "open Spotify"),
            ("claude: export calendar", "export calendar"),
            ("claude - export calendar", "export calendar"),
            ("claude export calendar", "export calendar"),
            ("gemini: run report", "run report"),
            ("gemini run report", "run report"),
            ("agy: automate workflow", "automate workflow"),
            ("Agent", ""),
            ("Agent.", ""),
            ("Do", ""),
            ("Do.", ""),
            ("Do:", ""),
            ("Claude", ""),
            ("Gemini", ""),
            ("Agy", ""),
        ]
        for title, expected in cases:
            with self.subTest(title=title):
                self.assertEqual(assistant.extract_agent_prompt(title), expected)

    def test_agent_trigger_matching(self):
        matches = [
            "do: open Spotify and play jazz",
            "do - open Notes",
            "do. launch Safari",
            "do, click button",
            "agent: open Notes and create note",
            "agent - check status",
            "agent. run report",
            "agent, click OK",
            "agent open Spotify",
            "claude: export calendar",
            "claude - export calendar",
            "claude export calendar",
            "gemini: run report",
            "gemini run report",
            "agy: automate workflow",
            "Agent",
            "Agent.",
            "Do",
            "Do.",
            "Do:",
            "Claude",
            "Gemini",
            "Agy",
        ]
        non_matches = [
            "Do the laundry",
            "Do taxes tomorrow",
            "Do grocery shopping",
            "Read Walmart earnings report",
        ]
        for title in matches:
            with self.subTest(title=title):
                self.assertIsNotNone(assistant.AGENT_TRIGGER.match(title), f"expected match: {title!r}")
                self.assertEqual(assistant.classify_route(title), "agent")
        for title in non_matches:
            with self.subTest(title=title):
                self.assertNotEqual(assistant.classify_route(title), "agent", f"expected non-agent route: {title!r}")

    def test_extract_terminal_command(self):
        cases = [
            ("terminal. run ls -l", "ls -l"),
            ("terminal: run ls -l", "ls -l"),
            ("terminal run ls -l", "ls -l"),
            ("terminal. ls -l", "ls -l"),
            ("terminal: ls -l", "ls -l"),
            ("terminal - ls -l", "ls -l"),
            ("terminal, ls -l", "ls -l"),
            ("terminal ls -l", "ls -l"),
            ("terminal command: ls -l", "ls -l"),
            ("terminal cmd: ls -l", "ls -l"),
            ("shell: uptime", "uptime"),
            ("shell. uptime", "uptime"),
            ("shell run uptime", "uptime"),
            ("sh: git status", "git status"),
            ("sh. git status", "git status"),
            ("sh - ls -la", "ls -la"),
            ("sh: run git status", "git status"),
            ("sh. run git status", "git status"),
            ("bash: echo hello", "echo hello"),
            ("bash. echo hello", "echo hello"),
            ("terminal: uptime", "uptime"),
            ("cmd: df -h", "df -h"),
            ("cmd. df -h", "df -h"),
            ("run: uv run pytest", "uv run pytest"),
            ("run. pytest", "pytest"),
            ("run - pytest", "pytest"),
            ("Terminal", ""),
            ("Terminal.", ""),
            ("Terminal. run", ""),
            ("Terminal run", ""),
            ("sh", ""),
            ("sh.", ""),
            ("sh:", ""),
            ("bash", ""),
            ("cmd", ""),
            ("run", ""),
            ("run.", ""),
        ]
        for title, expected in cases:
            with self.subTest(title=title):
                self.assertEqual(assistant.extract_terminal_command(title), expected)

    def test_terminal_trigger_matching(self):
        matches = [
            "terminal. run ls -l",
            "terminal: run ls -l",
            "terminal run ls -l",
            "terminal. ls -l",
            "terminal: ls -l",
            "terminal - ls -l",
            "terminal, ls -l",
            "terminal ls -l",
            "Terminal",
            "Terminal.",
            "terminal",
            "shell: uptime",
            "shell. uptime",
            "shell uptime",
            "sh: git status",
            "sh. git status",
            "sh - git status",
            "sh git status",
            "sh",
            "sh.",
            "bash: echo hello",
            "bash. echo hello",
            "cmd: df -h",
            "cmd. df -h",
            "run: uv run pytest",
            "run. pytest",
            "run - pytest",
            "run, pytest",
            "run",
            "run.",
        ]
        non_matches = [
            "Run 5 miles",
            "Run errands",
            "Run to the grocery store",
            "Run payroll",
            "Read Walmart earnings report",
        ]
        for title in matches:
            with self.subTest(title=title):
                self.assertIsNotNone(assistant.TERMINAL_TRIGGER.match(title), f"expected match: {title!r}")
                self.assertEqual(assistant.classify_route(title), "terminal")
        for title in non_matches:
            with self.subTest(title=title):
                self.assertNotEqual(assistant.classify_route(title), "terminal", f"expected non-terminal route: {title!r}")

    @patch("subprocess.run")
    def test_run_terminal_command_success_with_stdout(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="total 0\n-rw-r--r-- file.txt", stderr="")
        output = assistant.run_terminal_command("ls -la")
        self.assertEqual(output, "total 0\n-rw-r--r-- file.txt")
        mock_run.assert_called_once_with(
            "ls -la",
            shell=True,
            capture_output=True,
            text=True,
            timeout=assistant.TERMINAL_TIMEOUT_SECONDS,
        )

    def test_run_terminal_command_empty_command(self):
        output = assistant.run_terminal_command("")
        self.assertEqual(output, "Unrecognized command: no command specified.")

    @patch("subprocess.run")
    def test_run_terminal_command_unrecognized_command_not_found(self, mock_run):
        mock_run.return_value = MagicMock(returncode=127, stdout="", stderr="zsh: command not found: unknown_cmd")
        output = assistant.run_terminal_command("unknown_cmd")
        self.assertIn("Unrecognized command: unknown_cmd", output)
        self.assertIn("stderr:\nzsh: command not found: unknown_cmd", output)
        self.assertIn("(exit code: 127)", output)

    @patch("subprocess.run")
    def test_run_terminal_command_empty_output(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        output = assistant.run_terminal_command("true")
        self.assertEqual(output, "(no output)")

    @patch("subprocess.run")
    def test_run_terminal_command_with_stderr_and_nonzero_exit(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="cat: missing: No such file")
        output = assistant.run_terminal_command("cat missing")
        self.assertIn("stderr:\ncat: missing: No such file", output)
        self.assertIn("(exit code: 1)", output)

    @patch("subprocess.run")
    def test_run_terminal_command_with_both_stdout_and_stderr(self, mock_run):
        mock_run.return_value = MagicMock(returncode=2, stdout="processing...", stderr="warning: slow")
        output = assistant.run_terminal_command("some_cmd")
        self.assertIn("processing...", output)
        self.assertIn("stderr:\nwarning: slow", output)
        self.assertIn("(exit code: 2)", output)

    @patch("subprocess.run")
    def test_run_terminal_command_timeout(self, mock_run):
        import subprocess
        mock_run.side_effect = subprocess.TimeoutExpired(cmd="sleep 200", timeout=120)
        output = assistant.run_terminal_command("sleep 200", timeout=120)
        self.assertEqual(output, "Command timed out after 120s")

    @patch("subprocess.run")
    def test_run_terminal_command_os_error(self, mock_run):
        mock_run.side_effect = OSError("Permission denied")
        output = assistant.run_terminal_command("bad_cmd")
        self.assertIn("Command execution error: Permission denied", output)

    @patch("subprocess.run")
    def test_run_agent_task_success(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout=json.dumps({"is_error": False, "result": "Opened Spotify and played jazz."}),
            stderr="",
        )
        with patch.dict("os.environ", {"ANTHROPIC_API_KEY": "sk-test", "PATH": "/usr/bin"}, clear=False):
            output = assistant.run_agent_task("open Spotify and play jazz")

        self.assertEqual(output, "Opened Spotify and played jazz.")
        args, kwargs = mock_run.call_args
        argv = args[0]
        self.assertEqual(argv[0], "claude")
        self.assertEqual(argv[1], "-p")
        self.assertIn("open Spotify and play jazz", argv[2])
        self.assertIn("--model", argv)
        self.assertIn(assistant.AGENT_MODEL, argv)
        self.assertIn("--dangerously-skip-permissions", argv)
        self.assertIn("--output-format", argv)
        self.assertIn("json", argv)
        self.assertEqual(kwargs["timeout"], assistant.AGENT_TIMEOUT_SECONDS)
        self.assertNotIn("ANTHROPIC_API_KEY", kwargs["env"])

    def test_run_agent_task_empty_prompt(self):
        output = assistant.run_agent_task("")
        self.assertEqual(output, "Unrecognized agent task: no prompt provided.")

    @patch("subprocess.run")
    def test_run_agent_task_nonzero_exit(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="permission denied")
        output = assistant.run_agent_task("launch something")
        self.assertIn("Agent error (exit code 1)", output)
        self.assertIn("permission denied", output)

    @patch("subprocess.run")
    def test_run_agent_task_timeout(self, mock_run):
        import subprocess
        mock_run.side_effect = subprocess.TimeoutExpired(cmd="claude", timeout=300)
        output = assistant.run_agent_task("complex task", timeout=300)
        self.assertEqual(output, "Agent task timed out after 300s")

    @patch("subprocess.run")
    def test_run_agent_task_is_error_true(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout=json.dumps({"is_error": True, "result": "Quota exceeded"}),
            stderr="",
        )
        output = assistant.run_agent_task("prompt")
        self.assertEqual(output, "Agent error: Quota exceeded")

    @patch("subprocess.run")
    def test_run_agent_task_malformed_json(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="Raw agent text response", stderr="")
        output = assistant.run_agent_task("prompt")
        self.assertEqual(output, "Raw agent text response")

    @patch("subprocess.run")
    def test_run_agent_task_empty_result(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout=json.dumps({"is_error": False, "result": ""}),
            stderr="",
        )
        output = assistant.run_agent_task("prompt")
        self.assertEqual(output, "(Task completed with no output)")

    @patch("subprocess.run")
    def test_run_agent_task_os_error(self, mock_run):
        mock_run.side_effect = OSError("Executable not found")
        output = assistant.run_agent_task("prompt")
        self.assertIn("Agent task execution error: Executable not found", output)

    @patch("subprocess.run")
    def test_ask_obsidian_success(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout=json.dumps({"is_error": False, "result": "  Here are the folders.  "}),
            stderr="",
        )
        with patch.dict("os.environ", {"ANTHROPIC_API_KEY": "sk-test", "PATH": "/usr/bin"}, clear=False):
            answer = assistant.ask_obsidian("What folders are in my vault?")

        self.assertEqual(answer, "Here are the folders.")
        args, kwargs = mock_run.call_args
        argv = args[0]
        self.assertEqual(argv[:3], ["claude", "-p", "What folders are in my vault?"])
        self.assertIn("--model", argv)
        self.assertIn(assistant.OBSIDIAN_MODEL, argv)
        self.assertIn("--tools", argv)
        self.assertIn("Read,Glob,Grep", argv)
        self.assertIn("--permission-mode", argv)
        self.assertIn("dontAsk", argv)
        self.assertIn("--add-dir", argv)
        self.assertIn(assistant.OBSIDIAN_VAULT_DIR, argv)
        self.assertIn("--output-format", argv)
        self.assertIn("json", argv)
        self.assertEqual(kwargs["cwd"], assistant.OBSIDIAN_VAULT_DIR)
        self.assertEqual(kwargs["timeout"], assistant.OBSIDIAN_TIMEOUT_SECONDS)
        self.assertNotIn("ANTHROPIC_API_KEY", kwargs["env"])
        self.assertEqual(kwargs["env"].get("PATH"), "/usr/bin")

    @patch("subprocess.run")
    def test_ask_obsidian_nonzero_exit(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="boom")
        with self.assertRaises(RuntimeError) as cm:
            assistant.ask_obsidian("question")
        self.assertIn("boom", str(cm.exception))

    @patch("subprocess.run")
    def test_ask_obsidian_timeout(self, mock_run):
        import subprocess
        mock_run.side_effect = subprocess.TimeoutExpired(cmd="claude", timeout=assistant.OBSIDIAN_TIMEOUT_SECONDS)
        with self.assertRaises(RuntimeError) as cm:
            assistant.ask_obsidian("question")
        self.assertIn("timed out", str(cm.exception))

    @patch("subprocess.run")
    def test_ask_obsidian_is_error_true(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout=json.dumps({"is_error": True, "result": "Credit balance is too low"}),
            stderr="",
        )
        with self.assertRaises(RuntimeError) as cm:
            assistant.ask_obsidian("question")
        self.assertIn("Credit balance is too low", str(cm.exception))

    @patch("subprocess.run")
    def test_ask_obsidian_malformed_json(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="not json", stderr="")
        with self.assertRaises(RuntimeError):
            assistant.ask_obsidian("question")

    @patch("subprocess.run")
    def test_ask_obsidian_empty_result(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout=json.dumps({"is_error": False, "result": ""}),
            stderr="",
        )
        with self.assertRaises(RuntimeError):
            assistant.ask_obsidian("question")

    def test_build_updated_notes_no_original(self):
        result = assistant.build_updated_notes("", "The answer.")
        self.assertEqual(result, "Obsidian answer:\nThe answer.")

    def test_build_updated_notes_appends_to_existing(self):
        result = assistant.build_updated_notes("What folders exist?", "Here they are.")
        self.assertTrue(result.startswith("What folders exist?"))
        self.assertIn("--- Obsidian answer ---", result)
        self.assertTrue(result.endswith("Here they are."))

    def test_build_updated_notes_truncates_answer_not_original(self):
        original = "x" * 500
        answer = "y" * 9000
        result = assistant.build_updated_notes(original, answer)
        self.assertLessEqual(assistant.utf16_len(result), assistant.GOOGLE_TASKS_NOTES_MAX_UNITS)
        self.assertTrue(result.startswith(original))
        self.assertIn("[truncated]", result)

    def test_build_updated_notes_original_near_limit(self):
        original = "x" * 8190
        result = assistant.build_updated_notes(original, "some answer")
        self.assertLessEqual(assistant.utf16_len(result), assistant.GOOGLE_TASKS_NOTES_MAX_UNITS)
        self.mock_logger.warning.assert_called()

    def test_build_updated_notes_counts_utf16_units_not_characters(self):
        # Probed against the live API: 8192 emoji is 8192 characters but 16384 UTF-16
        # units, and Google rejects it. Counting characters would let this through.
        answer = "\U0001F680" * 6000
        result = assistant.build_updated_notes("", answer)
        self.assertLessEqual(assistant.utf16_len(result), assistant.GOOGLE_TASKS_NOTES_MAX_UNITS)
        self.assertIn("[truncated]", result)
        # A cut landing inside a surrogate pair must drop the orphan, not emit it
        self.assertEqual(result, result.encode("utf-16-le", "strict").decode("utf-16-le"))

    def test_build_updated_notes_leaves_multibyte_bmp_answer_intact(self):
        # 2 bytes each in UTF-8 but 1 UTF-16 unit, so 8000 of them fit and must not
        # be truncated on a byte count
        answer = "é" * 8000
        result = assistant.build_updated_notes("", answer)
        self.assertEqual(result, assistant.OBSIDIAN_ANSWER_HEADER_BARE + answer)
        self.assertNotIn("[truncated]", result)

    def test_truncate_utf16_does_not_split_surrogate_pairs(self):
        text = "ab\U0001F680cd"  # 6 UTF-16 units: a b <hi> <lo> c d
        self.assertEqual(assistant.utf16_len(text), 6)
        self.assertEqual(assistant.truncate_utf16(text, 3), "ab")
        self.assertEqual(assistant.truncate_utf16(text, 4), "ab\U0001F680")
        self.assertEqual(assistant.truncate_utf16(text, 99), text)

    @patch("subprocess.run")
    def test_mark_task_title_done_with_notes(self, mock_run):
        assistant.mark_task_title_done("list123", "task456", "Obsidian: what's up", notes="The answer.")
        args = mock_run.call_args[0][0]
        body = json.loads(args[args.index("--json") + 1])
        self.assertEqual(body, {"title": "Obsidian: what's up DONE", "notes": "The answer."})

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.ask_obsidian")
    def test_sync_routes_obsidian_task_and_calls_ask_obsidian(self, mock_ask, mock_fetch, mock_fetch_td, mock_mark_done):
        mock_fetch.return_value = [
            {"id": "task_obsidian", "title": "Obsidian: what folders are in my vault?"},
        ]
        mock_fetch_td.return_value = {}
        mock_ask.return_value = "Here are the folders."

        assistant.sync()

        mock_ask.assert_called_once_with("what folders are in my vault?")
        mock_mark_done.assert_called_once_with(
            assistant.TASKLIST, "task_obsidian", "Obsidian: what folders are in my vault?",
            notes="Obsidian answer:\nHere are the folders."
        )
        self.assertIn("task_obsidian", assistant.load_seen())

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.ask_obsidian")
    def test_sync_obsidian_bare_title_uses_notes_as_question(self, mock_ask, mock_fetch, mock_fetch_td, mock_mark_done):
        mock_fetch.return_value = [
            {"id": "task_bare", "title": "Obsidian", "notes": "What's my project structure?"},
        ]
        mock_fetch_td.return_value = {}
        mock_ask.return_value = "It's organized by numbered folders."

        assistant.sync()

        mock_ask.assert_called_once_with("What's my project structure?")

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.ask_obsidian")
    def test_sync_obsidian_title_and_notes_combined(self, mock_ask, mock_fetch, mock_fetch_td, mock_mark_done):
        mock_fetch.return_value = [
            {"id": "task_combo", "title": "Obsidian: what's the deal here", "notes": "Focus on 04-Projects."},
        ]
        mock_fetch_td.return_value = {}
        mock_ask.return_value = "answer"

        assistant.sync()

        question = mock_ask.call_args[0][0]
        self.assertIn("what's the deal here", question)
        self.assertIn("Focus on 04-Projects.", question)
        self.assertLess(question.index("what's the deal here"), question.index("Focus on 04-Projects."))

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.ask_obsidian")
    def test_sync_obsidian_no_question_anywhere_leaves_task_unseen(self, mock_ask, mock_fetch, mock_fetch_td, mock_mark_done):
        mock_fetch.return_value = [
            {"id": "task_empty", "title": "Obsidian Vault"},
        ]
        mock_fetch_td.return_value = {}

        assistant.sync()

        mock_ask.assert_not_called()
        mock_mark_done.assert_not_called()
        self.assertNotIn("task_empty", assistant.load_seen())

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.ask_obsidian")
    def test_sync_does_not_mark_task_seen_when_obsidian_action_fails(self, mock_ask, mock_fetch, mock_fetch_td, mock_mark_done):
        mock_fetch.return_value = [
            {"id": "task_fail", "title": "Obsidian: will this work?"},
        ]
        mock_fetch_td.return_value = {}
        mock_ask.side_effect = RuntimeError("claude -p timed out")

        # A failing task is logged and skipped, not re-raised out of sync()
        assistant.sync()

        mock_mark_done.assert_not_called()
        self.assertNotIn("task_fail", assistant.load_seen())

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.ask_obsidian")
    def test_sync_retries_marked_obsidian_task_with_clean_question(self, mock_ask, mock_fetch, mock_fetch_td, mock_mark_done):
        # A task left unseen after a prior GwsAuthError carries the "- gws auth needed"
        # marker on retry - the question sent to claude -p must not include it.
        mock_fetch.return_value = [
            {"id": "task_obsidian", "title": "Obsidian: what did I write about X? - gws auth needed"},
        ]
        mock_fetch_td.return_value = {}
        mock_ask.return_value = "the answer"

        assistant.sync()

        mock_ask.assert_called_once_with("what did I write about X?")

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    def test_sync_retries_marked_help_task_as_help_not_todoist(self, mock_fetch, mock_fetch_td, mock_mark_done):
        mock_fetch.return_value = [
            {"id": "task_help", "title": "help - gws auth needed"},
        ]
        mock_fetch_td.return_value = {}

        assistant.sync()

        # Regression: without stripping the marker this fails HELP_TRIGGER's whole-title
        # match and falls through to Todoist instead.
        notes_arg = mock_mark_done.call_args[1]["notes"]
        self.assertIn("Here's what you can ask me", notes_arg)

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.ask_obsidian")
    def test_sync_does_not_prefetch_todoist_when_only_obsidian_tasks_present(self, mock_ask, mock_fetch, mock_fetch_td, mock_mark_done):
        mock_fetch.return_value = [
            {"id": "task_obsidian", "title": "Obsidian: what's up"},
        ]
        mock_ask.return_value = "answer"

        assistant.sync()

        mock_fetch_td.assert_not_called()

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.ask_obsidian")
    @patch("assistant.add_to_cart")
    def test_sync_walmart_wins_when_title_matches_both_triggers(self, mock_add, mock_ask, mock_fetch, mock_fetch_td, mock_mark_done):
        mock_fetch.return_value = [
            {"id": "task_both", "title": "add obsidian book to walmart cart"},
        ]
        mock_fetch_td.return_value = {}
        mock_add.return_value = []

        assistant.sync()

        mock_add.assert_called_once()
        mock_ask.assert_not_called()

    def test_help_trigger_matches_whole_title_only(self):
        matches = ["help", "Help", "HELP", "help?", "Help!", "  help  ",
                   "what can I ask you", "what can I ask", "What can I ask you?"]
        non_matches = ["Help me buy milk", "what can I ask my boss",
                        "I need help", "help with walmart order"]
        for title in matches:
            self.assertIsNotNone(assistant.HELP_TRIGGER.match(title), f"expected match: {title!r}")
        for title in non_matches:
            self.assertIsNone(assistant.HELP_TRIGGER.match(title), f"expected no match: {title!r}")

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    def test_sync_routes_help_task_and_replies_with_guide(self, mock_fetch, mock_fetch_td, mock_mark_done):
        mock_fetch.return_value = [
            {"id": "task_help", "title": "help"},
        ]
        mock_fetch_td.return_value = {}

        assistant.sync()

        mock_mark_done.assert_called_once_with(
            assistant.TASKLIST, "task_help", "help",
            notes=assistant.HELP_TEXT  # bare header is "", so a fresh task's notes are just the guide
        )
        self.assertIn("task_help", assistant.load_seen())

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    def test_sync_help_task_preserves_existing_notes(self, mock_fetch, mock_fetch_td, mock_mark_done):
        mock_fetch.return_value = [
            {"id": "task_help_notes", "title": "What can I ask you?", "notes": "my existing note"},
        ]
        mock_fetch_td.return_value = {}

        assistant.sync()

        notes_arg = mock_mark_done.call_args.kwargs["notes"]
        self.assertEqual(notes_arg, "my existing note" + assistant.HELP_ANSWER_HEADER + assistant.HELP_TEXT)
        self.assertNotIn("Obsidian answer", notes_arg)

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.send_to_todoist")
    def test_sync_help_lookalike_title_routes_to_todoist_normally(self, mock_send, mock_fetch, mock_fetch_td, mock_mark_done):
        mock_fetch.return_value = [
            {"id": "task_real", "title": "Help me buy milk"},
        ]
        mock_fetch_td.return_value = {}

        assistant.sync()

        mock_send.assert_called_once()
        args = mock_send.call_args[0]
        self.assertEqual(args[0], "Help me buy milk")

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    def test_sync_does_not_prefetch_todoist_when_only_help_tasks_present(self, mock_fetch, mock_fetch_td, mock_mark_done):
        mock_fetch.return_value = [
            {"id": "task_help", "title": "help"},
        ]

        assistant.sync()

        mock_fetch_td.assert_not_called()

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.run_terminal_command")
    def test_sync_routes_terminal_task_from_title(self, mock_run_cmd, mock_fetch, mock_fetch_td, mock_mark_done):
        mock_fetch.return_value = [
            {"id": "task_sh", "title": "sh: git status"},
        ]
        mock_fetch_td.return_value = {}
        mock_run_cmd.return_value = "On branch main\nnothing to commit"

        assistant.sync()

        mock_run_cmd.assert_called_once_with("git status")
        mock_mark_done.assert_called_once_with(
            assistant.TASKLIST,
            "task_sh",
            "sh: git status",
            notes="Terminal output:\nOn branch main\nnothing to commit",
        )
        self.assertIn("task_sh", assistant.load_seen())

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.run_terminal_command")
    def test_sync_routes_terminal_task_from_dot_run_title(self, mock_run_cmd, mock_fetch, mock_fetch_td, mock_mark_done):
        mock_fetch.return_value = [
            {"id": "task_dot_run", "title": "terminal. run ls -l"},
        ]
        mock_fetch_td.return_value = {}
        mock_run_cmd.return_value = "total 12\n-rw-r--r-- file.txt"

        assistant.sync()

        mock_run_cmd.assert_called_once_with("ls -l")
        mock_mark_done.assert_called_once_with(
            assistant.TASKLIST,
            "task_dot_run",
            "terminal. run ls -l",
            notes="Terminal output:\ntotal 12\n-rw-r--r-- file.txt",
        )
        self.assertIn("task_dot_run", assistant.load_seen())

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.run_terminal_command")
    def test_sync_terminal_task_preserves_existing_notes(self, mock_run_cmd, mock_fetch, mock_fetch_td, mock_mark_done):
        mock_fetch.return_value = [
            {"id": "task_sh", "title": "run: pytest", "notes": "run all tests"},
        ]
        mock_fetch_td.return_value = {}
        mock_run_cmd.return_value = "3 passed"

        assistant.sync()

        mock_run_cmd.assert_called_once_with("pytest\nrun all tests")
        notes_arg = mock_mark_done.call_args.kwargs["notes"]
        self.assertEqual(notes_arg, "run all tests" + assistant.TERMINAL_ANSWER_HEADER + "3 passed")
        self.assertIn("task_sh", assistant.load_seen())

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.run_terminal_command")
    def test_sync_terminal_bare_title_runs_command_from_notes(self, mock_run_cmd, mock_fetch, mock_fetch_td, mock_mark_done):
        mock_fetch.return_value = [
            {"id": "task_sh", "title": "Terminal", "notes": "uptime"},
        ]
        mock_fetch_td.return_value = {}
        mock_run_cmd.return_value = "load averages: 1.20 1.15 1.10"

        assistant.sync()

        mock_run_cmd.assert_called_once_with("uptime")
        notes_arg = mock_mark_done.call_args.kwargs["notes"]
        self.assertEqual(notes_arg, "uptime" + assistant.TERMINAL_ANSWER_HEADER + "load averages: 1.20 1.15 1.10")
        self.assertIn("task_sh", assistant.load_seen())

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.run_terminal_command")
    def test_sync_terminal_bare_title_with_empty_notes_returns_unrecognized(self, mock_run_cmd, mock_fetch, mock_fetch_td, mock_mark_done):
        mock_fetch.return_value = [
            {"id": "task_empty", "title": "Terminal", "notes": ""},
        ]
        mock_fetch_td.return_value = {}

        assistant.sync()

        mock_run_cmd.assert_not_called()
        mock_mark_done.assert_called_once_with(
            assistant.TASKLIST,
            "task_empty",
            "Terminal",
            notes="Terminal output:\nUnrecognized command: no command provided in title or notes.",
        )
        self.assertIn("task_empty", assistant.load_seen())

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.run_terminal_command")
    def test_sync_does_not_prefetch_todoist_when_only_terminal_tasks_present(self, mock_run_cmd, mock_fetch, mock_fetch_td, mock_mark_done):
        mock_fetch.return_value = [
            {"id": "task_sh", "title": "sh: ls"},
        ]
        mock_run_cmd.return_value = "file.txt"

        assistant.sync()

        mock_fetch_td.assert_not_called()

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.run_terminal_command")
    def test_sync_leaves_terminal_task_unseen_when_notes_write_fails(self, mock_run_cmd, mock_fetch, mock_fetch_td, mock_mark_done):
        mock_fetch.return_value = [
            {"id": "task_sh", "title": "sh: ls"},
        ]
        mock_run_cmd.return_value = "file.txt"
        mock_mark_done.return_value = False

        assistant.sync()

        mock_mark_done.assert_called_once()
        self.assertNotIn("task_sh", assistant.load_seen())

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.run_agent_task")
    def test_sync_routes_agent_task_from_title(self, mock_run_agent, mock_fetch, mock_fetch_td, mock_mark_done):
        mock_fetch.return_value = [
            {"id": "task_agent", "title": "do: open Spotify and play jazz"},
        ]
        mock_fetch_td.return_value = {}
        mock_run_agent.return_value = "Opened Spotify and started playback."

        assistant.sync()

        mock_run_agent.assert_called_once_with("open Spotify and play jazz")
        mock_mark_done.assert_called_once_with(
            assistant.TASKLIST,
            "task_agent",
            "do: open Spotify and play jazz",
            notes="Agent output:\nOpened Spotify and started playback.",
        )
        self.assertIn("task_agent", assistant.load_seen())

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.run_agent_task")
    def test_sync_routes_agent_task_from_bare_title_using_notes(self, mock_run_agent, mock_fetch, mock_fetch_td, mock_mark_done):
        mock_fetch.return_value = [
            {"id": "task_agent", "title": "Agent", "notes": "open Notes and create note"},
        ]
        mock_fetch_td.return_value = {}
        mock_run_agent.return_value = "Created new note."

        assistant.sync()

        mock_run_agent.assert_called_once_with("open Notes and create note")
        self.assertIn("task_agent", assistant.load_seen())

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.run_agent_task")
    def test_sync_agent_task_combines_title_and_notes(self, mock_run_agent, mock_fetch, mock_fetch_td, mock_mark_done):
        mock_fetch.return_value = [
            {"id": "task_agent", "title": "claude: export calendar", "notes": "for this week only"},
        ]
        mock_fetch_td.return_value = {}
        mock_run_agent.return_value = "Exported calendar events."

        assistant.sync()

        mock_run_agent.assert_called_once_with("export calendar\nfor this week only")
        notes_arg = mock_mark_done.call_args.kwargs["notes"]
        self.assertEqual(notes_arg, "for this week only" + assistant.AGENT_ANSWER_HEADER + "Exported calendar events.")
        self.assertIn("task_agent", assistant.load_seen())

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.run_agent_task")
    def test_sync_agent_empty_prompt_writes_unrecognized_note_and_marks_done(self, mock_run_agent, mock_fetch, mock_fetch_td, mock_mark_done):
        mock_fetch.return_value = [
            {"id": "task_agent", "title": "Agent", "notes": ""},
        ]
        mock_fetch_td.return_value = {}

        assistant.sync()

        mock_run_agent.assert_not_called()
        mock_mark_done.assert_called_once_with(
            assistant.TASKLIST,
            "task_agent",
            "Agent",
            notes="Agent output:\nUnrecognized agent task: no instruction provided in title or notes.",
        )
        self.assertIn("task_agent", assistant.load_seen())

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.run_agent_task")
    def test_sync_leaves_agent_task_unseen_when_notes_write_fails(self, mock_run_agent, mock_fetch, mock_fetch_td, mock_mark_done):
        mock_fetch.return_value = [
            {"id": "task_agent", "title": "do: open Spotify"},
        ]
        mock_run_agent.return_value = "Done"
        mock_mark_done.return_value = False

        assistant.sync()

        mock_mark_done.assert_called_once()
        self.assertNotIn("task_agent", assistant.load_seen())

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    def test_sync_does_not_prefetch_todoist_when_only_agent_tasks_present(self, mock_fetch, mock_fetch_td, mock_mark_done):
        mock_fetch.return_value = [
            {"id": "task_agent", "title": "agent: check status"},
        ]

        assistant.sync()

        mock_fetch_td.assert_not_called()

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.send_to_todoist")
    @patch("assistant.add_to_cart")
    def test_sync_continues_past_a_failing_task(self, mock_add, mock_send, mock_fetch, mock_fetch_td, mock_mark_done):
        # First task blows up; the second one must still be processed in the same run.
        mock_fetch.return_value = [
            {"id": "task_fail", "title": "Buy walmart milk"},
            {"id": "task_ok", "title": "Call Bob"},
        ]
        mock_fetch_td.return_value = {}
        mock_add.side_effect = RuntimeError("Failed to add ['milk'] to Walmart cart after 3 attempts.")

        assistant.sync()

        mock_send.assert_called_once()
        self.assertEqual(mock_send.call_args[0][0], "Call Bob")

        seen = assistant.load_seen()
        self.assertIn("task_ok", seen)
        self.assertNotIn("task_fail", seen)

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.ask_obsidian")
    def test_sync_leaves_obsidian_task_unseen_when_notes_write_fails(self, mock_ask, mock_fetch, mock_fetch_td, mock_mark_done):
        # The answer only exists inside the patch call, so a failed write must be retried.
        mock_fetch.return_value = [
            {"id": "task_obsidian", "title": "Obsidian: what did I write about X?"},
        ]
        mock_ask.return_value = "the answer"
        mock_mark_done.return_value = False

        assistant.sync()

        mock_mark_done.assert_called_once()
        self.assertNotIn("task_obsidian", assistant.load_seen())

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    def test_sync_leaves_help_task_unseen_when_notes_write_fails(self, mock_fetch, mock_fetch_td, mock_mark_done):
        mock_fetch.return_value = [
            {"id": "task_help", "title": "help"},
        ]
        mock_mark_done.return_value = False

        assistant.sync()

        self.assertNotIn("task_help", assistant.load_seen())

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.send_to_todoist")
    def test_sync_still_marks_todoist_task_seen_when_rename_fails(self, mock_send, mock_fetch, mock_fetch_td, mock_mark_done):
        # Asymmetry with the two tests above is deliberate: for Todoist/Walmart the patch is
        # cosmetic and the push already happened, so un-seeing would duplicate the task.
        mock_fetch.return_value = [
            {"id": "task_todoist", "title": "Call Bob"},
        ]
        mock_fetch_td.return_value = {}
        mock_mark_done.return_value = False

        assistant.sync()

        mock_send.assert_called_once()
        self.assertIn("task_todoist", assistant.load_seen())

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.send_to_todoist")
    def test_sync_marks_todoist_task_seen_before_aborting_on_gws_auth_error(
        self, mock_send, mock_fetch, mock_fetch_td, mock_mark_done
    ):
        # Cosmetic patch call: the Todoist push already happened, so it must be marked seen
        # before the run aborts - otherwise a later poll (once auth is fixed) re-pushes it.
        mock_fetch.return_value = [
            {"id": "task_todoist", "title": "Call Bob"},
        ]
        mock_fetch_td.return_value = {}
        mock_mark_done.side_effect = assistant.GwsAuthError("GWS auth needed.")

        with self.assertRaises(assistant.GwsAuthError):
            assistant.sync()

        mock_send.assert_called_once()
        self.assertIn("task_todoist", assistant.load_seen())

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.ask_obsidian")
    def test_sync_leaves_obsidian_task_unseen_when_aborting_on_gws_auth_error(
        self, mock_ask, mock_fetch, mock_fetch_td, mock_mark_done
    ):
        # Load-bearing patch call: the answer was never persisted, so the task must stay
        # unseen for a later poll to redo it once auth is fixed.
        mock_fetch.return_value = [
            {"id": "task_obsidian", "title": "Obsidian: what did I write about X?"},
        ]
        mock_ask.return_value = "the answer"
        mock_mark_done.side_effect = assistant.GwsAuthError("GWS auth needed.")

        with self.assertRaises(assistant.GwsAuthError):
            assistant.sync()

        self.assertNotIn("task_obsidian", assistant.load_seen())

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("subprocess.run")
    def test_sync_duplicate_titles_in_one_batch_do_not_update_a_placeholder_id(
        self, mock_run, mock_fetch, mock_fetch_td, mock_mark_done
    ):
        # Two Google Tasks with the same title in one run: the first creates the Todoist task
        # and caches it with a null id; the second must not run `td task update <placeholder>`.
        mock_fetch.return_value = [
            {"id": "task_a", "title": "Buy bread", "due": "2026-07-04T00:00:00Z"},
            {"id": "task_b", "title": "Buy bread", "due": "2026-07-05T00:00:00Z"},
        ]
        mock_fetch_td.return_value = {}

        assistant.sync()

        commands = [call[0][0] for call in mock_run.call_args_list]
        self.assertEqual(len(commands), 1)
        self.assertEqual(commands[0][:3], ["td", "task", "add"])
        self.assertEqual(assistant.load_seen(), {"task_a", "task_b"})

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.send_to_todoist")
    @patch("assistant.ask_obsidian")
    @patch("assistant.add_to_cart")
    def test_sync_todoist_escape_prefix_beats_other_triggers(
        self, mock_add, mock_ask, mock_send, mock_fetch, mock_fetch_td, mock_mark_done
    ):
        # "Todoist: " forces the Todoist route even though both other triggers match,
        # and the prefix is stripped from the created task (but not the Google Task title).
        mock_fetch.return_value = [
            {"id": "task_escape", "title": "Todoist: buy milk at walmart", "due": "2026-07-04T00:00:00Z"},
            {"id": "task_escape2", "title": "Todoist: ask obsidian about taxes"},
        ]
        mock_fetch_td.return_value = {}

        assistant.sync()

        mock_add.assert_not_called()
        mock_ask.assert_not_called()
        titles = [call[0][0] for call in mock_send.call_args_list]
        self.assertEqual(titles, ["buy milk at walmart", "ask obsidian about taxes"])
        # The Google Task keeps its original title when renamed to DONE
        mock_mark_done.assert_any_call(assistant.TASKLIST, "task_escape", "Todoist: buy milk at walmart")

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.add_to_cart")
    def test_sync_does_not_prefetch_todoist_when_only_walmart_tasks_present(
        self, mock_add, mock_fetch, mock_fetch_td, mock_mark_done
    ):
        mock_fetch.return_value = [
            {"id": "task_walmart", "title": "Walmart: milk"},
        ]
        mock_add.return_value = []

        assistant.sync()

        mock_fetch_td.assert_not_called()

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.send_to_todoist")
    def test_sync_prefetches_todoist_for_escaped_task(self, mock_send, mock_fetch, mock_fetch_td, mock_mark_done):
        # The prefetch filter and the loop share classify_route, so an escaped task
        # (whose title also matches the Walmart trigger) must still get the cache.
        mock_fetch.return_value = [
            {"id": "task_escape", "title": "Todoist: buy milk at walmart"},
        ]
        mock_fetch_td.return_value = {}

        assistant.sync()

        mock_fetch_td.assert_called_once()

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.send_to_todoist")
    @patch("assistant.ask_obsidian")
    @patch("assistant.add_to_cart")
    def test_sync_does_not_misroute_incidental_trigger_words(
        self, mock_add, mock_ask, mock_send, mock_fetch, mock_fetch_td, mock_mark_done
    ):
        # Neither of these may reach Chrome or bill a claude -p call.
        mock_fetch.return_value = [
            {"id": "task_report", "title": "Read Walmart earnings report"},
            {"id": "task_stone", "title": "buy obsidian polish stone"},
        ]
        mock_fetch_td.return_value = {}

        assistant.sync()

        mock_add.assert_not_called()
        mock_ask.assert_not_called()
        self.assertEqual(mock_send.call_count, 2)

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.ask_obsidian")
    def test_sync_obsidian_vault_mention_keeps_full_question(self, mock_ask, mock_fetch, mock_fetch_td, mock_mark_done):
        # Routed by the "obsidian vault" rule, not a leading trigger - the question must
        # reach claude -p intact rather than having "obsidian" cut out of the middle.
        mock_fetch.return_value = [
            {"id": "task_vault", "title": "what's in my obsidian vault about taxes"},
        ]
        mock_ask.return_value = "answer"

        assistant.sync()

        mock_ask.assert_called_once_with("what's in my obsidian vault about taxes")

    @patch("assistant.mark_task_title_done")
    @patch("assistant.fetch_todoist_tasks")
    @patch("assistant.fetch_tasks")
    @patch("assistant.send_to_todoist")
    @patch("assistant.add_to_cart")
    def test_sync_returns_failed_count(self, mock_add, mock_send, mock_fetch, mock_fetch_td, mock_mark_done):
        # __main__ turns a non-zero return into a non-zero exit - the only failure signal
        # launchd gets now that per-task errors no longer propagate.
        mock_fetch.return_value = [
            {"id": "task_fail", "title": "Buy walmart milk"},
            {"id": "task_ok", "title": "Call Bob"},
        ]
        mock_fetch_td.return_value = {}
        mock_add.side_effect = RuntimeError("boom")

        self.assertEqual(assistant.sync(), 1)

        mock_add.side_effect = None
        mock_add.return_value = []
        assistant.save_seen(set())
        self.assertEqual(assistant.sync(), 0)

    @patch("subprocess.run")
    def test_mark_task_title_done_returns_false_on_timeout(self, mock_run):
        import subprocess
        mock_run.side_effect = subprocess.TimeoutExpired("gws", assistant.CLI_TIMEOUT_SECONDS)

        # Must not propagate: the routing work is already done by this point
        self.assertFalse(assistant.mark_task_title_done("list123", "task456", "Call Bob"))
        self.mock_logger.warning.assert_called()

    @patch("subprocess.run")
    def test_mark_task_title_done_returns_true_on_success(self, mock_run):
        self.assertTrue(assistant.mark_task_title_done("list123", "task456", "Call Bob"))


class TestSingleInstanceLock(unittest.TestCase):

    def setUp(self):
        self.test_dir = tempfile.TemporaryDirectory()
        self.lock_path = Path(self.test_dir.name) / "assistant.lock"
        self.lock_patcher = patch("assistant.LOCK_FILE", self.lock_path)
        self.lock_patcher.start()
        self.logger_patcher = patch("assistant.logger")
        self.mock_logger = self.logger_patcher.start()

    def tearDown(self):
        self.lock_patcher.stop()
        self.logger_patcher.stop()
        self.test_dir.cleanup()

    def test_acquires_on_fresh_file(self):
        with assistant.single_instance_lock() as acquired:
            self.assertTrue(acquired)
        self.assertTrue(self.lock_path.exists())

    def test_writes_holder_pid(self):
        import os
        with assistant.single_instance_lock() as acquired:
            self.assertTrue(acquired)
            self.assertEqual(self.lock_path.read_text().strip(), str(os.getpid()))

    def test_second_acquire_is_refused_while_held(self):
        with assistant.single_instance_lock() as first:
            self.assertTrue(first)
            with assistant.single_instance_lock() as second:
                self.assertFalse(second)
        self.mock_logger.warning.assert_called_once()
        self.assertIn("holds", self.mock_logger.warning.call_args[0][0])

    def test_refusal_reports_holder_pid(self):
        import os
        with assistant.single_instance_lock():
            with assistant.single_instance_lock() as second:
                self.assertFalse(second)
        self.assertIn(f"pid {os.getpid()}", self.mock_logger.warning.call_args[0][0])

    def test_lock_released_after_context_exit(self):
        with assistant.single_instance_lock() as first:
            self.assertTrue(first)
        with assistant.single_instance_lock() as second:
            self.assertTrue(second)

    def test_lock_released_when_body_raises(self):
        with self.assertRaises(RuntimeError):
            with assistant.single_instance_lock():
                raise RuntimeError("boom")
        # The lock must not survive an exception, or one crash wedges every later run
        with assistant.single_instance_lock() as acquired:
            self.assertTrue(acquired)

    def test_lock_file_is_not_deleted(self):
        # Unlinking would let a third process lock a fresh inode while the holder
        # still owns the old one
        with assistant.single_instance_lock():
            pass
        self.assertTrue(self.lock_path.exists())


if __name__ == "__main__":
    unittest.main()
