"""Tests for ../openspaces-tui.

All tests are hermetic: no GitHub API calls, no real Codespaces, and no real
OpenCode installation. The TUI tests use Textual's Pilot with a fake service.
"""

from __future__ import annotations

import asyncio
import base64
import fcntl
import importlib.machinery
import importlib.util
import json
import os
import pty
import select
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import termios
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "openspaces-tui"
TMP_ROOT = "/tmp/opencode"
SCOPE_STDERR = (
    'This API operation needs the "codespace" scope. To request it, run: '
    "gh auth refresh -h github.com -s codespace\n"
)


@pytest.fixture(scope="session")
def mod():
    loader = importlib.machinery.SourceFileLoader("openspaces_tui_under_test", str(SCRIPT))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = module
    loader.exec_module(module)
    return module


def scope_command_error(mod):
    result = mod.CommandResult(("gh", "codespace", "list"), 1, "", SCOPE_STDERR)
    return mod.GHCommandError(result)


class FakeService:
    """In-memory stand-in for GitHubService used by Pilot tests."""

    def __init__(self, mod):
        self.mod = mod
        self.auth = mod.AuthInfo(True, "octocat", "github.com", "codespace")
        self.auth_error = None
        self.repos = [
            mod.Repo("octocat/hello", "main"),
            mod.Repo("octocat/private", "dev", True),
        ]
        self.repos_error = None
        self.codespaces = [
            mod.Codespace(
                "cs-off",
                "octocat/hello",
                "Shutdown",
                "basicLinux32gb",
                "",
                "2026-12-26T10:00:00Z",
                "2026-12-25T10:00:00Z",
            ),
            mod.Codespace(
                "cs-on",
                "octocat/other",
                "Available",
                "standardLinux32gb",
                "",
                "2026-12-25T10:00:00Z",
                "2026-12-24T10:00:00Z",
            ),
        ]
        self.codespaces_error = None
        self.machines = [
            mod.Machine("basicLinux32gb", cpus=2, memory_gb=8.0, storage_gb=32.0),
            mod.Machine("premiumLinux", cpus=8, memory_gb=32.0, storage_gb=64.0),
            mod.Machine("standardLinux32gb", cpus=4, memory_gb=16.0, storage_gb=32.0),
        ]
        self.machines_error = None
        self.create_name = "cs-test"
        self.create_error = None
        self.wait_error = None
        self.wait_hook = None
        self.ensure_error = None
        self.ensure_hook = None
        self.setup_result = mod.CommandResult(("gh", "codespace", "ssh"), 0, "", "")
        self.setup_error = None
        self.delete_failures = {}
        self.details_by_name = {}
        self.details_error = None
        self.preserved_text = "OpenCode chat history export\n[user]\nhello from old codespace\n"
        self.sessions_json = json.dumps(
            {
                "version": 1,
                "sessions": [
                    {
                        "info": {
                            "id": "ses_old",
                            "projectID": "project-1",
                            "title": "Old session",
                            "cost": 0,
                            "tokens": {},
                            "time": {"created": 1700000000000, "updated": 1700000001000},
                            "location": {"directory": "/workspaces/demo"},
                        },
                        "messages": [{"type": "user", "text": "hello from old codespace"}],
                    }
                ],
            }
        )
        self.preserve_error = None
        self.upload_error = None
        self.upload_calls = []
        self.upload_sessions_error = None
        self.upload_sessions_calls = []
        self.import_sessions_error = None
        self.import_sessions_result = mod.CommandResult(
            ("gh", "codespace", "ssh"), 0, "", ""
        )
        self.import_sessions_calls = []
        self.stop_failures = {}
        self.calls = []

    def _record(self, name, *args, **kwargs):
        self.calls.append((name, args, kwargs))

    def calls_for(self, name):
        return [call for call in self.calls if call[0] == name]

    def args_for(self, name):
        return [call[1] for call in self.calls if call[0] == name]

    async def check_auth(self):
        self._record("check_auth")
        if self.auth_error is not None:
            raise self.auth_error
        return self.auth

    async def list_repos(self):
        self._record("list_repos")
        if self.repos_error is not None:
            raise self.repos_error
        return list(self.repos)

    async def list_codespaces(self):
        self._record("list_codespaces")
        if self.codespaces_error is not None:
            raise self.codespaces_error
        return list(self.codespaces)

    async def get_machines(self, repo, region):
        self._record("get_machines", repo, region)
        if self.machines_error is not None:
            raise self.machines_error
        return list(self.machines)

    async def create_codespace(self, repo, branch, region, machine, display_name):
        self._record("create_codespace", repo, branch, region, machine, display_name)
        if self.create_error is not None:
            raise self.create_error
        return self.create_name

    async def wait_until_available(self, name, *, timeout, interval, on_progress):
        self._record("wait_until_available", name, timeout=timeout, interval=interval)
        if self.wait_hook is not None:
            await self.wait_hook(name, timeout=timeout, interval=interval, on_progress=on_progress)
        if self.wait_error is not None:
            raise self.wait_error
        if on_progress is not None:
            on_progress("Provisioning")
            on_progress("Available")
        return "Available"

    async def ensure_available(self, name, *, timeout, interval, on_progress, on_event):
        self._record(
            "ensure_available",
            name,
            timeout=timeout,
            interval=interval,
            on_progress=on_progress,
            on_event=on_event,
        )
        if self.ensure_hook is not None:
            await self.ensure_hook(name, timeout=timeout, interval=interval)
        if self.ensure_error is not None:
            raise self.ensure_error
        if on_event is not None:
            on_event("Current state: Shutdown")
            on_event("Starting stopped codespace...")
        if on_progress is not None:
            on_progress("Available")
        return "Available"

    async def setup_codespace(self, name, *, on_output):
        self._record("setup_codespace", name)
        if self.setup_error is not None:
            raise self.setup_error
        if on_output is not None:
            on_output("==> Installing OpenCode")
            on_output("==> Done.")
        return self.setup_result

    async def delete_codespace(self, name):
        self._record("delete_codespace", name)
        failure = self.delete_failures.get(name)
        if failure is not None:
            raise failure
        self.codespaces = [cs for cs in self.codespaces if cs.name != name]

    async def stop_codespace(self, name):
        self._record("stop_codespace", name)
        failure = self.stop_failures.get(name)
        if failure is not None:
            raise failure
        updated = []
        for cs in self.codespaces:
            if cs.name == name:
                updated.append(
                    self.mod.Codespace(
                        cs.name,
                        cs.repository,
                        "Shutdown",
                        cs.machine_name,
                        cs.display_name,
                        cs.last_used_at,
                        cs.created_at,
                    )
                )
            else:
                updated.append(cs)
        self.codespaces = updated

    async def get_codespace_details(self, name):
        self._record("get_codespace_details", name)
        if self.details_error is not None:
            raise self.details_error
        if name in self.details_by_name:
            return self.details_by_name[name]
        cs = next((item for item in self.codespaces if item.name == name), None)
        return self.mod.CodespaceDetails(
            name=name,
            repository=cs.repository if cs is not None else "octocat/hello",
            location="WestEurope",
            machine_name=(cs.machine_name if cs is not None else "basicLinux32gb"),
            branch="main",
            display_name=cs.display_name if cs is not None else "",
            state=cs.state if cs is not None else "Available",
        )

    async def preserve_codespace(self, name, *, on_output=None, timeout=900.0):
        self._record("preserve_codespace", name, timeout=timeout)
        if on_output is not None:
            on_output("==> Pushing main to origin...")
            on_output("==> Exported OpenCode chat history")
        if self.preserve_error is not None:
            raise self.preserve_error
        return self.mod.PreservedHistory(
            source_codespace=name,
            text=self.preserved_text,
            local_path=f"/tmp/opencode/exports/{name}-opencode-history.txt",
            sessions_json=self.sessions_json,
            sessions_path=f"/tmp/opencode/exports/{name}-opencode-sessions.json",
        )

    async def upload_history(self, name, history, *, timeout=180.0):
        self._record("upload_history", name, history, timeout=timeout)
        self.upload_calls.append((name, history))
        if self.upload_error is not None:
            raise self.upload_error

    async def upload_sessions(self, name, sessions_json, *, timeout=180.0):
        self._record("upload_sessions", name, sessions_json, timeout=timeout)
        self.upload_sessions_calls.append((name, sessions_json))
        if self.upload_sessions_error is not None:
            raise self.upload_sessions_error

    async def import_sessions(self, name, *, on_output=None, timeout=300.0):
        self._record("import_sessions", name, timeout=timeout)
        self.import_sessions_calls.append(name)
        if on_output is not None:
            on_output("==> Importing 1 OpenCode session into /workspaces/demo...")
            on_output("Imported OpenCode session: Old session (ses_old)")
        if self.import_sessions_error is not None:
            raise self.import_sessions_error
        return self.import_sessions_result


async def pump(pilot, cycles=4, delay=0.01):
    for _ in range(cycles):
        await asyncio.sleep(delay)
        await pilot.pause()


async def wait_until(pilot, predicate, description="condition", cycles=300, delay=0.01):
    for _ in range(cycles):
        await asyncio.sleep(delay)
        await pilot.pause()
        if predicate():
            return
    raise AssertionError(f"Timed out waiting for {description}")


def text_of(widget):
    return str(widget.render())


def make_app(mod, service, runner=None, **kwargs):
    return mod.CodespaceApp(
        service=service,
        interactive_runner=runner if runner is not None else (lambda args: 0),
        **kwargs,
    )


# ---------------------------------------------------------------------------
# TUI: Home screen
# ---------------------------------------------------------------------------


def test_home_dashboard_shows_account_scope_and_usage(mod):
    async def scenario():
        service = FakeService(mod)
        app = make_app(mod, service)
        async with app.run_test(size=(100, 32)) as pilot:
            home = app.screen
            assert isinstance(home, mod.HomeScreen)
            await wait_until(
                pilot,
                lambda: "codespace OK" in text_of(home.query_one("#home-scope")),
                "home status",
            )
            assert "octocat on github.com" in text_of(home.query_one("#home-account"))
            assert "1 available" in text_of(home.query_one("#home-usage"))
            assert "2 total" in text_of(home.query_one("#home-usage"))
            assert home.query_one("#home-warning").has_class("hidden")
            assert home.query_one("#home-auth-row").has_class("hidden")
            fix_button = home.query_one("#btn-fix-auth")
            assert fix_button.disabled
            assert app.focused is not fix_button
            assert service.calls_for("check_auth")
            assert service.calls_for("list_codespaces")
            assert service.calls_for("list_repos")

    asyncio.run(scenario())


def test_home_missing_scope_shows_fix_command_and_refreshes(mod):
    async def scenario():
        service = FakeService(mod)
        service.auth = mod.AuthInfo(True, "octocat", "github.com", "repo")
        service.codespaces_error = scope_command_error(mod)
        runner_calls = []

        def runner(args):
            runner_calls.append(list(args))
            service.codespaces_error = None
            return 0

        app = make_app(mod, service, runner=runner)
        async with app.run_test(size=(100, 32)) as pilot:
            home = app.screen
            await wait_until(
                pilot,
                lambda: "MISSING" in text_of(home.query_one("#home-scope")),
                "missing scope warning",
            )
            warning = text_of(home.query_one("#home-warning"))
            assert mod.SCOPE_FIX_CMD in warning
            row = home.query_one("#home-auth-row")
            fix_button = home.query_one("#btn-fix-auth")
            assert not row.has_class("hidden")
            assert not fix_button.disabled
            assert fix_button.label == "Add codespace scope"

            await pilot.click("#btn-fix-auth")
            await wait_until(
                pilot,
                lambda: "codespace OK" in text_of(home.query_one("#home-scope")),
                "scope fix refresh",
            )
            assert runner_calls == [
                ["gh", "auth", "refresh", "-h", "github.com", "-s", "codespace"]
            ]
            assert home.query_one("#home-auth-row").has_class("hidden")
            assert home.query_one("#home-warning").has_class("hidden")
            assert home.query_one("#btn-fix-auth").disabled

    asyncio.run(scenario())


def test_home_not_logged_in_offers_login(mod):
    async def scenario():
        service = FakeService(mod)
        service.auth = mod.AuthInfo(False, error="not signed in")
        service.codespaces_error = mod.GHCommandError(
            mod.CommandResult(("gh", "codespace", "list"), 1, "", "not logged in")
        )
        runner_calls = []

        def runner(args):
            runner_calls.append(list(args))
            service.auth = mod.AuthInfo(True, "octocat", "github.com", "codespace")
            service.codespaces_error = None
            return 0

        app = make_app(mod, service, runner=runner)
        async with app.run_test(size=(100, 32)) as pilot:
            home = app.screen
            await wait_until(
                pilot,
                lambda: "not signed in" in text_of(home.query_one("#home-account")),
                "signed-out state",
            )
            fix_button = home.query_one("#btn-fix-auth")
            assert not fix_button.disabled
            assert fix_button.label == "Sign in to GitHub"
            await pilot.click("#btn-fix-auth")
            await wait_until(
                pilot,
                lambda: "codespace OK" in text_of(home.query_one("#home-scope")),
                "login refresh",
            )
            assert runner_calls == [["gh", "auth", "login", "--scopes", "codespace"]]

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# TUI: Create screen and --menu
# ---------------------------------------------------------------------------


def test_menu_flag_and_region_cores_picker(mod):
    assert mod.parse_args([]).menu is False
    assert mod.parse_args(["--menu"]).menu is True
    assert mod.parse_args(["--pick"]).menu is True

    async def scenario():
        service = FakeService(mod)
        app = make_app(mod, service, start_screen="create")
        async with app.run_test(size=(100, 32)) as pilot:
            await wait_until(
                pilot, lambda: isinstance(app.screen, mod.CreateScreen), "create screen"
            )
            create = app.screen
            note = create.query_one("#machine-note")
            await wait_until(
                pilot,
                lambda: (
                    not create.query_one("#repo-select").disabled
                    and not create.query_one("#machine").disabled
                    and "available for" in text_of(note)
                ),
                "create form load",
            )
            region = create.query_one("#region")
            region_values = [value for _, value in region._options]
            assert region.value == "WestEurope"
            assert region_values == ["EastUs", "SouthEastAsia", "WestEurope", "WestUs2"]

            machine = create.query_one("#machine")
            machine_values = [value for _, value in machine._options]
            machine_labels = [str(label) for label, _ in machine._options]
            assert "basicLinux32gb" in machine_values
            assert "standardLinux32gb" in machine_values
            assert any("cores" in label for label in machine_labels)
            assert ("octocat/hello", "WestEurope") in service.args_for("get_machines")

            region.value = "EastUs"
            await wait_until(
                pilot,
                lambda: ("octocat/hello", "EastUs") in service.args_for("get_machines"),
                "machine refresh on region change",
            )
            await wait_until(
                pilot,
                lambda: not create.query_one("#machine").disabled,
                "machine select enabled",
            )
            await pilot.click("#btn-create-back")
            await wait_until(
                pilot,
                lambda: isinstance(app.screen, mod.HomeScreen),
                "back to home dashboard",
            )

    asyncio.run(scenario())


