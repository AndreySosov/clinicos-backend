from pathlib import Path

from config import Settings


def test_settings_uses_provider_neutral_values_and_reads_application_paths():
    settings = Settings.from_environment(
        {
            "LLM_API_KEY": "generic-key",
            "LLM_BASE_URL": "https://generic.example/v1",
            "LLM_MODEL": "generic-model",
            "ROUTERAI_API_KEY": "ignored-legacy-key",
            "ROUTERAI_BASE_URL": "https://ignored.example/v1",
            "ROUTERAI_MODEL": "ignored-legacy-model",
            "CLINICOS_DATA_DIR": "var/clinicos",
            "CLINICOS_FIXTURE_FILE": "fixtures/source.json",
        }
    )

    assert settings.llm_api_key == "generic-key"
    assert settings.llm_base_url == "https://generic.example/v1"
    assert settings.llm_model == "generic-model"
    assert settings.data_dir == Path("var/clinicos")
    assert settings.fixture_file == Path("fixtures/source.json")
    assert "generic-key" not in repr(settings)
    assert "generic-model" not in repr(settings)


def test_settings_defaults_to_routerai_openai_compatible_endpoint():
    settings = Settings.from_environment({})

    assert settings.llm_api_key == ""
    assert settings.llm_base_url == "https://routerai.ru/api/v1"
    assert settings.llm_model == ""
