"""Coverage for memory/import_skills.py: Cognee skill sync validation."""

import json
import tempfile
from pathlib import Path
import pytest

from memory.import_skills import sync_skills, MAX_SKILL_BYTES

def _write_skill(root: Path, rel: str, text: str = 'skill content'):
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')
    return target

class FakeClient:
    def __init__(self):
        self.calls = []

    def _request(self, path, data=None):
        self.calls.append((path, data))
        payload = json.loads(data) if data else {}
        return {'status': 'completed', 'items': [
            {'kind': 'skill', 'name': payload.get('skill_name')}]}

def test_sync_skills_invalid_dataset_slug(tmp_path):
    root = tmp_path / 'root'
    root.mkdir()
    client = FakeClient()
    with pytest.raises(ValueError, match='dataset must be a project slug'):
        sync_skills(root, client, dataset='Bad Dataset!!')

def test_sync_skills_root_is_symlink(tmp_path):
    root = tmp_path / 'link'
    root.symlink_to(tmp_path / 'target')
    client = FakeClient()
    with pytest.raises(ValueError, match='skills root must be a directory without symlinks'):
        sync_skills(root, client)

def test_sync_skills_skill_dir_symlink(tmp_path):
    root = tmp_path / 'root'
    root.mkdir()
    skills_dir = root / 'skills'
    skills_dir.mkdir()
    skill_file = skills_dir / 'SKILL.md'
    skill_file.write_text('skill content', encoding='utf-8')
    bad_link = skills_dir / 'link.md'
    bad_link.symlink_to(tmp_path / 'elsewhere')
    client = FakeClient()
    with pytest.raises(ValueError, match='skills cannot contain symlinks'):
        sync_skills(root, client)

def test_sync_skills_invalid_relative_name(tmp_path):
    root = tmp_path / 'root'
    root.mkdir()
    _write_skill(root, 'Bad Name/SKILL.md')
    client = FakeClient()
    with pytest.raises(ValueError, match='invalid skill directory'):
        sync_skills(root, client)

def test_sync_skills_duplicate_slug(tmp_path):
    root = tmp_path / 'root'
    root.mkdir()
    _write_skill(root, 'a/b/SKILL.md', 'first')
    _write_skill(root, 'a--b/SKILL.md', 'second')
    client = FakeClient()
    with pytest.raises(ValueError, match='duplicate skill slug'):
        sync_skills(root, client)

def test_sync_skills_empty_file(tmp_path):
    root = tmp_path / 'root'
    root.mkdir()
    _write_skill(root, 'a/SKILL.md', '')
    client = FakeClient()
    with pytest.raises(ValueError, match='empty SKILL.md'):
        sync_skills(root, client)

def test_sync_skills_no_files_found(tmp_path):
    root = tmp_path / 'root'
    root.mkdir()
    client = FakeClient()
    with pytest.raises(ValueError, match='no SKILL.md files found'):
        sync_skills(root, client)

def test_sync_skills_skill_exceeds_byte_limit(tmp_path):
    root = tmp_path / 'root'
    root.mkdir()
    big = 'x' * (MAX_SKILL_BYTES + 1)
    _write_skill(root, 'a/SKILL.md', big)
    client = FakeClient()
    with pytest.raises(ValueError, match='exceeds'):
        sync_skills(root, client)

def test_sync_skills_happy_path(tmp_path):
    root = tmp_path / 'root'
    root.mkdir()
    _write_skill(root, 'a/SKILL.md', 'skill content')
    client = FakeClient()
    count = sync_skills(root, client)
    assert count == 1
    assert len(client.calls) == 1
    assert client.calls[0][0] == '/api/v1/skills'
