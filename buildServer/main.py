import os
import re
import subprocess
import json
import mimetypes
import threading
from pathlib import Path

import boto3
from redis import Redis
from dotenv import load_dotenv
import requests

load_dotenv()

publisher = Redis.from_url(os.getenv("REDIS_URL"))

s3_client = boto3.client(
    "s3",
    region_name="ap-south-1",
    aws_access_key_id=os.getenv("AWS_ACCESS_KEY"),
    aws_secret_access_key=os.getenv("AWS_SECRET_KEY"),
)

PROJECT_ID = os.environ.get("PROJECT_ID")
TYPE = os.environ.get("PROJECT_TYPE")

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".cache", ".next", ".vite"}

DEFAULT_NODE_VERSION = "20"
LOCKFILE_VERSION_TO_NODE = {1: "14", 2: "18", 3: "20"}
BUILD_OUTPUT_DIRS = ("dist", "build", ".output", "out", ".next", ".nuxt", "public")

# nvm is baked into the Docker image, hardcode the path so it stays stable.
NVM_DIR = "/root/.nvm"
NVM_SOURCE = (
    f'export NVM_DIR="{NVM_DIR}" && '
    f'[ -s "{NVM_DIR}/nvm.sh" ] && . "{NVM_DIR}/nvm.sh"'
)


# ── Logging ────────────────────────────────────────────────────────────────

def publish_log(log: str):
    try:
        publisher.publish(f"logs:{PROJECT_ID}", json.dumps({"log": log}))
    except Exception as e:
        print(f"Failed to publish log: {e}", flush=True)
    print(log, flush=True)


def stream_output(pipe, prefix: str = ""):
    for line in iter(pipe.readline, ""):
        text = line.rstrip()
        if text:
            publish_log(f"{prefix}{text}")


# ── Shell execution ───────────────────────────────────────────────────────

def run_streamed(command: str, cwd: Path | None = None) -> int:
    """Run a bash command, streaming stdout/stderr. Returns exit code."""
    process = subprocess.Popen(
        command,
        shell=True,
        executable="/bin/bash",
        cwd=str(cwd) if cwd else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )

    t1 = threading.Thread(target=stream_output, args=(process.stdout,))
    t2 = threading.Thread(target=stream_output, args=(process.stderr, "error: "))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    return process.wait()


# ── Node version detection ────────────────────────────────────────────────

def parse_exact_node_major(engine_spec: str) -> str | None:
    """Return an explicit major version only when the spec is a concrete target."""
    if not engine_spec:
        return None
    spec = engine_spec.strip()

    m = re.fullmatch(r"(?:\^|~)?(\d+)(?:\.\d+){0,2}", spec)
    if m:
        return m.group(1)

    m = re.fullmatch(r"(?:\^|~)?(\d+)\.x", spec, flags=re.IGNORECASE)
    if m:
        return m.group(1)

    m = re.fullmatch(r">=\s*(\d+)(?:\.\d+){0,2}\s*<\s*(\d+)", spec)
    if m:
        lower, upper = int(m.group(1)), int(m.group(2))
        if upper == lower + 1:
            return str(lower)

    return None


def read_json(path: Path) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def get_required_node_version(project_dir: Path) -> str:
    """
    Priority: package.json engines.node (explicit) -> package-lock.json root
    engines.node (explicit) -> lockfileVersion heuristic -> DEFAULT_NODE_VERSION.
    """
    pkg_path = project_dir / "package.json"
    lock_path = project_dir / "package-lock.json"

    if pkg_path.exists():
        try:
            raw = read_json(pkg_path).get("engines", {}).get("node", "")
            version = parse_exact_node_major(raw)
            if version:
                publish_log(f"package.json engines.node='{raw}' -> Node {version}")
                return version
        except Exception as e:
            publish_log(f"Warning: could not parse package.json: {e}")

    if lock_path.exists():
        try:
            lock = read_json(lock_path)
            raw = lock.get("packages", {}).get("", {}).get("engines", {}).get("node", "")
            version = parse_exact_node_major(raw)
            if version:
                publish_log(f"package-lock.json engines.node='{raw}' -> Node {version}")
                return version

            lv = lock.get("lockfileVersion")
            version = LOCKFILE_VERSION_TO_NODE.get(lv)
            if version:
                publish_log(f"lockfileVersion={lv} -> Node {version}")
                return version
        except Exception as e:
            publish_log(f"Warning: could not parse package-lock.json: {e}")

    publish_log(f"No version hint found; defaulting to Node {DEFAULT_NODE_VERSION}")
    return DEFAULT_NODE_VERSION


def list_installed_node_versions() -> list[str]:
    """Node majors already baked into the image - no network call needed."""
    versions_dir = Path(NVM_DIR) / "versions" / "node"
    majors = set()
    if versions_dir.exists():
        for entry in versions_dir.iterdir():
            m = re.match(r"v(\d+)", entry.name)
            if m:
                majors.add(m.group(1))
    return sorted(majors, key=int, reverse=True)


def verify_nvm() -> bool:
    rc = run_streamed(f"{NVM_SOURCE} && command -v nvm")
    if rc != 0:
        publish_log(f"nvm not found at {NVM_DIR} - is it installed in the Docker image?")
        return False
    return True


