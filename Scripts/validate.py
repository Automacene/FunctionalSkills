"""Check every functional skill against the layout, and run its examples against its handler.

Reports rather than throwing, so the whole corpus is checked in one pass. Exits non-zero when anything failed, so it
works as a build step. Examples run in-process with a stand-in for nuclio's context and event, so no nuclio is needed.

It also checks each package name a skill's build gives `pip install` against PyPI, so a made-up name (one an AI
invented, which someone may have registered since: slopsquatting) fails the build instead of being installed. A name
PyPI does not have fails; so does one whose first release is under PACKAGE_MIN_DAYS days old, unless
trusted-packages.txt names it; one with fewer than PACKAGE_MIN_RELEASES releases is a warning. When PyPI cannot be
reached, a name trusted-packages.txt lists passes with a warning and any other fails. --offline skips the check.

What it does not check, each reported as a warning or left alone: requirements files, editable installs, URLs and
paths (warnings); names installed with -i/--index-url/--extra-index-url (warnings: another index serves them);
the dependencies of what is installed, and the version a specifier picks (a new release of a known name passes).

    python3 Scripts/validate.py [--quiet] [--offline] [Skills/<category>/<skill> ...]
"""
import datetime
import importlib.util
import json
import pathlib
import re
import shlex
import sys
import urllib.error
import urllib.request
import yaml

sys.dont_write_bytecode = True  # importing a skill to run its examples leaves no __pycache__ in Skills/

ROOT = pathlib.Path(__file__).resolve().parent.parent
SKILLS = ROOT / "Skills"

NAME = re.compile(r"^[a-z][a-z0-9_]{0,61}[a-z0-9]$")   # nuclio function names; _ keeps them apart from topics
SEMVER = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")
TYPES = {"string", "integer", "number", "boolean", "array", "object"}
PYPI = "https://pypi.org/pypi/{}/json"
PACKAGE_MIN_DAYS = 90       # a package younger than this is how a squatted name looks
PACKAGE_MIN_RELEASES = 3
TRUSTED = ROOT / "trusted-packages.txt"   # names a person checked by hand, one a line; # starts a comment
EXTENSIONS = {"python": ".py", "golang": ".go", "nodejs": ".js", "shell": ".sh", "ruby": ".rb", "java": ".java"}


class Response:
    def __init__(self, body=None, headers=None, content_type="text/plain", status_code=200):
        self.body, self.headers, self.content_type, self.status_code = body, headers or {}, content_type, status_code


class Logger:
    def __getattr__(self, name):
        return lambda *args, **kwargs: None


class Context:
    Response = Response
    logger = Logger()
    user_data = type("UserData", (), {})()


class Event:
    def __init__(self, body):
        self.body, self.headers, self.method, self.path = body, {"Content-Type": "application/json"}, "POST", "/"


def check_fields(fields, where, problems):
    names = set()
    for field in fields or []:
        name = field.get("name")
        if not name:
            problems.append(f"{where}: a field has no name")
            continue
        if name in names:
            problems.append(f"{where}: {name} appears twice")
        names.add(name)
        if field.get("type") not in TYPES:
            problems.append(f"{where}.{name}: type {field.get('type')!r} is not one of {sorted(TYPES)}")
        if not field.get("description"):
            problems.append(f"{where}.{name}: no description")
    return names


def normalized(name):
    """A package name as PyPI compares names (PEP 503)."""
    return re.sub(r"[-_.]+", "-", name).lower()


def pip_packages(command):
    """The package names a command's `pip install`s name, and what they install that is not a name (URLs, paths,
    requirements files)."""
    try:
        words = shlex.split(command)
    except ValueError:
        return [], [command]
    names, others = [], []
    segment = []
    for word in words + [";"]:
        if word not in ("&&", ";", "||", "|"):
            segment.append(word)
            continue
        for start, w in enumerate(segment):
            if w == "install" and start and segment[start - 1].rsplit("/", 1)[-1] in ("pip", "pip3"):
                _pip_arguments(segment[start + 1:], names, others)
                break
        segment = []
    return names, others


# pip install's options that take a value (pip 24): the value is not a package name
TAKES_VALUE = {"-c", "--constraint", "-t", "--target", "--prefix", "--root", "--platform", "--python-version",
               "--implementation", "--abi", "--progress-bar", "--trusted-host", "--src", "--cache-dir",
               "--only-binary", "--no-binary", "--upgrade-strategy", "--timeout", "--retries", "--proxy", "--log",
               "--log-file", "--cert", "--client-cert", "--python", "--config-settings", "-C", "--report",
               "--global-option", "--exists-action", "--keyring-provider", "--use-feature", "--use-deprecated",
               "--resume-retries", "--group"}
