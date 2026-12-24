# pylint: disable=line-too-long
# pylint: disable=broad-exception-caught
"""Rescan InvokeAI output images and repair the image database.

This standalone maintenance script scans ``outputs/images`` recursively by
default, ignores every ``thumbnails`` directory, and reads metadata embedded in
PNG, JPEG, and WebP files. It restores recoverable metadata for existing image
records and registers image files that are missing from the InvokeAI database.

New images with embedded metadata are added to a daily ``Import-yy-mm-dd``
board. New images without embedded metadata are registered with NULL metadata
and added to a daily ``No metadata-yy-mm-dd`` board. Existing boards with these
names are reused. Use ``--no-recurse`` to scan only the top-level images
directory, ``--dry-run`` to report changes without writing them, and
``--no-backup`` to skip the automatic database backup.

InvokeAI should be stopped before running this script because it writes
directly to the SQLite database.

Examples (PowerShell)::

    # Use the paths configured in invokeai.yaml (run from the InvokeAI root).
    python ./Restore_Images_DB_v3.1.py

    # Override both the database and output-image paths.
    python ./Restore_Images_DB_v3.1.py --db-path "D:/InvokeAI/databases/invokeai.db" --outputs-path "E:/InvokeAI/outputs/images"

    # Preview changes without modifying the database or creating boards.
    python ./Restore_Images_DB_v3.1.py --db-path "D:/InvokeAI/databases/invokeai.db" --outputs-path "E:/InvokeAI/outputs/images" --dry-run

    # Scan only files directly inside outputs/images, without subdirectories.
    python ./Restore_Images_DB_v3.1.py --no-recurse
"""

import argparse
from contextlib import closing
import hashlib
import tempfile
import datetime
import json
import os
import re
import shutil
import sqlite3
import uuid
from pathlib import Path
from typing import Optional, Tuple

import PIL.Image
import yaml



def report_progress(processed: int, total: int) -> None:
    """Send machine-readable progress only when launched by the GUI."""
    if os.environ.get("INVOKEAI_TOOLS_PROGRESS") == "1":
        print(f"[PROGRESS] {processed} {total}", flush=True)


def stop_requested() -> bool:
    """Cooperative GUI cancellation; never interrupt a write in progress."""
    marker = os.environ.get("INVOKEAI_TOOLS_STOP_FILE")
    return bool(marker and Path(marker).is_file())


def cancellation_checkpoint(connection=None) -> None:
    if stop_requested():
        if connection is not None:
            connection.rollback()
            connection.close()
        print("[STOPPED] Stopped safely. Pending database changes were rolled back.", flush=True)
        raise SystemExit(130)


class ConfigMapper:
    """Configuration loader."""

    YAML_FILENAME = "invokeai.yaml"
    DATABASE_FILENAME = "invokeai.db"

    DEFAULT_OUTDIR = "outputs"
    DEFAULT_DB_DIR = "databases"

    def __init__(self) -> None:
        self.database_path: Optional[Path] = None
        self.database_backup_dir: Optional[Path] = None
        self.outputs_path: Optional[Path] = None

    def load(self, root: Path) -> bool:
        """Read paths from yaml config and validate."""
        yaml_path = root / self.YAML_FILENAME
        if not yaml_path.exists():
            print(f"Unable to find {self.YAML_FILENAME} at {yaml_path}!")
            return False

        db_dir, outdir = self._load_paths_from_yaml_file(yaml_path)
        if db_dir is None:
            db_dir = self.DEFAULT_DB_DIR
            print(f"{self.YAML_FILENAME} missing db_dir, defaulting to {db_dir}")
        if outdir is None:
            outdir = self.DEFAULT_OUTDIR
            print(f"{self.YAML_FILENAME} missing outdir, defaulting to {outdir}")

        if Path(db_dir).is_absolute():
            self.database_path = Path(db_dir) / self.DATABASE_FILENAME
        else:
            self.database_path = root / db_dir / self.DATABASE_FILENAME

        if Path(outdir).is_absolute():
            self.outputs_path = Path(outdir) / "images"
        else:
            self.outputs_path = root / outdir / "images"

        self.database_backup_dir = self.database_path.parent / "backup"

        db_exists = self.database_path.exists()
        outdir_exists = self.outputs_path.exists()
        print(
            f"Found {self.YAML_FILENAME} at {yaml_path}:\n"
            f"  Database: {self.database_path} - {'Exists' if db_exists else 'Not Found'}\n"
            f"  Outputs : {self.outputs_path} - {'Exists' if outdir_exists else 'Not Found'}"
        )

        if not db_exists or not outdir_exists:
            print("One or more paths do not exist. Please fix invokeai.yaml or pass overrides.")
            return False

        return True

    def _load_paths_from_yaml_file(self, yaml_path: Path) -> tuple[Optional[str], Optional[str]]:
        """Load an InvokeAI yaml file and get the database and outputs paths."""
        try:
            with open(yaml_path, "rt", encoding="utf-8-sig") as file:
                yamlinfo = yaml.safe_load(file) or {}
                if not isinstance(yamlinfo, dict):
                    raise ValueError("configuration must be a mapping")
                db_dir = yamlinfo.get("InvokeAI", {}).get("Paths", {}).get("db_dir", None)
                outdir = yamlinfo.get("InvokeAI", {}).get("Paths", {}).get("outdir", None)
                if outdir is None:
                    outdir = yamlinfo.get("InvokeAI", {}).get("Paths", {}).get("outputs_dir", None)
                if db_dir is None:
                    db_dir = yamlinfo.get("db_dir", None)
                if outdir is None:
                    outdir = yamlinfo.get("outdir", None)
                if outdir is None:
                    outdir = yamlinfo.get("outputs_dir", None)
                return db_dir, outdir
        except Exception as exc:
            raise ValueError(f"Unable to read paths from {yaml_path}: {exc}") from exc


