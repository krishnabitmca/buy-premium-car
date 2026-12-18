"""Bounded operational fact collection must not silently truncate exclusions."""
from unittest.mock import MagicMock
from src.coverage_operations import _listing_facts


def test_batched_facts_advance_over_empty_joined_batch():
    cur=MagicMock()
    cur.fetchall.side_effect=[
        [{'listing_id':'a'},{'listing_id':'b'}], [],
        [{'listing_id':'c'},{'listing_id':'d'}], [{'listing_id':'d','eligible':False}],
        [{'listing_id':'e'}], [{'listing_id':'e','eligible':True}],
    ]
    rows=_listing_facts(cur,10080,'true',"array[]::text[]",batch_size=2)
    assert rows==[{'listing_id':'d','eligible':False},{'listing_id':'e','eligible':True}]
    calls=cur.execute.call_args_list
    assert calls[0].args[1]==(2,)
    assert calls[2].args[1]==('b',2)
    assert calls[4].args[1]==('d',2)
    assert calls[3].args[1]==(10080,10080,10080,10080,['c','d'])
    assert 'order by observed_at desc,observation_id desc' in calls[3].args[0]


def test_empty_snapshot_has_no_fact_query():
    cur=MagicMock();cur.fetchall.return_value=[]
    assert _listing_facts(cur,10080,'true',"array[]::text[]",batch_size=2)==[]
    assert cur.execute.call_count==1