NOT_A_NAME = {"-r", "--requirement", "-e", "--editable", "-f", "--find-links"}
# what follows installs something this check does not read: reported, not checked
OTHER_INDEX = {"-i", "--index-url", "--extra-index-url"}
# names then come from another index too, which PyPI says nothing of: reported, and not asked of PyPI


def _pip_arguments(words, names, others):
    named = []
    words = iter(words)
    for word in words:
        if word.startswith("-"):
            option = word.split("=", 1)[0]
            if option in NOT_A_NAME or option in OTHER_INDEX:
                others.append(word if "=" in word else f"{word} {next(words, '')}".strip())
            elif option in TAKES_VALUE and "=" not in word:
                next(words, None)
            continue
        match = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(\[[^\]]*\])?\s*([<>=!~;@].*)?$", word)
        if match and "/" not in word:
            named.append(match.group(1))
        else:
            others.append(word)
    if any(other.split("=", 1)[0].split(" ", 1)[0] in OTHER_INDEX for other in others):
        others.extend(f"{name} (from an index other than PyPI)" for name in named)
    else:
        names.extend(named)


class PyPI:
    """What PyPI says about package names, each asked once a run."""

    def __init__(self):
        self.known, self.trusted = {}, set()
        if TRUSTED.is_file():
            for line in TRUSTED.read_text(encoding="utf-8").splitlines():
                line = line.split("#", 1)[0].strip()
                if line:
                    self.trusted.add(normalized(line))

    def facts(self, name):
        """None when PyPI has no such package; else (first release date, number of releases). Raises OSError."""
        key = normalized(name)
        if key not in self.known:
            try:
                with urllib.request.urlopen(PYPI.format(key), timeout=15) as response:
                    data = json.load(response)
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    raise
                self.known[key] = None
            else:
                uploads = [file["upload_time_iso_8601"] for files in data.get("releases", {}).values()
                           for file in files if file.get("upload_time_iso_8601")]
                releases = sum(1 for files in data.get("releases", {}).values() if files)
                first = min(uploads) if uploads else None
                self.known[key] = (datetime.datetime.fromisoformat(first.replace("Z", "+00:00")) if first else None,
                                   releases)
        return self.known[key]

    def check(self, name, problems, warnings):
        trusted = normalized(name) in self.trusted
        try:
            facts = self.facts(name)
        except OSError as e:
            if trusted:  # vetted already: a machine that cannot reach PyPI still builds it
                warnings.append(f"package {name}: could not ask PyPI ({e}); it is in {TRUSTED.name}")
            else:
                problems.append(f"package {name}: could not ask PyPI ({e}); add it to {TRUSTED.name} once it is "
                                f"checked, or run with --offline to skip this check")
            return
        if facts is None:
            problems.append(f"package {name}: PyPI has no such package (a made-up name? check the spelling)")
            return
        first, releases = facts
        if first is None:
            problems.append(f"package {name}: PyPI has no files for it")
            return
        age = (datetime.datetime.now(datetime.timezone.utc) - first).days
        if age < PACKAGE_MIN_DAYS and not trusted:
            problems.append(f"package {name}: first released {age} days ago; check it is the package meant, "
                            f"then add it to {TRUSTED.name}")
        elif releases < PACKAGE_MIN_RELEASES and not trusted:
            warnings.append(f"package {name}: only {releases} release{'s' if releases != 1 else ''} on PyPI")


def check_packages(spec, pypi, problems, warnings):
    """Every package the build installs with pip, checked against PyPI."""
    for command in (spec.get("build") or {}).get("commands") or []:
        names, others = pip_packages(str(command))
        for other in others:
            warnings.append(f"build installs {other!r}, which is not a package name: not checked")
        for name in names:
            pypi.check(name, problems, warnings)


def run_examples(doc, code_path, problems):
    spec = doc["spec"]
    module_name, function_name = spec["handler"].split(":")
    loader = importlib.util.spec_from_file_location(f"skill_{module_name}", code_path)
    module = importlib.util.module_from_spec(loader)
    try:
        loader.loader.exec_module(module)
    except Exception as e:
        problems.append(f"{code_path.name} will not import: {type(e).__name__}: {e}")
        return
    handler = getattr(module, function_name, None)
    if not callable(handler):
        problems.append(f"{code_path.name} has no {function_name}()")
        return
    for index, example in enumerate(spec.get("examples") or [], 1):
        try:
            reply = handler(Context(), Event(json.dumps(example.get("input", {})).encode()))
        except Exception as e:
            problems.append(f"example {index} raised {type(e).__name__}: {e}")
            continue
        status = getattr(reply, "status_code", 200)
        body = getattr(reply, "body", reply)
        if status != example.get("status", 200):
            problems.append(f"example {index}: status {status}, expected {example.get('status', 200)}")
        if "output" in example:
            try:
                got = json.loads(body) if isinstance(body, (str, bytes)) else body
            except ValueError:
                got = body
            if got != example["output"]:
                problems.append(f"example {index}: returned {got!r}, expected {example['output']!r}")


