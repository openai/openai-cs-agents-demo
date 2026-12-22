"""Model choices are read once when the backend starts."""

import os

from agents import ModelSettings
from agents.models import get_default_model_settings
from openai.types.shared import Reasoning

_LUNA = "gpt-6-luna"
AGENT_MODEL = os.getenv("OPENAI_AGENT_MODEL", "").strip() or "gpt-5.2"
GUARDRAIL_MODEL = os.getenv("OPENAI_GUARDRAIL_MODEL", "").strip() or _LUNA


def guardrail_settings() -> ModelSettings:
    # Both classifiers block the first response. Luna defaults to medium reasoning.
    if GUARDRAIL_MODEL == _LUNA:
        return ModelSettings(reasoning=Reasoning(effort="none"), verbosity="low")
    return get_default_model_settings(GUARDRAIL_MODEL)
