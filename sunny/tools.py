"""Tools Sunny can use, and the checks that run before any of them does.

Each tool has a JSON schema (sent to the model) and a Python function. Before a call runs:
1. its arguments are checked against the schema (the model's output is untrusted);
2. tools marked ``risky`` (opening apps, changing system settings, deleting things) need a spoken "yes" first.
"""
from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

_TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool, "array": list, "object": dict}


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict[str, dict[str, Any]]
    func: Callable[..., Any]
    required: list[str] = field(default_factory=list)
    risky: bool = False

    def schema(self) -> dict[str, Any]:
        return {"type": "object", "properties": self.parameters, "required": self.required,
                "additionalProperties": False}

    def validate(self, args: Any) -> str | None:
        """Return a problem description, or None if the arguments are usable."""
        if not isinstance(args, dict):
            return "arguments must be an object"
        for key in self.required:
            if key not in args:
                return f"missing required argument '{key}'"
        for key, value in args.items():
            spec = self.parameters.get(key)
            if spec is None:
                return f"unknown argument '{key}'"
            expected = _TYPES.get(spec.get("type", ""))
            bool_as_number = spec.get("type") != "boolean" and isinstance(value, bool)
            if expected and (not isinstance(value, expected) or bool_as_number):
                return f"argument '{key}' should be {spec['type']}"
            if "enum" in spec and value not in spec["enum"]:
                return f"argument '{key}' must be one of {spec['enum']}"
            if spec.get("type") in ("integer", "number"):
                if "minimum" in spec and value < spec["minimum"] or "maximum" in spec and value > spec["maximum"]:
                    return f"argument '{key}' is out of range"
        return None


@dataclass
class ToolResult:
    content: str
    is_error: bool = False


Confirm = Callable[[str], bool]


class Toolbox:
    def __init__(self, tools: list[Tool] | None = None):
        self._tools: dict[str, Tool] = {}
        for t in tools or []:
            self.add(t)

    def add(self, tool: Tool) -> None:
        if tool.name in self._tools:
            raise ValueError(f"duplicate tool {tool.name}")
        self._tools[tool.name] = tool

    def __contains__(self, name: str) -> bool:
        return name in self._tools

    def names(self) -> list[str]:
        return sorted(self._tools)

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def run(self, name: str, args: Any, confirm: Confirm) -> ToolResult:
        tool = self._tools.get(name)
        if tool is None:
            return ToolResult(f"No tool called '{name}'.", is_error=True)
        problem = tool.validate(args)
        if problem:
            return ToolResult(f"Invalid arguments: {problem}", is_error=True)
        if tool.risky and not confirm(describe(tool, args)):
            return ToolResult("The user said no, so this was not done.", is_error=True)
        try:
            out = tool.func(**args)
        except Exception as exc:  # report the failure to the model instead of crashing the conversation
            logger.exception("tool %s failed", name)
            return ToolResult(f"{name} failed: {exc}", is_error=True)
        return ToolResult(out if isinstance(out, str) else json.dumps(out, ensure_ascii=False, default=str))


def describe(tool: Tool, args: dict[str, Any]) -> str:
    """A short spoken description of a risky action, for the confirmation question."""
    detail = ", ".join(f"{k} {v}" for k, v in args.items())
    return f"{tool.name.replace('_', ' ')}" + (f" ({detail})" if detail else "")
