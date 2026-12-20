"""Load explicitly selected repository skills into a worker's instructions."""

import json
import hashlib
import os
import re
import sys
from pathlib import Path

from popot_agents.prompts import render_prompt
from popot_agents.runtime_config import RUNTIME


SKILLS_ROOT = Path(__file__).resolve().parents[1] / "skills"


def load_skill_instructions(selected: list[str], *, include_references: bool = True) -> str:
    """Validate selection and read Markdown, without executing bundled scripts."""
    if not isinstance(selected, list) or any(
            not isinstance(name, str)
            or re.fullmatch(r"[a-z0-9][a-z0-9_-]*(?:/[a-z0-9][a-z0-9_-]*)*", name) is None
            for name in selected):
        raise ValueError("skills must be a list of relative skill directory names")
    if len(selected) != len(set(selected)):
        raise ValueError("skills must not contain duplicates")
    if not selected:
        return ""

    limit = RUNTIME["limits"]["skill_prompt_bytes"]
    remaining = limit
    sections = []

    def append(text: str) -> None:
        nonlocal remaining
        remaining -= len(text.encode("utf-8"))
        if remaining < 0:
            raise ValueError(f"skills exceed limits.skill_prompt_bytes ({limit})")
        sections.append(text)

    append('\n\n' + render_prompt('skills/references') + '\n')
    root = SKILLS_ROOT.resolve()
    for name in selected:
        directory = root / name
        current = root
        for part in name.split("/"):
            current = current / part
            if current.is_symlink():
                raise ValueError(f"skills cannot contain symlinks: {name}")
        if not directory.is_dir() or not (directory / "SKILL.md").is_file():
            raise ValueError(f"skills entry is missing SKILL.md: {name}")
        documents = []
        for parent, dirs, files in os.walk(directory):
            for filename in dirs + files:
                path = Path(parent) / filename
                if path.is_symlink():
                    raise ValueError(f"skills cannot contain symlinks: {name}")
            documents.extend(Path(parent) / filename for filename in files
                             if filename.lower().endswith(".md"))
        documents.sort(key=lambda path: (path != directory / "SKILL.md", path.as_posix()))
        append(f"\n## Skill: {name}\nBundled directory: {directory}\n")
        references = []
        for path in documents:
            if not include_references and path != directory / 'SKILL.md':
                references.append(str(path))
                continue
            try:
                with path.open("rb") as source:
                    data = source.read(max(remaining, 0) + 1)
                if len(data) > remaining:
                    raise ValueError(f"skills exceed limits.skill_prompt_bytes ({limit})")
                content = data.decode("utf-8")
            except (OSError, UnicodeError) as exc:
                raise ValueError(f"skills document cannot be read as UTF-8: {name}/{path.name}") from exc
            if path == directory / "SKILL.md" and not content.strip():
                raise ValueError(f"skills entry has an empty SKILL.md: {name}")
            if not include_references and content.startswith('---\n'):
                metadata, end, _ = content[4:].partition('\n---\n')
                if end and '\ndescription:' in '\n' + metadata:
                    append(metadata + '\n')
                    references.append(str(path))
                    continue
            append(f"\n### {name}/{path.relative_to(directory).as_posix()}\n{content}\n")
        if references:
            append('\nOn-demand read-only references (not loaded):\n'
                   'Use bash with cat -- "<listed absolute path>" to read a relevant reference.\n'
                   + '\n'.join(references) + '\n')
    return "".join(sections)


def prepare_role_config(role_config: dict | None) -> dict:
    """Snapshot skills once at worker startup; safe to pass to a harness again."""
    prepared = dict(role_config or {})
    selected = prepared.pop("skills", [])
    if selected:
        prepared['_loaded_skills'] = list(selected)
    instructions = load_skill_instructions(selected, include_references='bash' not in prepared.get('tools', []))
    if instructions:
        prepared['_skills_prompt_sha256'] = hashlib.sha256(instructions.encode()).hexdigest()
        prepared["instructions"] = prepared.get("instructions", "") + instructions
        print(json.dumps({"event": "skills_loaded", "skills": selected,
                          "prompt_sha256": prepared['_skills_prompt_sha256'],
                          "prompt_bytes": len(instructions.encode("utf-8"))}),
              file=sys.stderr, flush=True)
    return prepared