def test_create_flow_creates_waits_sets_up_and_opens_shell(mod):
    async def scenario():
        service = FakeService(mod)
        runner_calls = []

        def runner(args):
            runner_calls.append(list(args))
            return 0

        app = make_app(mod, service, runner=runner)
        async with app.run_test(size=(100, 32)) as pilot:
            home = app.screen
            await wait_until(
                pilot,
                lambda: "codespace OK" in text_of(home.query_one("#home-scope")),
                "home ready",
            )
            await pilot.click("#btn-new")
            await wait_until(
                pilot, lambda: isinstance(app.screen, mod.CreateScreen), "create screen"
            )
            create = app.screen

            def form_ready():
                return (
                    not create.query_one("#repo-select").disabled
                    and not create.query_one("#machine").disabled
                    and "available for" in text_of(create.query_one("#machine-note"))
                )

            await wait_until(pilot, form_ready, "create form ready")

            create.query_one("#repo-select").value = "octocat/private"
            await wait_until(
                pilot,
                lambda: (
                    create.query_one("#branch").value == "dev"
                    and ("octocat/private", "WestEurope")
                    in service.args_for("get_machines")
                ),
                "repo change",
            )
            await wait_until(
                pilot,
                lambda: not create.query_one("#machine").disabled,
                "machines after repo change",
            )

            create.query_one("#branch").value = "feature/x"
            create.query_one("#region").value = "EastUs"
            await wait_until(
                pilot,
                lambda: ("octocat/private", "EastUs") in service.args_for("get_machines"),
                "region change",
            )
            await wait_until(
                pilot,
                lambda: not create.query_one("#machine").disabled,
                "machines after region change",
            )
            create.query_one("#machine").value = "standardLinux32gb"
            create.query_one("#display-name").value = "my-box"
            await pilot.click("#btn-create-go")
            await wait_until(
                pilot,
                lambda: bool(runner_calls) and isinstance(app.screen, mod.HomeScreen),
                "create flow and shell exit",
            )

            assert service.args_for("create_codespace") == [
                ("octocat/private", "feature/x", "EastUs", "standardLinux32gb", "my-box")
            ]
            assert service.args_for("wait_until_available") == [("cs-test",)]
            assert service.args_for("setup_codespace") == [("cs-test",)]
            order = [
                name
                for name, _, _ in service.calls
                if name in ("create_codespace", "wait_until_available", "setup_codespace")
            ]
            assert order == ["create_codespace", "wait_until_available", "setup_codespace"]
            wait_kwargs = service.calls_for("wait_until_available")[0][2]
            assert wait_kwargs["timeout"] == app.poll_timeout
            assert wait_kwargs["interval"] == app.poll_interval
            assert runner_calls == [["gh", "codespace", "ssh", "-c", "cs-test"]]

    asyncio.run(scenario())


def test_create_with_custom_repository_and_validation(mod):
    async def scenario():
        service = FakeService(mod)
        service.repos = []
        runner_calls = []
        app = make_app(
            mod,
            service,
            runner=lambda args: runner_calls.append(list(args)) or 0,
            start_screen="create",
        )
        async with app.run_test(size=(100, 32)) as pilot:
            await wait_until(
                pilot, lambda: isinstance(app.screen, mod.CreateScreen), "create screen"
            )
            create = app.screen
            repo_select = create.query_one("#repo-select")
            custom = create.query_one("#repo-custom")
            await wait_until(
                pilot,
                lambda: not repo_select.disabled and repo_select.value == mod.CUSTOM_REPO,
                "custom repository mode",
            )
            assert not custom.has_class("hidden")
            status = create.query_one("#form-status")
            assert "type a repository" in text_of(status)

            await pilot.click("#btn-create-go")
            await pump(pilot)
            assert "Enter a repository as owner/repo" in text_of(status)
            assert service.args_for("create_codespace") == []

            custom.value = "not a valid repo"
            await pilot.click("#btn-create-go")
            await pump(pilot)
            assert "Enter a repository as owner/repo" in text_of(status)

            custom.value = "octocat/custom"
            await pilot.click("#btn-create-refresh")
            await wait_until(
                pilot,
                lambda: ("octocat/custom", "WestEurope") in service.args_for("get_machines"),
                "custom repo machine refresh",
            )
            await wait_until(
                pilot,
                lambda: not create.query_one("#machine").disabled,
                "machine enabled after custom refresh",
            )
            await pilot.click("#btn-create-go")
            await wait_until(
                pilot,
                lambda: bool(runner_calls) and isinstance(app.screen, mod.HomeScreen),
                "custom repo create",
            )
            assert service.args_for("create_codespace") == [
                ("octocat/custom", "", "WestEurope", "basicLinux32gb", "")
            ]

    asyncio.run(scenario())


def test_create_falls_back_when_machines_api_fails(mod):
    async def scenario():
        service = FakeService(mod)
        service.machines_error = RuntimeError("machines API unavailable")
        app = make_app(mod, service, start_screen="create")
        async with app.run_test(size=(100, 32)) as pilot:
            await wait_until(
                pilot, lambda: isinstance(app.screen, mod.CreateScreen), "create screen"
            )
            create = app.screen
            note = create.query_one("#machine-note")
            await wait_until(
                pilot,
                lambda: "Using fallback machine list" in text_of(note),
                "fallback machine note",
            )
            assert "machines API unavailable" in text_of(note)
            machine = create.query_one("#machine")
            assert not machine.disabled
            values = [value for _, value in machine._options]
            assert values == ["basicLinux32gb", "standardLinux32gb"]

    asyncio.run(scenario())


def test_create_scope_error_shows_fix_command(mod):
    async def scenario():
        service = FakeService(mod)
        service.create_error = scope_command_error(mod)
        runner_calls = []
        app = make_app(
            mod,
            service,
            runner=lambda args: runner_calls.append(list(args)) or 0,
            start_screen="create",
        )
        async with app.run_test(size=(100, 32)) as pilot:
            await wait_until(
                pilot, lambda: isinstance(app.screen, mod.CreateScreen), "create screen"
            )
            create = app.screen
            await wait_until(
                pilot,
                lambda: not create.query_one("#machine").disabled,
                "create form ready",
            )
            await pilot.click("#btn-create-go")
            await wait_until(
                pilot,
                lambda: text_of(create.query_one("#create-progress-title")) == "Setup failed",
                "scope failure title",
            )
            status = text_of(create.query_one("#create-progress-status"))
            assert mod.SCOPE_FIX_CMD in status
            assert runner_calls == []
            assert service.args_for("setup_codespace") == []

    asyncio.run(scenario())


def test_create_setup_failure_shows_error_and_returns_home(mod):
    async def scenario():
        service = FakeService(mod)
        service.setup_result = mod.CommandResult(
            ("gh", "codespace", "ssh"), 1, "", "installer exploded\n"
        )
        runner_calls = []
        app = make_app(
            mod,
            service,
            runner=lambda args: runner_calls.append(list(args)) or 0,
            start_screen="create",
        )
        async with app.run_test(size=(100, 32)) as pilot:
            await wait_until(
                pilot, lambda: isinstance(app.screen, mod.CreateScreen), "create screen"
            )
            create = app.screen
            await wait_until(
                pilot,
                lambda: not create.query_one("#machine").disabled,
                "create form ready",
            )
            await pilot.click("#btn-create-go")
            await wait_until(
                pilot,
                lambda: text_of(create.query_one("#create-progress-title")) == "Setup failed",
                "setup failure title",
            )
            assert "installer exploded" in text_of(create.query_one("#create-progress-status"))
            assert runner_calls == []
            cancel = create.query_one("#btn-create-cancel")
            assert cancel.label == "Back to menu"
            log_text = "\n".join(strip.text for strip in create.query_one("#create-log").lines)
            assert "ERROR: installer exploded" in log_text
            await pilot.click("#btn-create-cancel")
            await wait_until(
                pilot, lambda: isinstance(app.screen, mod.HomeScreen), "return home"
            )

    asyncio.run(scenario())


def test_create_can_be_cancelled_while_waiting(mod):
    async def scenario():
        service = FakeService(mod)
        wait_started = asyncio.Event()
        release_wait = asyncio.Event()

        async def wait_hook(name, *, timeout, interval, on_progress):
            wait_started.set()
            await release_wait.wait()
            return "Available"

        service.wait_hook = wait_hook
        runner_calls = []
        app = make_app(
            mod,
            service,
            runner=lambda args: runner_calls.append(list(args)) or 0,
            start_screen="create",
        )
        async with app.run_test(size=(100, 32)) as pilot:
            await wait_until(
                pilot, lambda: isinstance(app.screen, mod.CreateScreen), "create screen"
            )
            create = app.screen
            await wait_until(
                pilot,
                lambda: not create.query_one("#machine").disabled,
                "create form ready",
            )
            await pilot.click("#btn-create-go")
            await wait_until(pilot, wait_started.is_set, "wait started")
            assert create.query_one("#create-progress-title").render() != "Setup failed"
            await pilot.click("#btn-create-cancel")
            await wait_until(
                pilot, lambda: isinstance(app.screen, mod.HomeScreen), "cancel to home"
            )
            release_wait.set()
            await pump(pilot)
            assert runner_calls == []
            assert service.args_for("setup_codespace") == []

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# TUI: Connect screen
# ---------------------------------------------------------------------------


def test_connect_flow_ensures_available_sets_up_and_opens_shell(mod):
    async def scenario():
        service = FakeService(mod)
        runner_calls = []

        def runner(args):
            runner_calls.append(list(args))
            return 0

        app = make_app(mod, service, runner=runner)
        async with app.run_test(size=(100, 32)) as pilot:
            home = app.screen
            await wait_until(
                pilot,
                lambda: "codespace OK" in text_of(home.query_one("#home-scope")),
                "home ready",
            )
            await pilot.click("#btn-connect")
            await pilot.pause()
            connect = app.screen
            assert isinstance(connect, mod.ConnectScreen)
            note = connect.query_one("#connect-note")
            option_list = connect.query_one("#connect-list")
            await wait_until(
                pilot,
                lambda: option_list.option_count == 2 and "2 codespace(s)" in text_of(note),
                "connect list",
            )
            assert app.focused is option_list
            assert option_list.highlighted == 0
            await pilot.press("enter")
            await wait_until(
                pilot,
                lambda: bool(runner_calls) and isinstance(app.screen, mod.HomeScreen),
                "connect flow",
            )
            assert service.args_for("ensure_available") == [("cs-off",)]
            assert service.args_for("setup_codespace") == [("cs-off",)]
            order = [
                name
                for name, _, _ in service.calls
                if name in ("ensure_available", "setup_codespace")
            ]
            assert order == ["ensure_available", "setup_codespace"]
            kwargs = service.calls_for("ensure_available")[0][2]
            assert kwargs["timeout"] == app.poll_timeout
            assert kwargs["interval"] == app.poll_interval
            assert runner_calls == [["gh", "codespace", "ssh", "-c", "cs-off"]]

    asyncio.run(scenario())


def test_connect_handles_load_error_and_refresh(mod):
    async def scenario():
        service = FakeService(mod)
        service.codespaces_error = RuntimeError("network down")
        app = make_app(mod, service)
        async with app.run_test(size=(100, 32)) as pilot:
            await pump(pilot)
            app.push_screen(mod.ConnectScreen())
            await pump(pilot)
            connect = app.screen
            assert isinstance(connect, mod.ConnectScreen)
            note = connect.query_one("#connect-note")
            option_list = connect.query_one("#connect-list")
            await wait_until(
                pilot,
                lambda: "Could not load codespaces: network down" in text_of(note),
                "connect load error",
            )
            assert option_list.disabled
            assert connect.query_one("#btn-connect-go").disabled

            service.codespaces_error = None
            service.codespaces = [service.codespaces[1]]
            await pilot.click("#btn-connect-refresh")
            await wait_until(
                pilot,
                lambda: option_list.option_count == 1 and not option_list.disabled,
                "connect refresh",
            )
            assert not connect.query_one("#btn-connect-go").disabled
            assert "1 codespace(s)" in text_of(note)

    asyncio.run(scenario())


def test_connect_failure_shows_error_and_returns_home(mod):
    async def scenario():
        service = FakeService(mod)
        service.setup_result = mod.CommandResult(
            ("gh", "codespace", "ssh"), 1, "", "ssh permission denied\n"
        )
        runner_calls = []
        app = make_app(mod, service, runner=lambda args: runner_calls.append(list(args)) or 0)
        async with app.run_test(size=(100, 32)) as pilot:
            await pump(pilot)
            app.push_screen(mod.ConnectScreen())
            await pump(pilot)
            connect = app.screen
            await wait_until(
                pilot, lambda: connect.query_one("#connect-list").option_count == 2, "list"
            )
            await pilot.press("enter")
            await wait_until(
                pilot,
                lambda: text_of(connect.query_one("#connect-progress-title")) == "Setup failed",
                "connect failure title",
            )
            assert "ssh permission denied" in text_of(connect.query_one("#connect-progress-status"))
            assert runner_calls == []
            cancel = connect.query_one("#btn-connect-cancel")
            assert cancel.label == "Back to menu"
            await pilot.click("#btn-connect-cancel")
            await wait_until(
                pilot, lambda: isinstance(app.screen, mod.HomeScreen), "back home"
            )

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# TUI: Delete screen
# ---------------------------------------------------------------------------


