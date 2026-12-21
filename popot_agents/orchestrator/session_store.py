"""Small durable store for chat transcripts on the API host."""

import json
import os
import re
import secrets
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from popot_agents.runtime_config import RUNTIME

SESSION_RETENTION = timedelta(days=RUNTIME["sessions"]["retention_days"])


class SessionStore:
    def __init__(self, directory: str | Path) -> None:
        self.directory = Path(directory)
        self._write_lock = threading.RLock()

    def _path(self, session_id: str) -> Path | None:
        if not re.fullmatch(r"[0-9a-f]{16}", session_id):
            return None
        return self.directory / f"{session_id}.json"

    def get(self, session_id: str) -> dict | None:
        path = self._path(session_id)
        if path is None or not path.exists():
            return None
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise OSError("invalid session file") from exc
        return None if self._expired(saved) else saved

    @staticmethod
    def expires_at(saved: dict) -> datetime | None:
        if (saved.get("roleConfig") or {}).get("ttl_seconds") == 0 \
                or (saved.get("roleConfig") or {}).get("_retain_history") is True:
            return None
        # Older session files have only updatedAt; use it when creation is unknown.
        created = datetime.fromisoformat(saved.get("createdAt", saved["updatedAt"]))
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        return created + SESSION_RETENTION

    @classmethod
    def _expired(cls, saved: dict) -> bool:
        expiry = cls.expires_at(saved)
        return expiry is not None and datetime.now(timezone.utc) >= expiry

    def prune_expired(self) -> set[str]:
        expired = set()
        for session_id in self.expired_ids():
            if self.delete_expired(session_id):
                expired.add(session_id)
        return expired

    def expired_ids(self) -> set[str]:
        if not self.directory.exists():
            return set()
        expired = set()
        for path in self.directory.glob("[0-9a-f]" * 16 + ".json"):
            try:
                saved = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if self._expired(saved):
                expired.add(path.stem)
        return expired

    def delete_expired(self, session_id: str) -> bool:
        path = self._path(session_id)
        if path is None or not path.exists():
            return False
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        if not self._expired(saved):
            return False
        path.unlink(missing_ok=True)
        return True

    def workflow_children(self, root_id, run_id):
        children = []
        for saved in self.list_chats():
            child = (saved.get('roleConfig') or {}).get('_ax_delegation') or {}
            if child.get('root_session_id') == root_id and child.get('run_id') == run_id:
                children.append(saved)
        return sorted(children, key=lambda saved: (saved.get('createdAt', ''), saved['sessionId']))

    def running_workflows(self):
        return [(item['sessionId'], meta.get('run_id')) for item in self.list_chats()
                if (meta := (item.get('roleConfig') or {}).get('_workflow')) and meta.get('state') == 'running']

    def chat_summaries(self):
        return [dict(item, turns=len(item['messages']) // 2) for item in self.list_chats()]

    def related_chats(self, root_id):
        return [item for item in self.list_chats() if item['sessionId'] == root_id or
                ((item.get('roleConfig') or {}).get('_ax_delegation') or {}).get('root_session_id') == root_id]

    def request_chats(self, request_id):
        return [item for item in self.list_chats()
                if ((item.get('roleConfig') or {}).get('_workflow') or {}).get('request_id') == request_id]

    def list_chats(self) -> list[dict]:
        if not self.directory.exists():
            return []
        chats = [saved for path in self.directory.glob("[0-9a-f]" * 16 + ".json")
                 if (saved := self.get(path.stem)) is not None]
        return sorted(chats, key=lambda chat: chat["updatedAt"], reverse=True)

    def save(self, session_id: str, agent: str, messages: list[dict[str, str]],
             role: str | None = None, role_config: dict | None = None) -> None:
        with self._write_lock:
            self._save(session_id, agent, messages, role, role_config)

    @staticmethod
    def _previous_session(path):
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise OSError("invalid session file") from exc

    @staticmethod
    def _stored_role_config(role_config, evidence, previous):
        prior = ((previous or {}).get('roleConfig') or {}).get('_work_evidence')
        if evidence is None and prior is None:
            return role_config
        return {**(role_config or {}), '_work_evidence': evidence if evidence is not None else prior}

    @staticmethod
    def _session_payload(session_id, agent, messages, role, role_config, now,
                         previous, interventions, run_details):
        created_at = previous.get("createdAt", previous["updatedAt"]) if previous else now
        saved_interventions = (previous or {}).get('interventions', []) if interventions is None else interventions
        payload = {
            "sessionId": session_id,
            "agent": agent,
            "role": role,
            "roleConfig": role_config,
            "messages": messages,
            "createdAt": created_at,
            "updatedAt": now,
            "interventions": saved_interventions,
        }
        prior_details = (previous or {}).get('runDetails')
        if run_details is not None or prior_details:
            payload['runDetails'] = run_details if run_details is not None else prior_details
        return payload

    def _save(self, session_id, agent, messages, role, role_config, *, evidence=None,  # NOSONAR (S3776)
              interventions=None, run_details=None):
        path = self._path(session_id)
        if path is None:
            raise ValueError("invalid session ID")
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.directory, 0o700)
        now = datetime.now(timezone.utc).isoformat()
        previous = self._previous_session(path)
        role_config = self._stored_role_config(role_config, evidence, previous)
        payload = self._session_payload(session_id, agent, messages, role, role_config, now,
                                        previous, interventions, run_details)
        descriptor, temporary = tempfile.mkstemp(prefix=f".{session_id}-", dir=self.directory)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                json.dump(payload, file, ensure_ascii=False)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def run_details(self, session_id, run_id, update=None):
        """Atomically update run metadata independently of transcript saves."""
        with self._write_lock:
            saved = self.get(session_id)
            if not saved:
                raise ValueError('unknown session')
            runs = saved.get('runDetails', {})
            details = runs.setdefault(run_id, {})
            if update is not None:
                update(details)
                self._save(session_id, saved['agent'], saved['messages'], saved['role'],
                           saved['roleConfig'], run_details=runs)
            return details

    def record_evidence(self, session_id, receipt):
        from popot_agents.work_evidence import retain_evidence
        with self._write_lock:
            saved = self.get(session_id)
            if saved is None:
                return
            config = saved.get('roleConfig') or {}
            evidence = retain_evidence(config.get('_work_evidence', []), receipt)
            self._save(session_id, saved['agent'], saved['messages'], saved.get('role'), config,
                       evidence=evidence)

    def enqueue_intervention(self, session_id, message, request_id=None):
        with self._write_lock:
            saved = self.get(session_id)
            if saved is None:
                return None
            items = saved.get('interventions', [])
            if request_id is not None:
                prior = next((item for item in items if item.get('requestId') == request_id), None)
                if prior is not None:
                    if prior['message'] != message:
                        raise ValueError('requestId belongs to another comment')
                    return prior
            if sum(item['status'] == 'queued' for item in items) >= 32:
                raise OverflowError('too many pending comments')
            if (sum(len(item['message'].encode('utf-8')) for item in items if item['status'] == 'queued')
                    + len(message.encode('utf-8')) > RUNTIME['limits']['history_bytes'] // 4):
                raise OverflowError('pending comments exceed the context budget')
            item = {'id': secrets.token_hex(16), 'message': message, 'status': 'queued',
                    'requestId': request_id, 'createdAt': datetime.now(timezone.utc).isoformat()}
            while len(items) >= 100:
                oldest_delivered = next((index for index, prior in enumerate(items)
                                         if prior['status'] == 'delivered'), None)
                if oldest_delivered is None:
                    break
                items.pop(oldest_delivered)
            items.append(item)
            self._save(session_id, saved['agent'], saved['messages'], saved.get('role'),
                       saved.get('roleConfig'), interventions=items)
            return item

    def pending_interventions(self, session_id):
        saved = self.get(session_id)
        return [item for item in saved.get('interventions', []) if item['status'] == 'queued'] if saved else []

    def recent_interventions(self, session_id):
        saved = self.get(session_id)
        return saved.get('interventions', []) if saved else []

    def acknowledge_interventions(self, session_id, ids):
        with self._write_lock:
            saved = self.get(session_id)
            if saved is None:
                return
            items = saved.get('interventions', [])
            changed = False
            for item in items:
                if item['id'] in ids and item['status'] == 'queued':
                    item['status'] = 'delivered'
                    changed = True
            if changed:
                self._save(session_id, saved['agent'], saved['messages'], saved.get('role'),
                           saved.get('roleConfig'), interventions=items)

    def delete(self, session_id: str) -> None:
        path = self._path(session_id)
        if path is not None:
            path.unlink(missing_ok=True)
