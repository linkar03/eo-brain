"""
eo_brain/agent/skills.py - Skills with progressive disclosure (agentskills.io layout).

A skill is a folder under ``eo_brain/skills/`` holding a ``SKILL.md`` (YAML
frontmatter with ``name`` and ``description``, then markdown instructions)
and optional ``references/*.md``. The model sees them in three levels:

* L1, metadata: ``name: description`` of every skill, always in the system
  prompt (``SkillRegistry.index``);
* L2, instructions: the body of one ``SKILL.md``, returned by the
  ``load_skill`` tool when the model asks for it;
* L3, references: one file under ``references/``, returned by
  ``read_skill_reference`` when the loaded instructions point to it.

The same folders are served as MCP resources (eo_brain/mcp/server.py), and
any agent framework that reads agentskills.io folders can load them as they
are. Files are read once, when the registry is built; references are read on
request, and only regular files inside the skill's own ``references/``
folder are ever returned.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import yaml

SKILLS_DIR = Path(__file__).resolve().parents[1] / "skills"
# The data agent's own skills. A separate root on purpose: they are neither
# offered to the orchestrator nor served over MCP.
DATA_SKILLS_DIR = Path(__file__).resolve().parents[1] / "data_skills"
SKILL_FILE = "SKILL.md"
REFERENCES_DIR = "references"
KEY_RULES_HEADING = "## Key rules"

# agentskills.io: lowercase letters, digits and single hyphens, at most 64
# characters, equal to the folder name; a description of at most 1024.
_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_MAX_NAME = 64
_MAX_DESCRIPTION = 1024
_MAX_REFERENCE_BYTES = 64 * 1024


class SkillError(ValueError):
    """A skill or reference that does not exist or cannot be served. The message is for the model."""


def _level(chars: int) -> Dict[str, int]:
    """Characters and estimated tokens: about four characters per token, a stable yardstick, not a tokenizer."""
    return {"chars": chars, "tokens_est": math.ceil(chars / 4)}


@dataclass(frozen=True)
class SkillMetadata:
    """L1: what the model always sees."""

    name: str
    description: str
    path: Path  # the skill's folder

    def line(self) -> str:
        return f"- {self.name}: {self.description}"


@dataclass(frozen=True)
class SkillDocument:
    """L2: the instructions of one skill and the references it offers."""

    metadata: SkillMetadata
    body: str
    references: Tuple[str, ...]  # paths relative to the skill folder, e.g. "references/algorithms.md"
    source: str  # the whole SKILL.md, frontmatter included

    @property
    def name(self) -> str:
        return self.metadata.name

    def key_rules(self) -> List[str]:
        """The bullets of the "## Key rules" section, one line each (shared with the MCP instructions)."""
        lines = self.body.splitlines()
        try:
            start = lines.index(KEY_RULES_HEADING) + 1
        except ValueError:
            return []
        rules: List[str] = []
        for line in lines[start:]:
            if line.startswith("#"):
                break
            if line.startswith("- "):
                rules.append(line[2:].strip())
            elif line.strip() and rules:
                rules[-1] = f"{rules[-1]} {line.strip()}"
        return rules


def parse_skill_file(text: str, *, where: str = "SKILL.md") -> Tuple[Dict[str, object], str]:
    """(frontmatter, body) of a SKILL.md. The frontmatter is the YAML between the first two '---' lines."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise SkillError(f"{where}: no YAML frontmatter (the file must start with '---')")
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        raise SkillError(f"{where}: the frontmatter is not closed by '---'") from None
    try:
        meta = yaml.safe_load("\n".join(lines[1:end])) or {}
    except yaml.YAMLError as e:
        raise SkillError(f"{where}: invalid YAML frontmatter: {e}") from None
    if not isinstance(meta, dict):
        raise SkillError(f"{where}: the frontmatter must be a mapping")
    return meta, "\n".join(lines[end + 1:]).strip() + "\n"


def _load_skill(folder: Path) -> SkillDocument:
    where = f"{folder.name}/{SKILL_FILE}"
    source = (folder / SKILL_FILE).read_text(encoding="utf-8")
    meta, body = parse_skill_file(source, where=where)
    name, description = meta.get("name"), meta.get("description")
    if not isinstance(name, str) or not _NAME_RE.match(name) or len(name) > _MAX_NAME:
        raise SkillError(f"{where}: name must be lowercase letters, digits and hyphens, at most {_MAX_NAME}")
    if name != folder.name:
        raise SkillError(f"{where}: name {name!r} differs from its folder {folder.name!r}")
    if not isinstance(description, str) or not description.strip():
        raise SkillError(f"{where}: description is missing")
    description = " ".join(description.split())
    if len(description) > _MAX_DESCRIPTION:
        raise SkillError(f"{where}: description over {_MAX_DESCRIPTION} characters")
    refs_dir = folder / REFERENCES_DIR
    references = tuple(
        f"{REFERENCES_DIR}/{p.name}"
        for p in sorted(refs_dir.glob("*.md")) if p.is_file() and not p.is_symlink()
    ) if refs_dir.is_dir() else ()
    return SkillDocument(
        metadata=SkillMetadata(name=name, description=description, path=folder),
        body=body, references=references, source=source,
    )


