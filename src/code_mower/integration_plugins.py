"""Optional CLI integrations, discoverable without importing their implementations."""

import importlib
from collections.abc import Callable
from dataclasses import dataclass

# Cloud-first v2.0 workflows can run without the local Board LaunchAgent daemon.
LEGACY_LOCAL_DAEMON_ASSUMPTIONS_RETIRED: bool = True


class IntegrationPluginUnavailableError(RuntimeError):
    def __init__(self, plugin_name: str, command: str, module_path: str, optional_extra: str) -> None:
        self.plugin_name = plugin_name
        self.command = command
        self.module_path = module_path
        self.optional_extra = optional_extra
        super().__init__(
            f"Optional integration {plugin_name!r} unavailable for {command!r} ({module_path}). "
            f"Install or repair the {optional_extra!r} integration and its dependencies."
        )


def _nonempty_strings(values: tuple[str, ...]) -> bool:
    return isinstance(values, tuple) and bool(values) and all(
        isinstance(value, str) and value.strip() for value in values
    )


@dataclass(frozen=True)
class IntegrationPluginSpec:
    name: str
    commands: tuple[str, ...]
    module_path: str
    entrypoint: str
    description: str
    optional_extra: str
    command_targets: tuple[tuple[str, str, str], ...] = ()

    def __post_init__(self) -> None:
        fields = self.name, self.module_path, self.entrypoint, self.description, self.optional_extra
        if not _nonempty_strings(fields):
            raise ValueError("Plugin metadata must contain non-empty strings")
        if not _nonempty_strings(self.commands) or len(set(self.commands)) != len(self.commands):
            raise ValueError("Expected a non-empty tuple of unique command names")
        if not isinstance(self.command_targets, tuple):
            raise ValueError("command_targets must be a tuple")
        seen = set()
        for target in self.command_targets:
            if not _nonempty_strings(target) or len(target) != 3:
                raise ValueError("Expected a (command, module_path, entrypoint) tuple")
            if target[0] not in self.commands or target[0] in seen:
                raise ValueError(f"Unknown or duplicate command target: {target[0]}")
            seen.add(target[0])

    def target_for_command(self, command: str) -> tuple[str, str]:
        if command not in self.commands:
            raise KeyError(command)
        for name, module, entrypoint in self.command_targets:
            if name == command:
                return module, entrypoint
        return self.module_path, self.entrypoint


INTEGRATION_PLUGINS: tuple[IntegrationPluginSpec, ...] = (
    IntegrationPluginSpec(
        "slack", ("slack",), "code_mower.slack_setup", "main",
        "Set up private Slack notifications.", "slack",
    ),
    IntegrationPluginSpec(
        "jira", ("tracker",), "code_mower.jira_mutations", "main",
        "Plan and apply Jira Cloud updates.", "jira",
    ),
    IntegrationPluginSpec(
        "graphify", ("context-graph", "context-packs"), "code_mower.context_graph_command", "main",
        "Build local repository graphs and context packs.", "graphify",
        (("context-packs", "code_mower.code_mower_context_packs", "main"),),
    ),
    IntegrationPluginSpec(
        "campaigns",
        ("cloud", "calibration", "release", "builder-experiment", "telemetry",
         "productivity", "reviewer-metrics"),
        "code_mower.cloud", "main",
        "Run benchmark campaigns, qualify releases and report metrics.", "campaigns",
        (
            ("calibration", "code_mower.code_mower_calibration", "main"),
            ("release", "code_mower.release_qualify", "main"),
            ("builder-experiment", "code_mower.builder_experiment", "main"),
            ("telemetry", "code_mower.code_mower_telemetry", "main"),
            ("productivity", "code_mower.productivity_report", "main"),
            ("reviewer-metrics", "code_mower.reviewer_metrics", "main"),
        ),
    ),
)
OPTIONAL_INTEGRATION_COMMANDS: tuple[str, ...] = tuple(
    command for plugin in INTEGRATION_PLUGINS for command in plugin.commands
)


def list_integration_plugins() -> tuple[IntegrationPluginSpec, ...]:
    return INTEGRATION_PLUGINS


def resolve_plugin_for_command(command: str) -> IntegrationPluginSpec | None:
    return next((plugin for plugin in INTEGRATION_PLUGINS if command in plugin.commands), None)


def load_integration_handler(command: str) -> Callable[[list[str]], int]:
    plugin = resolve_plugin_for_command(command)
    if plugin is None:
        raise KeyError(command)
    module_path, entrypoint = plugin.target_for_command(command)
    error_args = plugin.name, command, module_path, plugin.optional_extra
    try:
        module = importlib.import_module(module_path)
    except ImportError as exc:
        raise IntegrationPluginUnavailableError(*error_args) from exc
    handler = getattr(module, entrypoint, None)
    if not callable(handler):
        raise IntegrationPluginUnavailableError(*error_args)
    return handler
