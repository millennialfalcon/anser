import html
import io 
import re 
import requests 
import pyarrow as pa
import pyarrow.csv as pv
from astropy.table import Table

class TapError(Exception): 
    pass 

def tap_query(adql:str, upload:pa.Table|None = None, url:str="https://gaia.ari.uni-heidelberg.de/tap/sync") -> pa.Table: 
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