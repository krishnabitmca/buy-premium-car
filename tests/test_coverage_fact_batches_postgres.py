"""Compare paged operational facts across real disposable PostgreSQL batches."""
import pytest
pytest.importorskip('psycopg')
from tests.test_inventory_postgres import db, disposable_database, add_source, vehicle
from src.inventory_ingestion import ingest_vehicles
from src.inventory_db import eligibility_predicates, eligibility_checks
from src.inventory_freshness import global_expiry_minutes
from src.coverage_operations import _listing_facts

pytestmark=pytest.mark.integration


def test_paged_facts_preserve_latest_observation_and_exclusion_reasons(db):
    add_source(db)
    from dataclasses import replace
    a=vehicle()
    b=replace(a,url='https://fixture.invalid/car/2',vin='WBA12345678901235')
    ingest_vehicles([a,b])
    ingest_vehicles([replace(a,sold_signal=True,live_verified=False,price_lakh=None)])
    cap=global_expiry_minutes()
    eligible=' and '.join(eligibility_predicates())
    checks={**eligibility_checks(),'observation_vehicle_mismatch':'o.vehicle_id=v.vehicle_id'}
    reasons='array_remove(array['+','.join("case when ("+value+") is not true then '"+name+"' end" for name,value in checks.items())+'],NULL)'
    with db.cursor() as cur:
        small=_listing_facts(cur,cap,eligible,reasons,batch_size=1)
        large=_listing_facts(cur,cap,eligible,reasons,batch_size=1000)
    by_id=lambda rows:{row['listing_id']:row for row in rows}
    assert by_id(small)==by_id(large)
    assert len(small)==2
    assert sum(row['eligible'] for row in small)==1
    assert any('sold_or_availability_unknown' in row['exclusion_reasons'] for row in small if not row['eligible'])
