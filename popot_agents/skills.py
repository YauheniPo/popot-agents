"""Load explicitly selected repository skills into a worker's instructions."""

import hashlib
import json
import os
import re
import sys
from pathlib import Path

from popot_agents.prompts import render_prompt
from popot_agents.runtime_config import RUNTIME
from popot_agents.tools import MAX_TOOL_OUTPUT, ToolInputError


SKILLS_ROOT = Path(__file__).resolve().parents[1] / "skills"
SKILL_ENTRY = 'SKILL.md'


def _skill_directory(name):
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*(?:/[a-z0-9][a-z0-9_-]*)*", name):
        raise ValueError("skills must be relative directory names")
    directory = SKILLS_ROOT.resolve()
    for part in name.split('/'):
        directory = directory / part
        if directory.is_symlink():
            raise ValueError(f"skills cannot contain symlinks: {name}")
    return directory


def _documents(name):
    """Only bundled Markdown is addressable, with no symlinks in any path component."""
    directory = _skill_directory(name)
    documents = {}
    for parent, dirs, files in os.walk(directory):
        for filename in dirs + files:
            path = Path(parent) / filename
            if path.is_symlink():
                raise ValueError(f"skills cannot contain symlinks: {name}")
            if path.suffix.lower() == '.md' and path.is_file():
                documents[path.relative_to(directory).as_posix()] = path
    if SKILL_ENTRY not in documents:
        raise ValueError(f"skills entry is missing SKILL.md: {name}")
    return documents


def _read(path):
    limit = RUNTIME["limits"]["skill_prompt_bytes"]
    try:
        with path.open('rb') as source:
            data = source.read(limit + 1)
        if len(data) > limit:
            raise ValueError(f"skills exceed limits.skill_prompt_bytes ({limit})")
        return data.decode('utf-8')
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"skills document cannot be read as UTF-8: {path.name}") from exc


def _description(content):
    metadata, end, _ = content[4:].partition('\n---\n')
    if not content.startswith('---\n') or not end:
        return ''
    if re.search(r'(?m)^disable-model-invocation:[ \t]*true[ \t]*$', metadata):
        return None
    description = re.search(r'(?m)^description:[ \t]*(.*(?:\n[ \t]+.+)*)', metadata)
    return ' '.join(description[1].strip('>|- \'"').split()) if description else ''


def _skill_sections(name, include_references):
    documents = _documents(name)
    entry = _read(documents.pop(SKILL_ENTRY))
    if not entry.strip():
        raise ValueError(f"skills entry has an empty SKILL.md: {name}")
    if include_references:
        yield f'\n## Skill: {name}\n{entry}\n'
        for relative, path in sorted(documents.items()):
            yield f'\n### {name}/{relative}\n{_read(path)}\n'
    else:
        description = _description(entry)
        label = 'explicit user request only' if description is None else description or 'Read for details.'
        yield f'- {name} — {label}\n'


def load_skill_instructions(selected: list[str], *, include_references: bool = False) -> str:
    """HTTP roles get a compact catalog. A CLI without tool callbacks gets the documents."""
    if not isinstance(selected, list) or not all(isinstance(name, str) for name in selected):
        raise ValueError("skills must be a list of relative skill directory names")
    if len(selected) != len(set(selected)):
        raise ValueError("skills must not contain duplicates")
    if not selected:
        return ""
    limit = RUNTIME['limits']['skill_prompt_bytes']
    header = 'skills/references' if include_references else 'skills/catalog'
    sections = []
    remaining = limit

    def append(text):
        nonlocal remaining
        remaining -= len(text.encode('utf-8'))
        if remaining < 0:
            raise ValueError(f"skills exceed limits.skill_prompt_bytes ({limit})")
        sections.append(text)

    append('\n\n' + render_prompt(header) + '\n')
    for name in selected:
        for section in _skill_sections(name, include_references):
            append(section)
    return ''.join(sections)


def prepare_role_config(role_config: dict | None, *, include_references=False) -> dict:
    """Snapshot skills once at worker startup; safe to pass to a harness again."""
    prepared = dict(role_config or {})
    selected = prepared.pop("skills", [])
    if selected:
        prepared['_loaded_skills'] = list(selected)
    instructions = load_skill_instructions(selected, include_references=include_references)
    if instructions:
        prepared['_skills_prompt_sha256'] = hashlib.sha256(instructions.encode()).hexdigest()
        if not include_references:
            prepared['_skill_catalog'] = instructions
        prepared["instructions"] = prepared.get("instructions", "") + instructions
        print(json.dumps({"event": "skills_loaded", "skills": selected,
                          "prompt_sha256": prepared['_skills_prompt_sha256'],
                          "prompt_bytes": len(instructions.encode("utf-8"))}),
              file=sys.stderr, flush=True)
    return prepared


def _in_context(messages, header):
    reads = {call.get('id') for message in messages for call in message.get('tool_calls') or []
             if call.get('function', {}).get('name') == 'read_skill'}
    return any(m.get('role') == 'tool' and m.get('tool_call_id') in reads
               and m['content'].startswith(header) for m in messages)


def _document_text(name, path, user_context):
    docs = _documents(name)
    if path not in docs:
        raise ValueError('Unknown skill document. Read the entry point for available paths.')
    entry = _read(docs[SKILL_ENTRY])
    if _description(entry) is None:
        names = {name, name.rsplit('/', 1)[-1]}
        if not any(names.intersection(re.findall(r'[\w-]+(?:/[\w-]+)*', item['content'].lower()))
                   for item in user_context if item.get('role') == 'user'):
            raise ValueError('This skill requires an explicit user request by name.')
    if path != SKILL_ENTRY:
        return _read(docs[path])
    references = sorted(docs.keys() - {SKILL_ENTRY})
    if references:
        entry += '\nAvailable references for read_skill path:\n' + '\n'.join(references)
    return entry


def skill_tool(session):
    selected = session.role_config['_loaded_skills']

    def read(arguments, *, timeout_seconds, call_id):
        name = arguments.get('name')
        path = arguments.get('path', SKILL_ENTRY)
        offset = arguments.get('offset', 0)
        if type(offset) is not int or offset < 0:
            raise ToolInputError('Use a nonnegative character offset.')
        if name not in selected or not isinstance(path, str) or set(arguments) - {'name', 'path', 'offset'}:
            raise ToolInputError('Use a configured skill name and an optional listed Markdown path.')
        header = f'Skill document {name}/{path} offset={offset}\n'
        if _in_context(session.messages, header):
            return 'This skill document is already in context. Reuse its contents.'
        try:
            text = _document_text(name, path, session.user_context)
        except ValueError as exc:
            raise ToolInputError(str(exc)) from exc
        if offset and offset >= len(text):
            raise ToolInputError('Offset exceeds the skill document.')
        end = offset + MAX_TOOL_OUTPUT
        more = f'\nContinue with read_skill offset={end} and the same name and path.' if end < len(text) else ''
        return header + text[offset:end] + more

    schema = {'name': 'read_skill', 'description': 'Read a skill or one of its bundled Markdown references.',
              'parameters': {'type': 'object', 'properties': {
                  'name': {'type': 'string', 'enum': selected},
                  'offset': {'type': 'integer', 'minimum': 0, 'description': 'Character offset for the next page.'},
                  'path': {'type': 'string', 'description': 'Relative reference path. Defaults to SKILL.md.'}},
                  'required': ['name'], 'additionalProperties': False}}
    return {'schema': {'type': 'function', 'function': schema}, 'call': read}