def test_delete_multiselect_confirm_cancel_and_delete(mod):
    async def scenario():
        service = FakeService(mod)
        app = make_app(mod, service)
        async with app.run_test(size=(100, 32)) as pilot:
            home = app.screen
            await wait_until(
                pilot,
                lambda: "codespace OK" in text_of(home.query_one("#home-scope")),
                "home ready",
            )
            await pilot.click("#btn-delete")
            await wait_until(
                pilot, lambda: isinstance(app.screen, mod.DeleteScreen), "delete screen"
            )
            delete = app.screen
            selection_list = delete.query_one("#delete-list")
            await wait_until(
                pilot,
                lambda: selection_list.option_count == 2 and not selection_list.disabled,
                "delete list loaded",
            )
            delete_button = delete.query_one("#btn-delete-go")
            assert app.focused is selection_list
            assert selection_list.highlighted == 0
            assert delete_button.disabled
            assert str(delete_button.label) == "Delete selected (0)"

            await pilot.press("space")
            await pump(pilot)
            assert list(selection_list.selected) == ["cs-off"]
            assert str(delete_button.label) == "Delete selected (1)"
            assert not delete_button.disabled
            await pilot.press("down")
            await pilot.press("space")
            await pump(pilot)
            assert list(selection_list.selected) == ["cs-off", "cs-on"]
            assert str(delete_button.label) == "Delete selected (2)"

            await pilot.click("#btn-delete-go")
            await pump(pilot)
            confirm = app.screen
            assert isinstance(confirm, mod.ConfirmDeleteScreen)
            assert text_of(confirm.query_one("#confirm-title")) == "Delete 2 codespace(s)?"
            body = confirm.query_one("#confirm-body").query_one("Static")
            body_text = text_of(body)
            assert "cs-off" in body_text and "cs-on" in body_text
            assert app.focused is confirm.query_one("#confirm-cancel")
            assert service.args_for("delete_codespace") == []

            await pilot.press("escape")
            await pump(pilot)
            assert app.screen is delete
            assert service.args_for("delete_codespace") == []
            assert list(selection_list.selected) == ["cs-off", "cs-on"]

            await pilot.click("#btn-delete-go")
            await pump(pilot)
            assert isinstance(app.screen, mod.ConfirmDeleteScreen)
            await pilot.click("#confirm-cancel")
            await pump(pilot)
            assert app.screen is delete
            assert service.args_for("delete_codespace") == []

            await pilot.click("#btn-delete-go")
            await pump(pilot)
            confirm = app.screen
            assert isinstance(confirm, mod.ConfirmDeleteScreen)
            await pilot.click("#confirm-delete")
            await wait_until(
                pilot,
                lambda: len(service.args_for("delete_codespace")) == 2
                and selection_list.option_count == 0,
                "deletion complete and refreshed",
            )
            assert list(service.args_for("delete_codespace")) == [("cs-off",), ("cs-on",)]
            note = text_of(delete.query_one("#delete-note"))
            assert "Deleted 2 of 2 codespace(s)." in note
            assert "No codespaces to delete." in note
            assert selection_list.disabled
            assert delete_button.disabled
            assert str(delete_button.label) == "Delete selected (0)"
            await pilot.click("#btn-delete-back")
            await wait_until(
                pilot, lambda: isinstance(app.screen, mod.HomeScreen), "back home from delete"
            )

    asyncio.run(scenario())


def test_delete_select_all_toggle(mod):
    async def scenario():
        service = FakeService(mod)
        service.codespaces.append(
            mod.Codespace(
                "cs-third",
                "octocat/hello",
                "Available",
                "basicLinux32gb",
                "",
                "2026-12-20T10:00:00Z",
                "",
            )
        )
        app = make_app(mod, service)
        async with app.run_test(size=(100, 32)) as pilot:
            await pump(pilot)
            app.push_screen(mod.DeleteScreen())
            await pump(pilot)
            delete = app.screen
            selection_list = delete.query_one("#delete-list")
            await wait_until(
                pilot, lambda: selection_list.option_count == 3, "three codespaces"
            )
            delete_button = delete.query_one("#btn-delete-go")
            select_all = delete.query_one("#btn-select-all")
            assert str(select_all.label) == "Select all"

            await pilot.press("a")
            await pump(pilot)
            assert set(selection_list.selected) == {"cs-off", "cs-on", "cs-third"}
            assert str(delete_button.label) == "Delete selected (3)"
            assert str(select_all.label) == "Clear selection"

            await pilot.press("a")
            await pump(pilot)
            assert list(selection_list.selected) == []
            assert str(delete_button.label) == "Delete selected (0)"
            assert str(select_all.label) == "Select all"

            await pilot.click("#btn-select-all")
            await pump(pilot)
            assert set(selection_list.selected) == {"cs-off", "cs-on", "cs-third"}
            assert str(select_all.label) == "Clear selection"
            await pilot.click("#btn-select-all")
            await pump(pilot)
            assert list(selection_list.selected) == []
            assert service.args_for("delete_codespace") == []

    asyncio.run(scenario())


def test_delete_continues_after_one_failure_and_reports_summary(mod):
    async def scenario():
        service = FakeService(mod)
        service.delete_failures["cs-off"] = RuntimeError("conflict while deleting")
        app = make_app(mod, service)
        async with app.run_test(size=(100, 32)) as pilot:
            await pump(pilot)
            app.push_screen(mod.DeleteScreen())
            await pump(pilot)
            delete = app.screen
            selection_list = delete.query_one("#delete-list")
            await wait_until(
                pilot,
                lambda: selection_list.option_count == 2 and not selection_list.disabled,
                "delete list loaded",
            )
            await pilot.press("a")
            await pump(pilot)
            await pilot.click("#btn-delete-go")
            await pump(pilot)
            assert isinstance(app.screen, mod.ConfirmDeleteScreen)
            await pilot.click("#confirm-delete")
            await wait_until(
                pilot,
                lambda: "Deleted 1 of 2 codespace(s)." in text_of(delete.query_one("#delete-note")),
                "partial failure summary",
            )
            assert list(service.args_for("delete_codespace")) == [("cs-off",), ("cs-on",)]
            note = text_of(delete.query_one("#delete-note"))
            assert "Failed: cs-off (conflict while deleting)" in note
            assert selection_list.option_count == 1
            assert "cs-off" in [cs.name for cs in service.codespaces]

    asyncio.run(scenario())


def test_delete_empty_list(mod):
    async def scenario():
        service = FakeService(mod)
        service.codespaces = []
        app = make_app(mod, service, start_screen="create")
        async with app.run_test(size=(100, 32)) as pilot:
            await pump(pilot)
            app.push_screen(mod.DeleteScreen())
            await pump(pilot)
            delete = app.screen
            await wait_until(
                pilot,
                lambda: "No codespaces to delete." in text_of(delete.query_one("#delete-note")),
                "empty delete list",
            )
            assert delete.query_one("#delete-list").disabled
            assert delete.query_one("#btn-delete-go").disabled
            assert delete.query_one("#btn-select-all").disabled

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# TUI: Replace selected and Stop running
# ---------------------------------------------------------------------------


def test_delete_replace_button_requires_exactly_one_selection(mod):
    async def scenario():
        service = FakeService(mod)
        app = make_app(mod, service)
        async with app.run_test(size=(100, 32)) as pilot:
            await pump(pilot)
            app.push_screen(mod.DeleteScreen())
            await pump(pilot)
            delete = app.screen
            selection_list = delete.query_one("#delete-list")
            await wait_until(
                pilot,
                lambda: selection_list.option_count == 2 and not selection_list.disabled,
                "delete list loaded",
            )
            replace_button = delete.query_one("#btn-replace-go")
            assert replace_button.disabled
            await pilot.press("space")
            await pump(pilot)
            assert list(selection_list.selected) == ["cs-off"]
            assert not replace_button.disabled
            await pilot.press("down")
            await pilot.press("space")
            await pump(pilot)
            assert len(selection_list.selected) == 2
            assert replace_button.disabled
            await pilot.press("r")
            await pump(pilot)
            assert service.args_for("delete_codespace") == []
            assert service.args_for("preserve_codespace") == []

    asyncio.run(scenario())


def test_replace_flow_confirm_cancel_and_full_sequence(mod):
    async def scenario():
        service = FakeService(mod)
        runner_calls = []

        def runner(args):
            runner_calls.append(list(args))
            return 0

        app = make_app(mod, service, runner=runner)
        async with app.run_test(size=(110, 40)) as pilot:
            home = app.screen
            await wait_until(
                pilot,
                lambda: "codespace OK" in text_of(home.query_one("#home-scope")),
                "home ready",
            )
            await pilot.click("#btn-delete")
            await wait_until(
                pilot, lambda: isinstance(app.screen, mod.DeleteScreen), "delete screen"
            )
            delete = app.screen
            selection_list = delete.query_one("#delete-list")
            await wait_until(
                pilot,
                lambda: selection_list.option_count == 2 and not selection_list.disabled,
                "delete list loaded",
            )
            await pilot.press("space")
            await pump(pilot)
            await pilot.click("#btn-replace-go")
            await pump(pilot)
            confirm = app.screen
            assert isinstance(confirm, mod.ConfirmReplaceScreen)
            assert text_of(confirm.query_one("#replace-title")) == "Replace cs-off?"
            warning = text_of(confirm.query_one("#replace-warning"))
            assert "pushed to main" in warning
            assert "OpenCode chat history" in warning
            assert "sessions are imported" in warning
            assert "permanently deleted" in warning
            body = text_of(confirm.query_one("#replace-body").query_one("Static"))
            assert "cs-off" in body and "octocat/hello" in body
            assert app.focused is confirm.query_one("#replace-cancel")
            assert service.args_for("preserve_codespace") == []
            assert service.args_for("delete_codespace") == []

            await pilot.press("escape")
            await pump(pilot)
            assert app.screen is delete
            assert list(selection_list.selected) == ["cs-off"]

            await pilot.click("#btn-replace-go")
            await pump(pilot)
            confirm = app.screen
            assert isinstance(confirm, mod.ConfirmReplaceScreen)
            await pilot.click("#replace-confirm")
            await wait_until(
                pilot,
                lambda: bool(runner_calls) and isinstance(app.screen, mod.HomeScreen),
                "replace flow and opencode exit",
            )

            relevant = [
                name
                for name, _, _ in service.calls
                if name
                in (
                    "ensure_available",
                    "get_codespace_details",
                    "preserve_codespace",
                    "delete_codespace",
                    "create_codespace",
                    "wait_until_available",
                    "setup_codespace",
                    "upload_history",
                    "upload_sessions",
                    "import_sessions",
                )
            ]
            assert relevant == [
                "ensure_available",
                "get_codespace_details",
                "preserve_codespace",
                "delete_codespace",
                "create_codespace",
                "wait_until_available",
                "setup_codespace",
                "upload_history",
                "upload_sessions",
                "import_sessions",
            ]
            assert service.args_for("delete_codespace") == [("cs-off",)]
            assert service.args_for("create_codespace") == [
                ("octocat/hello", "main", "WestEurope", "basicLinux32gb", "")
            ]
            assert service.upload_calls == [("cs-test", service.preserved_text)]
            assert service.upload_sessions_calls == [("cs-test", service.sessions_json)]
            assert service.import_sessions_calls == ["cs-test"]
            assert runner_calls == [
                [
                    "gh",
                    "codespace",
                    "ssh",
                    "-c",
                    "cs-test",
                    "--",
                    "-t",
                    mod.build_launch_with_draft_remote_command(),
                ]
            ]

    asyncio.run(scenario())


def test_replace_failure_before_delete_keeps_old_codespace(mod):
    async def scenario():
        service = FakeService(mod)
        service.preserve_error = RuntimeError("push rejected by remote")
        runner_calls = []
        app = make_app(
            mod, service, runner=lambda args: runner_calls.append(list(args)) or 0
        )
        async with app.run_test(size=(110, 40)) as pilot:
            await pump(pilot)
            app.push_screen(mod.DeleteScreen())
            await pump(pilot)
            delete = app.screen
            selection_list = delete.query_one("#delete-list")
            await wait_until(
                pilot,
                lambda: selection_list.option_count == 2 and not selection_list.disabled,
                "delete list loaded",
            )
            await pilot.press("space")
            await pump(pilot)
            await pilot.click("#btn-replace-go")
            await pump(pilot)
            await pilot.click("#replace-confirm")
            await wait_until(
                pilot,
                lambda: text_of(delete.query_one("#delete-progress-title")) == "Replacement failed",
                "replace failure title",
            )
            assert "push rejected by remote" in text_of(delete.query_one("#delete-progress-status"))
            log_text = "\n".join(
                strip.text for strip in delete.query_one("#delete-log").lines
            )
            assert "ERROR: push rejected by remote" in log_text
            assert delete.query_one("#btn-delete-cancel").label == "Back to menu"
            assert service.args_for("delete_codespace") == []
            assert service.args_for("create_codespace") == []
            assert runner_calls == []
            await pilot.click("#btn-delete-cancel")
            await wait_until(
                pilot, lambda: isinstance(app.screen, mod.HomeScreen), "back home"
            )

    asyncio.run(scenario())


def test_replace_delete_failure_logs_local_backup(mod):
    async def scenario():
        service = FakeService(mod)
        service.delete_failures["cs-off"] = RuntimeError("delete denied")
        runner_calls = []
        app = make_app(
            mod, service, runner=lambda args: runner_calls.append(list(args)) or 0
        )
        async with app.run_test(size=(110, 40)) as pilot:
            await pump(pilot)
            app.push_screen(mod.DeleteScreen())
            await pump(pilot)
            delete = app.screen
            selection_list = delete.query_one("#delete-list")
            await wait_until(
                pilot,
                lambda: selection_list.option_count == 2 and not selection_list.disabled,
                "delete list loaded",
            )
            await pilot.press("space")
            await pump(pilot)
            await pilot.click("#btn-replace-go")
            await pump(pilot)
            await pilot.click("#replace-confirm")
            await wait_until(
                pilot,
                lambda: text_of(delete.query_one("#delete-progress-title")) == "Replacement failed",
                "replace failure title",
            )
            log_text = "\n".join(
                strip.text for strip in delete.query_one("#delete-log").lines
            )
            assert "/tmp/opencode/exports/cs-off-opencode-history.txt" in log_text
            assert "delete denied" in log_text
            assert service.args_for("create_codespace") == []
            assert runner_calls == []

    asyncio.run(scenario())


def test_replace_setup_failure_after_delete_reports_new_codespace(mod):
    async def scenario():
        service = FakeService(mod)
        service.setup_result = mod.CommandResult(
            ("gh", "codespace", "ssh"), 1, "", "installer exploded\n"
        )
        runner_calls = []
        app = make_app(
            mod, service, runner=lambda args: runner_calls.append(list(args)) or 0
        )
        async with app.run_test(size=(110, 40)) as pilot:
            await pump(pilot)
            app.push_screen(mod.DeleteScreen())
            await pump(pilot)
            delete = app.screen
            selection_list = delete.query_one("#delete-list")
            await wait_until(
                pilot,
                lambda: selection_list.option_count == 2 and not selection_list.disabled,
                "delete list loaded",
            )
            await pilot.press("space")
            await pump(pilot)
            await pilot.click("#btn-replace-go")
            await pump(pilot)
            await pilot.click("#replace-confirm")
            await wait_until(
                pilot,
                lambda: text_of(delete.query_one("#delete-progress-title")) == "Replacement failed",
                "replace failure title",
            )
            log_text = "\n".join(
                strip.text for strip in delete.query_one("#delete-log").lines
            )
            assert "installer exploded" in log_text
            assert "Replacement codespace: cs-test" in log_text
            assert service.args_for("delete_codespace") == [("cs-off",)]
            assert service.upload_calls == []
            assert runner_calls == []

    asyncio.run(scenario())


