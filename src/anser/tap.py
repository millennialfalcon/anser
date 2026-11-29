import hashlib
import html
import io 
import json
import re 
import requests 
import pyarrow as pa
import pyarrow.csv as pv
import pyarrow.parquet as pq
from astropy.table import Table
from pathlib import Path

#constants 
URL = "https://gaia.ari.uni-heidelberg.de/tap/sync"
ROOT = Path(__file__).resolve().parents[2]
CACHE_DIR = ROOT / "data" / "cache" / "tap"

#classes
class TapError(Exception): 
    pass 

#methods
def tap_query(adql:str, upload:pa.Table|None = None, url:str=URL) -> pa.Table: 
    data = {
        "REQUEST" : "doQuery", 
        "LANG" : "ADQL", 
        "FORMAT" : "csv",
        "QUERY" : adql 
    }

    if upload is None: 
        r = requests.post(url, data = data, timeout=60)
    else:
        data["UPLOAD"] = "stars,param:stars"
        buf = io.BytesIO() 
        table = Table.from_df(upload)
        table.write(buf, format="votable") 
        files = {"stars":buf.getvalue()}
        r = requests.post(url, data = data, files = files, timeout=60)

    if not r.ok:  
        text = r.text 
        pattern = r'value="ERROR">(?P<message>[^<]*)'
        m = re.search(pattern, text)
        if m: 
            raise TapError(f"Error Message: {html.unescape(m["message"]).strip()}")
        else: 
            raise TapError(f"Error message not captured. Status code: {r.status_code}. Response text: {text[:200]}")

    buf = io.BytesIO(r.content)
    table = pv.read_csv(buf)
    return table

def cached_query(adql:str, upload:pa.Table|None=None, url:str=URL, cache_dir:Path=CACHE_DIR, force:bool=False) -> pa.Table:
    h = hashlib.sha256()
    h.update(adql.encode())
    h.update(b"\0")
    
    if upload is not None: 
        j = json.dumps(upload.to_pydict())
        j = h.update(j.encode())

    key = h.hexdigest()    
    path = cache_dir / f"{key}.parquet"

    if not force and path.exists(): 
        return pq.read_table(path)
    else: 
        table = tap_query(adql, upload, url)
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_suffix(".part")
        pq.write_table(table, partial)
        partial.replace(path)
        return table