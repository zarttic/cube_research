"""Support versioned fact and geometry reuse over a persistent benchmark SSH channel."""

def versioned_worker():
    base_geometry = geometry_plan
    geometry = {}
    source_geometry = {}
    # One worker session serves several paired requests without local file writes.
    maximum_bytes = 32 * 2**20
    kept_bytes = 0
    original = globals()["geometry_plan"]

    def select_geometry(src, cell, oracle):
        nonlocal kept_bytes
        layout = str(src.crs), tuple(src.transform), src.shape
        region = source_geometry.get(cell)
        key = layout, region or cell
        if oracle or not share:
            return base_geometry(src, cell, oracle)
        if key in geometry:
            hits[0] += 1
            return geometry[key]
        result = base_geometry(src, cell, oracle)
        if kept_bytes + result[1].nbytes <= maximum_bytes:
            geometry[key] = result
            kept_bytes += result[1].nbytes
        return result

    original_polygon = globals()["cell_polygon"]
    globals()["cell_polygon"] = lambda cell: shapely.from_wkb(bytes.fromhex(source_geometry[cell])) \
        if cell in source_geometry else original_polygon(cell)
    globals()["geometry_plan"] = select_geometry
    try:
        for line in sys.stdin:
            payload = json.loads(line)
            if payload.get("cmd") == "close":
                break
            if payload.get("cmd") == "identify":
                print(json.dumps({"host": socket.gethostname(), "assets": identify(payload["assets"]),
                                  "gdal": rasterio.__gdal_version__}), flush=True)
                continue
            result = {}
            try:
                options = payload["options"]
                share = options["share_geometry"]
                hits = [0]
                if options.get("clear_geometry"):
                    geometry.clear()
                    kept_bytes = 0
                source_geometry = payload.get("geometries", {})
                if payload["arm"] == "oracle":
                    result = execute({}, payload["assets"], payload["case"], "oracle", {})
                else:
                    result = execute({}, payload["assets"], payload["case"], "window_shared", payload["facts"])
                result.update(geometry_hits=hits[0], saved_geometry=len(geometry),
                              saved_geometry_bytes=kept_bytes)
            except Exception:
                result = {"error": traceback.format_exc()}
            print(json.dumps(result), flush=True)
    finally:
        globals()["geometry_plan"] = original
        globals()["cell_polygon"] = original_polygon


def identify(assets):
    results = []
    for asset in assets:
        path = Path(asset["path"])
        with rasterio.open(path) as src:
            files = sorted(Path(name) for name in src.files)
        digest = hashlib.sha256()
        for name in files:
            with name.open("rb") as file:
                digest.update(hashlib.file_digest(file, "sha256").digest())
        results.append({**asset, "sha256": digest.hexdigest(),
                        "bytes": sum(name.stat().st_size for name in files)})
    return results


versioned_worker()
