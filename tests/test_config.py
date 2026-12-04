from pathlib import Path

from clinicos.config import Settings


def test_settings_prefers_routerai_and_reads_application_paths():
    settings = Settings.from_environment(
        {
            "ROUTERAI_API_KEY": "router-key",
            "ROUTERAI_BASE_URL": "https://router.example/v1/",
            "ROUTERAI_MODEL": "router-model",
            "LLM_API_KEY": "generic-key",
            "LLM_BASE_URL": "https://generic.example/v1",
            "LLM_MODEL": "generic-model",
            "CLINICOS_DATA_DIR": "var/clinicos",
            "CLINICOS_FIXTURE_FILE": "fixtures/source.json",
        }
    )

    assert settings.llm_api_key == "router-key"
    assert settings.llm_base_url == "https://router.example/v1"
    assert settings.llm_model == "router-model"
    assert settings.data_dir == Path("var/clinicos")
    assert settings.fixture_file == Path("fixtures/source.json")
    assert "router-key" not in repr(settings)
    assert "router-model" not in repr(settings)


def test_settings_falls_back_to_provider_neutral_llm_values():
    settings = Settings.from_environment(
        {
            "LLM_API_KEY": "generic-key",
            "LLM_BASE_URL": "https://generic.example/v1/",
            "LLM_MODEL": "generic-model",
        }
    )

    assert settings.llm_api_key == "generic-key"
    assert settings.llm_base_url == "https://generic.example/v1"
    assert settings.llm_model == "generic-model"