def test_replace_session_import_failure_logs_backup_and_new_codespace(mod):
    async def scenario():
        service = FakeService(mod)
        service.import_sessions_result = mod.CommandResult(
            ("gh", "codespace", "ssh"), 1, "", "session import rejected\n"
        )
        runner_calls = []
        app = make_app(
            mod, service, runner=lambda args: runner_calls.append(list(args)) or 0
        )
        async with app.run_test(size=(110, 40)) as pilot:
            await pump(pilot)
            app.push_screen(mod.DeleteScreen())
            await pump(pilot)
            delete = app.screen
            selection_list = delete.query_one("#delete-list")
            await wait_until(
                pilot,
                lambda: selection_list.option_count == 2 and not selection_list.disabled,
                "delete list loaded",
            )
            await pilot.press("space")
            await pump(pilot)
            await pilot.click("#btn-replace-go")
            await pump(pilot)
            await pilot.click("#replace-confirm")
            await wait_until(
                pilot,
                lambda: text_of(delete.query_one("#delete-progress-title")) == "Replacement failed",
                "replace failure title",
            )
            log_text = "\n".join(
                strip.text for strip in delete.query_one("#delete-log").lines
            )
            assert "session import rejected" in log_text
            assert "/tmp/opencode/exports/cs-off-opencode-history.txt" in log_text
            assert "/tmp/opencode/exports/cs-off-opencode-sessions.json" in log_text
            assert "Replacement codespace: cs-test" in log_text
            assert service.args_for("delete_codespace") == [("cs-off",)]
            assert service.upload_calls == [("cs-test", service.preserved_text)]
            assert service.upload_sessions_calls == [("cs-test", service.sessions_json)]
            assert service.import_sessions_calls == ["cs-test"]
            assert runner_calls == []

    asyncio.run(scenario())


def test_home_stop_running_screen_stops_selected_with_confirmation(mod):
    async def scenario():
        service = FakeService(mod)
        app = make_app(mod, service)
        async with app.run_test(size=(100, 32)) as pilot:
            home = app.screen
            await wait_until(
                pilot,
                lambda: "codespace OK" in text_of(home.query_one("#home-scope")),
                "home ready",
            )
            await pilot.click("#btn-stop")
            await wait_until(
                pilot, lambda: isinstance(app.screen, mod.StopScreen), "stop screen"
            )
            stop_screen = app.screen
            selection_list = stop_screen.query_one("#stop-list")
            await wait_until(
                pilot,
                lambda: selection_list.option_count == 1 and not selection_list.disabled,
                "running codespaces loaded",
            )
            note = text_of(stop_screen.query_one("#stop-note"))
            assert "1 running codespace(s) of 2 total" in note
            stop_button = stop_screen.query_one("#btn-stop-go")
            assert stop_button.disabled
            assert str(stop_button.label) == "Stop selected (0)"
            assert app.focused is selection_list
            await pilot.press("space")
            await pump(pilot)
            assert list(selection_list.selected) == ["cs-on"]
            assert not stop_button.disabled
            assert str(stop_button.label) == "Stop selected (1)"

            await pilot.click("#btn-stop-go")
            await pump(pilot)
            confirm = app.screen
            assert isinstance(confirm, mod.ConfirmStopScreen)
            assert text_of(confirm.query_one("#stop-title")) == "Stop 1 codespace(s)?"
            assert "preserved" in text_of(confirm.query_one("#stop-warning"))
            body = text_of(confirm.query_one("#stop-body").query_one("Static"))
            assert "cs-on" in body and "cs-off" not in body
            assert app.focused is confirm.query_one("#stop-confirm-cancel")
            await pilot.press("escape")
            await pump(pilot)
            assert app.screen is stop_screen
            assert service.args_for("stop_codespace") == []

            await pilot.click("#btn-stop-go")
            await pump(pilot)
            confirm = app.screen
            assert isinstance(confirm, mod.ConfirmStopScreen)
            await pilot.click("#stop-confirm-ok")
            await wait_until(
                pilot,
                lambda: "Stopped 1 of 1 codespace(s)." in text_of(stop_screen.query_one("#stop-note"))
                and selection_list.option_count == 0,
                "stop complete and refreshed",
            )
            assert "No running codespaces to stop." in text_of(stop_screen.query_one("#stop-note"))
            assert service.args_for("stop_codespace") == [("cs-on",)]
            assert selection_list.disabled
            assert stop_screen.query_one("#btn-stop-go").disabled
            await pilot.click("#btn-stop-back")
            await wait_until(
                pilot, lambda: isinstance(app.screen, mod.HomeScreen), "back home from stop"
            )

    asyncio.run(scenario())


def test_stop_partial_failure_reports_and_refreshes(mod):
    async def scenario():
        service = FakeService(mod)
        service.codespaces = [
            mod.Codespace("cs-a", "octocat/hello", "Available", "basicLinux32gb"),
            mod.Codespace("cs-b", "octocat/hello", "Available", "standardLinux32gb"),
            mod.Codespace("cs-c", "octocat/hello", "Shutdown", "basicLinux32gb"),
        ]
        service.stop_failures["cs-a"] = RuntimeError("stop failed")
        app = make_app(mod, service)
        async with app.run_test(size=(100, 32)) as pilot:
            await pump(pilot)
            app.push_screen(mod.StopScreen())
            await pump(pilot)
            stop_screen = app.screen
            selection_list = stop_screen.query_one("#stop-list")
            await wait_until(
                pilot,
                lambda: selection_list.option_count == 2 and not selection_list.disabled,
                "running codespaces loaded",
            )
            await pilot.press("a")
            await pump(pilot)
            assert set(selection_list.selected) == {"cs-a", "cs-b"}
            await pilot.click("#btn-stop-go")
            await pump(pilot)
            confirm = app.screen
            assert isinstance(confirm, mod.ConfirmStopScreen)
            await pilot.click("#stop-confirm-ok")
            await wait_until(
                pilot,
                lambda: "Stopped 1 of 2 codespace(s)." in text_of(stop_screen.query_one("#stop-note")),
                "partial stop summary",
            )
            note = text_of(stop_screen.query_one("#stop-note"))
            assert "Failed: cs-a (stop failed)" in note
            assert service.args_for("stop_codespace") == [("cs-a",), ("cs-b",)]
            assert selection_list.option_count == 1
            assert [cs.name for cs in service.codespaces if mod.is_running(cs)] == ["cs-a"]

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# GitHubService
# ---------------------------------------------------------------------------


def test_helpers(mod):
    assert mod.valid_repo("octocat/hello-world")
    assert mod.valid_repo("octo_cat/repo.js")
    assert not mod.valid_repo("octocat")
    assert not mod.valid_repo("octocat/hello/world")
    assert not mod.valid_repo("octocat/hello world")
    assert not mod.valid_repo("")
    assert mod.strip_ansi("\x1b[31merror\x1b[0m") == "error"
    assert mod.is_scope_error('needs the "codespace" scope')
    assert mod.is_scope_error("run: gh auth refresh -h github.com -s codespace")
    assert not mod.is_scope_error("network error")
    assert mod.summarize_error("line one\nError: boom\n\n") == "Error: boom"
    assert mod.format_gb(8 * 1024**3) == 8.0
    assert mod.format_gb("bad") is None
    assert mod.format_gb(0) is None
    machine = mod.machine_from_api(
        {
            "name": "standardLinux32gb",
            "display_name": "Standard",
            "cpus": 4,
            "memory_in_bytes": 16 * 1024**3,
            "storage_in_bytes": 32 * 1024**3,
        }
    )
    assert machine is not None
    assert machine.label == "4 cores, 16 GB RAM, 32 GB storage  ·  standardLinux32gb"
    assert mod.machine_from_api({"cpus": 2}) is None
    labels = [m.label for m in mod.fallback_machines()]
    assert any("2 cores" in label for label in labels)
    assert any("4 cores" in label for label in labels)
    # Recent timestamps and old timestamps both render without raising.
    assert mod.format_last_used("")
    assert mod.format_last_used("not-a-date")
    assert mod.format_last_used("2026-12-26T10:00:00Z")


def test_service_create_codespace_arguments_and_parsing(mod):
    async def scenario():
        service = mod.GitHubService()
        calls = []

        async def fake_run(*args, timeout=60.0, on_output=None):
            calls.append((args, timeout, on_output))
            return mod.CommandResult(args, 0, "cs-created\n", "")

        service._run = fake_run
        name = await service.create_codespace(
            "octocat/hello", "main", "WestEurope", "basicLinux32gb", "my box"
        )
        assert name == "cs-created"
        args, timeout, _ = calls[0]
        assert args == (
            "codespace",
            "create",
            "--repo",
            "octocat/hello",
            "--location",
            "WestEurope",
            "--machine",
            "basicLinux32gb",
            "--default-permissions",
            "--branch",
            "main",
            "--display-name",
            "my box",
        )
        assert timeout == 600

        calls.clear()
        name = await service.create_codespace(
            "octocat/hello", "  ", "EastUs", "standardLinux32gb", ""
        )
        assert name == "cs-created"
        args = calls[0][0]
        assert "--branch" not in args
        assert "--display-name" not in args
        assert args[:4] == ("codespace", "create", "--repo", "octocat/hello")

    asyncio.run(scenario())


def test_service_create_codespace_errors(mod):
    def make_service(response):
        service = mod.GitHubService()

        async def fake_run(*args, timeout=60.0, on_output=None):
            return mod.CommandResult(args, response[0], response[1], response[2])

        service._run = fake_run
        return service

    async def scenario():
        service = make_service((1, "", SCOPE_STDERR))
        with pytest.raises(mod.GHCommandError) as excinfo:
            await service.create_codespace("octocat/hello", "", "EastUs", "basicLinux32gb", "")
        assert str(excinfo.value) == mod.SCOPE_HELP

        service = make_service((0, "", ""))
        with pytest.raises(mod.GHCommandError) as excinfo:
            await service.create_codespace("octocat/hello", "", "EastUs", "basicLinux32gb", "")
        assert "did not print a codespace name" in str(excinfo.value)

        service = make_service((0, "line one\nline two\n", ""))
        with pytest.raises(mod.GHCommandError):
            await service.create_codespace("octocat/hello", "", "EastUs", "basicLinux32gb", "")

    asyncio.run(scenario())


def test_service_list_codespaces_repos_and_machines(mod):
    async def scenario():
        service = mod.GitHubService()
        codespaces_json = [
            {
                "name": "cs-shut-old",
                "displayName": "",
                "repository": "octocat/hello",
                "state": "Shutdown",
                "machineName": "basicLinux32gb",
                "lastUsedAt": "2026-12-20T12:00:00Z",
                "createdAt": "2026-12-19T12:00:00Z",
            },
            {
                "name": "cs-avail-old",
                "displayName": "Old box",
                "repository": "octocat/hello",
                "state": "Available",
                "machineName": "standardLinux32gb",
                "lastUsedAt": "2026-12-24T12:00:00Z",
                "createdAt": "2026-12-23T12:00:00Z",
            },
            {
                "name": "cs-shut-recent",
                "displayName": "",
                "repository": "octocat/private",
                "state": "Shutdown",
                "machineName": "basicLinux32gb",
                "lastUsedAt": "2026-12-26T12:00:00Z",
                "createdAt": "2026-12-25T12:00:00Z",
            },
            {
                "name": "cs-avail-new",
                "displayName": "",
                "repository": "octocat/hello",
                "state": "Available",
                "machineName": "standardLinux32gb",
                "lastUsedAt": "2026-12-25T12:00:00Z",
                "createdAt": "2026-12-24T12:00:00Z",
            },
        ]
        repos_json = [
            {"nameWithOwner": "octocat/zeta", "defaultBranchRef": {"name": "main"}},
            {"nameWithOwner": "octocat/Alpha", "defaultBranchRef": "trunk"},
            {"nameWithOwner": "octocat/beta", "isPrivate": True, "defaultBranchRef": None},
            {"nameWithOwner": "", "defaultBranchRef": None},
        ]
        machines_json = {
            "machines": [
                {
                    "name": "standardLinux32gb",
                    "display_name": "Standard",
                    "operating_system": "linux",
                    "storage_in_bytes": 32 * 1024**3,
                    "memory_in_bytes": 16 * 1024**3,
                    "cpus": 4,
                    "prebuild_availability": "ready",
                },
                {
                    "name": "basicLinux32gb",
                    "display_name": "Basic",
                    "operating_system": "linux",
                    "storage_in_bytes": 32 * 1024**3,
                    "memory_in_bytes": 8 * 1024**3,
                    "cpus": 2,
                    "prebuild_availability": None,
                },
            ],
            "total_count": 2,
        }
        calls = []

        async def fake_run(*args, timeout=60.0, on_output=None):
            calls.append(args)
            if args[:2] == ("codespace", "list"):
                return mod.CommandResult(args, 0, json.dumps(codespaces_json), "")
            if args[:2] == ("repo", "list"):
                return mod.CommandResult(args, 0, json.dumps(repos_json), "")
            if args[0] == "api" and args[1].startswith("repos/octocat/hello/codespaces/machines"):
                return mod.CommandResult(args, 0, json.dumps(machines_json), "")
            raise AssertionError(f"Unexpected gh args: {args}")

        service._run = fake_run

        codespaces = await service.list_codespaces()
        assert [cs.name for cs in codespaces] == [
            "cs-avail-new",
            "cs-avail-old",
            "cs-shut-recent",
            "cs-shut-old",
        ]
        assert codespaces[1].display_name == "Old box"
        assert codespaces[1].repository == "octocat/hello"
        assert codespaces[1].machine_short == "4 cores"
        list_args = calls[0]
        assert list_args[:4] == ("codespace", "list", "--limit", "100")
        assert "--json" in list_args

        repos = await service.list_repos()
        assert [repo.name for repo in repos] == [
            "octocat/Alpha",
            "octocat/beta",
            "octocat/zeta",
        ]
        assert repos[0].default_branch == "trunk"
        assert repos[1].is_private is True
        assert repos[1].default_branch == ""
        assert repos[2].default_branch == "main"
        repo_args = calls[1]
        assert repo_args[:4] == ("repo", "list", "--limit", "100")

        machines = await service.get_machines("octocat/hello", "WestEurope")
        assert [m.name for m in machines] == ["basicLinux32gb", "standardLinux32gb"]
        assert machines[0].cpus == 2
        assert machines[0].memory_gb == 8.0
        assert machines[0].storage_gb == 32.0
        assert machines[1].label == "4 cores, 16 GB RAM, 32 GB storage  ·  standardLinux32gb"
        assert calls[2] == (
            "api",
            "repos/octocat/hello/codespaces/machines?location=WestEurope",
        )
        with pytest.raises(ValueError):
            await service.get_machines("bad repo", "WestEurope")
        assert len(calls) == 3

    asyncio.run(scenario())


