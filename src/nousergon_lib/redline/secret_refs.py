"""Which secrets a file hands to whoever reads it, by name.

A service, a container or an agent gets a secret where its settings name one: a key under ``secrets:``, a parameter
path, an SSM prefix, a systemd credential. :func:`new_secrets` compares those names and their places in two versions, so that a
new name, or an old one at a new place, reads as access that wasn't there before.

A place counts, not only a name: a file can already name a secret for one reader and give it to a second one.
"""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Iterator
from typing import NamedTuple, cast

import yaml

#: Files that settings, units and deployments are written in. Code gets its names from one of them.
SETTING_SUFFIXES = (".yaml", ".yml", ".json", ".toml", ".tf", ".hcl", ".tfvars", ".conf", ".env", ".ini", ".cfg",
                    ".properties", ".service", ".socket", ".timer", ".sh", ".template")
_DATA_SUFFIXES = (".yaml", ".yml", ".json", ".toml")
#: Files that hand a service its variables: a variable that such a file names reaches the service.
_VARIABLE_SUFFIXES = (".service", ".socket", ".timer", ".conf", ".env")

#: A key that holds secrets, by the last word of its name: `secrets`, `edge_secrets`, `credentials`.
_HOLDS = {"secret", "secrets", "credential", "credentials"}
#: A key whose value is a secret's name when it is a path: `dsn_parameter`, `ssm_prefix`.
_NAMES = {"parameter", "parameters", "ssm"}
#: An absolute path, of a parameter store or a file, and no tail of a URL, a variable or a longer path.
_PATH = re.compile(r"(?:(?<![\w./:$}~*-])|(?<=ssm:)|(?<=ssm-secure:))/(?:[\w.-]+/)*[\w.-]*(?![\w*{])")
#: One whose own name says that it is a secret, whichever key holds it.
_TELLS = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+|(?i:.*(?:secret|token|password|passwd|credential|dsn|(?:^|[_-])pat$"
                    r"|(?:api|private|access|app|signing|consumer|tts)[_-]?key|database[_-]url))")
#: A file on a machine that holds a secret: something under `/run/box-secrets/`, `/run/credentials/`.
_KEPT = re.compile(r"(?<![\w./-])/(?:[\w.-]+/)*[\w.-]*(?:secrets?|credentials?)\b[\w.-]*(?:/[\w.-]*)*")
#: A name that speaks of a secret: `credential_secret`, `GITHUB_TOKEN_FILE`.
_ABOUT = {"secret", "secrets", "credential", "credentials", "key", "keys", "token", "password", "dsn", "pat"}
#: The last word of a key whose value is the variable that a secret comes in: `router_key_env: CONSUMER_A`.
_HOLDS_VARIABLE = {"env", "secret", "secrets", "credential", "credentials"}
_VARIABLE = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+")
_WORD = re.compile(r"(?<![\w/.-])[A-Z][A-Z0-9_]*(?![\w/-])(?!=\d+\s*$)")
#: `CREDENTIAL_SECRET=CONSUMER_A`
_SET = re.compile(r"([A-Z][A-Z0-9_]*)=([A-Z][A-Z0-9_]*)(?![\w/.-])")
#: Keys that only people read.
_PROSE = {"description", "comment", "note", "notes", "title", "summary", "reason"}
#: A unit's file of variables. The one that a release brings along names its secrets itself; any other can hold them.
_ENV_FILE = re.compile(r"(?:^\s*EnvironmentFile\s*=\s*-?|\s--env-file[ =])(?!\S*/current/)(\S+)")
#: `SetCredential=` holds the value itself after the colon, so only its name is taken.
_LOAD = re.compile(r"^\s*(?:(?:Load|Import)Credential(?:Encrypted)?\s*=\s*(\S+)|SetCredential(?:Encrypted)?\s*=\s*([^\s:]+))")
_LINE_KEY = re.compile(r"""^\s*(?:export\s+|-\s+)?["']?([A-Za-z_][\w.-]*)["']?\s*[:=]""")
_ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]*")


def _last(key: str) -> str:
    words = [w for w in re.split(r"[_.\-\s]+", re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key).lower()) if w]
    return words[-1] if words else ""


def _named(text: str, *, any_path: bool) -> list[str]:
    paths = [m.group(0) for m in _PATH.finditer(text) if m.group(0).strip("/")]
    if not any_path:
        paths = [p for p in paths if p.count("/") > 1 and _TELLS.fullmatch(p.rsplit("/", 1)[-1])]
    return paths + [m.group(0) for m in _KEPT.finditer(text)]


def _about(key: str) -> bool:
    return bool(_ABOUT & set(re.split(r"[_.\-]+", key.lower())))


def _is_variable(key: str, value: str) -> bool:
    """Whether ``value`` is the variable that a secret comes in, as ``key`` says."""
    return bool(_VARIABLE.fullmatch(value)) and _about(key) and (_last(key) in _HOLDS_VARIABLE or _about(value))


