"""Read the current per-device session state with Django's session payload."""

from types import SimpleNamespace

from django.contrib.sessions.backends.db import SessionStore as DatabaseSessionStore
from django.db.models import OuterRef, Subquery
from django.db.models.functions import JSONObject
from django.utils import timezone


class SessionStore(DatabaseSessionStore):
    def _session_query(self):
        from .models import UserSession

        device_record = UserSession.objects.filter(session_key=OuterRef("session_key")).annotate(
            data=JSONObject(
                pk="pk", user_id="user_id", device_id="device_id", revoked_at="revoked_at",
                revoked_reason="revoked_reason", replaced_by_session_key="replaced_by_session_key",
            ),
        ).values("data")[:1]
        return self.model.objects.filter(
            session_key=self.session_key, expire_date__gt=timezone.now(),
        ).annotate(device_record=Subquery(device_record))

    def _decode_record(self, record):
        if record is None:
            self._session_key = None
            return {}
        device = SimpleNamespace(**record.device_record) if record.device_record is not None else None
        self.device_session_snapshot = (record.session_key, device)
        return self.decode(record.session_data)

    def load(self):
        return self._decode_record(self._session_query().first())

    async def aload(self):
        return self._decode_record(await self._session_query().afirst())
