"""A loadable research-module plugin used by tests (not a domain module)."""

from tessera_control.research_models import StrictResearchRequest
from tessera_control.research_modules import ResearchModuleManifest


class ExampleConfig(StrictResearchRequest):
    label: str = "default"


class _Example:
    def manifest(self) -> ResearchModuleManifest:
        return ResearchModuleManifest(
            module_id="tests.example",
            module_version="0.0.1",
            contract_version="1",
            display_name="Example research module",
            interfaces=["MetricVocabulary"],
        )


def manifest() -> ResearchModuleManifest:
    return _Example().manifest()


def config_model() -> type[ExampleConfig]:
    return ExampleConfig
