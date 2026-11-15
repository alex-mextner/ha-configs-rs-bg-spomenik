"""Render the actual HA script chains with strict, offline service boundaries."""

# The repository invokes these fixtures with stdlib unittest; keep its real
# assertions and exception contexts without adding a pytest runtime dependency.
# These test modules use existing nonpackage discovery and top-level imports.
# ruff: noqa: PT009, PT027, INP001
import ast
import copy
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml
from jinja2 import Environment, StrictUndefined
from jinja2.nativetypes import NativeEnvironment

ROOT = Path(__file__).resolve().parents[2]
HASH = "a" * 40
ASSET = HASH + ":7"
REVISION_EPOCH = "f4a4e811aa2e4678a8d76180202d5c33"


class Loader(yaml.SafeLoader):
    """Read HA YAML with scalar secret references and no Python constructors."""


Loader.add_constructor("!secret", lambda loader, node: loader.construct_scalar(node))


def load_package(path: Path) -> dict[str, Any]:
    """Load one package through the custom SafeLoader and dispose its parser."""
    loader = Loader(path.read_text())
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


class ScriptStoppedError(RuntimeError):
    """Represent a stop; the runner consumes only non-error stops."""

    def __init__(self, message: str, *, is_error: bool = True) -> None:
        super().__init__(message)
        self.is_error = is_error