def test_service_list_errors_raise_command_error(mod):
    async def scenario():
        service = mod.GitHubService()

        async def fake_run(*args, timeout=60.0, on_output=None):
            return mod.CommandResult(args, 1, "", SCOPE_STDERR)

        service._run = fake_run
        for coroutine in (
            service.list_codespaces(),
            service.list_repos(),
            service.get_machines("octocat/hello", "EastUs"),
            service.get_codespace_state("cs-one"),
            service.delete_codespace("cs-one"),
        ):
            with pytest.raises(mod.GHCommandError) as excinfo:
                await coroutine
            assert str(excinfo.value) == mod.SCOPE_HELP

    asyncio.run(scenario())


def test_service_check_auth(mod):
    async def scenario():
        service = mod.GitHubService()
        payload = {
            "hosts": {
                "github.com": [
                    {"state": "failed", "active": False, "login": "old"},
                    {
                        "state": "success",
                        "active": True,
                        "host": "github.com",
                        "login": "octocat",
                        "scopes": "repo, codespace",
                    },
                ]
            }
        }
        calls = []

        async def fake_run(*args, timeout=60.0, on_output=None):
            calls.append(args)
            return mod.CommandResult(args, 0, json.dumps(payload), "")

        service._run = fake_run
        auth = await service.check_auth()
        assert calls == [("auth", "status", "--json", "hosts")]
        assert auth.logged_in is True
        assert auth.user == "octocat"
        assert auth.host == "github.com"
        assert auth.scopes == "repo, codespace"

        # Falls back to a non-active success entry when none is marked active.
        payload["hosts"]["github.com"][1]["active"] = False
        auth = await service.check_auth()
        assert auth.logged_in is True
        assert auth.user == "octocat"

        async def failing_run(*args, timeout=60.0, on_output=None):
            return mod.CommandResult(args, 1, "", SCOPE_STDERR)

        service._run = failing_run
        auth = await service.check_auth()
        assert auth.logged_in is False
        assert auth.error == mod.SCOPE_HELP

        async def missing_run(*args, timeout=60.0, on_output=None):
            return mod.CommandResult(args, 127, "", "gh CLI not found on PATH")

        service._run = missing_run
        auth = await service.check_auth()
        assert auth.logged_in is False
        assert "gh CLI not found" in auth.error

        legacy = mod.GitHubService()

        async def legacy_run(*args, timeout=60.0, on_output=None):
            return mod.CommandResult(
                args, 0, "Logged in to github.com account octocat (keyring)\n", ""
            )

        legacy._run = legacy_run
        auth = await legacy.check_auth()
        assert auth.logged_in is True
        assert auth.user == "octocat"

    asyncio.run(scenario())


def test_service_wait_until_available(mod):
    async def scenario():
        clock = [0.0]
        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            clock[0] += seconds

        service = mod.GitHubService(sleep=fake_sleep, clock=lambda: clock[0])
        states = iter(["Starting", "Available"])
        progress = []

        async def get_state(name):
            assert name == "cs-one"
            return next(states)

        service.get_codespace_state = get_state
        state = await service.wait_until_available(
            "cs-one", timeout=10, interval=3, on_progress=progress.append
        )
        assert state == "Available"
        assert progress == ["Starting", "Available"]
        assert sleeps == [3.0]

        async def failed_state(name):
            return "Failed"

        service.get_codespace_state = failed_state
        with pytest.raises(mod.SetupError, match="terminal state: Failed"):
            await service.wait_until_available("cs-one", timeout=10, interval=3)

        clock[0] = 0.0
        sleeps.clear()

        async def always_starting(name):
            return "Starting"

        service.get_codespace_state = always_starting
        with pytest.raises(mod.SetupError, match="Timed out after 10s"):
            await service.wait_until_available("cs-one", timeout=10, interval=3)
        assert sleeps == [3.0, 3.0, 3.0, 1.0]
        assert clock[0] == 10.0

    asyncio.run(scenario())


def test_service_ensure_available(mod):
    async def scenario():
        def make_service(states, clock, sleeps):
            async def fake_sleep(seconds):
                sleeps.append(seconds)
                clock[0] += seconds

            service = mod.GitHubService(sleep=fake_sleep, clock=lambda: clock[0])
            state_iter = iter(states)
            starts = []

            async def get_state(name):
                return next(state_iter)

            async def start(name):
                starts.append(name)

            service.get_codespace_state = get_state
            service.start_codespace = start
            return service, starts

        # Already available: no start call.
        clock, sleeps = [0.0], []
        service, starts = make_service(["Available"], clock, sleeps)
        events, progress = [], []
        state = await service.ensure_available(
            "cs-one", timeout=10, interval=3, on_progress=progress.append, on_event=events.append
        )
        assert state == "Available"
        assert starts == []
        assert events == ["Current state: Available"]
        assert progress == ["Available"]
        assert sleeps == []

        # Shutdown: start once, then wait for Available.
        clock, sleeps = [0.0], []
        service, starts = make_service(["Shutdown", "Starting", "Available"], clock, sleeps)
        events, progress = [], []
        state = await service.ensure_available(
            "cs-one", timeout=10, interval=3, on_progress=progress.append, on_event=events.append
        )
        assert state == "Available"
        assert starts == ["cs-one"]
        assert events == ["Current state: Shutdown", "Starting stopped codespace..."]
        assert progress == ["Starting", "Available"]
        assert sleeps == [3.0]

        # ShuttingDown: wait for Shutdown, then start.
        clock, sleeps = [0.0], []
        service, starts = make_service(
            ["ShuttingDown", "Shutdown", "Available"], clock, sleeps
        )
        events, progress = [], []
        state = await service.ensure_available(
            "cs-one", timeout=10, interval=3, on_progress=progress.append, on_event=events.append
        )
        assert state == "Available"
        assert starts == ["cs-one"]
        assert events == [
            "Current state: ShuttingDown",
            "Waiting for the codespace to finish shutting down...",
            "Current state: Shutdown",
            "Starting stopped codespace...",
        ]
        assert progress == ["Available"]
        assert sleeps == [3.0]

        # Terminal state fails immediately without attempting a start.
        clock, sleeps = [0.0], []
        service, starts = make_service(["Failed"], clock, sleeps)
        with pytest.raises(mod.SetupError, match="terminal state: Failed"):
            await service.ensure_available("cs-one", timeout=10, interval=3)
        assert starts == []

        # ShuttingDown timeout.
        clock, sleeps = [0.0], []
        service, starts = make_service(
            ["ShuttingDown"] + ["ShuttingDown"] * 20, clock, sleeps
        )
        with pytest.raises(mod.SetupError, match="Timed out after 10s waiting for cs-one to shut down"):
            await service.ensure_available("cs-one", timeout=10, interval=3)
        assert starts == []
        assert sleeps == [3.0, 3.0, 3.0, 1.0]

    asyncio.run(scenario())


def test_service_start_codespace_conflict_and_error(mod):
    async def scenario():
        service = mod.GitHubService()
        calls = []

        async def conflict_run(*args, timeout=60.0, on_output=None):
            calls.append((args, timeout))
            return mod.CommandResult(args, 1, "", "gh: Conflict (HTTP 409)\n")

        service._run = conflict_run
        await service.start_codespace("cs-one")
        assert calls == [(("api", "-X", "POST", "user/codespaces/cs-one/start"), 60)]

        async def error_run(*args, timeout=60.0, on_output=None):
            return mod.CommandResult(args, 1, "", "gh: server error (HTTP 500)\n")

        service._run = error_run
        with pytest.raises(mod.GHCommandError, match="server error"):
            await service.start_codespace("cs-one")

    asyncio.run(scenario())


def test_service_setup_and_delete_commands(mod):
    async def scenario():
        service = mod.GitHubService()
        calls = []
        streamed = []

        async def fake_run(*args, timeout=60.0, on_output=None):
            calls.append((args, timeout, on_output))
            if on_output is not None:
                on_output("remote output line")
            if args[:2] == ("codespace", "delete"):
                return mod.CommandResult(args, 1, "", "delete denied\n")
            return mod.CommandResult(args, 0, "", "")

        service._run = fake_run
        result = await service.setup_codespace("cs-one", on_output=streamed.append, timeout=42)
        assert result.returncode == 0
        assert streamed == ["remote output line"]
        args, timeout, on_output = calls[0]
        assert timeout == 42
        assert callable(on_output)
        assert args[:5] == ("codespace", "ssh", "-c", "cs-one", "--")
        assert len(args) == 6
        command = args[5]
        prefix = "printf %s "
        suffix = " | base64 -d | bash -s"
        assert command.startswith(prefix) and command.endswith(suffix)
        payload = command[len(prefix) : -len(suffix)]
        assert " " not in payload
        decoded = base64.b64decode(payload).decode("utf-8")
        assert decoded == mod.build_remote_setup_script()
        assert mod.MODEL in decoded

        with pytest.raises(mod.GHCommandError, match="delete denied"):
            await service.delete_codespace("cs-one")
        assert calls[1][0] == ("codespace", "delete", "-c", "cs-one", "--force")

    asyncio.run(scenario())


def test_service_stop_codespace_command_and_error(mod):
    async def scenario():
        service = mod.GitHubService()
        calls = []

        async def ok_run(*args, timeout=60.0, on_output=None):
            calls.append((args, timeout))
            return mod.CommandResult(args, 0, "", "")

        service._run = ok_run
        await service.stop_codespace("cs-one")
        assert calls == [(("codespace", "stop", "-c", "cs-one"), 120)]

        async def fail_run(*args, timeout=60.0, on_output=None):
            return mod.CommandResult(args, 1, "", "no such codespace\n")

        service._run = fail_run
        with pytest.raises(mod.GHCommandError, match="no such codespace"):
            await service.stop_codespace("cs-one")

    asyncio.run(scenario())


def test_service_get_codespace_details(mod):
    async def scenario():
        service = mod.GitHubService()
        calls = []

        async def fake_run(*args, timeout=60.0, on_output=None):
            calls.append((args, timeout))
            payload = {
                "name": "cs-one",
                "displayName": "Box",
                "repository": "octocat/hello",
                "location": "EastUs",
                "machineName": "standardLinux32gb",
                "gitStatus": {"ref": "refs/heads/main"},
                "state": "Available",
            }
            return mod.CommandResult(args, 0, json.dumps(payload), "")

        service._run = fake_run
        details = await service.get_codespace_details("cs-one")
        assert details == mod.CodespaceDetails(
            "cs-one",
            "octocat/hello",
            "EastUs",
            "standardLinux32gb",
            "main",
            "Box",
            "Available",
        )
        args, timeout = calls[0]
        assert args == (
            "codespace",
            "view",
            "-c",
            "cs-one",
            "--json",
            "name,displayName,repository,location,machineName,gitStatus,state",
        )
        assert timeout == 30

        async def dict_run(*args, timeout=60.0, on_output=None):
            payload = {
                "repository": {"nameWithOwner": "octocat/other"},
                "gitStatus": {"ref": "refs/remotes/origin/dev"},
            }
            return mod.CommandResult(args, 0, json.dumps(payload), "")

        service._run = dict_run
        details = await service.get_codespace_details("cs-two")
        assert details.name == "cs-two"
        assert details.repository == "octocat/other"
        assert details.branch == "dev"

        async def bad_run(*args, timeout=60.0, on_output=None):
            return mod.CommandResult(args, 0, "[]", "")

        service._run = bad_run
        with pytest.raises(mod.GHCommandError, match="Unexpected codespace details"):
            await service.get_codespace_details("cs-one")

    asyncio.run(scenario())


def test_extract_history_payload(mod):
    payload = "OpenCode history\nline two\n"
    encoded = base64.b64encode(payload.encode()).decode()
    stdout = (
        "logs before\n"
        f"{mod.HISTORY_BEGIN_MARKER}\n{encoded}\n{mod.HISTORY_END_MARKER}\n"
        "logs after\n"
    )
    assert mod.extract_history_payload(stdout) == payload
    for bad in (
        "no markers here",
        f"{mod.HISTORY_BEGIN_MARKER}\n{encoded}\n",
        f"{mod.HISTORY_BEGIN_MARKER}\n!!!not-base64!!!\n{mod.HISTORY_END_MARKER}\n",
    ):
        with pytest.raises(ValueError):
            mod.extract_history_payload(bad)


def test_extract_sessions_payload(mod):
    payload = json.dumps({"version": 1, "sessions": [{"info": {"id": "ses_old"}}]})
    encoded = base64.b64encode(payload.encode()).decode()
    stdout = (
        "logs before\n"
        f"{mod.SESSIONS_BEGIN_MARKER}\n{encoded}\n{mod.SESSIONS_END_MARKER}\n"
        "logs after\n"
    )
    assert mod.extract_sessions_payload(stdout) == payload
    for bad in (
        "no markers here",
        f"{mod.SESSIONS_BEGIN_MARKER}\n{encoded}\n",
        f"{mod.SESSIONS_BEGIN_MARKER}\n!!!bad!!!\n{mod.SESSIONS_END_MARKER}\n",
        f"{mod.SESSIONS_BEGIN_MARKER}\n"
        f"{base64.b64encode(b'not json').decode()}\n{mod.SESSIONS_END_MARKER}\n",
        f"{mod.SESSIONS_BEGIN_MARKER}\n"
        f"{base64.b64encode(b'{\"version\": 1}').decode()}\n"
        f"{mod.SESSIONS_END_MARKER}\n",
    ):
        with pytest.raises(ValueError):
            mod.extract_sessions_payload(bad)


