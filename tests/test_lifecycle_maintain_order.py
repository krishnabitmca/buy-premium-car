"""Keep the canonical projection fence out of expensive renewal queue work."""
from unittest.mock import MagicMock

from src import inventory_lifecycle as lifecycle


def test_maintain_writes_projection_last_in_same_transaction(monkeypatch):
    conn=MagicMock()
    conn.__enter__.return_value=conn
    cur=conn.cursor.return_value.__enter__.return_value
    calls=[]
    def execute(sql, params=None):
        calls.append(' '.join(sql.split()))
        cur.rowcount=len(calls)
    cur.execute.side_effect=execute
    monkeypatch.setattr(lifecycle,'_connect',lambda:conn)
    assert lifecycle.maintain(limit=8)=={'expired':3,'enrolled':1,'recovered':2}
    assert calls[0].startswith('insert into inventory_listing_refresh')
    assert calls[1].startswith('update inventory_listing_refresh')
    assert calls[2].startswith('with expired as')
    assert "set status='stale',freshness_state='expired'" in calls[2]
    conn.commit.assert_called_once_with()