class InvokeAIMetadata:
    """DTO for core Invoke AI generation properties parsed from metadata."""

    def __init__(self) -> None:
        self.generation_mode = None
        self.steps = None
        self.cfg_scale = None
        self.model_name = None
        self.scheduler = None
        self.seed = None
        self.width = None
        self.height = None
        self.rand_device = None
        self.strength = None
        self.init_image = None
        self.positive_prompt = None
        self.negative_prompt = None
        self.imported_app_version = None

    def to_json(self) -> str:
        """Convert the active instance to json format."""
        prop_dict = {}
        prop_dict["generation_mode"] = self.generation_mode
        if self.positive_prompt or self.negative_prompt:
            prop_dict["positive_prompt"] = "" if self.positive_prompt is None else self.positive_prompt
            prop_dict["negative_prompt"] = "" if self.negative_prompt is None else self.negative_prompt
        prop_dict["width"] = self.width
        prop_dict["height"] = self.height
        if self.seed:
            prop_dict["seed"] = self.seed
        prop_dict["rand_device"] = self.rand_device
        prop_dict["cfg_scale"] = self.cfg_scale
        prop_dict["steps"] = self.steps
        prop_dict["scheduler"] = self.scheduler
        prop_dict["clip_skip"] = 0
        prop_dict["model"] = {}
        prop_dict["model"]["model_name"] = self.model_name
        prop_dict["model"]["base_model"] = None
        prop_dict["controlnets"] = []
        prop_dict["loras"] = []
        prop_dict["vae"] = None
        prop_dict["strength"] = self.strength
        prop_dict["init_image"] = self.init_image
        prop_dict["positive_style_prompt"] = None
        prop_dict["negative_style_prompt"] = None
        prop_dict["refiner_model"] = None
        prop_dict["refiner_cfg_scale"] = None
        prop_dict["refiner_steps"] = None
        prop_dict["refiner_scheduler"] = None
        prop_dict["refiner_aesthetic_store"] = None
        prop_dict["refiner_start"] = None
        prop_dict["imported_app_version"] = self.imported_app_version

        return json.dumps(prop_dict)