def test_service_preserve_codespace_saves_history_and_handles_errors(mod):
    async def scenario():
        with tempfile.TemporaryDirectory(dir=TMP_ROOT) as td:
            service = mod.GitHubService(state_dir=td)
            calls = []
            streamed = []
            payload = "OpenCode chat history export\n[user]\nhello\n"
            encoded = base64.b64encode(payload.encode()).decode()
            sessions_payload = json.dumps(
                {
                    "version": 1,
                    "sessions": [
                        {
                            "info": {
                                "id": "ses_old",
                                "title": "Old session",
                                "projectID": "project-1",
                                "cost": 0,
                                "tokens": {},
                                "time": {"created": 1, "updated": 2},
                                "location": {"directory": "/workspaces/demo"},
                            },
                            "messages": [],
                        }
                    ],
                }
            )
            sessions_encoded = base64.b64encode(sessions_payload.encode()).decode()
            stdout = (
                f"some log\n{mod.HISTORY_BEGIN_MARKER}\n{encoded}\n"
                f"{mod.HISTORY_END_MARKER}\n{mod.SESSIONS_BEGIN_MARKER}\n"
                f"{sessions_encoded}\n{mod.SESSIONS_END_MARKER}\n"
            )

            async def fake_run(*args, timeout=60.0, on_output=None):
                calls.append((args, timeout, on_output))
                if on_output is not None:
                    on_output("==> Pushing main to origin...")
                    on_output(mod.HISTORY_BEGIN_MARKER)
                    on_output(encoded)
                    on_output(mod.HISTORY_END_MARKER)
                    on_output(mod.SESSIONS_BEGIN_MARKER)
                    on_output(sessions_encoded)
                    on_output(mod.SESSIONS_END_MARKER)
                    on_output("==> Exported OpenCode chat history")
                return mod.CommandResult(args, 0, stdout, "")

            service._run = fake_run
            result = await service.preserve_codespace(
                "cs-old", on_output=streamed.append, timeout=42
            )
            assert result.source_codespace == "cs-old"
            assert result.text == payload
            assert result.sessions_json == sessions_payload
            assert result.session_count == 1
            local_path = Path(result.local_path)
            assert local_path.parent == Path(td) / "exports"
            assert "cs-old" in local_path.name
            assert local_path.read_text(encoding="utf-8") == payload
            sessions_path = Path(result.sessions_path)
            assert sessions_path.parent == Path(td) / "exports"
            assert "cs-old" in sessions_path.name
            assert sessions_path.read_text(encoding="utf-8") == sessions_payload + "\n"
            assert streamed == [
                "==> Pushing main to origin...",
                "==> Exported OpenCode chat history",
            ]
            args, timeout, on_output = calls[0]
            assert timeout == 42
            assert args[:5] == ("codespace", "ssh", "-c", "cs-old", "--")
            command = args[5]
            prefix = "printf %s "
            suffix = " | base64 -d | bash -s"
            assert command.startswith(prefix) and command.endswith(suffix)
            decoded = base64.b64decode(command[len(prefix) : -len(suffix)]).decode("utf-8")
            assert decoded == mod.build_remote_preserve_script()

            async def no_markers_run(*args, timeout=60.0, on_output=None):
                return mod.CommandResult(args, 0, "only logs, no payload\n", "")

            service._run = no_markers_run
            with pytest.raises(mod.GHCommandError, match="did not return exported"):
                await service.preserve_codespace("cs-old")

            async def fail_run(*args, timeout=60.0, on_output=None):
                return mod.CommandResult(args, 1, "", "error: push rejected\n")

            service._run = fail_run
            with pytest.raises(mod.GHCommandError, match="push rejected"):
                await service.preserve_codespace("cs-old")

    asyncio.run(scenario())


def test_service_upload_history_streams_stdin_and_validates(mod):
    async def scenario():
        service = mod.GitHubService()
        calls = []

        async def fake_run(*args, timeout=60.0, on_output=None, input_data=None):
            calls.append((args, timeout, input_data))
            return mod.CommandResult(args, 0, "", "")

        service._run = fake_run
        history = "line one\nline two\n"
        await service.upload_history("cs-new", history)
        args, timeout, input_data = calls[0]
        assert args[:5] == ("codespace", "ssh", "-c", "cs-new", "--")
        assert args[5] == (
            'cat > "$HOME/opencode-chat-history.txt" && '
            'chmod 600 "$HOME/opencode-chat-history.txt"'
        )
        assert timeout == 180.0
        assert input_data == history.encode("utf-8")

        for bad_name in ("", "../bad", ".hidden", "a/b"):
            with pytest.raises(ValueError):
                await service.upload_history("cs-new", history, remote_filename=bad_name)

        async def fail_run(*args, timeout=60.0, on_output=None, input_data=None):
            return mod.CommandResult(args, 1, "", "write failed\n")

        service._run = fail_run
        with pytest.raises(mod.GHCommandError, match="write failed"):
            await service.upload_history("cs-new", history)

    asyncio.run(scenario())


def test_service_upload_sessions_and_import_sessions(mod):
    async def scenario():
        service = mod.GitHubService()
        calls = []

        async def fake_run(*args, timeout=60.0, on_output=None, input_data=None):
            calls.append((args, timeout, on_output, input_data))
            if args[3] == "cs-new" and args[5].startswith("cat >"):
                return mod.CommandResult(args, 0, "", "")
            if on_output is not None:
                on_output("==> Migrated 1 OpenCode session(s).")
            return mod.CommandResult(args, 0, "imported\n", "")

        service._run = fake_run
        sessions_json = json.dumps({"version": 1, "sessions": [{"info": {"id": "ses_old"}}]})
        await service.upload_sessions("cs-new", sessions_json)
        args, timeout, _on_output, input_data = calls[0]
        assert args[:5] == ("codespace", "ssh", "-c", "cs-new", "--")
        assert args[5] == (
            'cat > "$HOME/opencode-sessions.json" && '
            'chmod 600 "$HOME/opencode-sessions.json"'
        )
        assert timeout == 180.0
        assert input_data == sessions_json.encode("utf-8")
        for bad_name in ("", "../bad", ".hidden", "a/b"):
            with pytest.raises(ValueError):
                await service.upload_sessions("cs-new", sessions_json, remote_filename=bad_name)

        streamed = []
        result = await service.import_sessions(
            "cs-new", on_output=streamed.append, timeout=77
        )
        assert result.ok
        args, timeout, _on_output, input_data = calls[-1]
        assert args[:5] == ("codespace", "ssh", "-c", "cs-new", "--")
        assert timeout == 77
        assert input_data is None
        assert streamed == ["==> Migrated 1 OpenCode session(s)."]
        command = args[5]
        prefix = "printf %s "
        suffix = " | base64 -d | bash -s"
        assert command.startswith(prefix) and command.endswith(suffix)
        decoded = base64.b64decode(command[len(prefix) : -len(suffix)]).decode("utf-8")
        assert decoded == mod.build_remote_import_sessions_script()

        async def fail_run(*args, timeout=60.0, on_output=None, input_data=None):
            return mod.CommandResult(args, 1, "", "write failed\n")

        service._run = fail_run
        with pytest.raises(mod.GHCommandError, match="write failed"):
            await service.upload_sessions("cs-new", sessions_json)

    asyncio.run(scenario())


def test_service_run_real_subprocess_accepts_stdin(mod):
    async def scenario():
        with tempfile.TemporaryDirectory(dir=TMP_ROOT) as td:
            fake_gh = Path(td) / "fake-gh"
            fake_gh.write_text(
                "#!/usr/bin/env bash\n"
                "set -u\n"
                "if [ \"${1:-}\" = \"cat\" ]; then\n"
                "  cat\n"
                "  exit \"${2:-0}\"\n"
                "fi\n"
                "exit 2\n"
            )
            fake_gh.chmod(0o755)
            service = mod.GitHubService(gh=str(fake_gh))
            result = await service._run("cat", "0", input_data=b"stdin-payload\n")
            assert result.ok
            assert result.stdout == "stdin-payload\n"
            failed = await service._run("cat", "3", input_data=b"ignored\n")
            assert failed.returncode == 3

    asyncio.run(scenario())


def test_service_run_real_subprocess(mod):
    async def scenario():
        with tempfile.TemporaryDirectory(dir=TMP_ROOT) as td:
            fake_gh = Path(td) / "fake-gh"
            fake_gh.write_text(
                "#!/usr/bin/env bash\n"
                "set -u\n"
                "case \"${1:-}\" in\n"
                "  out)\n"
                "    printf 'stdout-line\\n'\n"
                "    printf '\\033[31mstderr-line\\033[0m\\n' >&2\n"
                "    exit \"${2:-0}\"\n"
                "    ;;\n"
                "  sleep)\n"
                "    exec sleep 5\n"
                "    ;;\n"
                "esac\n"
            )
            fake_gh.chmod(0o755)
            service = mod.GitHubService(gh=str(fake_gh))
            lines = []
            result = await service._run("out", "0", on_output=lines.append, timeout=5)
            assert result.ok
            assert result.returncode == 0
            assert result.stdout == "stdout-line\n"
            assert "stderr-line" in mod.strip_ansi(result.stderr)
            assert set(lines) == {"stdout-line", "stderr-line"}

            result = await service._run("out", "3", timeout=5)
            assert result.returncode == 3

            result = await service._run("sleep", "0", timeout=0.2)
            assert result.returncode == 124
            assert "timed out after 0.2s" in result.stderr

            result = await service._run("sleep", "0", on_output=lines.append, timeout=0.2)
            assert result.returncode == 124
            assert "timed out after 0.2s" in result.stderr

            missing = mod.GitHubService(gh="/nonexistent/gh-binary")
            result = await missing._run("anything")
            assert result.returncode == 127
            assert "gh CLI not found" in result.stderr

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Remote setup script (run locally under bash with temp HOME)
# ---------------------------------------------------------------------------

BASH_RC = "# baseline bashrc\ncase $- in\n  *i*) ;;\n  *) return;;\nesac\n"

FAKE_CURL_TEMPLATE = r'''#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$*" > "$HOME/installer_args.txt"
printf '%s\n' "$PATH" > "$HOME/installer_path.txt"
cat <<'INSTALL'
#!/usr/bin/env bash
set -euo pipefail
mkdir -p "$HOME/.opencode/bin"
cat > "$HOME/.opencode/bin/opencode" <<'EOF'
#!/usr/bin/env bash
echo "opencode 9.9.9-installed"
EOF
chmod +x "$HOME/.opencode/bin/opencode"
if [ "__WRITES__" = "1" ]; then
  printf '\nexport PATH="$HOME/.opencode/bin:$PATH"\n' >> "$HOME/.bashrc"
fi
INSTALL
'''


def make_remote_home(root: Path, *, binary=True, bashrc=BASH_RC):
    home = root / "home"
    home.mkdir()
    (home / ".bashrc").write_text(bashrc)
    if binary:
        bindir = home / ".opencode" / "bin"
        bindir.mkdir(parents=True)
        exe = bindir / "opencode"
        exe.write_text("#!/usr/bin/env bash\necho 'opencode 1.2.3-test'\n")
        exe.chmod(0o755)
    return home


def remote_env(home: Path, *, shell="/bin/bash", extra_bin: Path | None = None):
    path = "/usr/local/bin:/usr/bin:/bin"
    if extra_bin is not None:
        path = f"{extra_bin}:{path}"
    return {
        "HOME": str(home),
        "PATH": path,
        "SHELL": shell,
        "TERM": "dumb",
    }


def run_remote_script(mod, home: Path, **env_kwargs):
    env = remote_env(home, **env_kwargs)
    return subprocess.run(
        ["bash", "-s"],
        input=mod.build_remote_setup_script(),
        text=True,
        capture_output=True,
        env=env,
        timeout=30,
    )


def rc_lines(path: Path):
    return [line for line in path.read_text().splitlines() if ".opencode/bin" in line]


def test_remote_setup_creates_config_and_refreshes_path(mod):
    with tempfile.TemporaryDirectory(dir=TMP_ROOT) as td:
        home = make_remote_home(Path(td))
        before_bashrc = (home / ".bashrc").read_text()
        result = run_remote_script(mod, home)
        assert result.returncode == 0, result.stderr
        assert "Shell refresh verified" in result.stdout
        assert "Default model: opencode/deepseek-v4.1-flash-free" in result.stdout

        config = home / ".config" / "opencode" / "opencode.json"
        assert json.loads(config.read_text()) == {
            "$schema": "https://opencode.ai/config.json",
            "model": "opencode/deepseek-v4.1-flash-free",
        }
        bashrc_after = (home / ".bashrc").read_text()
        assert bashrc_after.startswith(before_bashrc)
        assert rc_lines(home / ".bashrc") == ['export PATH="$HOME/.opencode/bin:$PATH"']
        assert f'export PATH="$HOME/.opencode/bin:$PATH"' in bashrc_after

        env = remote_env(home)
        probe = subprocess.run(
            ["bash", "-ic", "command -v opencode && opencode --version"],
            input="",
            text=True,
            capture_output=True,
            env=env,
            timeout=15,
        )
        assert probe.returncode == 0, probe.stderr
        lines = [line for line in probe.stdout.splitlines() if line.strip()]
        assert lines[-2] == str(home / ".opencode" / "bin" / "opencode")
        assert lines[-1] == "opencode 1.2.3-test"

        # Running again is idempotent: no duplicate PATH line, config still valid.
        second = run_remote_script(mod, home)
        assert second.returncode == 0, second.stderr
        assert "OpenCode PATH is already configured" in second.stdout
        assert rc_lines(home / ".bashrc") == ['export PATH="$HOME/.opencode/bin:$PATH"']
        assert json.loads(config.read_text())["model"] == mod.MODEL


def test_remote_setup_preserves_jsonc_comments_and_file_mode(mod):
    with tempfile.TemporaryDirectory(dir=TMP_ROOT) as td:
        home = make_remote_home(Path(td))
        config = home / ".config" / "opencode" / "opencode.json"
        config.parent.mkdir(parents=True)
        original = (
            "{\n"
            "  // keep this comment\n"
            '  "theme": "dark",\n'
            '  "model": "old/model", // inline comment\n'
            '  "keybindings": {"leader": "ctrl+x"},\n'
            "}\n"
        )
        config.write_text(original)
        config.chmod(0o600)
        result = run_remote_script(mod, home)
        assert result.returncode == 0, result.stderr
        expected = original.replace('"old/model"', f'"{mod.MODEL}"')
        assert config.read_text() == expected
        assert config.stat().st_mode & 0o777 == 0o600
        assert f"Set model to {mod.MODEL}" in result.stdout
        assert "Created" not in result.stdout


@pytest.mark.parametrize(
    "filename,original,preserved",
    [
        (
            "opencode.json",
            '{\n  // top\n  "theme": "dark",\n}\n',
            ["// top", '"theme": "dark"'],
        ),
        (
            "opencode.json",
            '{\n  "provider": {"model": "nested/one"}\n}\n',
            ['"provider": {"model": "nested/one"}'],
        ),
        (
            "opencode.jsonc",
            '{\n  // "model": "fake/one"\n  "theme": "dark"\n}\n',
            ['// "model": "fake/one"', '"theme": "dark"'],
        ),
        ("opencode.json", "{}", []),
        ("opencode.json", '{"theme": "dark"}', ['{"theme": "dark"']),
        (
            "opencode.json",
            '{\n  /* block "model": "fake" */\n  "x": [1, 2,],\n  "theme": "dark",\n}\n',
            ['/* block "model": "fake" */', '"x": [1, 2,]', '"theme": "dark"'],
        ),
    ],
)
def test_remote_setup_adds_model_preserving_content(mod, filename, original, preserved):
    with tempfile.TemporaryDirectory(dir=TMP_ROOT) as td:
        home = make_remote_home(Path(td))
        config = home / ".config" / "opencode" / filename
        config.parent.mkdir(parents=True)
        config.write_text(original)
        result = run_remote_script(mod, home)
        assert result.returncode == 0, result.stderr
        updated = config.read_text()
        assert f'"model": "{mod.MODEL}"' in updated
        for snippet in preserved:
            assert snippet in updated
        assert f"Set model to {mod.MODEL}" in result.stdout


