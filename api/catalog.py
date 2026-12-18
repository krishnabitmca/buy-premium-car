from __future__ import annotations
import json
import logging
import re
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs,urlparse
from src.live_marketplaces import live_brands,live_models
from src.car_catalog import CAR_MAKES

_NON_MODEL_NAMES = {
    "images","image","gallery","galleries","photos","photo","videos","video",
    "reviews","review","news","offers","offer","dealers","dealer","service",
    "compare","accessories","view all models","all models",
}

# Listing condition and promotional labels are not canonical vehicle model names.
# Preserve genuine family/trim labels; this only rejects unambiguous prefixes.
_PROMOTIONAL_MODEL_PREFIX = re.compile(
    r"^(?:just\s+added\b|(?:used|pre[- ]?owned|demo|certified)\s+)", re.I
)

# Public catalogue metadata only. Never cache listing prices or availability.
_model_cache=OrderedDict()
_model_cache_lock=threading.Lock()
_model_refresh=ThreadPoolExecutor(max_workers=2,thread_name_prefix='model-catalog')
_observed_refresh=ThreadPoolExecutor(max_workers=2,thread_name_prefix='observed-models')
_model_pending=set()
_enrichment_pending=set()
_brand_cache=[]
_brand_next_refresh=0.0
_brand_refresh_pending=False


class CatalogPending(Exception):
    pass


class ObservedCatalogUnavailable(Exception):
    pass


def _refresh_brands():
    global _brand_cache,_brand_next_refresh,_brand_refresh_pending
    try:
        rows=live_brands()
        with _model_cache_lock:
            if rows:_brand_cache=[dict(row) for row in rows]
            _brand_next_refresh=time.monotonic()+(900 if rows else 30)
    except Exception:
        with _model_cache_lock:_brand_next_refresh=time.monotonic()+30
    finally:
        with _model_cache_lock:_brand_refresh_pending=False


def catalog_brands():
    """Taxonomy is immediately selectable; discovery enrichment never blocks HTTP."""
    global _brand_refresh_pending
    with _model_cache_lock:
        cached=[dict(row) for row in _brand_cache]
        refresh=not _brand_refresh_pending and time.monotonic()>=_brand_next_refresh
        if refresh:_brand_refresh_pending=True
    if refresh:
        try:_model_refresh.submit(_refresh_brands)
        except Exception:
            with _model_cache_lock:_brand_refresh_pending=False
    discovered={row['name']:row for row in cached}
    return [discovered.get(name,{'name':name,'catalog_verified':'taxonomy',
                                'inventory_coverage':'unverified'})
            for name in sorted(set(CAR_MAKES)|set(discovered))]


def observed_models(brand):
    """Names are metadata, including discontinued models; never proof of stock."""
    from src.source_registry_db import enabled,_connect
    if not enabled():return []
    try:
        with _connect(checkout_timeout=2) as conn,conn.cursor() as cur:
            cur.execute("set local statement_timeout='1000ms'")
            # Probe listing evidence once per distinct brand/model, using the existing
            # brand/model index; preserve case-insensitive brand and historical evidence.
            cur.execute("""with candidates as materialized (
                    select distinct brand, model from vehicles
                    where lower(brand)=lower(%s) and length(model) between 1 and 100
                )
                select distinct c.model as name from candidates c
                where exists(
                    select 1 from vehicles v join listings l on l.vehicle_id=v.vehicle_id
                    join sources s using(source_id)
                    where v.brand=c.brand and v.model=c.model
                    and s.enabled and l.last_verified_at is not null
                )
                order by c.model limit 500""",(brand,))
            rows=[{'name':row['name'],'catalog_verified':'observed_inventory'} for row in cur.fetchall()]
        return _observed_model_names(brand,rows)
    except Exception as exc:
        logging.getLogger(__name__).warning('observed_catalog_failed type=%s',type(exc).__name__)
        raise ObservedCatalogUnavailable() from None


def _observed_model_names(brand,rows):
    from src.normalize import normalize_model
    original={row['name'].casefold():row['name'] for row in rows}
    derived=[]
    for row in rows:
        title=re.sub(r'(?i)\b(\d+)[- ]+series\b',r'\1 Series',row['name'])
        series=re.match(r'(\d+) Series\b',title)
        model=series[0] if series else normalize_model(brand+' '+title,'')[1]
        if model:
            # Preserve source casing for acronyms and prefer existing base names.
            match=re.match(re.escape(model),title,re.I)
            name=original.get(model.casefold()) or (match[0] if match else model)
            derived.append({'name':name,'catalog_verified':'observed_inventory'})
    # Equivalent class-family spellings prefer the observed hyphenated form.
    derived.sort(key=lambda row:'-' not in row['name'])
    return _sanitize_models([*derived,*rows])


def _cache_models(key,models,ttl=900,*,merge=False,preserve_expiry=False,observed_pending=None):
    with _model_cache_lock:
        previous=_model_cache.get(key)
        if merge:
            # A slow external response must not replace a newer observed lookup
            # or its canonical family spelling with captured older metadata.
            models=_sanitize_models([*(previous[1] if previous else []),*models])
        pending=previous[2] if previous and merge else bool(observed_pending)
        # Slow enrichment cannot hide a newer failed observed lookup or extend its retry.
        expiry=previous[0] if previous and (preserve_expiry or (merge and previous[2])) else time.monotonic()+ttl
        _model_cache[key]=(expiry,models,pending)
        _model_cache.move_to_end(key)
        while len(_model_cache)>64:_model_cache.popitem(last=False)


