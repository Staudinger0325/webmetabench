"""Assemble GitHub Pages from the project's published builds, not from source.

From the repository root: python3 scripts/build_paper_site.py --output /tmp/wmb-site
Serve that directory at / for a local preview. Pass --base-path /webmetabench
for GitHub Pages. The evaluation builds and the sample data are never edited.
"""
import argparse
import json
import re
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
RELEASE = "https://github.com/Staudinger0325/webmetabench/releases/download/"
EXAMPLES = {
    "lighting": "Juanescacha__Portfolio__defect_01__requirements_v1",
    "globe": "kuasar-mknd__visualdon-projet__defect_03__requirements_v1",
    "reveal": "Om101101__Obys-Agency-Clone__defect_03__requirements_v1",
    "drawing": "toeverything__AFFiNE__defect_03__requirements_v1",
    "sand": "playcanvas__engine__defect_01__requirements_v1",
    "potions": "pixijs__open-games__puzzling-potions__defect_12__requirements_v1",
}


def download(url, output):
    subprocess.run(["curl", "--fail", "--silent", "--show-error", "--location",
                    "--proto", "=https", "--retry", "3", "--connect-timeout", "20",
                    "--output", str(output), url], check=True)


def archive(cache, group, parts):
    """Open a release archive, joining the two parts of the engine package."""
    path = cache / (group + ".tar.gz")
    with path.open("wb") as dest:
        for part in parts:
            if "/" in part or not re.fullmatch(r"[\w.-]+", part):
                raise ValueError("Unexpected asset name")
            local = cache / "part"
            download(RELEASE + group + "/" + part, local)
            with local.open("rb") as f:
                shutil.copyfileobj(f, dest, 1024 * 1024)
            local.unlink()
    return tarfile.open(path, mode="r|gz", bufsize=1024 * 1024)


def keep_sand(path):
    # Publish the actual standalone example, not the unrelated example browser.
    return (path.startswith(("static/scripts/", "static/assets/wasm/",
                             "static/assets/cubemaps/helipad-env-atlas",
                             "modules/fflate/", "iframe/shaders_integer-textures."))
            or (path.startswith("iframe/") and "_" not in path
                and path.endswith((".css", ".js", ".mjs", ".json"))))


def localize_obys(html, root):
    # Keep the original script order, use one copy for the two builds and
    # retain the original URL when a dependency cannot be mirrored.
    vendor = root / "demos" / "reveal" / "vendor"
    vendor.mkdir(parents=True, exist_ok=True)
    def bundle(m):
        url = m[1]
        path = vendor / url.rsplit("/", 1)[-1]
        if not path.is_file():
            try:
                download(url, path)
            except subprocess.CalledProcessError:
                path.unlink(missing_ok=True)
                return m[0]
        return 'src="../vendor/' + path.name + '"'
    return re.sub(r'src="(https://(?:cdn\.jsdelivr\.net|cdnjs\.cloudflare\.com)/[^"]+\.js)"',
                  bundle, html)


def relocate(data, rel, slug, prefix, root):
    # Only adjust public asset paths. Do not patch project interactions.
    if rel.suffix not in (".html", ".css", ".js", ".mjs"):
        return data
    source = data.decode("utf-8")
    if slug in ("drawing", "globe", "lighting"):
        source = re.sub(r'''(?P<q>["'`(])/(?=(?:assets/|data/|logo\.svg|vite\.svg))''',
                        lambda m: m["q"] + prefix, source)
        if rel.suffix in (".js", ".mjs"):
            # Vite's dynamic modulepreload resolver prefixes chunk names at runtime.
            source = source.replace('return"/"+', 'return"' + prefix + '"+')
            source = source.replace('=>"/"+', '=>"' + prefix + '"+')
    if slug == "globe" and rel.name == "index.html":
        source = re.sub(r"<script\b[^>]*cloudflareinsights[^>]*></script>", "", source)
        source = re.sub(r'<link rel="icon"[^>]*vite\.svg[^>]*>', "", source)
    if slug == "reveal" and rel.name == "index.html":
        source = localize_obys(source, root)
    return source.encode("utf-8")


def demos(root, base, cache):
    rows = json.loads((ROOT / "dataset/single_defect.json").read_bytes())["samples"]
    samples = {s["sample_id"]: s for s in rows}
    lookup = {p["project_id"]: p for p in json.loads(
        (ROOT / "dataset/provenance.json").read_bytes())["projects"]}
    for slug, sample_id in EXAMPLES.items():
        row = samples[sample_id]
        project = row["project_id"]
        print("Deploying", slug, row["versions"], flush=True)
        parts = [x["name"] for x in lookup[project]["downloads"]["static"]["assets"]]
        versions = {row["versions"]["gold"]: "original", row["versions"]["defect"]: "defective"}
        entry = "iframe/shaders_integer-textures.html" if slug == "sand" else "index.html"
        entries = set()
        with archive(cache, "dataset-v1", parts) as src:
            for member in src:
                if not member.isfile():
                    continue
                path = PurePosixPath(member.name)
                if path.is_absolute() or ".." in path.parts or len(path.parts) < 2:
                    continue
                variant = versions.get("/".join(path.parts[:2]))
                if not variant:
                    if path.parts[0] == project and (path.name == "NOTICE.webmetabench.txt"
                                                    or path.parts[1] == "licenses"):
                        dest = root / "demos" / slug / "notices" / Path(*path.parts[1:])
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        dest.write_bytes(src.extractfile(member).read())
                    continue
                rel = PurePosixPath(*path.parts[2:])
                if (rel.suffix in (".map", ".md") or rel.name in ("_headers", "robots.txt", "sitemap.xml")
                    or any(p.startswith(".") for p in rel.parts) or "defects" in rel.parts):
                    continue
                if slug == "sand" and not keep_sand(str(rel)):
                    continue
                dest = root / "demos" / slug / variant / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                data = src.extractfile(member).read()
                prefix = f"{base}/demos/{slug}/{variant}/"
                dest.write_bytes(relocate(data, rel, slug, prefix, root))
                if str(rel) == entry:
                    entries.add(variant)
        if entries != {"original", "defective"}:
            raise RuntimeError("Missing build for " + slug)


def recordings(root, cache):
    meta = json.loads((ROOT / "dataset/gold_videos.json").read_bytes())
    names = {v["sample_id"]: v["path"] for v in meta["samples"]}
    need = {names[ident]: slug for slug, ident in EXAMPLES.items()}
    with archive(cache, "gold-videos-v1", [meta["archive"]["name"]]) as src:
        for member in src:
            slug = need.pop(str(PurePosixPath(member.name)), None)
            if slug and member.isfile():
                dest = root / "media" / (slug + ".mp4")
                with dest.open("wb") as out:
                    shutil.copyfileobj(src.extractfile(member), out)
    if need:
        raise RuntimeError("Missing reference recordings: " + str(list(need)))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-path", default="")
    parser.add_argument("--output", type=Path, default=ROOT / "_site")
    args = parser.parse_args()
    base = args.base_path.rstrip("/")
    if not re.fullmatch(r"(?:/[\w.-]+)*", base):
        parser.error("Invalid deployment prefix")
    shutil.copytree(ROOT / "website", args.output, ignore=shutil.ignore_patterns(".*"))
    with tempfile.TemporaryDirectory() as tmp:
        cache = Path(tmp)
        recordings(args.output, cache)
        demos(args.output, base, cache)


if __name__ == "__main__":
    main()
