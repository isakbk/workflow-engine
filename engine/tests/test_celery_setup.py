import importlib

import pytest
from django.conf import settings

import conf.settings as conf_settings


@pytest.fixture
def restore_settings_module(monkeypatch):
    yield
    monkeypatch.undo()
    importlib.reload(conf_settings)


def test_celery_app_is_exposed_by_conf_package():
    from conf import celery_app
    from conf.celery import app

    assert celery_app is app
    assert app.main == "conf"


def test_django_settings_have_a_broker_url():
    assert isinstance(settings.CELERY_BROKER_URL, str)
    assert settings.CELERY_BROKER_URL


def test_broker_url_comes_from_environment(monkeypatch, restore_settings_module):
    monkeypatch.setenv("CELERY_BROKER_URL", "redis://example-host:6379/9")
    reloaded = importlib.reload(conf_settings)
    assert reloaded.CELERY_BROKER_URL == "redis://example-host:6379/9"


def test_default_broker_url_when_environment_is_missing(
    monkeypatch, restore_settings_module
):
    monkeypatch.delenv("CELERY_BROKER_URL", raising=False)
    reloaded = importlib.reload(conf_settings)
    assert reloaded.CELERY_BROKER_URL == "redis://localhost:6379/0"


def test_engine_tasks_are_registered():
    from conf.celery import app

    import engine.tasks  # noqa: F401

    assert "engine.run_task_run" in app.tasks
    assert "engine.execute_workflow_run" in app.tasks


def test_eager_mode_is_on_only_when_environment_says_one(
    monkeypatch, restore_settings_module
):
    monkeypatch.setenv("CELERY_TASK_ALWAYS_EAGER", "1")
    reloaded = importlib.reload(conf_settings)
    assert reloaded.CELERY_TASK_ALWAYS_EAGER is True


def test_eager_mode_is_off_by_default(monkeypatch, restore_settings_module):
    monkeypatch.delenv("CELERY_TASK_ALWAYS_EAGER", raising=False)
    reloaded = importlib.reload(conf_settings)
    assert reloaded.CELERY_TASK_ALWAYS_EAGER is False