class InvokeAIMetadataParser:
    """Parses strings with json data to find Invoke AI core metadata properties."""

    def parse_meta_tag_dream(self, dream_string: str) -> InvokeAIMetadata:
        """Take as input a legacy dream prompt string from pre-1.15."""
        props = InvokeAIMetadata()

        props.imported_app_version = "pre1.15"
        seed_match = re.search(r"-S\s*(\d+)", dream_string)
        if seed_match is not None:
            try:
                props.seed = int(seed_match[1])
            except ValueError:
                props.seed = None
            raw_prompt = re.sub(r"(-S\s*\d+)", "", dream_string)
        else:
            raw_prompt = dream_string

        pos_prompt, neg_prompt = self.split_prompt(raw_prompt)

        props.positive_prompt = pos_prompt
        props.negative_prompt = neg_prompt

        return props

    def parse_meta_tag_sd_metadata(self, tag_value: dict) -> InvokeAIMetadata:
        """Parse sd-metadata JSON from InvokeAI 1.15 through 2.3.5 post-2."""
        props = InvokeAIMetadata()

        props.imported_app_version = tag_value.get("app_version")
        props.model_name = tag_value.get("model_weights")
        img_node = tag_value.get("image")
        if img_node is not None:
            props.generation_mode = img_node.get("type")
            props.width = img_node.get("width")
            props.height = img_node.get("height")
            props.seed = img_node.get("seed")
            props.rand_device = "cuda"
            props.cfg_scale = img_node.get("cfg_scale")
            props.steps = img_node.get("steps")
            props.scheduler = self.map_scheduler(img_node.get("sampler"))
            props.strength = img_node.get("strength")
            if props.strength is None:
                props.strength = img_node.get("strength_steps")
            props.init_image = img_node.get("init_image_path")
            if props.init_image is None:
                props.init_image = img_node.get("init_img")
            if props.init_image is not None:
                props.init_image = os.path.basename(props.init_image)
            raw_prompt = img_node.get("prompt")
            if isinstance(raw_prompt, list):
                raw_prompt = raw_prompt[0].get("prompt")

            props.positive_prompt, props.negative_prompt = self.split_prompt(raw_prompt)

        return props

    def parse_meta_tag_invokeai(self, tag_value: dict) -> InvokeAIMetadata:
        """Parse invokeai JSON from 3.0.0 beta 1 through 5."""
        props = InvokeAIMetadata()

        props.imported_app_version = "3.0.0 or later"
        props.generation_mode = tag_value.get("type")
        if props.generation_mode is not None:
            props.generation_mode = props.generation_mode.replace("t2l", "txt2img").replace("l2l", "img2img")

        props.width = tag_value.get("width")
        props.height = tag_value.get("height")
        props.seed = tag_value.get("seed")
        props.cfg_scale = tag_value.get("cfg_scale")
        props.steps = tag_value.get("steps")
        props.scheduler = tag_value.get("scheduler")
        props.strength = tag_value.get("strength")
        props.positive_prompt = tag_value.get("positive_conditioning")
        props.negative_prompt = tag_value.get("negative_conditioning")

        return props

    def map_scheduler(self, old_scheduler: Optional[str]) -> Optional[str]:
        """Convert legacy sampler names to matching 3.0 schedulers."""
        if old_scheduler is None:
            return None
        scheduler_map = {
            "ddim": "ddim",
            "plms": "pnmd",
            "k_lms": "lms",
            "k_dpm_2": "kdpm_2",
            "k_dpm_2_a": "kdpm_2_a",
            "dpmpp_2": "dpmpp_2s",
            "k_dpmpp_2": "dpmpp_2m",
            "k_dpmpp_2_a": None,
            "k_euler": "euler",
            "k_euler_a": "euler_a",
            "k_heun": "heun",
        }
        return scheduler_map.get(old_scheduler)

    def split_prompt(self, raw_prompt: Optional[str]) -> tuple[str, str]:
        """Split unified prompt strings into positive and negative prompts."""
        if raw_prompt is None:
            return "", ""
        raw_prompt_search = raw_prompt.replace("\r", "").replace("\n", "")
        matches = re.findall(r"\[(.+?)\]", raw_prompt_search)
        if len(matches) > 0:
            negative_prompt = ""
            if len(matches) == 1:
                negative_prompt = matches[0].strip().strip(",")
            else:
                for match in matches:
                    negative_prompt += f"({match.strip().strip(',')})"
            positive_prompt = re.sub(r"(\[.+?\])", "", raw_prompt_search).strip()
        else:
            positive_prompt = raw_prompt_search.strip()
            negative_prompt = ""

        return positive_prompt, negative_prompt


def _coerce_info_value(value: object) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, str):
        return value
    return str(value)


