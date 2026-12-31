"""validate's reading of pip commands, and its PyPI check without PyPI. Run: python3 -m pytest Scripts"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import validate  # noqa: E402


def test_names_are_read_and_option_values_are_not():
    names, others = validate.pip_packages("pip install --timeout 30 --retries 3 requests==2.31 'pydantic[email]>=2' "
                                          "--only-binary :all: --upgrade-strategy eager numpy && echo done")
    assert names == ["requests", "pydantic", "numpy"] and others == []


def test_what_is_not_a_name_is_reported():
    names, others = validate.pip_packages("pip3 install -r requirements.txt -e ./local https://x.example/a.whl six")
    assert names == ["six"]
    assert others == ["-r requirements.txt", "-e ./local", "https://x.example/a.whl"]


def test_names_from_another_index_are_not_asked_of_pypi():
    names, others = validate.pip_packages("pip install --extra-index-url https://pkgs.example/simple internal-tool")
    assert names == [] and "internal-tool (from an index other than PyPI)" in others


class Unreachable(validate.PyPI):
    def facts(self, name):
        raise OSError("no network")


def test_without_pypi_a_trusted_name_passes_and_another_fails():
    pypi = Unreachable()
    pypi.trusted = {"requests"}
    problems, warnings = [], []
    pypi.check("requests", problems, warnings)
    pypi.check("reqeusts", problems, warnings)
    assert len(warnings) == 1 and "requests" in warnings[0]
    assert len(problems) == 1 and "reqeusts" in problems[0]
