"""Versioned prompt templates (spec §17) with data-block rendering (spec §6.8).

A prompt is a Markdown file in ``llm/prompts/``::

    ---
    id: licence_check
    version: 1
    ---
    ## system
    ...instructions...
    ## human
    ...task... {{trusted_variable}} {{document_variable}}

Variables are ``{{name}}``. *Trusted* values (ids, numbers, criteria) may go anywhere; *untrusted*
values (document text) are wrapped in a delimited data block and are only allowed in the human
message, never in the system message. The system message always carries the untrusted-data
notice when a prompt takes document text. A manifest records each file's version and hash, so
changing a prompt without bumping its version is caught by a test.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage

from tenderlens.core.errors import FatalError
from tenderlens.core.verify.injection import UNTRUSTED_DATA_NOTICE, wrap_untrusted

PROMPT_DIR = Path(__file__).parent / "prompts"
MANIFEST = PROMPT_DIR / "manifest.json"
_VARIABLE = re.compile(r"\{\{(\w+)\}\}")
_HEADER = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)
_SECTION = re.compile(r"^## (system|human)\s*$", re.MULTILINE)


@dataclass(frozen=True)
class PromptTemplate:
    id: str
    version: int
    system: str
    human: str
    sha256: str

    @property
    def variables(self) -> set[str]:
        return set(_VARIABLE.findall(self.system)) | set(_VARIABLE.findall(self.human))

    def render(
        self, trusted: Mapping[str, str] | None = None, untrusted: Mapping[str, str] | None = None
    ) -> list[BaseMessage]:
        trusted, untrusted = dict(trusted or {}), dict(untrusted or {})
        overlap = set(trusted) & set(untrusted)
        if overlap:
            raise FatalError(
                f"prompt {self.id}: variable(s) given as trusted and untrusted: {overlap}"
            )
        in_system = set(_VARIABLE.findall(self.system))
        if in_system & set(untrusted):
            raise FatalError(
                f"prompt {self.id}: document text must never go into the system message "
                f"({sorted(in_system & set(untrusted))})"
            )
        wanted, given = self.variables, set(trusted) | set(untrusted)
        if wanted != given:
            raise FatalError(
                f"prompt {self.id}: variables do not match "
                f"(missing {sorted(wanted - given)}, unexpected {sorted(given - wanted)})"
            )
        values = {**trusted, **{k: wrap_untrusted(v, k.upper()) for k, v in untrusted.items()}}

        def fill(text: str) -> str:
            return _VARIABLE.sub(lambda m: values[m.group(1)], text)

        system = fill(self.system)
        if untrusted:
            system = f"{system}\n\n{UNTRUSTED_DATA_NOTICE}"
        return [SystemMessage(content=system), HumanMessage(content=fill(self.human))]


def parse_prompt(text: str, source: str = "prompt") -> PromptTemplate:
    text = text.replace("\r\n", "\n")
    header = _HEADER.match(text)
    if header is None:
        raise FatalError(f"{source}: missing '---' header with id and version")
    fields = dict(
        line.split(":", 1) for line in header.group(1).splitlines() if ":" in line
    )
    try:
        prompt_id, version = fields["id"].strip(), int(fields["version"].strip())
    except (KeyError, ValueError) as exc:
        raise FatalError(f"{source}: header needs 'id' and an integer 'version'") from exc
    body = text[header.end():]
    parts = _SECTION.split(body)
    # split() yields: [preamble, 'system', text, 'human', text]
    sections = dict(zip(parts[1::2], (p.strip() for p in parts[2::2]), strict=False))
    if set(sections) != {"system", "human"}:
        raise FatalError(f"{source}: needs '## system' and '## human' sections")
    return PromptTemplate(
        id=prompt_id,
        version=version,
        system=sections["system"],
        human=sections["human"],
        sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
    )


def load_prompt(prompt_id: str, directory: Path = PROMPT_DIR) -> PromptTemplate:
    path = directory / f"{prompt_id}.md"
    if not path.exists():
        raise FatalError(f"unknown prompt '{prompt_id}' ({path})")
    template = parse_prompt(path.read_text(encoding="utf-8"), source=path.name)
    if template.id != prompt_id:
        raise FatalError(f"{path.name}: header id '{template.id}' does not match the file name")
    return template


def _prompt_files(directory: Path) -> list[Path]:
    return sorted(directory.glob("*.md"))


def verify_manifest(directory: Path = PROMPT_DIR) -> list[str]:
    """Problems with the prompt manifest (empty = every prompt matches its recorded version)."""
    manifest_path = directory / "manifest.json"
    manifest: dict[str, dict[str, Any]] = (
        json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}
    )
    problems: list[str] = []
    seen = set()
    for path in _prompt_files(directory):
        template = load_prompt(path.stem, directory)
        seen.add(template.id)
        recorded = manifest.get(template.id)
        if recorded is None:
            problems.append(f"{template.id}: not in the manifest (run update_manifest)")
        elif recorded["sha256"] != template.sha256 and recorded["version"] == template.version:
            problems.append(
                f"{template.id}: text changed but version is still {template.version}; bump it"
            )
        elif recorded["sha256"] != template.sha256:
            problems.append(f"{template.id}: version bumped; record it with update_manifest")
        elif recorded["version"] != template.version:  # pragma: no cover - same hash, new version
            problems.append(f"{template.id}: manifest version differs from the file")
    problems += [
        f"{pid}: in the manifest but the file is gone" for pid in manifest if pid not in seen
    ]
    return problems


def update_manifest(directory: Path = PROMPT_DIR) -> None:
    """Record the current version and hash of every prompt (do this when bumping a version)."""
    manifest = {}
    for path in _prompt_files(directory):
        t = load_prompt(path.stem, directory)
        manifest[t.id] = {"version": t.version, "sha256": t.sha256}
    (directory / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":  # python -m tenderlens.llm.prompting  -> check;  ... --update -> record
    import sys

    if "--update" in sys.argv:
        update_manifest()
        print("prompt manifest updated")
    else:
        issues = verify_manifest()
        print("\n".join(issues) or "prompt manifest OK")
        sys.exit(1 if issues else 0)