def _names_one(key: str) -> bool:
    words = re.split(r"[_.\-]+", key.lower())
    return bool(_NAMES & set(words)) or _last(key) in _HOLDS


def _who(item: object) -> str:
    """The name of an item of a list. A secret that one item names already is a new one for another item."""
    if not isinstance(item, dict):
        return ""
    fields = cast("dict[object, object]", item)
    return name if isinstance(name := fields.get("name"), str) else ""


def _is_map(value: object) -> bool:
    return isinstance(value, dict)


def _plain(value: object) -> str | None:
    """The text of one value; None for a block."""
    return None if isinstance(value, (dict, list)) else str(value)


class Place(NamedTuple):
    """Where a secret is named. ``whose`` compares two versions and holds the name of a list's item; ``shown`` is for people and
    holds keys and numbers only."""

    whose: str = ""
    shown: str = ""

    def key(self, key: str) -> Place:
        return Place(f"{self.whose}.{key}", f"{self.shown}.{key}".lstrip("."))

    def item(self, number: int, item: object) -> Place:
        # A secret that one item names already is a new one for another item.
        return Place(f"{self.whose}[{who}]" if (who := _who(item)) else self.whose, f"{self.shown}[{number}]")


def _walk(node: object, place: Place, key: str, held: bool, paths: bool = False) -> Iterator[tuple[Place, str]]:
    """``held``: the block above holds secrets, so what stands right in it is one, path or not.
    ``paths``: that block or key names parameters, so every path in it is one."""
    if isinstance(node, dict):
        for name, value in cast("dict[object, object]", node).items():
            text = str(name)
            if text in _PROSE:
                continue
            inside, plain = place.key(text), _plain(value)
            if held and plain is not None and _ENV_NAME.fullmatch(text) and not _named(plain, any_path=True):
                yield inside, text
            if isinstance(value, str) and (_is_variable(key, value) or _is_variable(text, value)):
                yield inside, value
            names = _names_one(text) or (paths and not _is_map(value))
            yield from _walk(value, inside, text, _last(text) in _HOLDS, names)
    elif isinstance(node, list):
        for number, item in enumerate(cast("list[object]", node), 1):
            if held and isinstance(item, str):
                yield place, item
            else:
                yield from _walk(item, place.item(number, item), key, held, paths)
    elif isinstance(node, str):
        for path in _named(node, any_path=held or paths):
            yield place, path


class _Loader(yaml.SafeLoader):
    """Reads a value with a tag of its own (`!Ref x`) as the plain value."""


def _untagged(loader: _Loader, _tag: str, node: yaml.Node) -> object:
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return node.value


_Loader.add_multi_constructor("!", _untagged)  # pyright: ignore[reportUnknownMemberType] - the stub has no types


def _data(path: str, text: str) -> list[object] | None:
    """The documents of the file. None: it isn't readable as data (a template), so its lines are read."""
    try:
        if path.endswith(".json"):
            return [cast(object, json.loads(text))]
        return [tomllib.loads(text)] if path.endswith(".toml") else list(yaml.load_all(text, Loader=_Loader))
    except (ValueError, yaml.YAMLError, RecursionError):
        return None


def _in_line(line: str, key: str, *, variables: bool) -> Iterator[str]:
    if load := _LOAD.match(line):
        yield load[1] or load[2]
        return
    if handed := _ENV_FILE.search(line):
        yield handed[1]
    yield from _named(line, any_path=_names_one(key))
    if variables:
        yield from (word for word in _WORD.findall(line) if _about(word))
        yield from (value for name, value in _SET.findall(line) if _is_variable(name, value))


def _lines(text: str, *, variables: bool) -> Iterator[tuple[Place, str]]:
    """The whole file is one service's, whichever line names the secret; only ``shown`` says which one does."""
    for number, line in enumerate(text.splitlines(), 1):
        if not line.lstrip().startswith(("#", "//", ";", "location ")):
            key = found[1] if (found := _LINE_KEY.match(line)) else ""
            yield from ((Place(shown=f"line {number}"), name) for name in _in_line(line, key, variables=variables))


def is_settings(path: str) -> bool:
    return path.endswith(SETTING_SUFFIXES)


def _refs(path: str, text: str | None) -> Iterator[tuple[Place, str]]:
    if not text or not is_settings(path):
        return
    data = _data(path, text) if path.endswith(_DATA_SUFFIXES) else None
    if data is None:
        yield from _lines(text, variables=path.endswith(_VARIABLE_SUFFIXES))
    for document in data or []:
        yield from _walk(document, Place(), "", held=False)


def new_secrets(path: str, text: str | None, old_path: str, old: str | None) -> list[str]:
    """The places where the settings file ``path`` with ``text`` hands out a secret that ``old`` didn't hand out there.

    Only places, never what stands there: it can be a secret that somebody wrote into the file."""
    before = {(place.whose, name) for place, name in _refs(old_path, old)}
    return list(dict.fromkeys(place.shown or "the top" for place, name in _refs(path, text) if (place.whose, name) not in before))