@pytest.mark.parametrize("content", ["{ bad json ", "[]\n"])
def test_remote_setup_invalid_existing_config_fails_without_overwrite(mod, content):
    with tempfile.TemporaryDirectory(dir=TMP_ROOT) as td:
        home = make_remote_home(Path(td))
        config = home / ".config" / "opencode" / "opencode.json"
        config.parent.mkdir(parents=True)
        config.write_text(content)
        result = run_remote_script(mod, home)
        assert result.returncode != 0
        assert "error:" in result.stderr
        assert config.read_text() == content


@pytest.mark.parametrize("installer_writes_rc", [True, False])
def test_remote_setup_installs_when_binary_missing(mod, installer_writes_rc):
    with tempfile.TemporaryDirectory(dir=TMP_ROOT) as td:
        root = Path(td)
        home = make_remote_home(root, binary=False)
        extra_bin = root / "bin"
        extra_bin.mkdir()
        fake_curl = extra_bin / "curl"
        fake_curl.write_text(
            FAKE_CURL_TEMPLATE.replace("__WRITES__", "1" if installer_writes_rc else "0")
        )
        fake_curl.chmod(0o755)
        result = run_remote_script(mod, home, extra_bin=extra_bin)
        assert result.returncode == 0, result.stderr
        assert "Installing OpenCode (official V2 installer)" in result.stdout
        assert "OpenCode ready: opencode 9.9.9-installed" in result.stdout
        assert "Default model: opencode/deepseek-v4.1-flash-free" in result.stdout

        assert (home / "installer_args.txt").read_text().strip() == (
            "-fsSL https://opencode.ai/v2/install"
        )
        installer_path = (home / "installer_path.txt").read_text()
        assert ".opencode/bin" not in installer_path
        assert len(rc_lines(home / ".bashrc")) == 1
        if installer_writes_rc:
            assert "OpenCode PATH is already configured" in result.stdout
        else:
            assert "Added OpenCode to PATH" in result.stdout

        config = home / ".config" / "opencode" / "opencode.json"
        assert json.loads(config.read_text())["model"] == mod.MODEL
        probe = subprocess.run(
            ["bash", "-ic", "command -v opencode"],
            input="",
            text=True,
            capture_output=True,
            env=remote_env(home, extra_bin=extra_bin),
            timeout=15,
        )
        assert probe.returncode == 0, probe.stderr
        assert probe.stdout.strip().splitlines()[-1] == str(
            home / ".opencode" / "bin" / "opencode"
        )


def test_remote_setup_installer_failure_is_reported(mod):
    with tempfile.TemporaryDirectory(dir=TMP_ROOT) as td:
        root = Path(td)
        home = make_remote_home(root, binary=False)
        extra_bin = root / "bin"
        extra_bin.mkdir()
        fake_curl = extra_bin / "curl"
        fake_curl.write_text("#!/usr/bin/env bash\nexit 22\n")
        fake_curl.chmod(0o755)
        result = run_remote_script(mod, home, extra_bin=extra_bin)
        assert result.returncode != 0
        assert "failed to install OpenCode" in result.stderr
        assert not (home / ".opencode" / "bin" / "opencode").exists()
        assert rc_lines(home / ".bashrc") == []


def test_remote_setup_fish_and_zsh_paths(mod):
    with tempfile.TemporaryDirectory(dir=TMP_ROOT) as td:
        home = make_remote_home(Path(td))
        result = run_remote_script(mod, home, shell="/usr/bin/fish")
        assert result.returncode == 0, result.stderr
        fish_config = home / ".config" / "fish" / "config.fish"
        assert fish_config.exists()
        assert fish_config.read_text().count(".opencode/bin") == 1
        assert 'fish_add_path "$HOME/.opencode/bin"' in fish_config.read_text()
        assert "Added OpenCode to PATH" in result.stdout
        if shutil.which("fish"):
            probe = subprocess.run(
                ["fish", "-ic", "command -v opencode"],
                input="",
                text=True,
                capture_output=True,
                env=remote_env(home, shell="/usr/bin/fish"),
                timeout=15,
            )
            assert probe.returncode == 0, probe.stderr
            assert probe.stdout.strip().splitlines()[-1] == str(
                home / ".opencode" / "bin" / "opencode"
            )

    with tempfile.TemporaryDirectory(dir=TMP_ROOT) as td:
        home = make_remote_home(Path(td))
        result = run_remote_script(mod, home, shell="/nonexistent/zsh")
        assert result.returncode == 0, result.stderr
        zshrc = home / ".zshrc"
        assert zshrc.exists()
        assert zshrc.read_text().count(".opencode/bin") == 1
        assert 'export PATH="$HOME/.opencode/bin:$PATH"' in zshrc.read_text()
        assert "Added OpenCode to PATH" in result.stdout


# ---------------------------------------------------------------------------
# Remote preserve/export script and launch-with-draft command
# ---------------------------------------------------------------------------

FAKE_OPENCODE_HISTORY = '''#!/usr/bin/env bash
set -euo pipefail
if [ "${1:-}" = "session" ] && [ "${2:-}" = "list" ]; then
  printf '%s\\n' '[{"id":"ses_test","title":"Test session","created":1700000000000,"directory":"/workspaces/demo"}]'
elif [ "${1:-}" = "session" ] && [ "${2:-}" = "export" ]; then
  printf '%s\\n' '{"info":{"id":"ses_test","title":"Test session","model":{"providerID":"opencode","id":"deepseek"}},"messages":[{"type":"user","text":"hello from user","files":[]},{"type":"assistant","agent":"build","content":[{"type":"text","text":"hello from assistant"},{"type":"tool","name":"bash","state":{"input":{"command":"ls"},"content":"file.txt\\n"}}]}]}'
else
  echo "unexpected opencode args: $*" >&2
  exit 1
fi
'''


FAKE_OPENCODE_LIMIT_EXPORT = '''#!/usr/bin/env bash
set -euo pipefail
if [ "${1:-}" = "session" ] && [ "${2:-}" = "list" ]; then
  printf '%s\\n' '[{"id":"ses_limit","title":"Limit session","created":1700000000000,"directory":"/workspaces/demo"}]'
elif [ "${1:-}" = "session" ] && [ "${2:-}" = "export" ]; then
  printf '%s\\n' '{"info":{"id":"ses_limit","title":"Limit session","outcome":"failed","time":{"created":1700000000000,"updated":1700000001000,"busy":1700000000100,"idle":1700000000200,"viewed":1700000000200}},"messages":[{"type":"user","text":"hello","files":[]},{"type":"assistant","agent":"build","finish":"error","content":[],"error":{"type":"provider.free-limit","message":"Free usage limit reached.","status":429,"retryAfterMs":3600000}},{"type":"idle","outcome":"failed","error":{"type":"provider.free-limit","message":"Free usage limit reached.","status":429,"retryAfterMs":3600000}}]}'
else
  exit 1
fi
'''


FAKE_OPENCODE_DRAFT = r'''#!/usr/bin/env python3
import json
import os
import sys
import tty

with open(os.environ["FAKE_OPENCODE_ARGS"], "w", encoding="utf-8") as handle:
    json.dump(sys.argv[1:], handle)
tty.setraw(0)
os.write(1, b"\x1b[?1049hAsk anything")
received = bytearray()
while True:
    chunk = os.read(0, 65536)
    if not chunk:
        break
    received.extend(chunk)
    with open(os.environ["FAKE_OPENCODE_INPUT"], "wb") as handle:
        handle.write(received)
    os.write(1, chunk)
    if b"\r" in chunk:
        break
os.write(1, b"\x1b[?1049l")
'''


FAKE_OPENCODE_ARGS_ONLY = r'''#!/usr/bin/env python3
import json
import os
import sys

with open(os.environ["FAKE_OPENCODE_ARGS"], "w", encoding="utf-8") as handle:
    json.dump(sys.argv[1:], handle)
'''


FAKE_OPENCODE_IMPORT = '''#!/usr/bin/env bash
set -euo pipefail
if [ "${1:-}" = "--standalone" ]; then shift; fi
if [ "${1:-}" != "session" ] || [ "${2:-}" != "import" ]; then
  echo "unexpected opencode args: $*" >&2
  exit 2
fi
session_file="${3:?}"
shift 3
directory=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --directory) directory="${2:-}"; shift 2 ;;
    *) shift ;;
  esac
done
python3 - "$session_file" "$HOME/imported-sessions.jsonl" "$directory" <<'PY'
import json
import sys
session = json.load(open(sys.argv[1], encoding="utf-8"))
entry = {
    "id": session["info"]["id"],
    "title": session["info"].get("title", ""),
    "directory": sys.argv[3],
}
with open(sys.argv[2], "a", encoding="utf-8") as handle:
    handle.write(json.dumps(entry) + "\\n")
PY
'''


def _git(repo: Path, *args: str):
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        text=True,
        capture_output=True,
        timeout=30,
        check=True,
    )


def make_preserve_repo(root: Path, *, branch: str = "feature"):
    home = root / "home"
    home.mkdir()
    remote = root / "remote.git"
    subprocess.run(
        ["git", "init", "--bare", str(remote)],
        text=True,
        capture_output=True,
        timeout=30,
        check=True,
    )
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", branch)
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "base.txt").write_text("base\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial commit")
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "origin", f"{branch}:main")
    return home, repo, remote


def run_preserve_script(mod, repo: Path, home: Path):
    env = remote_env(home)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["CODESPACE_ENV_SECRETS"] = "/nonexistent/codespace-env-secrets"
    return subprocess.run(
        ["bash", "-s"],
        input=mod.build_remote_preserve_script(),
        cwd=repo,
        text=True,
        capture_output=True,
        env=env,
        timeout=60,
    )


def install_fake_opencode(home: Path, script: str) -> Path:
    bindir = home / ".opencode" / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    exe = bindir / "opencode"
    exe.write_text(script)
    exe.chmod(0o755)
    return exe


def test_remote_preserve_script_commits_merges_pushes_and_exports_history(mod):
    with tempfile.TemporaryDirectory(dir=TMP_ROOT) as td:
        root = Path(td)
        home, repo, remote = make_preserve_repo(root)
        # Existing commit on a feature branch must also be carried onto main.
        (repo / "branch-only.txt").write_text("branch commit\n")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "branch commit")
        # Uncommitted tracked edits and untracked files must be saved too.
        (repo / "base.txt").write_text("changed\n")
        (repo / "new.txt").write_text("new file\n")
        install_fake_opencode(home, FAKE_OPENCODE_HISTORY)

        result = run_preserve_script(mod, repo, home)
        assert result.returncode == 0, result.stderr
        assert "Committed changes:" in result.stdout
        assert "Pushed main to origin." in result.stdout
        # Base64 history is line-wrapped so _run's line streaming never sees an
        # unbounded line for large histories.
        assert max(len(line) for line in result.stdout.splitlines()) <= 100
        assert _git(repo, "symbolic-ref", "--short", "HEAD").stdout.strip() == "main"
        assert _git(repo, "status", "--porcelain").stdout == ""
        assert (repo / "branch-only.txt").read_text() == "branch commit\n"
        assert (repo / "new.txt").read_text() == "new file\n"
        assert (repo / "base.txt").read_text() == "changed\n"

        exported = mod.extract_history_payload(result.stdout)
        assert exported == (home / "opencode-chat-history.txt").read_text()
        sessions_raw = mod.extract_sessions_payload(result.stdout)
        assert sessions_raw == (home / "opencode-sessions.json").read_text()
        sessions_bundle = json.loads(sessions_raw)
        assert sessions_bundle["version"] == 1
        assert len(sessions_bundle["sessions"]) == 1
        assert sessions_bundle["sessions"][0]["info"]["id"] == "ses_test"
        assert sessions_bundle["sessions"][0]["messages"][0]["text"] == "hello from user"
        for expected in (
            "OpenCode chat history export",
            "Sessions: 1",
            "Session: Test session",
            "ID: ses_test",
            "Created: 2023-11-14 22:13:20 UTC",
            "Model: opencode/deepseek",
            "[user]",
            "hello from user",
            "[assistant (build)]",
            "hello from assistant",
            "[tool: bash]",
            'input: {"command": "ls"}',
            "file.txt",
        ):
            assert expected in exported

        clone = root / "clone"
        subprocess.run(
            ["git", "clone", "--branch", "main", str(remote), str(clone)],
            text=True,
            capture_output=True,
            timeout=30,
            check=True,
        )
        assert (clone / "branch-only.txt").read_text() == "branch commit\n"
        assert (clone / "new.txt").read_text() == "new file\n"
        assert (clone / "base.txt").read_text() == "changed\n"
        subjects = _git(clone, "log", "--format=%s").stdout
        assert "branch commit" in subjects
        assert "Save Codespace changes before replacement" in subjects


