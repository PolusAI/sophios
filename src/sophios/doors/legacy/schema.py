"""Draft-07 JSON Schema fragment for quarantined 0.0.1 `.wic` workflows."""
from typing import Any

__all__ = ["legacy_schema"]


def legacy_schema() -> dict[str, Any]:
    """Return the Draft-07 JSON Schema for 0.0.1 (`steps:` / `wic:` root) `.wic` documents."""
    step_body: dict[str, Any] = {
        "type": ["object", "null"],
        "properties": {
            "id": {"type": "string"},
            "run": {"type": "string"},
            "in": {"type": "object"},
            "out": {
                "oneOf": [
                    {"type": "array"},
                    {"type": "object"},
                ]
            },
            "scatter": {
                "oneOf": [
                    {"type": "string"},
                    {"type": "array", "items": {"type": "string"}},
                ]
            },
            "scatterMethod": {
                "type": "string",
                "enum": ["dotproduct", "flat_crossproduct", "nested_crossproduct"],
            },
            "wic": {"$ref": "#/$defs/wic_meta"},
        },
        "not": {
            "anyOf": [
                {"required": ["when"]},
                {"required": ["requirements"]},
                {"required": ["hints"]},
            ]
        },
    }
    return {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "title": "Sophios 0.0.1 Legacy Workflow",
        "type": "object",
        "anyOf": [{"required": ["steps"]}, {"required": ["wic"]}],
        "not": {
            "anyOf": [
                {"required": ["workflow"]},
                {"required": ["tool"]},
                {"required": ["requirements"]},
                {"required": ["hints"]},
            ]
        },
        "properties": {
            "inputs": {"type": "object"},
            "outputs": {"type": "object"},
            "steps": {
                "oneOf": [
                    {
                        "type": "array",
                        "items": {
                            "oneOf": [
                                {"type": "string"},
                                {"type": "object"},
                            ]
                        },
                    },
                    {
                        "type": "object",
                        "additionalProperties": step_body,
                    },
                ]
            },
            "wic": {"$ref": "#/$defs/wic_meta"},
            "$namespaces": {"type": "object", "additionalProperties": {"type": "string"}},
            "$schemas": {"type": "array", "items": {"type": "string"}},
            "cwlVersion": {"type": "string"},
            "class": {"type": "string"},
            "label": {"type": "string"},
            "doc": {"type": "string"},
        },
        "$defs": {
            "wic_meta": {
                "type": "object",
                "properties": {
                    "namespace": {"type": "string"},
                    "implementation": {"type": "string"},
                    "default_implementation": {"type": "string"},
                    "implementations": {"type": "object"},
                    "inlineable": {"type": "boolean"},
                    "graphviz": {"type": "object"},
                    "backend": {"type": "string"},
                    "steps": {"type": "object"},
                },
            }
        },
    }