def read_image_metadata(image_path: Path) -> Tuple[Optional[str], bool, int, int]:
    """Read metadata and dimensions from an image file."""
    parser = InvokeAIMetadataParser()

    with PIL.Image.open(image_path) as img:
        img.load()
        width, height = img.size
        info = img.info

    has_workflow = "invokeai_workflow" in info or "invokeai_graph" in info

    latest_json_string = _coerce_info_value(info.get("invokeai_metadata"))
    if latest_json_string:
        return latest_json_string, has_workflow, width, height

    converted_field: Optional[InvokeAIMetadata] = None

    sd_metadata = _coerce_info_value(info.get("sd-metadata"))
    if sd_metadata:
        try:
            converted_field = parser.parse_meta_tag_sd_metadata(json.loads(sd_metadata))
        except json.JSONDecodeError:
            converted_field = None
    else:
        invokeai_metadata = _coerce_info_value(info.get("invokeai"))
        if invokeai_metadata:
            try:
                converted_field = parser.parse_meta_tag_invokeai(json.loads(invokeai_metadata))
            except json.JSONDecodeError:
                converted_field = None
        else:
            dream_metadata = _coerce_info_value(info.get("dream")) or _coerce_info_value(info.get("Dream"))
            if dream_metadata:
                converted_field = parser.parse_meta_tag_dream(dream_metadata)

    if converted_field is None:
        return None, has_workflow, width, height

    if converted_field.width is None:
        converted_field.width = width
    if converted_field.height is None:
        converted_field.height = height

    return converted_field.to_json(), has_workflow, width, height


def is_metadata_missing(value: Optional[str]) -> bool:
    if value is None:
        return True
    if isinstance(value, str) and value.strip() in ("", "null", "None"):
        return True
    return False


def iter_image_files(outputs_path: Path, recurse: bool) -> list[Path]:
    pattern = "**/*" if recurse else "*"
    image_paths = []
    for path in outputs_path.glob(pattern):
        cancellation_checkpoint()
        if not path.is_file():
            continue
        if any(part.lower() == "thumbnails" for part in path.relative_to(outputs_path).parts):
            continue
        if path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
            continue
        image_paths.append(path)
    return image_paths


def backup_db(database_path: Path, backup_dir: Path) -> None:
    """Take a backup of the database."""
    if not backup_dir.exists():
        print(f"Database backup directory {backup_dir} does not exist -> creating...", end="")
        backup_dir.mkdir(parents=True, exist_ok=True)
        print("Done!")
    timestamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup_path = backup_dir / f"backup-{timestamp}-invokeai.db"
    print(f"Making DB backup at {backup_path}...", end="")
    try:
        with closing(sqlite3.connect(database_path.resolve().as_uri() + "?mode=ro", uri=True)) as source:
            with closing(sqlite3.connect(backup_path)) as target:
                source.backup(target, pages=256, progress=lambda *args: cancellation_checkpoint())
    except BaseException:
        backup_path.unlink(missing_ok=True)
        raise
    print("Done!")


def get_table_columns(cursor: sqlite3.Cursor, table_name: str) -> set[str]:
    """Return the column names for a SQLite table."""
    cursor.execute(f"PRAGMA table_info({table_name})")
    return {column[1] for column in cursor.fetchall()}


def get_or_create_board(cursor: sqlite3.Cursor, board_name: str, owner_id: str) -> Tuple[str, bool]:
    """Resolve a board within the selected owner's boards outside projects."""
    board_columns = get_table_columns(cursor, "boards")
    if not board_columns:
        raise RuntimeError("The database does not contain a boards table")

    conditions = ["board_name = ?"]
    parameters = [board_name]
    if "user_id" in board_columns:
        conditions.append("COALESCE(user_id, 'system') = ?")
        parameters.append(owner_id)
    if "project_id" in board_columns:
        conditions.append("project_id IS NULL")
    if "deleted_at" in board_columns:
        conditions.append("deleted_at IS NULL")
    rows = cursor.execute(
        f"SELECT board_id FROM boards WHERE {' AND '.join(conditions)} ORDER BY created_at LIMIT 2", parameters
    ).fetchall()
    if len(rows) > 1:
        raise ValueError(f"Multiple boards named {board_name!r} exist for the selected owner.")
    if rows:
        return rows[0][0], False

    board_id = str(uuid.uuid4())
    columns = ["board_id", "board_name"]
    values = [board_id, board_name]
    if "user_id" in board_columns:
        columns.append("user_id")
        values.append(owner_id)

    placeholders = ",".join("?" for _ in columns)
    cursor.execute(
        f"INSERT INTO boards ({', '.join(columns)}) VALUES ({placeholders})",
        values,
    )
    return board_id, True



def file_digest(path: Path) -> bytes:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.digest()