def _refresh_models(key,brand,observed,observed_failed=False):
    try:
        models=_sanitize_models([*live_models(brand),*observed])
        if models:
            # External metadata is useful even if the observed lookup failed,
            # but it must not postpone the short observed retry. A newer
            # successful observed lookup retains its own expiry.
            _cache_models(key,models,ttl=1 if observed_failed else 900,merge=True,
                          preserve_expiry=observed_failed,observed_pending=observed_failed)
        else:
            with _model_cache_lock:previous=_model_cache.get(key)
            if previous is None:_cache_models(key,[],ttl=30)
    except Exception:
        with _model_cache_lock:previous=_model_cache.get(key)
        if previous is None:_cache_models(key,[],ttl=30)
    finally:
        with _model_cache_lock:_enrichment_pending.discard(key)


def _load_observed_models(key,brand):
    # Never queue fast database metadata behind external catalogue transports.
    try:
        failed=False
        try:observed=_sanitize_models(observed_models(brand))
        except Exception:observed=[];failed=True
        with _model_cache_lock:previous=_model_cache.get(key)
        _cache_models(key,observed or (previous[1] if previous else []),ttl=900 if observed else (1 if failed else 30),
                      observed_pending=failed)
        with _model_cache_lock:
            enrich=key not in _enrichment_pending and len(_enrichment_pending)<16
            if enrich:_enrichment_pending.add(key)
        if enrich:
            try:_model_refresh.submit(_refresh_models,key,brand,observed,failed)
            except Exception:
                with _model_cache_lock:_enrichment_pending.discard(key)
    finally:
        with _model_cache_lock:_model_pending.discard(key)


def catalog_models(brand):
    key=brand.strip().casefold()
    with _model_cache_lock:
        cached=_model_cache.get(key)
        due=not cached or cached[0]<=time.monotonic()
        refresh=due and key not in _model_pending and len(_model_pending)<16
        if refresh:_model_pending.add(key)
    if refresh:
        try:_observed_refresh.submit(_load_observed_models,key,brand)
        except Exception:
            with _model_cache_lock:_model_pending.discard(key)
    with _model_cache_lock:
        cached=_model_cache.get(key)
        if cached and cached[1]:
            # An external-only catalogue after a failed observed lookup is incomplete.
            # Keep the existing Retry-After contract so the browser does not freeze
            # discontinued models out of its dropdown. Historical observed metadata
            # can still be served during transient failures; it is not stock proof.
            if cached[2] and not any(row.get('catalog_verified')=='observed_inventory' for row in cached[1]):
                raise CatalogPending('Observed model metadata is warming; retry shortly')
            _model_cache.move_to_end(key)
            return [dict(row) for row in cached[1]]
    raise CatalogPending('Model metadata is warming; retry shortly')

def _sanitize_models(models):
    """Defense-in-depth: never expose source navigation as customer models."""
    result=[]
    seen=set()
    for item in models or []:
        if not isinstance(item,dict):
            continue
        name=" ".join(str(item.get("name") or "").split()).strip()
        url=str(item.get("url") or "").strip()
        if not name or name.lower() in _NON_MODEL_NAMES or _PROMOTIONAL_MODEL_PREFIX.match(name):
            continue
        path=urlparse(url).path.lower().rstrip("/")
        if any(token in path.split("/") for token in {
            "gallery","images","photos","photo","videos","video","reviews",
            "review","news","offers","offer","dealers","dealer","service",
            "compare","accessories"
        }):
            continue
        key=str(item.get("slug") or re.sub(r"[^a-z0-9]+","-",name.lower()).strip("-"))
        if key in seen:
            continue
        seen.add(key)
        result.append({**item,"name":name,"slug":key})
    return sorted(result,key=lambda x:x["name"].lower())

def response(h,status,payload,*,retry_after=None):
    raw=json.dumps(payload,ensure_ascii=False).encode()
    h.send_response(status)
    h.send_header("Content-Type","application/json; charset=utf-8")
    h.send_header("Cache-Control","no-store, max-age=0")
    h.send_header("Access-Control-Allow-Origin","*")
    if retry_after is not None:h.send_header('Retry-After',str(retry_after))
    h.end_headers();h.wfile.write(raw)

class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if urlparse(self.path).path!="/api/catalog":
            return response(self,404,{"error":"Not found"})
        try:
            q=parse_qs(urlparse(self.path).query)
            brand=(q.get("brand") or [""])[0].strip()
            if brand:
                models=catalog_models(brand)
                return response(self,200,{"ok":True,"mode":"live","source":"Observed model metadata with live catalogue enrichment","brand":brand,"catalog_fallback":any(x.get("catalog_verified") in {"fallback","observed_inventory"} for x in models),"models":models})
            brands=catalog_brands()
            return response(self,200,{"ok":True,"mode":"live",
                "source":"India make taxonomy with discovered catalog metadata",
                "coverage_notice":"A selectable brand does not establish indexed inventory or marketplace coverage.",
                "brands":brands})
        except CatalogPending:
            return response(self,503,{'ok':False,'error':'Model metadata is warming; retry shortly'},retry_after=1)
        except Exception as exc:
            return response(self,502,{"ok":False,"mode":"live","error":f"Live catalog unavailable: {exc}"})
