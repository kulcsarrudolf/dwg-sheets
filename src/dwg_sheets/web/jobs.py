"""Export jobs: one uploaded drawing, its sheets, and the PDFs, kept in a private folder.

Each job lives in `<work_dir>/<job id>/`:
    input/<drawing>     the upload
    pdf/<sheet>.pdf     the exports
    job.json            the state the browser polls

The state file is the single source of truth, so the web process holds no job
state in memory. Jobs are deleted after their time to live, because drawings
carry client details.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import time
import uuid
import zipfile
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from ..cadcraft import CadCraftError
from ..export import Options, Plan, SheetResult
from ..raster import PNG_QUALITY

JOB_ID = re.compile(r"^[0-9a-f]{32}$")


@dataclass
class SheetInfo:
    name: str
    scale: float
    page_mm: list[float]
    double: bool
    file: str  # file name inside pdf/
    status: str = "pending"  # pending | done | failed
    error: str | None = None
    label: str = ""  # unique: the number, with -1, -2, ... when several sheets share it
    png: str | None = None  # image file name inside pdf/, when images were asked for
    png_dpi: int | None = None
    thumb: str | None = None  # preview image file name inside pdf/, once it is drawn


@dataclass
class JobState:
    id: str
    drawing: str
    created: float
    status: str = "queued"  # queued | reading | exporting | done | failed
    error: str | None = None  # English message, for API users
    # Stable id and values for the message, so the page can show it in the reader's language:
    # no_sheets, unreadable, partial {failed, total}, unexpected
    error_code: str | None = None
    error_params: dict = field(default_factory=dict)
    sheets: list[SheetInfo] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)
    duplicates: dict[str, int] = field(default_factory=dict)  # sheet numbers several sheets share
    images: str = "none"  # none | standard | 2x: PNG images next to the PDFs (see raster.PNG_QUALITY)
    compact: bool = True  # each PDF holds only its own sheet (see export.Options.compact)
    # Settings the person gave (title_pattern, scale_pattern, units, margins_mm); what is left out is worked out.
    request: dict = field(default_factory=dict)
    profile: dict | None = None  # what the drawing was read with (profile.Profile), once it is read

    @property
    def running(self) -> bool:
        return self.status in ("queued", "reading", "exporting")

    def to_json(self) -> dict:
        return asdict(self)

    @classmethod
    def from_json(cls, data: dict) -> JobState:
        sheets = [SheetInfo(**s) for s in data.pop("sheets", [])]
        return cls(**data, sheets=sheets)


class JobBusy(Exception):
    """The job is still running, so it cannot start over yet."""


class JobStore:
    def __init__(self, root: Path, ttl_seconds: float) -> None:
        self.root = root
        self.ttl = ttl_seconds
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    # Paths -----------------------------------------------------------------

    def dir(self, job_id: str) -> Path:
        if not JOB_ID.match(job_id):
            raise KeyError(job_id)
        return self.root / job_id

    def pdf_dir(self, job_id: str) -> Path:
        return self.dir(job_id) / "pdf"

    def output_path(self, job_id: str, file: str) -> Path:
        """A PDF, PNG or preview of this job, only if the job lists it (so no path from the URL reaches the disk)."""
        state = self.load(job_id)
        if not any(file in (s.file, s.png, s.thumb) and s.status == "done" for s in state.sheets):
            raise KeyError(file)
        return self.pdf_dir(job_id) / file

    # State -----------------------------------------------------------------

    def create(
        self,
        drawing_name: str,
        write_upload: Callable[[Path], None],
        images: str = "none",
        request: dict | None = None,
        compact: bool = True,
    ) -> JobState:
        job_id = uuid.uuid4().hex
        d = self.root / job_id
        (d / "input").mkdir(parents=True)
        try:
            write_upload(d / "input" / _safe_upload_name(drawing_name))
        except BaseException:
            shutil.rmtree(d, ignore_errors=True)
            raise
        state = JobState(job_id, drawing_name, time.time(), images=images, compact=compact, request=request or {})
        self.save(state)
        return state

    def reset(self, job_id: str, request: dict) -> JobState:
        """Start a finished job over with other settings: its files go, the upload stays.

        Raises KeyError if there is no such job and JobBusy while it is still running.
        """
        with self._lock:
            old = self.load(job_id)
            if old.running:
                raise JobBusy(job_id)
            state = JobState(old.id, old.drawing, old.created, images=old.images, compact=old.compact, request=request)
            shutil.rmtree(self.pdf_dir(job_id), ignore_errors=True)
            for z in self.dir(job_id).glob("sheets*.zip"):
                z.unlink(missing_ok=True)
            self._write(state)
        return state

    def input_path(self, job_id: str) -> Path:
        (path,) = (self.dir(job_id) / "input").iterdir()
        return path

    def load(self, job_id: str) -> JobState:
        path = self.dir(job_id) / "job.json"
        try:
            data = json.loads(path.read_text())
        except FileNotFoundError:
            raise KeyError(job_id) from None
        return JobState.from_json(data)

    def save(self, state: JobState) -> None:
        with self._lock:
            self._write(state)

    def _write(self, state: JobState) -> None:
        d = self.dir(state.id)
        tmp = d / "job.json.tmp"
        tmp.write_text(json.dumps(state.to_json()))
        os.replace(tmp, d / "job.json")

    def delete(self, job_id: str) -> None:
        shutil.rmtree(self.dir(job_id), ignore_errors=True)

    def fail_interrupted(self) -> int:
        """Close the jobs a stopped server left running: finished sheets stay, the rest are failed.

        Jobs run inside the server process, so at start-up nothing can still be working on one.
        Call it only then, and only with one server process on this folder.
        """
        closed = 0
        for d in self.root.iterdir():
            if not (d.is_dir() and JOB_ID.match(d.name)):
                continue
            try:
                state = self.load(d.name)
            except (KeyError, ValueError, TypeError):
                continue  # half-written job: purge_expired removes it
            if not state.running:
                continue
            for s in state.sheets:
                if s.status == "pending":
                    s.status, s.error = "failed", "Interrupted: the server restarted during the export."
            _settle(state)
            if not state.sheets:
                state.error = "Interrupted: the server restarted before the drawing was read."
                state.error_code = "unexpected"
            self.save(state)
            closed += 1
        return closed

    def purge_expired(self, now: float | None = None) -> int:
        now = time.time() if now is None else now
        removed = 0
        for d in self.root.iterdir():
            if not (d.is_dir() and JOB_ID.match(d.name)):
                continue
            try:
                created = self.load(d.name).created
            except (KeyError, ValueError, TypeError):
                created = d.stat().st_mtime  # half-written job: fall back to the folder's age
            if now - created > self.ttl:
                shutil.rmtree(d, ignore_errors=True)
                removed += 1
        return removed

    # Downloads -------------------------------------------------------------

    def zip_path(self, job_id: str, only: Iterable[int] | None = None) -> Path:
        """Exported PDFs (and images) in one ZIP, built once and kept.

        With no `only`, every sheet, once the job is done. With `only`, the sheets at those positions in
        the job's list that are finished, at any time; there must be at least one.
        """
        state = self.load(job_id)
        if only is None:
            if state.status != "done":
                raise KeyError(job_id)
            picked = [s for s in state.sheets if s.status == "done"]
            path = self.dir(job_id) / "sheets.zip"
        else:
            wanted = sorted({i for i in only if 0 <= i < len(state.sheets) and state.sheets[i].status == "done"})
            if not wanted:
                raise KeyError(job_id)
            picked = [state.sheets[i] for i in wanted]
            key = hashlib.sha1(",".join(map(str, wanted)).encode()).hexdigest()[:16]
            path = self.dir(job_id) / f"sheets-{key}.zip"
        if not path.exists():
            tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")  # two requests may build it at once
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
                for s in picked:
                    for name in filter(None, (s.file, s.png)):
                        z.write(self.pdf_dir(job_id) / name, name)
            os.replace(tmp, path)
        return path


# The exporter is injected so tests can run without CADCraft.
Planner = Callable[[Path, Path, Options, str], Plan]
Exporter = Callable[[Plan, Options, Callable[[SheetResult], None]], list[SheetResult]]


def run_job(store: JobStore, job_id: str, options: Options, planner: Planner, exporter: Exporter) -> None:
    """Find and export the sheets of one job, saving progress to its state file as it goes."""
    state = store.load(job_id)
    try:
        state.status = "reading"
        store.save(state)
        drawing = store.input_path(job_id)
        stem = Path(state.drawing).stem
        req = state.request
        options = replace(
            options,
            png_dpi=PNG_QUALITY.get(state.images),
            compact=state.compact,
            title_pattern=req.get("title_pattern") or None,
            scale_pattern=req.get("scale_pattern") or None,
            units=req.get("units") or "auto",
            margins_mm=tuple(req["margins_mm"]) if req.get("margins_mm") else options.margins_mm,
        )
        p = planner(drawing, store.pdf_dir(job_id), options, stem)
        state.profile = p.profile.to_json()
        state.sheets = [
            SheetInfo(
                r.name,
                r.scale,
                list(r.page_mm),
                r.double,
                r.file.name,
                label=r.label,
                png=r.png.name if r.png else None,
            )
            for r in p.results
        ]
        state.skipped = [{"name": s.name, "reason": s.reason, "code": s.code} for s in p.skipped]
        state.duplicates = dict(p.duplicates)
        if not p.results:
            state.status = "failed"
            state.error = "No sheets found. Each sheet needs a title block text inside a rectangular frame."
            state.error_code = "no_sheets"
            store.save(state)
            return
        state.status = "exporting"
        store.save(state)

        # Each result to its own row. Not by name or file: sheets can share a number.
        info_for = {id(r): info for r, info in zip(p.results, state.sheets, strict=True)}
        progress_lock = threading.Lock()  # sheets finish on several export threads

        def on_done(r: SheetResult) -> None:
            with progress_lock:
                info = info_for[id(r)]
                info.status = "done" if r.ok else "failed"
                info.error = r.error
                info.png_dpi = r.png_dpi
                info.thumb = r.thumb.name if r.thumb and r.ok else None
                store.save(state)

        exporter(p, options, on_done)
        _settle(state)
    except CadCraftError as e:
        state.status = "failed"
        state.error = f"The drawing could not be read: {e}"
        state.error_code = "unreadable"
    except Exception as e:  # keep the job readable for the browser whatever went wrong
        state.status = "failed"
        state.error = f"Unexpected error: {e}"
        state.error_code = "unexpected"
    store.save(state)


def _settle(state: JobState) -> None:
    """The job's final status from its sheets: done if any sheet was exported."""
    failed = [s for s in state.sheets if s.status != "done"]
    state.status = "done" if len(failed) < len(state.sheets) else "failed"
    if failed:
        state.error = f"{len(failed)} of {len(state.sheets)} sheet(s) could not be exported."
        state.error_code = "partial"
        state.error_params = {"failed": len(failed), "total": len(state.sheets)}


def _safe_upload_name(name: str) -> str:
    base = Path(name).name
    suffix = Path(base).suffix.lower()
    return f"drawing{suffix}" if suffix in (".dwg", ".dxf") else "drawing"
