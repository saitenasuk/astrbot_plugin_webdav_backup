import asyncio
import inspect
import json
import os
from pathlib import Path
from time import monotonic
from zipfile import ZIP_DEFLATED, ZipFile

from sqlalchemy import select, text

from astrbot.core import sp
from astrbot.core.backup.constants import KB_METADATA_MODELS, MAIN_DB_MODELS
from astrbot.core.backup.exporter import AstrBotExporter
from astrbot.core.utils.astrbot_path import get_astrbot_knowledge_base_path

try:
    from astrbot.core.backup.constants import resolve_safe_kb_dir
except ImportError:

    def resolve_safe_kb_dir(kb_root: Path, kb_id: str) -> Path | None:
        """Resolve a direct, non-symlink child directory for ``kb_id`` under ``kb_root``.

        Args:
            kb_root: Root directory containing knowledge base storage folders.
            kb_id: Knowledge base identifier from metadata.

        Returns:
            Resolved directory path under ``kb_root``, or ``None`` if unsafe.
        """
        if (
            not isinstance(kb_id, str)
            or not kb_id
            or kb_id in {".", "..", "kb.db", "kb.db-wal", "kb.db-shm", "kb.db-journal"}
            or any(ch in kb_id for ch in ("/", "\\", ":", "\x00"))
        ):
            return None
        try:
            candidate = kb_root / kb_id
            if candidate.is_symlink():
                return None
            resolved = candidate.resolve(strict=False)
            if resolved.parent != kb_root.resolve(strict=False):
                return None
            if resolved.exists() and not resolved.is_dir():
                return None
            return resolved
        except (OSError, ValueError):
            return None

NAME = "astrbot_plugin_webdav_backup"
DIRECTORIES = (
    "config",
    "plugins",
    "plugin_data",
    "webchat",
    "skills",
    "t2i_templates",
    "temp",
)


def _write_directories(zf, data, include_temp, plugin_folder, on_progress=None):
    """Write only selected native directory entries and collect manifest statistics.

    Args:
        zf: Open destination archive, exclusively accessed by this worker.
        data: AstrBot data root.
        include_temp: Whether to include the temporary directory.
        plugin_folder: Installed directory name used by AstrBot for plugin config.
        on_progress: Optional thread-safe callback receiving progress dicts.

    Returns:
        Native directory statistics keyed by directory name.
    """
    stats = {}
    active_dirs = [
        name
        for name in DIRECTORIES
        if not (name == "temp" and not include_temp)
        and not (data / name).is_symlink()
        and (data / name).is_dir()
    ]
    total_dirs = len(active_dirs) or 1
    total_files = 0
    total_bytes = 0
    last_emit = 0.0

    for idx, name in enumerate(active_dirs):
        root = data / name
        count = size = 0
        base_pct = 45 + (idx / total_dirs) * 50

        if on_progress:
            last_emit = monotonic()
            on_progress(
                {
                    "stage": "directories",
                    "detail": f"正在打包目录 {name}（{idx + 1}/{len(active_dirs)}）…",
                    "percent": round(base_pct, 1),
                    "determinate": True,
                    "files": total_files,
                    "bytes": total_bytes,
                }
            )

        def raise_walk_error(err):
            raise err

        for folder, dirs, files in os.walk(root, onerror=raise_walk_error):
            parent = Path(folder)
            dirs[:] = [
                d
                for d in dirs
                if d not in (".git", "__pycache__") and not (parent / d).is_symlink()
            ]
            for file in files:
                path = parent / file
                if file.endswith(".pyc") or path.is_symlink() or not path.is_file():
                    continue
                member = f"directories/{name}/{path.relative_to(root).as_posix()}"
                own_config = (
                    name == "config"
                    and parent == root
                    and any(
                        file.startswith(f"{prefix}_config.json")
                        for prefix in {NAME, plugin_folder}
                    )
                )
                if own_config:
                    if not file.endswith("_config.json"):
                        continue
                    config = json.loads(path.read_bytes())
                    config["password"] = ""
                    content = json.dumps(config, ensure_ascii=False, indent=2).encode()
                    zf.writestr(member, content)
                else:
                    zf.write(path, member)
                file_size = zf.getinfo(member).file_size
                count += 1
                size += file_size
                total_files += 1
                total_bytes += file_size
                if on_progress:
                    now = monotonic()
                    if now - last_emit >= 0.25:
                        last_emit = now
                        on_progress(
                            {
                                "stage": "directories",
                                "detail": f"正在打包目录 {name}（已写入 {total_files} 个文件）…",
                                "percent": round(base_pct, 1),
                                "determinate": True,
                                "files": total_files,
                                "bytes": total_bytes,
                            }
                        )
        stats[name] = {"files": count, "size": size}
    return stats


