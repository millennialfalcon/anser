import pyarrow as pa 

def figure_stars(edges:pa.Table) -> tuple[list[int],list[int]]: 
    gaia = set()
    hip = set()
    for star in edges["star_a"].to_pylist() + edges["star_b"].to_pylist(): 
        prefix, _, number = star.partition(":")
        if prefix == "gaia_dr3":
            gaia.add(int(number))
        elif prefix == "hip": 
            hip.add(int(number))
        elif prefix == "dso":
            continue 
        else: 
            raise ValueError(f"Unknown star format: {star}")
    return (sorted(hip), sorted(gaia))