class SkillRegistry:
    """Every skill under ``root`` (each ``*/SKILL.md``), in name order."""

    def __init__(self, root: Path = SKILLS_DIR):
        self.root = Path(root)
        self._skills: Dict[str, SkillDocument] = {}
        for skill_md in sorted(self.root.glob(f"*/{SKILL_FILE}")):
            doc = _load_skill(skill_md.parent)
            self._skills[doc.name] = doc
        if not self._skills:
            raise SkillError(f"No skills found under {self.root}")

    # -- L1 --

    def names(self) -> List[str]:
        return list(self._skills)

    def metadata(self) -> List[SkillMetadata]:
        return [doc.metadata for doc in self._skills.values()]

    def index(self) -> str:
        """The L1 index for the system prompt: one ``- name: description`` line per skill."""
        return "\n".join(m.line() for m in self.metadata())

    # -- L2 --

    def load(self, name: str) -> SkillDocument:
        doc = self._skills.get(str(name).strip()) if isinstance(name, str) else None
        if doc is None:
            raise SkillError(f"Unknown skill {name!r}. Available: {', '.join(self._skills)}.")
        return doc

    # -- L3 --

    def reference_path(self, skill_name: str, reference: str) -> Path:
        """
        The file ``reference`` names inside the skill's ``references/`` folder.
        Accepts "algorithms.md" or "references/algorithms.md"; refuses anything
        that resolves outside that folder (``..``, absolute paths, symlinks out)
        and anything that is not a regular file.
        """
        doc = self.load(skill_name)
        if not isinstance(reference, str) or not reference.strip():
            raise SkillError("reference is empty.")
        ref = reference.strip().replace("\\", "/")
        if ref.startswith(f"{REFERENCES_DIR}/"):
            ref = ref[len(REFERENCES_DIR) + 1:]
        base = (doc.metadata.path / REFERENCES_DIR).resolve()
        target = (base / ref).resolve()
        if not target.is_relative_to(base) or not target.is_file():
            offered = ", ".join(doc.references) or "none"
            raise SkillError(f"Skill {doc.name!r} has no reference {reference!r}. References: {offered}.")
        return target

    def read_reference(self, skill_name: str, reference: str) -> str:
        path = self.reference_path(skill_name, reference)
        if path.stat().st_size > _MAX_REFERENCE_BYTES:
            raise SkillError(f"Reference {reference!r} is over {_MAX_REFERENCE_BYTES} bytes.")
        return path.read_text(encoding="utf-8")

    def reference_name(self, skill_name: str, reference: str) -> str:
        """The canonical "references/<file>" form of a reference that exists."""
        return f"{REFERENCES_DIR}/{self.reference_path(skill_name, reference).name}"

    # -- Budget --

    def prompt_budget_stats(self) -> Dict[str, object]:
        """
        Characters and estimated tokens (chars / 4) of each level: the L1
        index the prompt always carries, all L2 bodies, all L3 references.
        Deterministic: it reads files, never a model's tokenizer.
        """
        index = self.index()
        bodies = {name: doc.body for name, doc in self._skills.items()}
        refs = {
            f"{name}/{ref}": self.read_reference(name, ref)
            for name, doc in self._skills.items() for ref in doc.references
        }
        l1 = len(index)
        l2 = sum(len(t) for t in bodies.values())
        l3 = sum(len(t) for t in refs.values())
        return {
            "skills": len(self._skills),
            "references": len(refs),
            "L1": _level(l1),
            "L1+L2": _level(l1 + l2),
            "L1+L2+L3": _level(l1 + l2 + l3),
            "per_skill_L2": {name: _level(len(t)) for name, t in bodies.items()},
            "per_reference_L3": {name: _level(len(t)) for name, t in refs.items()},
        }


_default: Optional[SkillRegistry] = None


def default_registry() -> SkillRegistry:
    """The registry of the shipped skills, built once."""
    global _default
    if _default is None:
        _default = SkillRegistry()
    return _default


_data: Optional[SkillRegistry] = None


def data_skill_registry() -> SkillRegistry:
    """The registry of the data agent's skills, built once."""
    global _data
    if _data is None:
        _data = SkillRegistry(DATA_SKILLS_DIR)
    return _data