def resolve_node_version(requested: str) -> str | None:
    """
    Pick which already-installed Node version to use. Build containers are
    typically network-restricted, so we never attempt to download a new
    version - we just use the closest one that's actually present.
    """
    installed = list_installed_node_versions()
    if not installed:
        return None
    if requested in installed:
        return requested

    lower_or_equal = [v for v in installed if int(v) <= int(requested)]
    chosen = lower_or_equal[0] if lower_or_equal else installed[-1]
    publish_log(f"Node {requested} isn't installed in this image; using Node {chosen} instead")
    return chosen


# ── Package manager detection ─────────────────────────────────────────────

def detect_package_manager(project_dir: Path) -> tuple[str, str]:
    """Return (install_cmd, build_cmd) based on whichever lockfile is present."""
    if (project_dir / "pnpm-lock.yaml").exists():
        return "pnpm install --frozen-lockfile", "pnpm run build"
    if (project_dir / "yarn.lock").exists():
        return "yarn install --frozen-lockfile", "yarn build"
    return "npm install --no-audit --no-fund", "npm run build"


# ── Build output detection ────────────────────────────────────────────────

def find_build_output_dir(project_dir: Path) -> Path | None:
    for name in BUILD_OUTPUT_DIRS:
        candidate = project_dir / name
        if candidate.is_dir():
            publish_log(f"Found build directory: {candidate}")
            return candidate

    candidates = [
        p.parent for p in project_dir.rglob("index.html")
        if not any(skip in p.parent.parts for skip in ("node_modules", ".git", "src"))
    ]
    if candidates:
        candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        publish_log(f"Detected build directory: {candidates[0]}")
        return candidates[0]

    return None


def clean_previous_build_artifacts(project_dir: Path):
    for folder in ("node_modules", "dist", "build", ".next", ".nuxt", ".output", "out"):
        target = project_dir / folder
        if target.exists():
            subprocess.run(["rm", "-rf", str(target)], check=False)


# ── Status reporting ───────────────────────────────────────────────────────

def report_status(status: str, reason: str = ""):
    if reason:
        publish_log(f"Build failed: {reason}")
    try:
        requests.post(
            f'{os.getenv("API_URL")}/buildstatus',
            json={"slug": PROJECT_ID, "projectStatus": status},
            headers={"Authorization": f'Bearer {os.getenv("SERVICE_TOKEN")}'},
            timeout=15,
        )
    except Exception as e:
        publish_log(f"Failed to report status '{status}': {e}")


# ── S3 upload ──────────────────────────────────────────────────────────────

def upload_file(file_path: Path, relative_path: Path):
    content_type, _ = mimetypes.guess_type(str(file_path))
    content_type = content_type or "application/octet-stream"
    with open(file_path, "rb") as f:
        s3_client.put_object(
            Bucket="msio-outputs-1",
            Key=f"__outputs/{PROJECT_ID}/{relative_path.as_posix()}",
            Body=f,
            ContentType=content_type,
        )


def upload_directory(dist_dir: Path):
    publish_log(f"Starting upload from {dist_dir.name}")
    for root, dirs, files in os.walk(dist_dir):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for filename in files:
            file_path = Path(root) / filename
            relative_path = file_path.relative_to(dist_dir)
            try:
                upload_file(file_path, relative_path)
                publish_log(f"uploaded {relative_path.as_posix()}")
            except Exception as e:
                raise RuntimeError(f"upload failed for {relative_path.as_posix()}: {e}")


# ── Build ────────────────────────────────────────────────────────────────

def build_node_project(project_dir: Path) -> Path:
    if not verify_nvm():
        raise RuntimeError("could not access nvm")

    requested_version = get_required_node_version(project_dir)
    version = resolve_node_version(requested_version)
    if version is None:
        raise RuntimeError("no Node.js version is installed in this image")

    install_cmd, build_cmd = detect_package_manager(project_dir)
    publish_log(f"Using Node.js {version} via '{install_cmd.split()[0]}'")

    clean_previous_build_artifacts(project_dir)

    rc = run_streamed(
        f'{NVM_SOURCE} && nvm use {version} && node -v && npm -v && '
        f'cd "{project_dir}" && {install_cmd} && {build_cmd}',
        cwd=project_dir,
    )
    if rc != 0:
        raise RuntimeError(
            f"build exited with code {rc} on Node.js {version} - see the 'error:' lines above for the actual cause"
        )

    publish_log(f"Build Complete using Node.js {version}")

    dist_dir = find_build_output_dir(project_dir)
    if dist_dir is None:
        publish_log("Project structure:")
        for p in sorted(project_dir.rglob("*")):
            publish_log(str(p.relative_to(project_dir)))
        raise RuntimeError("no build output directory found after build")

    publish_log(f"Uploading from: {dist_dir}")
    return dist_dir


# ── Main ─────────────────────────────────────────────────────────────────

def main():
    publish_log("Build Started...")

    project_dir = Path(__file__).parent / "output"
    if not project_dir.exists():
        report_status("Failed", f"output directory not found at {project_dir}")
        return

    try:
        if TYPE == "node":
            dist_dir = build_node_project(project_dir)
        else:
            dist_dir = project_dir
            if not dist_dir.exists():
                raise RuntimeError(f"output folder not found at {dist_dir}")

        upload_directory(dist_dir)
    except Exception as e:
        report_status("Failed", str(e))
        return

    publish_log("Done")
    report_status("live")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        publish_log(f"Unhandled exception: {e}")
        report_status("Failed")