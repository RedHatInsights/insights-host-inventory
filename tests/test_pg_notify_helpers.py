import pytest
from psycopg2 import sql

from lib.db import pg_listen
from lib.db import pg_notify
from lib.db import pg_unlisten
from lib.db import workspace_channel


@pytest.mark.parametrize("operation", ["created", "updated", "delete"])
def test_workspace_channel_accepts_event_types(operation):
    assert workspace_channel(operation) == f"workspace_{operation}"


@pytest.mark.parametrize("operation", ["created; DROP TABLE hbi.hosts;--", "bogus", "", "created'"])
def test_workspace_channel_rejects_untrusted_input(operation):
    with pytest.raises(ValueError):
        workspace_channel(operation)


def test_pg_notify_uses_bind_parameters(mocker):
    cursor = mocker.MagicMock()
    payload = "'; DROP TABLE hbi.hosts; --"

    pg_notify(cursor, "workspace_created", payload)

    cursor.execute.assert_called_once_with("SELECT pg_notify(%s, %s)", ("workspace_created", payload))


def test_pg_listen_and_unlisten_quote_channel(mocker):
    cursor = mocker.MagicMock()

    pg_listen(cursor, 'evil"; DROP TABLE x; --')
    pg_unlisten(cursor, "workspace_created")

    listen_stmt, unlisten_stmt = (call.args[0] for call in cursor.execute.call_args_list)
    assert isinstance(listen_stmt, sql.Composed)
    assert isinstance(unlisten_stmt, sql.Composed)
    assert listen_stmt.seq[1].string == 'evil"; DROP TABLE x; --'
    assert unlisten_stmt.seq[1].string == "workspace_created"