def copy_verified(source: Path, target: Path) -> bool:
    """Publish a verified copy without replacing an existing destination."""
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".import-", suffix=".tmp", dir=target.parent)
    os.close(descriptor)
    temporary_path = Path(temporary)
    try:
        shutil.copy2(source, temporary_path)
        if file_digest(source) != file_digest(temporary_path):
            raise OSError(f"Copy verification failed: {source}")
        with temporary_path.open("r+b") as stream:
            os.fsync(stream.fileno())
        try:
            # A same-directory hard link publishes the whole file atomically and
            # fails if the name already exists, instead of overwriting it.
            os.link(temporary_path, target)
        except FileExistsError:
            if file_digest(target) != file_digest(temporary_path):
                raise FileExistsError(f"Destination conflict: {target}")
            return False
        return True
    finally:
        temporary_path.unlink(missing_ok=True)


def ensure_thumbnail(source: Path, outputs_path: Path, image_subfolder: str, dry_run: bool = False) -> bool:
    """Create a missing InvokeAI-compatible WebP thumbnail without replacing files."""
    root = outputs_path.resolve()
    thumbnail_root = root / "thumbnails"
    target = thumbnail_root / image_subfolder / source.with_suffix(".webp").name
    if not thumbnail_root.resolve().is_relative_to(root) or not target.resolve().is_relative_to(thumbnail_root.resolve()):
        raise ValueError(f"Unsafe thumbnail destination: {target}")
    if target.is_file():
        return False
    if target.exists():
        raise OSError(f"Thumbnail destination is not a file: {target}")
    print(f"{'[DRY] Would create' if dry_run else '[INFO] Creating'} thumbnail: {target}")
    if dry_run:
        return True
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".thumbnail-", suffix=".tmp", dir=target.parent)
    temporary_path = Path(temporary)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            with PIL.Image.open(source) as image:
                # Match InvokeAI's 256-pixel, aspect-preserving WebP previews.
                has_alpha = "A" in image.getbands() or "transparency" in image.info
                with image.convert("RGBA" if has_alpha else "RGB") as thumbnail:
                    thumbnail.thumbnail((256, 256))
                    thumbnail.save(stream, format="WEBP")
            stream.flush()
            os.fsync(stream.fileno())
        with PIL.Image.open(temporary_path) as check:
            check.verify()
        try:
            os.link(temporary_path, target)
        except FileExistsError:
            if not target.is_file():
                raise
            return False
        return True
    finally:
        temporary_path.unlink(missing_ok=True)


def import_strategy(root: Path) -> str:
    config_file = root / "invokeai.yaml"
    config = yaml.safe_load(config_file.read_text(encoding="utf-8-sig")) if config_file.is_file() else {}
    config = config or {}
    strategy = config.get("image_subfolder_strategy", "flat")
    if strategy not in {"flat", "date", "type", "hash"}:
        raise ValueError(f"Unsupported image_subfolder_strategy: {strategy}")
    return strategy


def import_subfolder(strategy: str, name: str, image_category: str = "general") -> str:
    if strategy == "date":
        return datetime.datetime.now().strftime("%Y/%m/%d")
    if strategy == "type":
        return image_category
    if strategy == "hash":
        return name[:2]
    return ""