def check(config, pypi=None, warnings=None):
    """Everything wrong with one skill, as a list of sentences. With pypi, its build's packages are checked too, and
    what is doubtful but not wrong goes to warnings."""
    problems = []
    warnings = [] if warnings is None else warnings
    try:
        doc = yaml.safe_load(config.read_text(encoding="utf-8"))
    except Exception as error:
        return [f"will not parse: {error}"]
    if not isinstance(doc, dict):
        return ["is not a mapping"]
    if doc.get("apiVersion") != "nuclio.io/v1beta1" or doc.get("kind") != "NuclioFunction":
        problems.append("is not apiVersion nuclio.io/v1beta1, kind NuclioFunction")

    meta, spec = doc.get("metadata") or {}, doc.get("spec") or {}
    category, skill = config.parent.parent.name, config.parent.name
    name = meta.get("name")
    if not name or not NAME.match(str(name)):
        problems.append(f"metadata.name {name!r} is not lowercase letters, digits and _")
    if name != config.stem:
        problems.append(f"filename {config.stem!r} does not match metadata.name {name!r}")
    if "namespace" in meta:
        problems.append("metadata.namespace is set at deploy time; leave it out")

    labels, annotations = meta.get("labels") or {}, meta.get("annotations") or {}
    if labels.get("automacene.org/category") != category:
        problems.append(f"label automacene.org/category is {labels.get('automacene.org/category')!r}, the folder is {category!r}")
    if labels.get("automacene.org/skill") != skill:
        problems.append(f"label automacene.org/skill is {labels.get('automacene.org/skill')!r}, the folder is {skill!r}")
    if not SEMVER.match(str(labels.get("automacene.org/version", ""))):
        problems.append(f"label automacene.org/version {labels.get('automacene.org/version')!r} is not semver")
    for key in ("automacene.org/title", "automacene.org/authors"):
        if not annotations.get(key):
            problems.append(f"missing annotation {key}")
    if not spec.get("description"):
        problems.append("no spec.description")
    if "build" in spec and ("functionSourceCode" in spec["build"] or "path" in spec["build"]):
        problems.append("spec.build names the code; the code file next to the config is what gets deployed")

    handler, runtime = str(spec.get("handler", "")), str(spec.get("runtime", ""))
    extension = EXTENSIONS.get(runtime.split(":")[0])
    if ":" not in handler:
        problems.append(f"spec.handler {handler!r} is not <module>:<function>")
    if not extension:
        problems.append(f"spec.runtime {runtime!r} is not a known runtime")

    inputs = check_fields(spec.get("inputs"), "spec.inputs", problems)
    check_fields(spec.get("output"), "spec.output", problems)
    for index, example in enumerate(spec.get("examples") or [], 1):
        unknown = set(example.get("input") or {}) - inputs
        if unknown:
            problems.append(f"example {index} sends undeclared inputs: {', '.join(sorted(unknown))}")

    if pypi is not None:
        check_packages(spec, pypi, problems, warnings)

    others = [f for f in config.parent.glob("*.yaml") if f != config]
    if others:
        problems.append(f"more than one config in {skill}/: {', '.join(f.name for f in others)}")
    if ":" in handler and extension:
        code = config.parent / (handler.split(":")[0] + extension)
        if not code.is_file():
            problems.append(f"no {code.name} next to the config")
        elif extension == ".py" and spec.get("examples") and not [p for p in problems if not p.startswith("package ")]:
            run_examples(doc, code, problems)
    return problems


def main(argv):
    quiet = "--quiet" in argv
    pypi = None if "--offline" in argv else PyPI()
    folders = [pathlib.Path(a).resolve() for a in argv if not a.startswith("--")] or [SKILLS]
    configs = sorted(c for folder in folders for c in folder.rglob("*.yaml")
                     if len(c.relative_to(SKILLS).parts) == 3)
    failed = 0
    for config in configs:
        warnings = []
        problems = check(config, pypi, warnings)
        if problems:
            failed += 1
            print(f"✗ {config.relative_to(ROOT)}")
            for problem in problems:
                print(f"    {problem}")
        elif not quiet or warnings:
            print(f"✓ {config.relative_to(ROOT)}")
        for warning in warnings:
            print(f"    warning: {warning}")
    print(f"\n{len(configs) - failed}/{len(configs)} skills pass")
    return 1 if failed or not configs else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
