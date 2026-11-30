from pathlib import Path

from django.conf import settings

REQUIRED = {
    "django",
    "djangorestframework",
    "celery",
    "redis",
    "pytest",
    "pytest-django",
}


def read_requirements():
    path = Path(settings.BASE_DIR) / "requirements.txt"
    assert path.exists(), "requirements.txt is missing in the project root"
    return path.read_bytes()


def package_lines():
    text = read_requirements().decode("utf-8")
    lines = [line.strip() for line in text.splitlines()]
    return [line for line in lines if line and not line.startswith("#")]


def test_requirements_file_is_plain_text():
    raw = read_requirements()
    assert not raw.startswith((b"\xff\xfe", b"\xfe\xff", b"\xef\xbb\xbf"))
    assert b"\x00" not in raw
    raw.decode("utf-8")


def test_requirements_lists_runtime_and_test_packages():
    names = {
        line.split("==")[0].strip().lower().replace("_", "-")
        for line in package_lines()
    }
    missing = REQUIRED - names
    assert not missing, f"missing from requirements.txt: {sorted(missing)}"


def test_every_requirement_is_pinned():
    for line in package_lines():
        assert "==" in line, f"not pinned: {line}"