class ScriptHarness:
    """Execute only the supported HA actions with strict mocked boundaries."""

    def __init__(self) -> None:
        self.checks = unittest.TestCase()
        self.package = load_package(ROOT / "packages/kodi_media.yaml")
        torrents = load_package(ROOT / "packages/transmission.yaml")
        self.scripts = {**self.package["script"], **torrents["script"]}
        self.environment = NativeEnvironment(undefined=StrictUndefined)
        self.environment.filters["bool"] = bool
        self.payload_environment = Environment(
            autoescape=True, undefined=StrictUndefined
        )
        self.payload_environment.filters["bool"] = bool
        self.states = {
            "media_player.projector": "off",
            "binary_sensor.projector_hdmi_connected": "off",
            "script.remote_mode_select_pair": "off",
        }
        self.attributes = {
            "power_intent_revision": REVISION_EPOCH + ":7",
            "last_power_intent": False,
            "power_sync_target": None,
            "power_sync_error": None,
        }
        self.selected = {
            "content_key": "movie:example:2012",
            "torrent_hash": HASH,
            "asset_id": ASSET,
        }
        self.select_response = {
            "status": 200,
            "content": {
                "ok": True,
                "ready": True,
                "selection": copy.deepcopy(self.selected),
            },
        }
        self.play_response = {
            "status": 200,
            "content": {
                "ok": True,
                "kodi": "playing",
                "selection": copy.deepcopy(self.selected),
            },
        }
        self.calls = []
        self.wait_hook = None
        self.select_hook = None
        self.route_hook = None
        self.after_wake_hook = None
        self.physical_wakes = 0
        self.running = set()
        self.queued = {}
        self.available_services = {
            ("ekf_appliances", "wake_if_current"),
            ("script", "remote_mode_select_pair"),
        }

    def render(self, value, context) -> Any:
        if not isinstance(value, str) or not any(
            token in value for token in ("{{", "{%")
        ):
            return value
        functions = {
            "state_attr": lambda entity, name: (
                self.attributes.get(name)
                if entity == "media_player.projector"
                else None
            ),
            "states": lambda entity: self.states.get(entity, "unknown"),
            "is_state": lambda entity, state: (
                self.states.get(entity, "unknown") == state
            ),
        }
        result = self.environment.from_string(value).render(**functions, **context)
        if isinstance(result, str):
            try:
                return ast.literal_eval(result.strip())
            except (ValueError, SyntaxError):
                return result.strip()
        return result

    def run(self, script, data=None) -> None:
        """Model HA single/queued admission, including queued calls after failure."""
        context = dict(data or {})
        if script in self.running:
            if self.scripts[script].get("mode", "single") == "queued":
                self.queued.setdefault(script, []).append(context)
            return
        self.running.add(script)
        try:
            self.sequence(self.scripts[script]["sequence"], context)
        except ScriptStoppedError as stop:
            if stop.is_error:
                raise
        finally:
            self.running.remove(script)
            pending = self.queued.get(script, [])
            if pending:
                self.run(script, pending.pop(0))

    def sequence(self, steps, context) -> None:
        handlers = {
            "variables": self.variables_step,
            "if": self.conditional_step,
            "stop": self.stop_step,
            "wait_template": self.wait_step,
            "action": self.action,
        }
        for step in steps:
            kind = next((key for key in handlers if key in step), None)
            self.checks.assertIsNotNone(kind, "Unexpected HA action shape")
            handlers[kind](step, context)

    def variables_step(self, step, context) -> None:
        for key, value in step["variables"].items():
            context[key] = self.render(value, context)

    def conditional_step(self, step, context) -> None:
        if self.render(step["if"], context):
            self.sequence(step["then"], context)

    def stop_step(self, step, context) -> None:
        raise ScriptStoppedError(step["stop"], is_error=step.get("error", False))

    def wait_step(self, step, context) -> None:
        if self.wait_hook:
            self.wait_hook(self)
        context["wait"] = {
            "completed": bool(self.render(step["wait_template"], context))
        }

    def require_service(self, action: str) -> None:
        """Model HA rejecting an unregistered service before dispatch."""
        key = tuple(action.split(".", 1))
        if (
            key
            in {
                ("ekf_appliances", "wake_if_current"),
                ("script", "remote_mode_select_pair"),
            }
            and key not in self.available_services
        ):
            message = "Service not found"
            raise ScriptStoppedError(message)

    def action(self, step, context) -> None:
        action = step["action"]
        self.require_service(action)
        data = {
            key: self.render(value, context)
            for key, value in step.get("data", {}).items()
        }
        if action == "script.source_to_projector":
            self.calls.append((action, data))
            self.accepted_wake()
            return
        if action == "script.remote_mode_select_pair":
            self.checks.assertEqual(data, {"pair": "projector"})
            self.calls.append((action, data))
            if self.route_hook:
                self.route_hook(self)
            return
        if action == "ekf_appliances.wake_if_current":
            self.guarded_wake_step(step, data, context)
            return
        if action.startswith("script."):
            self.run(action.removeprefix("script."), data)
            return
        self.rest_action(step, data, context)

    def guarded_wake_step(self, step, data, context) -> None:
        """Return the revision captured by native acceptance before awaiting."""
        self.checks.assertEqual(step["target"], {"entity_id": "media_player.projector"})
        self.calls.append((step["action"], data))
        if data["expected_revision"] != self.attributes["power_intent_revision"]:
            message = "Superseded native guarded wake"
            raise ScriptStoppedError(message)
        self.accepted_wake()
        accepted = self.attributes["power_intent_revision"]
        if data.get("route_focus"):
            self.action(
                {
                    "action": "script.remote_mode_select_pair",
                    "data": {"pair": "projector"},
                },
                context,
            )
        if self.after_wake_hook:
            self.after_wake_hook(self)
        if "response_variable" in step:
            context[step["response_variable"]] = {
                "media_player.projector": {"accepted_revision": accepted}
            }

    def accepted_wake(self) -> None:
        """Model the native atomic acceptance after its revision comparison."""
        self.physical_wakes += 1
        epoch, sequence = self.attributes["power_intent_revision"].rsplit(":", 1)
        self.attributes.update(
            power_intent_revision=f"{epoch}:{int(sequence) + 1}",
            last_power_intent=True,
        )
        self.states.update(
            {
                "media_player.projector": "idle",
                "binary_sensor.projector_hdmi_connected": "on",
            }
        )

    def rest_action(self, step, data, context) -> None:
        action = step["action"]
        self.checks.assertIn(
            action,
            {
                "rest_command.host_kodi_media_select",
                "rest_command.host_kodi_media_play",
            },
        )
        name = action.removeprefix("rest_command.")
        config = self.package["rest_command"][name]
        self.checks.assertEqual(config["method"], "POST")
        self.checks.assertEqual(config["url"], name + "_url")
        rendered = self.payload_environment.from_string(config["payload"]).render(
            **data
        )
        request = json.loads(str(rendered).strip())
        self.calls.append((action, request))
        if name.endswith("_select") and self.select_hook:
            self.select_hook(self)
        response = (
            self.select_response if name.endswith("_select") else self.play_response
        )
        context[step["response_variable"]] = copy.deepcopy(response)

    def calls_for(self, action) -> list[dict[str, Any]]:
        return [data for service, data in self.calls if service == action]