def test_remote_preserve_script_loads_codespace_github_env_for_push(mod):
    with tempfile.TemporaryDirectory(dir=TMP_ROOT) as td:
        root = Path(td)
        home, repo, _remote = make_preserve_repo(root, branch="main")
        (repo / "base.txt").write_text("changed\n")
        install_fake_opencode(home, FAKE_OPENCODE_HISTORY)

        secrets = root / "env-secrets"
        secrets.write_text(
            f"GITHUB_TOKEN={base64.b64encode(b'remote-token').decode()}\n"
            f"GITHUB_SERVER_URL={base64.b64encode(b'https://github.com').decode()}\n"
            f"OTHER_SECRET={base64.b64encode(b'ignore-me').decode()}\n",
            encoding="utf-8",
        )
        capture = root / "git-push-env.txt"
        bindir = root / "bin"
        bindir.mkdir()
        real_git = shutil.which("git")
        assert real_git is not None
        wrapper = bindir / "git"
        wrapper.write_text(
            "#!/usr/bin/env bash\n"
            'if [ "${1:-}" = "push" ]; then\n'
            '  printf \'%s|%s|%s\\n\' "${GITHUB_TOKEN:-}" '
            '"${GITHUB_SERVER_URL:-}" "${OTHER_SECRET:-}" > "'
            + str(capture)
            + '"\n'
            "fi\n"
            f'exec "{real_git}" "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)

        env = remote_env(home, extra_bin=bindir)
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["CODESPACE_ENV_SECRETS"] = str(secrets)
        result = subprocess.run(
            ["bash", "-s"],
            input=mod.build_remote_preserve_script(),
            cwd=repo,
            text=True,
            capture_output=True,
            env=env,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
        assert capture.read_text().strip() == "remote-token|https://github.com|"
        assert "Pushed main to origin." in result.stdout


def test_remote_preserve_script_finds_workspace_when_started_from_home(mod):
    with tempfile.TemporaryDirectory(dir=TMP_ROOT) as td:
        root = Path(td)
        home, repo, _remote = make_preserve_repo(root, branch="main")
        (repo / "base.txt").write_text("changed from workspace\n")
        workspaces = root / "workspaces"
        workspaces.mkdir()
        workspace = workspaces / "demo"
        repo.rename(workspace)
        install_fake_opencode(home, FAKE_OPENCODE_HISTORY)
        env = remote_env(home)
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["WORKSPACES_DIR"] = str(workspaces)
        env["CODESPACE_ENV_SECRETS"] = "/nonexistent/codespace-env-secrets"
        # `gh codespace ssh -- <command>` starts in the user's home directory.
        result = subprocess.run(
            ["bash", "-s"],
            input=mod.build_remote_preserve_script(),
            cwd=home,
            text=True,
            capture_output=True,
            env=env,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
        assert f"Saving all changes to main in {workspace}" in result.stdout
        assert "Pushed main to origin." in result.stdout
        assert _git(workspace, "symbolic-ref", "--short", "HEAD").stdout.strip() == "main"
        assert _git(workspace, "status", "--porcelain").stdout == ""
        exported = mod.extract_history_payload(result.stdout)
        assert "Session: Test session" in exported
        assert json.loads(mod.extract_sessions_payload(result.stdout))["sessions"][0][
            "info"
        ]["id"] == "ses_test"


def test_remote_preserve_script_falls_back_to_sqlite_history(mod):
    with tempfile.TemporaryDirectory(dir=TMP_ROOT) as td:
        root = Path(td)
        home, repo, _remote = make_preserve_repo(root, branch="main")
        log_file = home / "opencode-calls.log"
        install_fake_opencode(
            home,
            "#!/usr/bin/env bash\n"
            f'printf "%s\\n" "$*" >> "{log_file}"\n'
            'echo "session export failed" >&2\n'
            "exit 1\n",
        )
        db_dir = home / ".local" / "share" / "opencode"
        db_dir.mkdir(parents=True)
        conn = sqlite3.connect(db_dir / "opencode.db")
        try:
            conn.executescript(
                """
                create table session (
                    id text primary key, title text, time_created integer,
                    time_updated integer, directory text, model text
                );
                create table message (
                    id text primary key, session_id text, time_created integer,
                    data text
                );
                create table part (
                    id text primary key, message_id text, time_created integer,
                    data text
                );
                """
            )
            conn.execute(
                "insert into session values (?, ?, ?, ?, ?, ?)",
                (
                    "ses_db",
                    "DB session",
                    1700000000000,
                    1700000005000,
                    "/workspaces/demo",
                    "opencode/deepseek",
                ),
            )
            conn.execute(
                "insert into message values (?, ?, ?, ?)",
                ("msg_u", "ses_db", 1700000001000, json.dumps({"role": "user"})),
            )
            conn.execute(
                "insert into message values (?, ?, ?, ?)",
                ("msg_a", "ses_db", 1700000002000, json.dumps({"role": "assistant"})),
            )
            conn.execute(
                "insert into part values (?, ?, ?, ?)",
                (
                    "part_u",
                    "msg_u",
                    1700000001000,
                    json.dumps({"type": "text", "text": "db user line"}),
                ),
            )
            conn.execute(
                "insert into part values (?, ?, ?, ?)",
                (
                    "part_a",
                    "msg_a",
                    1700000002000,
                    json.dumps({"type": "text", "text": "db assistant line"}),
                ),
            )
            conn.execute(
                "insert into part values (?, ?, ?, ?)",
                (
                    "part_r",
                    "msg_a",
                    1700000002001,
                    json.dumps({"type": "reasoning", "text": "db reasoning"}),
                ),
            )
            conn.execute(
                "insert into part values (?, ?, ?, ?)",
                (
                    "part_t",
                    "msg_a",
                    1700000002002,
                    json.dumps(
                        {
                            "type": "tool",
                            "name": "bash",
                            "state": {
                                "input": {"command": "pwd"},
                                "content": "/workspaces/demo",
                            },
                        }
                    ),
                ),
            )
            conn.commit()
        finally:
            conn.close()

        result = run_preserve_script(mod, repo, home)
        assert result.returncode == 0, result.stderr
        assert "session export ses_db" in log_file.read_text()
        assert json.loads(mod.extract_sessions_payload(result.stdout))["sessions"] == []
        assert "could not be exported as portable session JSON" in result.stderr
        exported = mod.extract_history_payload(result.stdout)
        for expected in (
            "Session: DB session",
            "ID: ses_db",
            "Directory: /workspaces/demo",
            "Model: opencode/deepseek",
            "[user]",
            "db user line",
            "[assistant]",
            "db assistant line",
            "[reasoning]",
            "db reasoning",
            "[tool: bash]",
            'input: {"command": "pwd"}',
            "/workspaces/demo",
        ):
            assert expected in exported


def test_remote_preserve_script_without_sessions_still_exports_text(mod):
    with tempfile.TemporaryDirectory(dir=TMP_ROOT) as td:
        root = Path(td)
        home, repo, _remote = make_preserve_repo(root, branch="main")
        install_fake_opencode(
            home,
            "#!/usr/bin/env bash\n"
            'if [ "${1:-}" = "session" ] && [ "${2:-}" = "list" ]; then\n'
            "  printf '[]\\n'\n"
            "  exit 0\n"
            "fi\n"
            "exit 1\n",
        )
        result = run_preserve_script(mod, repo, home)
        assert result.returncode == 0, result.stderr
        exported = mod.extract_history_payload(result.stdout)
        assert "Sessions: 0" in exported
        assert "No OpenCode chat sessions were found in this Codespace." in exported


def test_remote_import_sessions_script_imports_bundle_into_repo(mod):
    with tempfile.TemporaryDirectory(dir=TMP_ROOT) as td:
        root = Path(td)
        home = root / "home"
        home.mkdir()
        repo = root / "workspaces" / "demo"
        repo.mkdir(parents=True)
        (repo / ".git").mkdir()
        install_fake_opencode(home, FAKE_OPENCODE_IMPORT)
        sessions = {
            "version": 1,
            "sessions": [
                {"info": {"id": "ses_1", "title": "First session"}, "messages": []},
                {"info": {"id": "ses_2", "title": "Second session"}, "messages": []},
            ],
        }
        (home / "opencode-sessions.json").write_text(json.dumps(sessions))
        result = subprocess.run(
            ["bash", "-s"],
            input=mod.build_remote_import_sessions_script(),
            cwd=repo,
            env=remote_env(home),
            text=True,
            capture_output=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
        assert f"Importing 2 OpenCode session(s) into {repo}" in result.stdout
        assert "Imported OpenCode session: First session (ses_1)" in result.stdout
        assert "Imported OpenCode session: Second session (ses_2)" in result.stdout
        assert "Migrated 2 OpenCode session(s)." in result.stdout
        imported = [
            json.loads(line)
            for line in (home / "imported-sessions.jsonl").read_text().splitlines()
        ]
        assert imported == [
            {"id": "ses_1", "title": "First session", "directory": str(repo)},
            {"id": "ses_2", "title": "Second session", "directory": str(repo)},
        ]

        (home / "opencode-sessions.json").write_text(
            json.dumps({"version": 1, "sessions": []})
        )
        (home / "imported-sessions.jsonl").unlink()
        empty = subprocess.run(
            ["bash", "-s"],
            input=mod.build_remote_import_sessions_script(),
            cwd=repo,
            env=remote_env(home),
            text=True,
            capture_output=True,
            timeout=60,
        )
        assert empty.returncode == 0, empty.stderr
        assert "No OpenCode sessions to import." in empty.stdout
        assert not (home / "imported-sessions.jsonl").exists()


def test_remote_import_sessions_script_reports_failures(mod):
    with tempfile.TemporaryDirectory(dir=TMP_ROOT) as td:
        root = Path(td)
        home = root / "home"
        home.mkdir()
        repo = root / "repo"
        repo.mkdir()
        (repo / ".git").mkdir()
        install_fake_opencode(
            home,
            "#!/usr/bin/env bash\n"
            "echo 'import rejected by opencode' >&2\n"
            "exit 1\n",
        )
        (home / "opencode-sessions.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "sessions": [
                        {"info": {"id": "ses_bad", "title": "Broken session"}, "messages": []}
                    ],
                }
            )
        )
        result = subprocess.run(
            ["bash", "-s"],
            input=mod.build_remote_import_sessions_script(),
            cwd=repo,
            env=remote_env(home),
            text=True,
            capture_output=True,
            timeout=60,
        )
        assert result.returncode != 0
        assert "failed to import OpenCode session" in result.stderr
        assert "import rejected by opencode" in result.stderr
        assert "failed to import OpenCode sessions" in result.stderr


def test_remote_preserve_script_strips_transient_limit_errors(mod):
    with tempfile.TemporaryDirectory(dir=TMP_ROOT) as td:
        root = Path(td)
        home, repo, _remote = make_preserve_repo(root, branch="main")
        install_fake_opencode(home, FAKE_OPENCODE_LIMIT_EXPORT)

        result = run_preserve_script(mod, repo, home)
        assert result.returncode == 0, result.stderr
        sessions_raw = mod.extract_sessions_payload(result.stdout)
        history = mod.extract_history_payload(result.stdout)
        for text in (sessions_raw, history):
            assert "Free usage limit reached" not in text
            assert "provider.free-limit" not in text
        bundle = json.loads(sessions_raw)
        session = bundle["sessions"][0]
        assert session["info"]["id"] == "ses_limit"
        assert "outcome" not in session["info"]
        assert "idle" not in session["info"]["time"]
        assert [msg["type"] for msg in session["messages"]] == ["user"]
        assert session["messages"][0]["text"] == "hello"
        history_file = (home / "opencode-chat-history.txt").read_text()
        assert "Free usage limit reached" not in history_file
        assert "[user]" in history_file and "hello" in history_file
        assert "Free usage limit reached" not in (
            home / "opencode-sessions.json"
        ).read_text()


def test_remote_preserve_script_push_failure_does_not_emit_history(mod):
    with tempfile.TemporaryDirectory(dir=TMP_ROOT) as td:
        root = Path(td)
        home, repo, remote = make_preserve_repo(root, branch="main")
        hook = remote / "hooks" / "pre-receive"
        hook.write_text("#!/usr/bin/env bash\necho 'push rejected by hook' >&2\nexit 1\n")
        hook.chmod(0o755)
        (repo / "base.txt").write_text("changed\n")
        install_fake_opencode(home, FAKE_OPENCODE_HISTORY)

        result = run_preserve_script(mod, repo, home)
        assert result.returncode != 0
        assert "push rejected by hook" in result.stderr
        assert mod.HISTORY_BEGIN_MARKER not in result.stdout
        assert not (home / "opencode-chat-history.txt").exists()


def run_launch_in_pty(remote_command, root, env, input_path, args_path, timeout=10):
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
    proc = subprocess.Popen(
        ["bash", "-c", remote_command],
        cwd=root,
        env=env,
        stdin=slave,
        stdout=slave,
        stderr=slave,
        close_fds=True,
    )
    os.close(slave)
    os.set_blocking(master, False)
    output = bytearray()
    deadline = time.monotonic() + timeout
    saw_draft = False
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select([master], [], [], 0.05)
            if ready:
                try:
                    chunk = os.read(master, 65536)
                except (BlockingIOError, OSError):
                    chunk = b""
                if chunk:
                    output.extend(chunk)
            if input_path.exists():
                try:
                    content = input_path.read_bytes()
                except OSError:
                    content = b""
                if b"\x1b[201~" in content:
                    assert b"\r" not in content, "draft was submitted automatically"
                    saw_draft = True
                    break
        assert saw_draft, f"draft was not injected: {output!r}"
        os.write(master, b"\r")
        proc.wait(timeout=5)
        assert proc.returncode == 0, output.decode("utf-8", "replace")
        return input_path.read_bytes(), json.loads(args_path.read_text(encoding="utf-8"))
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
        os.close(master)


def test_launch_with_draft_command_loads_history_file_as_draft(mod):
    with tempfile.TemporaryDirectory(dir=TMP_ROOT) as td:
        root = Path(td)
        home = root / "home"
        home.mkdir()
        args_path = root / "opencode-args.json"
        input_path = root / "opencode-input.bin"
        install_fake_opencode(home, FAKE_OPENCODE_DRAFT)
        history = home / mod.HISTORY_FILENAME
        history.write_text("history line 1\nhistory line 2\n")
        env = remote_env(home)
        env["TERM"] = "xterm-256color"
        env["FAKE_OPENCODE_ARGS"] = str(args_path)
        env["FAKE_OPENCODE_INPUT"] = str(input_path)
        remote_command = mod.build_launch_with_draft_remote_command()
        assert remote_command.startswith("bash -lc '")
        received, args = run_launch_in_pty(
            remote_command, root, env, input_path, args_path
        )
        assert args == ["--standalone"]
        assert received == (
            b"\x1b[200~history line 1\nhistory line 2\n\x1b[201~\r"
        )

        input_path.unlink()
        history.write_text("x" * (mod.MAX_DRAFT_BYTES + 1))
        expected_message = (
            f"OpenCode chat history is larger than {mod.MAX_DRAFT_BYTES} bytes and could "
            f"not be pre-filled as a draft. It was saved to ~/{mod.HISTORY_FILENAME}."
        )
        received, args = run_launch_in_pty(
            remote_command, root, env, input_path, args_path
        )
        assert args == ["--standalone"]
        assert received == (
            b"\x1b[200~" + expected_message.encode("utf-8") + b"\x1b[201~\r"
        )

        history.write_text("")
        args_path.unlink()
        install_fake_opencode(home, FAKE_OPENCODE_ARGS_ONLY)
        result = subprocess.run(
            ["bash", "-c", remote_command],
            cwd=root,
            text=True,
            capture_output=True,
            env=env,
            timeout=15,
        )
        assert result.returncode == 0, result.stderr
        assert json.loads(args_path.read_text(encoding="utf-8")) == ["--standalone"]
