import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import zipfile


SUMS_NAME = "SHA256SUMS.txt"
HASH_ENTRY = re.compile(r"([0-9a-fA-F]{64})[ \t]+\*?([^\r\n]+)")
TAG = re.compile(r"v\d+\.\d+\.\d+")
BUCKET = "ewapp-descargas"


def command(*args, capture=False):
    return subprocess.run(args, check=True, text=True, capture_output=capture).stdout


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def latest_release(repo):
    return json.loads(command("gh", "api", f"repos/{repo}/releases/latest", capture=True))


def asset_list(release, names):
    assets = {asset["name"]: asset for asset in release["assets"]}
    selected = {}
    for name in names:
        asset = assets.get(name)
        if not asset or asset["state"] != "uploaded" or asset["size"] <= 0:
            raise ValueError(f"Falta un archivo completo en la release: {name}")
        selected[name] = (asset["id"], asset["size"])
    return selected


def download(repo, tag, name, directory, size):
    command("gh", "release", "download", tag, "--repo", repo, "--pattern", name, "--dir", str(directory))
    path = directory / name
    if path.stat().st_size != size:
        raise ValueError(f"Tamaño inesperado: {name}")
    return path


def expected_hashes(manifest, files):
    result = {}
    for line in manifest.read_text(encoding="utf-8-sig").splitlines():
        match = HASH_ENTRY.fullmatch(line)
        if not match:
            continue
        digest, name = match.groups()
        if name in files:
            if name in result:
                raise ValueError(f"SHA-256 duplicado: {name}")
            result[name] = digest.lower()
    if result.keys() != set(files):
        raise ValueError(f"Faltan sumas SHA-256: {', '.join(sorted(set(files) - result.keys()))}")
    return result


def create_zip(repo, tag, directory, files, assets):
    manifest = download(repo, tag, SUMS_NAME, directory, assets[SUMS_NAME][1])
    hashes = expected_hashes(manifest, files)
    target = directory / f"EWAPP-{tag[1:]}-windows-x64-completo.zip"
    with zipfile.ZipFile(target, "x", compression=zipfile.ZIP_STORED) as archive:
        for name in files:
            path = download(repo, tag, name, directory, assets[name][1])
            if sha256(path) != hashes[name]:
                raise ValueError(f"SHA-256 incorrecto: {name}")
            entry = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            entry.file_size = path.stat().st_size
            with path.open("rb") as source, archive.open(entry, "w") as member:
                while chunk := source.read(8 * 1024 * 1024):
                    member.write(chunk)
            path.unlink()
    with zipfile.ZipFile(target) as archive:
        if archive.namelist() != files or archive.testzip() is not None:
            raise ValueError("El ZIP generado no es válido.")
    return target


def write_landing(path, tag, key, digest):
    path.write_text(f"""<!doctype html>
<html lang="es"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Descarga de EWAPP</title>
<main>
<h1>EWAPP {tag[1:]} para Windows</h1>
<p><a id="zip" href="/{key}">Descargar ZIP completo</a></p>
<p>SHA-256 del ZIP</p><p><code style="overflow-wrap:anywhere">{digest}</code></p>
</main>
<script>if (location.hash !== '#sha256') location.assign(document.getElementById('zip').href);</script>
</html>
""", encoding="utf-8")


def upload_zip(endpoint, target, key, digest):
    disposition = f'attachment; filename="{target.name}"'
    command(
        "aws", "--endpoint-url", endpoint, "s3", "cp", str(target), f"s3://{BUCKET}/{key}",
        "--only-show-errors", "--content-type", "application/zip", "--content-disposition", disposition,
        "--metadata", f"sha256={digest}",
    )
    remote = json.loads(command(
        "aws", "--endpoint-url", endpoint, "s3api", "head-object",
        "--bucket", BUCKET, "--key", key, capture=True,
    ))
    if (remote.get("ContentLength") != target.stat().st_size
            or remote.get("Metadata", {}).get("sha256") != digest
            or remote.get("ContentDisposition") != disposition):
        raise ValueError("R2 no confirmó el tamaño y los metadatos esperados del ZIP.")


def main():
    repo = os.environ["GITHUB_REPOSITORY"]
    dry_run = os.environ.get("EWAPP_DRY_RUN", "true").lower() != "false"
    endpoint = os.environ.get("R2_ENDPOINT", "").rstrip("/")
    if not dry_run:
        if not re.fullmatch(r"https://[a-f0-9]{32}(?:\.(?:eu|us|fedramp))?\.r2\.cloudflarestorage\.com", endpoint):
            raise ValueError("Configura R2_ENDPOINT con el endpoint S3 de Cloudflare.")
        if not all(os.environ.get(key) for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")):
            raise ValueError("Faltan los secretos de acceso a R2.")
    release = latest_release(repo)
    tag = release["tag_name"]
    requested = os.environ.get("EWAPP_PUBLISHED_TAG")
    if requested and requested != tag:
        print("La release publicada no es la última estable de GitHub. Se conserva la descarga actual.")
        return
    if not TAG.fullmatch(tag) or release["draft"] or release["prerelease"]:
        raise ValueError("La release debe ser estable y tener una etiqueta como v1.1.0.")
    prefix = f"EWAPP-{tag[1:]}-windows-x64"
    files = [f"{prefix}.exe", *(f"{prefix}-{part}.bin" for part in range(1, 5))]
    selected = asset_list(release, [SUMS_NAME, *files])

    with tempfile.TemporaryDirectory(prefix="ewapp-release-") as directory:
        folder = Path(directory)
        target = create_zip(repo, tag, folder, files, selected)
        digest = sha256(target)
        key = f"releases/{digest}/{target.name}"
        print(f"{target.name} · {target.stat().st_size} bytes · SHA-256 {digest}", flush=True)
        if dry_run:
            print("Simulación completada sin escribir en R2.")
            return

        upload_zip(endpoint, target, key, digest)
        current = latest_release(repo)
        if current["id"] != release["id"] or asset_list(current, selected) != selected:
            raise ValueError("La última release o sus archivos cambiaron. Se conserva el enlace anterior.")
        landing = folder / "ultima.html"
        write_landing(landing, tag, key, digest)
        command(
            "aws", "--endpoint-url", endpoint, "s3api", "put-object", "--bucket", BUCKET,
            "--key", "ultima.html", "--body", str(landing), "--content-type", "text/html; charset=utf-8",
            "--cache-control", "no-store",
        )
        print("R2 actualizado. El enlace fijo apunta al ZIP verificado.")


if __name__ == "__main__":
    main()