class ProjectorScriptTests(unittest.TestCase):
    """Verify exact-file selection and cancellation before physical services."""

    def test_stop_error_flag_distinguishes_failure_from_normal_completion(self) -> None:
        for error in (None, False, True):
            with self.subTest(error=error):
                harness = ScriptHarness()
                step = {"stop": "Finished"}
                if error is not None:
                    step["error"] = error
                harness.scripts["stop_contract"] = {
                    "sequence": [
                        {"if": True, "then": [step]},
                        {
                            "action": "script.remote_mode_select_pair",
                            "data": {"pair": "projector"},
                        },
                    ]
                }
                failed = False
                try:
                    harness.run("stop_contract")
                except ScriptStoppedError:
                    failed = True
                self.assertEqual(failed, error is True)
                self.assertEqual(harness.calls, [])
                self.assertEqual(harness.running, set())

    def test_generic_series_resumes_without_a_torrent_scope(self) -> None:
        harness = ScriptHarness()
        harness.run("kodi_series_on_projector")
        self.assertEqual(
            harness.calls_for("rest_command.host_kodi_media_select"),
            [
                {
                    "media_type": "series",
                    "next_episode": False,
                }
            ],
        )
        self.assertEqual(
            harness.calls_for("rest_command.host_kodi_media_play"),
            [
                {
                    "content_key": "movie:example:2012",
                    "torrent_hash": HASH,
                    "asset_id": ASSET,
                    "expected_power_intent_revision": REVISION_EPOCH + ":8",
                }
            ],
        )

    def test_torrent_card_delegates_exact_identity_before_power(self) -> None:
        harness = ScriptHarness()
        harness.run(
            "transmission_play_torrent",
            {
                "id": 11,
                "torrent_hash": HASH,
                "name": "Example",
                "download_dir": "/downloads",
            },
        )
        self.assertEqual(
            harness.calls[0],
            (
                "rest_command.host_kodi_media_select",
                {
                    "media_type": "auto",
                    "next_episode": False,
                    "torrent_id": 11,
                    "torrent_hash": HASH,
                },
            ),
        )
        self.assertEqual(
            [name for name, _data in harness.calls],
            [
                "rest_command.host_kodi_media_select",
                "ekf_appliances.wake_if_current",
                "script.remote_mode_select_pair",
                "rest_command.host_kodi_media_play",
            ],
        )

    def test_torrent_card_without_identity_cannot_fall_back_to_a_generic_movie(
        self,
    ) -> None:
        harness = ScriptHarness()
        with self.assertRaises(ScriptStoppedError):
            harness.run("transmission_play_torrent", {"name": "Unidentified"})
        self.assertEqual(harness.calls, [])

    def test_empty_or_malformed_selection_never_changes_power(self) -> None:
        responses = [
            {},
            {"status": 409, "content": {"ok": False, "error": "no_completed_media"}},
            {"status": 200, "content": "not-json"},
            {
                "status": 200,
                "content": {
                    "ok": True,
                    "ready": True,
                    "selection": {
                        "content_key": "movie:example",
                        "torrent_hash": HASH,
                    },
                },
            },
        ]
        for response in responses:
            with self.subTest(response=response):
                harness = ScriptHarness()
                harness.select_response = response
                with self.assertRaises(ScriptStoppedError):
                    harness.run(
                        "transmission_play_torrent", {"id": 11, "torrent_hash": HASH}
                    )
                self.assertEqual(
                    harness.calls_for("script.remote_mode_select_pair"), []
                )
                self.assertEqual(
                    harness.calls_for("ekf_appliances.wake_if_current"), []
                )
                self.assertEqual(harness.physical_wakes, 0)
                self.assertEqual(
                    harness.calls_for("rest_command.host_kodi_media_play"), []
                )

    def test_old_projector_without_revision_stops_before_power(self) -> None:
        harness = ScriptHarness()
        harness.attributes.pop("power_intent_revision")
        with self.assertRaises(ScriptStoppedError):
            harness.run("kodi_movie_on_projector")
        self.assertEqual(harness.calls_for("script.remote_mode_select_pair"), [])
        self.assertEqual(harness.calls_for("ekf_appliances.wake_if_current"), [])
        self.assertEqual(harness.physical_wakes, 0)
        self.assertEqual(harness.calls_for("rest_command.host_kodi_media_play"), [])

    def test_cancellation_during_readiness_never_calls_media_play(self) -> None:
        harness = ScriptHarness()
        harness.wait_hook = lambda state: state.attributes.update(
            power_intent_revision=REVISION_EPOCH + ":9",
            last_power_intent=False,
        )
        with self.assertRaises(ScriptStoppedError):
            harness.run("kodi_series_on_projector")
        self.assertEqual(harness.calls_for("rest_command.host_kodi_media_play"), [])

    def test_missing_hdmi_readiness_never_calls_media_play(self) -> None:
        harness = ScriptHarness()
        harness.wait_hook = lambda state: state.states.update(
            {"binary_sensor.projector_hdmi_connected": "off"}
        )
        with self.assertRaises(ScriptStoppedError):
            harness.run("kodi_movie_on_projector")
        self.assertEqual(harness.calls_for("rest_command.host_kodi_media_play"), [])

    def test_mismatched_playback_asset_is_reported_as_failure(self) -> None:
        harness = ScriptHarness()
        harness.play_response["content"]["selection"]["asset_id"] = HASH + ":8"
        with self.assertRaises(ScriptStoppedError):
            harness.run("kodi_movie_on_projector")

    def test_hash_scoped_selection_cannot_power_for_a_different_torrent(self) -> None:
        harness = ScriptHarness()
        with self.assertRaises(ScriptStoppedError):
            harness.run(
                "transmission_play_torrent", {"id": 11, "torrent_hash": "b" * 40}
            )
        self.assertEqual(harness.calls_for("script.remote_mode_select_pair"), [])
        self.assertEqual(harness.calls_for("ekf_appliances.wake_if_current"), [])
        self.assertEqual(harness.physical_wakes, 0)
        self.assertEqual(harness.calls_for("rest_command.host_kodi_media_play"), [])

    def test_off_during_pending_selection_cancels_before_any_wake(self) -> None:
        harness = ScriptHarness()

        def off_during_selection(state: ScriptHarness) -> None:
            state.attributes.update(
                power_intent_revision=REVISION_EPOCH + ":8",
                last_power_intent=False,
            )
            state.states["media_player.projector"] = "off"

        harness.select_hook = off_during_selection
        with self.assertRaises(ScriptStoppedError):
            harness.run("kodi_movie_on_projector")
        self.assertEqual(harness.calls_for("script.remote_mode_select_pair"), [])
        self.assertEqual(harness.calls_for("ekf_appliances.wake_if_current"), [])
        self.assertEqual(harness.calls_for("rest_command.host_kodi_media_play"), [])
        self.assertFalse(harness.attributes["last_power_intent"])
        self.assertEqual(harness.physical_wakes, 0)

    def test_off_after_precheck_is_refused_by_atomic_wake(self) -> None:
        harness = ScriptHarness()

        require_service = harness.require_service

        def off_before_wake(action: str) -> None:
            require_service(action)
            if action != "ekf_appliances.wake_if_current":
                return
            harness.attributes.update(
                power_intent_revision=REVISION_EPOCH + ":8",
                last_power_intent=False,
            )
            harness.states["media_player.projector"] = "off"

        harness.require_service = off_before_wake
        with self.assertRaises(ScriptStoppedError):
            harness.run("kodi_series_on_projector")
        self.assertEqual(
            harness.calls_for("ekf_appliances.wake_if_current"),
            [{"expected_revision": REVISION_EPOCH + ":7", "route_focus": True}],
        )
        self.assertEqual(harness.physical_wakes, 0)
        self.assertEqual(harness.calls_for("rest_command.host_kodi_media_play"), [])
        self.assertFalse(harness.attributes["last_power_intent"])

    def test_later_off_on_during_wake_cannot_authorize_previous_play(self) -> None:
        harness = ScriptHarness()

        def later_off_on(state: ScriptHarness) -> None:
            state.attributes.update(
                power_intent_revision=REVISION_EPOCH + ":10",
                last_power_intent=True,
            )

        harness.after_wake_hook = later_off_on
        with self.assertRaises(ScriptStoppedError):
            harness.run("kodi_movie_on_projector")
        self.assertEqual(harness.physical_wakes, 1)
        self.assertEqual(harness.calls_for("rest_command.host_kodi_media_play"), [])

    def test_duplicate_play_cannot_wait_through_later_off_and_wake(self) -> None:
        harness = ScriptHarness()

        def duplicate_then_off(state: ScriptHarness) -> None:
            state.select_hook = None
            state.run("kodi_movie_on_projector")
            state.attributes.update(
                power_intent_revision=REVISION_EPOCH + ":8",
                last_power_intent=False,
            )
            state.states.update(
                {
                    "media_player.projector": "off",
                    "binary_sensor.projector_hdmi_connected": "off",
                }
            )

        harness.select_hook = duplicate_then_off
        with self.assertRaises(ScriptStoppedError):
            harness.run("transmission_play_torrent", {"id": 11, "torrent_hash": HASH})
        self.assertEqual(harness.physical_wakes, 0)
        self.assertEqual(harness.calls_for("ekf_appliances.wake_if_current"), [])
        self.assertEqual(harness.calls_for("rest_command.host_kodi_media_play"), [])

    def test_missing_native_wake_prerequisite_stops_before_power(
        self,
    ) -> None:
        for service in (
            ("ekf_appliances", "wake_if_current"),
            ("script", "remote_mode_select_pair"),
        ):
            with self.subTest(service=service):
                harness = ScriptHarness()
                harness.available_services.remove(service)
                if service == ("script", "remote_mode_select_pair"):
                    harness.states.pop("script.remote_mode_select_pair")
                with self.assertRaises(ScriptStoppedError):
                    harness.run("kodi_movie_on_projector")
                self.assertEqual(harness.physical_wakes, 0)
                self.assertEqual(
                    harness.calls_for("script.remote_mode_select_pair"), []
                )
                self.assertEqual(
                    harness.calls_for("rest_command.host_kodi_media_play"), []
                )

    def test_unsupported_wake_response_never_changes_routing(self) -> None:
        """Model HA refusing return_response before dispatching an older service."""
        harness = ScriptHarness()

        def unsupported_response(
            step: dict[str, Any],
            _data: dict[str, Any],
            _context: dict[str, Any],
        ) -> None:
            self.assertEqual(step["response_variable"], "wake_response")
            message = "Service does not support response data"
            raise ScriptStoppedError(message)

        harness.guarded_wake_step = unsupported_response
        with self.assertRaisesRegex(ScriptStoppedError, "does not support response"):
            harness.run("kodi_movie_on_projector")
        self.assertEqual(harness.physical_wakes, 0)
        self.assertEqual(harness.calls_for("script.remote_mode_select_pair"), [])
        self.assertEqual(harness.calls_for("rest_command.host_kodi_media_play"), [])
        self.assertEqual(
            [action for action, _ in harness.calls],
            ["rest_command.host_kodi_media_select"],
        )

    def test_unavailable_route_entity_refuses_power(self) -> None:
        """A missing or unavailable dependency cannot precede physical wake."""
        for state in (None, "unknown", "unavailable"):
            with self.subTest(state=state):
                harness = ScriptHarness()
                if state is None:
                    harness.states.pop("script.remote_mode_select_pair")
                else:
                    harness.states["script.remote_mode_select_pair"] = state
                with self.assertRaises(ScriptStoppedError):
                    harness.run("kodi_movie_on_projector")
                self.assertEqual(harness.physical_wakes, 0)
                self.assertEqual(
                    harness.calls_for("script.remote_mode_select_pair"), []
                )
                self.assertEqual(
                    harness.calls_for("rest_command.host_kodi_media_play"), []
                )

    def canonical_alias_harness(self) -> ScriptHarness:
        harness = ScriptHarness()
        harness.play_response["content"]["selection"].update(
            content_key="movie:tmdb:123",
            content_aliases=[harness.selected["content_key"]],
        )
        return harness

    def test_canonical_content_alias_confirms_the_exact_requested_asset(self) -> None:
        harness = self.canonical_alias_harness()
        harness.run("kodi_movie_on_projector")
        requests = harness.calls_for("rest_command.host_kodi_media_play")
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]["content_key"], harness.selected["content_key"])
        self.assertEqual(requests[0]["torrent_hash"], HASH)
        self.assertEqual(requests[0]["asset_id"], ASSET)
        self.assertEqual(
            requests[0]["expected_power_intent_revision"], REVISION_EPOCH + ":8"
        )

    def test_content_alias_requires_a_matching_typed_collection(self) -> None:
        original = "movie:example:2012"
        for aliases in (
            original,
            {original: True},
            None,
            7,
            [],
            ["movie:unrelated"],
            [1, 2],
        ):
            with self.subTest(aliases=aliases):
                harness = self.canonical_alias_harness()
                harness.play_response["content"]["selection"]["content_aliases"] = (
                    aliases
                )
                with self.assertRaises(ScriptStoppedError):
                    harness.run("kodi_movie_on_projector")

    def test_content_alias_cannot_change_the_requested_torrent_hash(self) -> None:
        harness = self.canonical_alias_harness()
        harness.play_response["content"]["selection"]["torrent_hash"] = "b" * 40
        with self.assertRaises(ScriptStoppedError):
            harness.run("kodi_movie_on_projector")

    def test_content_alias_cannot_change_the_requested_asset(self) -> None:
        harness = self.canonical_alias_harness()
        harness.play_response["content"]["selection"]["asset_id"] = HASH + ":99"
        with self.assertRaises(ScriptStoppedError):
            harness.run("kodi_movie_on_projector")

    def test_content_alias_requires_a_nonempty_string_canonical_key(self) -> None:
        for canonical in ("", None, 7, [], {}):
            with self.subTest(canonical=canonical):
                harness = self.canonical_alias_harness()
                harness.play_response["content"]["selection"]["content_key"] = canonical
                with self.assertRaises(ScriptStoppedError):
                    harness.run("kodi_movie_on_projector")

    def test_reused_numeric_id_without_captured_hash_never_selects_replacement(
        self,
    ) -> None:
        """Reject a stale legacy card before lookup, routing, wake or playback."""
        with tempfile.TemporaryDirectory(prefix="ha-playback-id-") as directory:
            original = Path(directory) / "MovieA.mkv"
            self.assertFalse(original.exists())
            harness = ScriptHarness()
            replacement = {
                "content_key": "movie:replacement:2026",
                "torrent_hash": "b" * 40,
                "asset_id": "b" * 40 + ":0",
            }
            harness.select_response["content"]["selection"] = replacement
            harness.play_response["content"]["selection"] = replacement
            with self.assertRaisesRegex(ScriptStoppedError, "Обновите карточку"):
                harness.run(
                    "transmission_play_torrent",
                    {"id": 7, "name": original.name, "download_dir": directory},
                )
            self.assertEqual(harness.calls, [])
            self.assertEqual(harness.physical_wakes, 0)


if __name__ == "__main__":
    unittest.main()