def main() -> int:
    parser = argparse.ArgumentParser(description="Rescan outputs and restore missing metadata in the DB.")
    parser.add_argument("--db-path", type=Path, help="Override path to invokeai.db")
    parser.add_argument("--outputs-path", type=Path, help="Override path to outputs/images directory")
    parser.add_argument(
        "--recurse",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Recurse into subfolders under outputs/images (default: enabled; use --no-recurse to disable)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Scan and report without updating the DB")
    parser.add_argument("--no-backup", action="store_true", help="Skip DB backup before updating")
    parser.add_argument("--limit", type=int, default=0, help="Limit number of files to process (0 = no limit)")
    parser.add_argument("--source-path", type=Path, help="Optional batch folder; external files are copied into outputs/images")
    parser.add_argument("--board-name", help="Board for newly registered images; blank uses automatic boards")
    parser.add_argument("--owner-id", default="system", help="InvokeAI user ID for restored images and boards")
    parser.add_argument("--destination", choices=("media", "uploads"), default="media", help="Board tab for newly registered images")
    args = parser.parse_args()
    image_category, image_origin = ("user", "external") if args.destination == "uploads" else ("general", "internal")

    config = ConfigMapper()
    root = Path.cwd()
    config_loaded = config.load(root)

    database_path = args.db_path or (config.database_path if config_loaded else None)
    outputs_path = args.outputs_path or (config.outputs_path if config_loaded else None)
    if database_path is None or outputs_path is None:
        print("Unable to determine database or outputs paths.")
        return 1

    if not config_loaded and (args.db_path is None or args.outputs_path is None):
        return 1

    backup_dir = config.database_backup_dir
    if args.db_path is not None or backup_dir is None:
        backup_dir = database_path.parent / "backup"

    if not database_path.exists():
        print(f"Database not found: {database_path}")
        return 1
    if not outputs_path.exists():
        print(f"Outputs/images not found: {outputs_path}")
        return 1

    outputs_path = outputs_path.resolve()
    source_path = (args.source_path or outputs_path).expanduser().resolve()
    if not source_path.is_dir():
        print(f"Source directory not found: {source_path}")
        return 1
    external_source = not source_path.is_relative_to(outputs_path)
    if external_source and outputs_path.is_relative_to(source_path):
        print("Source must not contain the destination images directory.")
        return 1
    strategy = import_strategy(root) if external_source else "flat"
    print(f"Using source  : {source_path}")
    if external_source:
        print(f"External import layout: {strategy}")
    print(f"Using database: {database_path}")
    print(f"Using outputs : {outputs_path}")

    cancellation_checkpoint()
    if not args.dry_run and not args.no_backup:
        backup_db(database_path, backup_dir)

    connection = sqlite3.connect(database_path.resolve().as_uri() + ("?mode=ro" if args.dry_run else "?mode=rw"), uri=True)
    connection.execute("PRAGMA foreign_keys=ON")
    cursor = connection.cursor()

    columns = get_table_columns(cursor, "images")
    user_columns = get_table_columns(cursor, "users")
    if user_columns:
        valid_owner = cursor.execute(
            "SELECT 1 FROM users WHERE user_id = ? AND is_active = 1", (args.owner_id,)
        ).fetchone()
    else:
        valid_owner = args.owner_id == "system"
    if not valid_owner or (args.owner_id != "system" and "user_id" not in columns):
        print("[ERROR] The selected owner is unavailable in this database.")
        connection.close()
        return 1
    other_owner_images = set()
    has_owner_column = "user_id" in columns
    if has_owner_column:
        other_owner_images = {
            row[0] for row in cursor.execute(
                "SELECT image_name FROM images WHERE COALESCE(user_id, 'system') != ?", (args.owner_id,)
            )
        }
    has_file_size_column = "file_size_bytes" in columns
    has_workflow_column = "has_workflow" in columns
    has_subfolder_column = "image_subfolder" in columns

    if not get_table_columns(cursor, "board_images"):
        print("Database does not contain the required board_images table.")
        connection.close()
        return 1

    cursor.execute("SELECT image_name, metadata FROM images")
    existing_metadata = {row[0]: row[1] for row in cursor.fetchall()}
    existing_subfolders = {}
    if has_subfolder_column:
        cursor.execute("SELECT image_name, image_subfolder FROM images")
        existing_subfolders = {row[0]: row[1] or "" for row in cursor.fetchall()}

    image_paths = iter_image_files(source_path, args.recurse)
    # Validate the whole scan before applying --limit or making database changes.
    names = {}
    for path in image_paths:
        cancellation_checkpoint(connection)
        if not path.resolve().is_relative_to(source_path):
            print(f"Image resolves outside the selected images directory: {path}")
            connection.close()
            return 1
        if path.name in names:
            print(f"Ambiguous image name: {names[path.name]} and {path}")
            connection.close()
            return 1
        names[path.name] = path
    destination_files = {}
    if external_source:
        for path in iter_image_files(outputs_path, True):
            destination_files.setdefault(path.name, []).append(path)
    nested_count = sum(path.parent != outputs_path for path in image_paths) if not external_source else (len(image_paths) if strategy != "flat" else 0)
    print(f"Directory scan: {len(image_paths)} images, {nested_count} in subfolders.")
    if nested_count and not has_subfolder_column:
        print("This database has no image_subfolder column; nested images cannot be registered safely.")
        connection.close()
        return 1
    if args.limit > 0:
        image_paths = image_paths[: args.limit]

    stats = {
        "processed": 0,
        "inserted": 0,
        "updated": 0,
        "paths_updated": 0,
        "copied": 0,
        "thumbnails_created": 0,
        "conflicts": 0,
        "skipped_has_metadata": 0,
        "skipped_no_metadata": 0,
        "errors": 0,
        "added_to_import_board": 0,
        "added_to_no_metadata_board": 0,
    }
    date_suffix = datetime.datetime.now().strftime("%y-%m-%d")
    import_board_name = (args.board_name or "").strip() or f"Import-{date_suffix}"
    no_metadata_board_name = (args.board_name or "").strip() or f"No metadata-{date_suffix}"
    board_ids: dict[str, str] = {}
    created_boards: list[str] = []

    report_progress(0, len(image_paths))
    connection.execute("BEGIN")
    for image_path in image_paths:
        cancellation_checkpoint(connection)
        image_name = image_path.name
        stats["processed"] += 1
        if image_name in other_owner_images:
            print(f"[INFO] Skipping {image_name}: registered to another owner")
            report_progress(stats["processed"], len(image_paths))
            continue
        source_image = image_path
        stats_before = stats.copy()
        created_before = len(created_boards)
        cursor.execute("SAVEPOINT import_image")
        completed = False
        try:
            if external_source:
                candidates = destination_files.get(image_name, [])
                if len(candidates) > 1 or (candidates and file_digest(candidates[0]) != file_digest(source_image)):
                    stats["conflicts"] += 1
                    print(f"[CONFLICT] Skipped {source_image}: destination name has different or ambiguous contents")
                    cursor.execute("RELEASE import_image")
                    completed = True
                    continue
                if candidates:
                    if not candidates[0].resolve().is_relative_to(outputs_path):
                        raise ValueError(f"Destination resolves outside outputs/images: {candidates[0]}")
                    image_path = candidates[0]
                    print(f"[INFO] Identical file already present: {image_path}")
                else:
                    # Reuse an existing record's location when its file is missing.
                    folder = existing_subfolders.get(image_name, import_subfolder(strategy, image_name, image_category))
                    image_path = outputs_path / folder / image_name
                    if not image_path.resolve().is_relative_to(outputs_path):
                        raise ValueError(f"Unsafe destination: {image_path}")
                    # Verify readability before publishing a new file.
                    with PIL.Image.open(source_image) as image:
                        image.verify()
                    print(f"{'[DRY] Would copy' if args.dry_run else '[INFO] Copying'} {source_image} -> {image_path}")
                    if not args.dry_run:
                        copy_verified(source_image, image_path)
                    stats["copied"] += 1
                    destination_files[image_name] = [image_path]
                cancellation_checkpoint(connection)
            relative_parent = image_path.parent.relative_to(outputs_path)
            image_subfolder = "" if relative_parent == Path(".") else relative_parent.as_posix()
            if image_subfolder and not has_subfolder_column:
                raise ValueError("This database has no image_subfolder column; nested images cannot be registered safely.")
            thumbnail_source = source_image if args.dry_run else image_path
            if ensure_thumbnail(thumbnail_source, outputs_path, image_subfolder, args.dry_run):
                stats["thumbnails_created"] += 1
            cancellation_checkpoint(connection)
            # Paths must be repaired even for records whose metadata is already present.
            if has_subfolder_column and image_name in existing_metadata:
                if existing_subfolders.get(image_name, "") != image_subfolder:
                    print(f"{'[DRY] Would update' if args.dry_run else '[INFO] Updating'} image path: {image_name} -> {image_subfolder or '(flat)'}")
                    if not args.dry_run:
                        cursor.execute("UPDATE images SET image_subfolder = ? WHERE image_name = ?",
                                       (image_subfolder, image_name))
                    stats["paths_updated"] += 1
            metadata_value = existing_metadata.get(image_name)
            if metadata_value is not None and not is_metadata_missing(metadata_value):
                stats["skipped_has_metadata"] += 1
                cursor.execute("RELEASE import_image")
                completed = True
                continue

            metadata_json, has_workflow, width, height = read_image_metadata(source_image)
            # Existing rows without recoverable metadata need no update. New image files
            # are still registered (with NULL metadata) and added to the import board.
            if metadata_json is None and image_name in existing_metadata:
                stats["skipped_no_metadata"] += 1
                cursor.execute("RELEASE import_image")
                completed = True
                continue

            if image_name in existing_metadata:
                stats["updated"] += 1
                if not args.dry_run:
                    if has_workflow_column:
                        cursor.execute(
                            "UPDATE images SET metadata = ?, has_workflow = ? WHERE image_name = ?",
                            (metadata_json, bool(has_workflow), image_name),
                        )
                    else:
                        cursor.execute(
                            "UPDATE images SET metadata = ? WHERE image_name = ?",
                            (metadata_json, image_name),
                        )
            else:
                stats["inserted"] += 1
                created_at = datetime.datetime.fromtimestamp(
                    os.path.getmtime(source_image),
                    datetime.timezone.utc,
                )
                created_at_str = created_at.strftime("%Y-%m-%d %H:%M:%S")
                columns = [
                    "image_name",
                    "image_origin",
                    "image_category",
                    "width",
                    "height",
                    "metadata",
                    "is_intermediate",
                    "created_at",
                    "updated_at",
                ]
                values = [
                    image_name,
                    image_origin,
                    image_category,
                    width,
                    height,
                    metadata_json,
                    False,
                    created_at_str,
                    created_at_str,
                ]
                if has_subfolder_column:
                    columns.append("image_subfolder")
                    values.append(image_subfolder)
                if has_workflow_column:
                    columns.append("has_workflow")
                    values.append(bool(has_workflow))

                if has_owner_column:
                    columns.append("user_id")
                    values.append(args.owner_id)
                if has_file_size_column:
                    columns.append("file_size_bytes")
                    values.append(thumbnail_source.stat().st_size)

                placeholders = ",".join("?" for _ in columns)
                query = f"INSERT INTO images ({', '.join(columns)}) VALUES ({placeholders})"
                target_board_name = no_metadata_board_name if metadata_json is None else import_board_name

                if not args.dry_run:
                    target_board_id = board_ids.get(target_board_name)
                    if target_board_id is None:
                        target_board_id, board_created = get_or_create_board(cursor, target_board_name, args.owner_id)
                        board_ids[target_board_name] = target_board_id
                        if board_created:
                            created_boards.append(target_board_name)
                    cursor.execute(query, values)
                    cursor.execute(
                        "INSERT INTO board_images (board_id, image_name) VALUES (?, ?)",
                        (target_board_id, image_name),
                    )
                if metadata_json is None:
                    stats["added_to_no_metadata_board"] += 1
                else:
                    stats["added_to_import_board"] += 1
                existing_metadata[image_name] = metadata_json

            cursor.execute("RELEASE import_image")
            completed = True
        except Exception as exc:
            cursor.execute("ROLLBACK TO import_image")
            cursor.execute("RELEASE import_image")
            board_ids.clear()
            del created_boards[created_before:]
            copied = stats["copied"]
            thumbnails_created = stats["thumbnails_created"]
            stats = stats_before
            # Completed filesystem writes survive the per-image database rollback.
            stats["copied"] = copied
            stats["thumbnails_created"] = thumbnails_created
            stats["errors"] += 1
            print(f"Error processing {source_image}: {exc}")
            completed = True
        finally:
            # Handled errors and skips count; interrupted files do not.
            if completed:
                report_progress(stats["processed"], len(image_paths))

    cancellation_checkpoint(connection)
    if not args.dry_run:
        connection.commit()
    connection.close()

    print("\nRescan complete:")
    print(f"  Processed            : {stats['processed']}")
    print(f"  Inserted             : {stats['inserted']}")
    print(f"  Metadata updated     : {stats['updated']}")
    print(f"  Image paths updated  : {stats['paths_updated']}")
    print(f"  Files copied/planned : {stats['copied']}")
    print(f"  Thumbnails made/planned: {stats['thumbnails_created']}")
    print(f"  Conflicts skipped    : {stats['conflicts']}")
    print(f"  Skipped (already in DB with metadata): {stats['skipped_has_metadata']}")
    print(f"  Skipped (already in DB; no metadata found in file): {stats['skipped_no_metadata']}")
    print(f"  Errors               : {stats['errors']}")
    if import_board_name == no_metadata_board_name:
        added = stats["added_to_import_board"] + stats["added_to_no_metadata_board"]
        print(f"  Added to {import_board_name}: {added}")
    else:
        print(f"  Added to {import_board_name}: {stats['added_to_import_board']}")
        print(f"  Added to {no_metadata_board_name}: {stats['added_to_no_metadata_board']}")
    for board_name in created_boards:
        print(f"  Created board         : {board_name}")

    return 0 if stats["errors"] == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())