async def create_archive(
    data,
    target,
    main_db,
    kb_manager,
    include_temp: bool,
    plugin_folder=NAME,
    on_progress=None,
):
    """Produce a native ZIP with the standard backup components and optionally temp.

    Args:
        data: AstrBot data directory.
        target: New file in an isolated staging directory outside backed-up trees.
        main_db: Live database owned by the host event loop.
        kb_manager: Host knowledge base manager.
        include_temp: Whether to include the temporary directory.
        plugin_folder: Actual installed folder name.
        on_progress: Optional callback invoked with progress payload dicts.
    """
    if kb_manager is None:
        raise RuntimeError("知识库管理器尚未就绪")

    if getattr(sp, "db_helper", None) is main_db and callable(
        getattr(sp, "flush", None)
    ):
        await sp.flush()

    def emit(payload: dict):
        if on_progress:
            on_progress(payload)

    exporter = AstrBotExporter(main_db, kb_manager)
    with ZipFile(target, "x", compression=ZIP_DEFLATED) as zf:

        def write_json(member, value):
            raw = json.dumps(value, ensure_ascii=False, indent=2, default=str)
            zf.writestr(member, raw)
            exporter._add_checksum(member, raw)

        async def read_tables(db, models):
            # An unreadable table must fail the job. Native restore replaces the DB.
            result = {}
            async with db.get_db() as session:
                await session.execute(text("BEGIN"))
                for name, model in models.items():
                    rows = await session.execute(select(model))
                    result[name] = [
                        exporter._model_to_dict(row) for row in rows.scalars()
                    ]
            return result

        emit(
            {
                "stage": "database",
                "detail": "正在导出主数据库…",
                "percent": 5.0,
                "determinate": True,
            }
        )
        main = await read_tables(main_db, MAIN_DB_MODELS)
        await asyncio.to_thread(write_json, "databases/main_db.json", main)

        emit(
            {
                "stage": "kb",
                "detail": "正在导出知识库元数据…",
                "percent": 15.0,
                "determinate": True,
            }
        )
        metadata = await read_tables(kb_manager.kb_db, KB_METADATA_MODELS)
        await asyncio.to_thread(write_json, "databases/kb_metadata.json", metadata)

        kb_insts = kb_manager.kb_insts or {}
        kb_targets: list[tuple[str, object | None, Path]] = []
        seen_kb_ids: set[str] = set()
        for kb_id, helper in kb_insts.items():
            seen_kb_ids.add(kb_id)
            kb_targets.append((kb_id, helper, Path(helper.kb_dir)))

        kb_db_path = getattr(getattr(kb_manager, "kb_db", None), "db_path", None)
        kb_root = (
            Path(kb_db_path).parent
            if isinstance(kb_db_path, (str, Path))
            else Path(get_astrbot_knowledge_base_path())
        )
        for kb_record in metadata.get("knowledge_bases", []):
            kb_id = kb_record.get("kb_id") if isinstance(kb_record, dict) else None
            if not kb_id or kb_id in seen_kb_ids:
                continue
            kb_dir = resolve_safe_kb_dir(kb_root, kb_id)
            if kb_dir is None:
                raise ValueError(f"Unsafe knowledge base ID in metadata: {kb_id!r}")
            seen_kb_ids.add(kb_id)
            kb_targets.append((kb_id, None, kb_dir))

        kbs_with_chunks = {
            doc.get("kb_id")
            for doc in metadata.get("kb_documents", [])
            if isinstance(doc, dict) and (doc.get("chunk_count") or 0) > 0
        }

        docs_params = inspect.signature(exporter._export_kb_documents).parameters
        docs_supports_kb_dir = (
            "kb_dir" in docs_params and "expect_documents" in docs_params
        )
        faiss_supports_kb_dir = (
            "kb_dir" in inspect.signature(exporter._export_faiss_index).parameters
        )
        media_supports_kb_dir = (
            "kb_dir" in inspect.signature(exporter._export_kb_media_files).parameters
        )
        manifest_supports_exported_kbs = (
            "exported_kb_dirs"
            in inspect.signature(exporter._generate_manifest).parameters
        )

        exported_kb_dirs: dict[str, Path] = {}
        total_kbs = len(kb_targets)
        for idx, (kb_id, helper, kb_dir) in enumerate(kb_targets, start=1):
            exported_kb_dirs[kb_id] = kb_dir
            emit(
                {
                    "stage": "kb",
                    "detail": f"正在导出知识库（{idx}/{total_kbs}）…",
                    "percent": round(15.0 + (idx / max(total_kbs, 1)) * 15.0, 1),
                    "determinate": True,
                }
            )
            expect_docs = (kb_dir / "index.faiss").exists() or (
                kb_id in kbs_with_chunks
            )
            if docs_supports_kb_dir:
                documents = await exporter._export_kb_documents(
                    helper,
                    kb_dir=kb_dir,
                    expect_documents=expect_docs,
                )
            else:
                vec_db = (
                    getattr(helper, "vec_db", None) if helper is not None else None
                )
                document_storage = getattr(vec_db, "document_storage", None)
                if (
                    document_storage is not None
                    and getattr(document_storage, "engine", True) is not None
                ):
                    docs = await document_storage.get_documents(
                        metadata_filters={},
                        offset=0,
                        limit=None,
                    )
                    documents = {"documents": docs}
                else:
                    doc_db_path = kb_dir / "doc.db"
                    if not doc_db_path.is_file():
                        if expect_docs:
                            raise FileNotFoundError(
                                f"Missing knowledge base document store: {doc_db_path}"
                            )
                        documents = {"documents": []}
                    else:
                        from astrbot.core.db.vec_db.faiss_impl.document_storage import (
                            DocumentStorage,
                        )

                        temp_storage = DocumentStorage(str(doc_db_path))
                        await temp_storage.connect()
                        try:
                            docs = await temp_storage.get_documents(
                                metadata_filters={},
                                offset=0,
                                limit=None,
                            )
                            documents = {"documents": docs}
                        finally:
                            await temp_storage.close()

            await asyncio.to_thread(
                write_json, f"databases/kb_{kb_id}/documents.json", documents
            )

            if faiss_supports_kb_dir:
                await exporter._export_faiss_index(zf, helper, kb_id, kb_dir=kb_dir)
            elif helper is not None:
                await exporter._export_faiss_index(zf, helper, kb_id)
            else:
                index_path = kb_dir / "index.faiss"
                if index_path.exists():
                    zf.write(str(index_path), f"databases/kb_{kb_id}/index.faiss")

            if media_supports_kb_dir:
                await exporter._export_kb_media_files(zf, helper, kb_id, kb_dir=kb_dir)
            elif helper is not None:
                await exporter._export_kb_media_files(zf, helper, kb_id)
            else:
                media_dir = kb_dir / "medias" / kb_id
                if media_dir.exists():
                    for folder, _, files in os.walk(media_dir):
                        for file in files:
                            file_path = Path(folder) / file
                            rel_path = file_path.relative_to(kb_dir).as_posix()
                            zf.write(str(file_path), f"files/kb_media/{kb_id}/{rel_path}")

        emit(
            {
                "stage": "config",
                "detail": "正在导出配置文件…",
                "percent": 32.0,
                "determinate": True,
            }
        )
        for filename in ("cmd_config.json", "mcp_server.json"):
            path = data / filename
            if path.is_file() and not path.is_symlink():
                content = await asyncio.to_thread(path.read_bytes)
                member = f"config/{filename}"
                zf.writestr(member, content)
                exporter._add_checksum(member, content)

        attachments = main.get("attachments", [])
        emit(
            {
                "stage": "attachments",
                "detail": (
                    f"正在导出附件文件（{len(attachments)} 条记录）…"
                    if attachments
                    else "正在检查附件文件…"
                ),
                "percent": 40.0,
                "determinate": True,
            }
        )
        await exporter._export_attachments(zf, attachments)

        loop = asyncio.get_running_loop()
        dir_progress = (
            (lambda payload: loop.call_soon_threadsafe(on_progress, payload))
            if on_progress
            else None
        )
        stats = await asyncio.to_thread(
            _write_directories, zf, data, include_temp, plugin_folder, dir_progress
        )
        if on_progress:
            await asyncio.sleep(0)

        emit(
            {
                "stage": "manifest",
                "detail": "正在生成清单并完成打包…",
                "percent": 98.0,
                "determinate": True,
            }
        )
        if manifest_supports_exported_kbs:
            manifest = exporter._generate_manifest(
                main, metadata, stats, exported_kb_dirs=exported_kb_dirs
            )
        else:
            manifest = exporter._generate_manifest(main, metadata, stats)
            kb_documents = manifest.setdefault("tables", {}).setdefault(
                "kb_documents", {}
            )
            for kb_id in exported_kb_dirs:
                kb_documents.setdefault(kb_id, "documents")
            kb_media = manifest.setdefault("files", {}).setdefault("kb_media", {})
            for kb_id, kb_dir in exported_kb_dirs.items():
                if kb_id not in kb_insts:
                    media_dir = kb_dir / "medias" / kb_id
                    if media_dir.exists():
                        media_files = [
                            file for _, _, files in os.walk(media_dir) for file in files
                        ]
                        if media_files:
                            kb_media[kb_id] = media_files

        namelist = set(zf.namelist())
        manifest.setdefault(
            "has_config",
            "config/cmd_config.json" in namelist
            or "config/mcp_server.json" in namelist,
        )
        manifest.setdefault(
            "has_knowledge_bases",
            bool(metadata.get("knowledge_bases"))
            or bool(manifest.get("tables", {}).get("kb_documents")),
        )
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
