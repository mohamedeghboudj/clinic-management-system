"""End-to-end panel-to-service authorization, expiry and edge validation tests."""

from __future__ import annotations

import asyncio
import gc
import json
import tkinter as tk
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from tkinter import ttk as real_ttk
from types import SimpleNamespace
from typing import cast
from uuid import UUID, uuid4

import pytest

from clinic_management.api.clinical_routes import ClinicalHttpHandlers, JsonResult
from clinic_management.application.clinical.service import ClinicalService
from clinic_management.desktop.panels import _clinical_helpers, _clinical_layout
from clinic_management.desktop.panels._clinical_helpers import (
    SelectionLike,
    configure_clinical_styles,
    format_hint_label,
    is_high_contrast_windows,
)
from clinic_management.desktop.panels.clinical import ClinicalPanel
from clinic_management.desktop.views import clinical as clinical_views
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.shared.errors import AuthenticationError, ClinicError
from tests.support.clinical_transaction import memory_workflow_appointment_context
from tests.unit.application.test_clinical_workflow import APPT_ID, PATIENT_ID, _setup_clinic

type _Pending = tuple[
    Callable[[], Awaitable[object]], Callable[[object], None], Callable[[str], None]
]
_HC_ROOT: list[tk.Tk] = []


@dataclass(frozen=True, slots=True)
class _Sel:
    """In-test Selection double."""

    patient_id: UUID | None = None
    appointment_id: UUID | None = None
    consultation_id: UUID | None = None
    service_ids: tuple[UUID, ...] = ()
    invoice_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class _Sess:
    """In-test ActiveSession double."""

    principal: Principal
    client: _HandlerBridgeTransport
    epoch: int


class _DeferredJobs:
    """Jobs double supporting both immediate execution and deferred cancellation."""

    def __init__(self, *, immediate: bool = True) -> None:
        """Initialize callback queues."""
        self.immediate = immediate
        self.pending: list[_Pending] = []
        self.cancelled: list[int] = []
        self._seq = 0

    def post(self, callback: Callable[[], None]) -> None:
        """Invoke posted callback on Tk."""
        callback()

    def submit[T](
        self,
        work: Callable[[], Awaitable[T]],
        done: Callable[[T], None],
        failed: Callable[[str], None],
    ) -> Callable[[], None]:
        """Run work now or enqueue for manual pumping."""
        self._seq += 1
        jid = self._seq
        if not self.immediate:
            self.pending.append((work, lambda r: done(r), failed))  # type: ignore[arg-type]
            return lambda: self.cancelled.append(jid)
        try:
            res = asyncio.run(work())
        except Exception as exc:  # noqa: BLE001 -- test double converts failure to code
            failed(str(getattr(exc, "code", None) or "UNAVAILABLE"))
        else:
            done(res)
        return lambda: self.cancelled.append(jid)

    def run_next(self) -> None:
        """Run one pending job synchronously."""
        work, done, failed = self.pending.pop(0)
        try:
            res = asyncio.run(work())
        except Exception as exc:  # noqa: BLE001 -- test double converts failure to code
            failed(str(getattr(exc, "code", None) or "UNAVAILABLE"))
        else:
            done(res)


class _Host:
    """Host double wrapping a real Principal and HTTP bridge."""

    def __init__(
        self, principal: Principal, client: _HandlerBridgeTransport, *, immediate: bool = True
    ) -> None:
        """Initialize host session state."""
        self.jobs = _DeferredJobs(immediate=immediate)
        self.session = _Sess(principal=principal, client=client, epoch=1)
        self._sel: SelectionLike = _Sel()
        self.expired = 0

    def current(self) -> SelectionLike:
        """Return active selection."""
        return self._sel

    def select(self, value: SelectionLike) -> None:
        """Store updated selection."""
        self._sel = value

    def expire(self) -> None:
        """Record auth expiration call."""
        self.expired += 1


@dataclass
class _HttpReq:
    """Minimal ``HttpRequest`` passed into ``ClinicalHttpHandlers``."""

    headers: Mapping[str, str]
    match_info: Mapping[str, str]
    query: Mapping[str, str]
    raw_body: str = ""

    async def text(self) -> str:
        """Return JSON body string."""
        return self.raw_body


class _HandlerBridgeTransport:
    """Routes ``ClinicalApiClient`` HTTP calls straight to real ``ClinicalHttpHandlers``."""

    def __init__(self, workflow: ClinicalService, principal: Principal) -> None:
        """Initialize handler bridge for a fixed acting principal."""
        self.workflow = workflow
        self.handlers = ClinicalHttpHandlers(workflow)
        self.principal = principal
        self.force_error: ClinicError | None = None
        self.payload_log: list[dict[str, object]] = []

    async def request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, object] | None = None,
        query: dict[str, str] | None = None,
        key: UUID | None = None,
        version: int | None = None,
    ) -> dict[str, object]:
        """Dispatch clinical v1 endpoint to real server handlers."""
        if self.force_error is not None:
            raise self.force_error
        headers: dict[str, str] = {}
        if key is not None:
            headers["Idempotency-Key"] = str(key)
        if version is not None:
            headers["If-Match"] = f'"{version}"'
        raw = json.dumps(body) if body is not None else "{}"
        parts = [p for p in path.split("/") if p]
        if (
            method == "GET"
            and len(parts) == 3
            and parts[0] == "appointments"
            and parts[2] == "context"
        ):
            payload = memory_workflow_appointment_context(
                self.workflow, self.principal, UUID(parts[1])
            )
            self.payload_log.append(payload)
            return payload
        req = _HttpReq(
            headers=headers, match_info=self._match(parts), query=query or {}, raw_body=raw
        )
        res = await self._dispatch(method, parts, req)
        payload = cast("dict[str, object]", dict(res.body))
        self.payload_log.append(payload)
        return payload

    @staticmethod
    def _match(parts: list[str]) -> dict[str, str]:
        """Extract UUID path parameters from clinical route."""
        if len(parts) >= 2 and parts[0] == "consultations":
            return {"consultation_id": parts[1]}
        if len(parts) >= 2 and parts[0] == "clinical-entries":
            return {"entry_id": parts[1]}
        if len(parts) >= 2 and parts[0] == "patients":
            return {"patient_id": parts[1]}
        return {}

    async def _dispatch(self, method: str, parts: list[str], req: _HttpReq) -> JsonResult:
        """Select matching ``ClinicalHttpHandlers`` coroutine."""
        corr = uuid4()
        p = self.principal
        if method == "POST" and parts == ["consultations"]:
            return await self.handlers.start(req, principal=p, correlation_id=corr)
        if method == "PATCH" and len(parts) == 3 and parts[2] == "note":
            return await self.handlers.save_note(req, principal=p, correlation_id=corr)
        if method == "POST" and len(parts) == 3 and parts[2] == "finalize":
            return await self.handlers.finalize(req, principal=p, correlation_id=corr)
        if method == "POST" and len(parts) == 3 and parts[2] == "amendments":
            return await self.handlers.amend(req, principal=p, correlation_id=corr)
        if method == "POST" and parts == ["prescriptions"]:
            return await self.handlers.prescribe(req, principal=p, correlation_id=corr)
        if method == "GET" and len(parts) == 3 and parts[2] == "history":
            return await self.handlers.history(req, principal=p)
        if method == "GET" and parts == ["services"]:
            return await self.handlers.services(req, principal=p)
        if method == "GET" and len(parts) == 2 and parts[0] == "consultations":
            return await self.handlers.consultation(req, principal=p)
        if method == "GET" and len(parts) == 2 and parts[0] == "clinical-entries":
            return await self.handlers.corrections(req, principal=p)
        raise AssertionError(f"Unhandled route {method} {parts}")


class _MockVar:
    """In-memory StringVar for display-less CI fallback."""

    def __init__(self, master: object = None, value: str = "") -> None:
        """Initialize variable value."""
        del master
        self._value = value

    def get(self) -> str:
        """Read variable."""
        return self._value

    def set(self, value: str) -> None:
        """Write variable."""
        self._value = value


class _MockWidget:
    """Minimal widget stub for X11-less Linux CI."""

    def __init__(self, _master: object | None = None, **kw: object) -> None:
        """Initialize stub state."""
        cmd = kw.get("command")
        self._cmd = cmd if callable(cmd) else None
        self.state = str(kw.get("state", "normal"))
        var = kw.get("textvariable")
        self._var = var if isinstance(var, _MockVar) else None
        self.buf = ""
        self.rows: list[str] = []
        self._sel: list[int] = []

    def _noop(self, *_a: object, **_k: object) -> None:
        """Ignore layout hooks."""

    grid = pack = grid_configure = columnconfigure = rowconfigure = bind = _noop
    focus_set = mark_set = withdraw = geometry = update_idletasks = destroy = _noop

    def configure(self, **kw: object) -> None:
        """Store disabled/normal state."""
        if "state" in kw:
            self.state = str(kw["state"])

    def cget(self, key: str) -> str:
        """Return widget option."""
        return self.state if key == "state" else ""

    def delete(self, *_a: object) -> None:
        """Reset widget content."""
        self.buf = ""
        self.rows.clear()
        self._sel.clear()

    def insert(self, _i: object, val: str) -> None:
        """Insert string/row."""
        self.buf += val
        self.rows.append(val)

    def get(self, *_a: object) -> str:
        """Read content."""
        return self._var.get() if self._var is not None else self.buf

    def invoke(self) -> None:
        """Trigger command when active."""
        if self._cmd is not None and self.state != "disabled":
            self._cmd()

    curselection = lambda self: tuple(self._sel)  # noqa: E731
    index = lambda self, _m: "1.0"  # noqa: E731
    focus_get = lambda self: None  # noqa: E731

    def selection_set(self, index: int) -> None:
        """Select row index."""
        self._sel = [index]


@pytest.fixture(scope="module", autouse=True)
def _teardown_hc_root() -> Iterator[None]:
    """Destroy module-level Tk root cleanly when module tests finish."""
    yield
    while _HC_ROOT:
        _HC_ROOT.pop().destroy()
    gc.collect()


@contextmanager
def _container(monkeypatch: pytest.MonkeyPatch) -> Iterator[tk.Misc]:
    """Yield isolated container on shared Tk root or headless mock."""
    if not _HC_ROOT:
        try:
            root = tk.Tk()
            root.withdraw()
            root.geometry("1366x768")
            _HC_ROOT.append(root)
        except tk.TclError:
            fake_tk = SimpleNamespace(
                StringVar=_MockVar,
                Text=_MockWidget,
                Listbox=_MockWidget,
                Entry=_MockWidget,
                TclError=tk.TclError,
            )
            fake_ttk = SimpleNamespace(
                Frame=_MockWidget,
                Label=_MockWidget,
                Button=_MockWidget,
                Entry=_MockWidget,
                LabelFrame=_MockWidget,
                Style=lambda _w=None: SimpleNamespace(
                    configure=lambda *_a, **_k: None, map=lambda *_a, **_k: None
                ),
            )
            for attr in ("__init__", "grid", "columnconfigure", "rowconfigure", "bind", "destroy"):
                monkeypatch.setattr(real_ttk.Frame, attr, lambda *_a, **_k: None)
            for mod in (_clinical_layout, clinical_views):
                monkeypatch.setattr(mod, "tk", fake_tk)
                monkeypatch.setattr(mod, "ttk", fake_ttk)
            monkeypatch.setattr(_clinical_helpers, "ttk", fake_ttk)
            yield cast("tk.Misc", _MockWidget())
            return
    frame = real_ttk.Frame(_HC_ROOT[0])
    frame.grid(row=0, column=0, sticky="nsew")
    try:
        yield frame
    finally:
        frame.destroy()


def test_real_clinical_handlers_enforce_assignment_and_hide_narrative(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prove assigned doctor workflow succeeds while secretary and unassigned doctor are denied."""
    _, workflow, doc_a, doc_b, secretary = _setup_clinic()
    doc_tx = _HandlerBridgeTransport(workflow, doc_a)
    with _container(monkeypatch) as frame:
        panel_a = ClinicalPanel(frame, _Host(doc_a, doc_tx), confirm=lambda _t, _m: True)
        try:
            panel_a.show(_Sel(patient_id=PATIENT_ID, appointment_id=APPT_ID))
            panel_a.view_frame.note_text.insert("1.0", "Confidential BP 180/95")
            panel_a._on_start_clicked()
            assert panel_a.state.consultation is not None
            cons_id = panel_a.state.consultation.consultation_id
            panel_a.save("Confidential BP 180/95 revised")
            panel_a.finalize()

            assert not any(
                "Confidential" in json.dumps(p)
                for p in doc_tx.payload_log
                if "items" in p and "services" in str(p)
            )
            svc_payload = next(
                p
                for p in doc_tx.payload_log
                if isinstance(p.get("items"), list) and "unit_price" in json.dumps(p["items"])
            )
            svc_items = cast("list[dict[str, object]]", svc_payload["items"])
            assert (
                svc_items
                and "unit_price" in svc_items[0]
                and "Confidential" not in json.dumps(svc_payload)
            )
        finally:
            panel_a.close()

        denied_codes = {"PERMISSION_DENIED", "ACCESS_DENIED", "CLINICAL_ACCESS_DENIED", "NOT_FOUND"}
        for denied_actor in (doc_b, secretary):
            denied_tx = _HandlerBridgeTransport(workflow, denied_actor)
            panel_denied = ClinicalPanel(
                frame, _Host(denied_actor, denied_tx), confirm=lambda _t, _m: True
            )
            try:
                panel_denied.show(
                    _Sel(patient_id=PATIENT_ID, appointment_id=APPT_ID, consultation_id=cons_id)
                )
                assert panel_denied.state.error_code in denied_codes
                assert "[Denied]" in panel_denied.widgets.status_var.get()
                assert panel_denied.view_frame.note_text.get("1.0", "end-1c") == ""
                assert "Confidential" not in panel_denied.widgets.status_var.get()
                assert "Confidential" not in json.dumps(denied_tx.payload_log)
            finally:
                panel_denied.close()


def test_pending_fetch_cancelled_on_signout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify closing the panel cancels pending background fetches cleanly."""
    _, workflow, doc_a, _, _ = _setup_clinic()
    tx = _HandlerBridgeTransport(workflow, doc_a)
    with _container(monkeypatch) as frame:
        host = _Host(doc_a, tx, immediate=False)
        panel = ClinicalPanel(frame, host, confirm=lambda _t, _m: True)
        panel.show(_Sel(patient_id=PATIENT_ID, appointment_id=APPT_ID))
        assert len(host.jobs.pending) == 1
        panel.close()
        assert len(host.jobs.cancelled) == 1
        host.jobs.run_next()
        assert panel.closed is True


def _exercise_closed_panel(panel2: ClinicalPanel) -> None:
    """Ensure closed panel ignores subsequent user and host callbacks safely."""
    panel2.open_visit(APPT_ID, PATIENT_ID)
    panel2.start("x")
    panel2.save("x")
    panel2.show(_Sel(patient_id=PATIENT_ID))
    panel2.refresh(None)
    panel2.set_responsive_width(950)
    panel2._amend_entry("r", "t")
    for name in (
        "finalize reload _focus_filter _on_escape _compare_conflict "
        "_on_note_edited _add_rx_item _issue_rx _open_selected_history "
        "_confirm_services_for_billing"
    ).split():
        getattr(panel2, name)()


def test_validation_edges_high_contrast_and_auth_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify empty-action guards, shortcut focus, down reorder and auth expiry handling."""
    _, workflow, doc_a, _, _ = _setup_clinic()
    tx = _HandlerBridgeTransport(workflow, doc_a)
    with _container(monkeypatch) as frame:
        panel2 = ClinicalPanel(frame, _Host(doc_a, tx, immediate=True), confirm=lambda _t, _m: True)
        try:
            panel2.save("Pre-start save routes safely")
            for action in (
                panel2._issue_rx,
                panel2._open_selected_history,
                lambda: panel2._amend_entry("", ""),
                panel2._confirm_services_for_billing,
            ):
                action()
                assert "[! Error]" in panel2.widgets.status_var.get()
            panel2.open_visit(APPT_ID, PATIENT_ID)
            assert panel2.state.appointment_id == APPT_ID and panel2.frame is panel2.widgets.root
            panel2.refresh(None)
            panel2.show(_Sel(patient_id=PATIENT_ID, appointment_id=APPT_ID, service_ids=(uuid4(),)))
            panel2.reload()
            panel2._compare_conflict()
            panel2._on_note_edited()
            panel2._focus_filter()
            keys = ("name", "strength", "form", "dose", "route", "frequency", "duration")
            r1 = ("MedA", "10mg", "tab", "1", "po", "od", "5d")
            r2 = ("MedB", "", "", "2", "po", "bd", "3d")
            for row in (r1, r2):
                for k, v in zip(keys, row, strict=True):
                    panel2.widgets.rx_vars[k].set(v)
                panel2._add_rx_item()
            panel2.view_frame.rx_list.selection_set(0)
            panel2._move_rx_item(1)
            assert [i.medication.name for i in panel2.state.prescription_items] == ["MedB", "MedA"]
            panel2._on_resize(SimpleNamespace(widget=panel2.widgets.root, width=850))  # type: ignore[arg-type]
            tx.force_error = AuthenticationError(code="UNAUTHENTICATED", message_key="auth.expired")
            panel2.refresh(None)
            assert cast("_Host", panel2.host).expired >= 1

            async def _boom() -> None:
                """Raise non-domain worker exception for safe error path."""
                raise RuntimeError("boom")

            panel2._submit_read(_boom)
            status = panel2.widgets.status_var.get().lower()
            assert "str" not in status or "unavailable" in status
            assert "Reconnected" in format_hint_label(None)
            monkeypatch.setattr(_clinical_helpers, "is_high_contrast_windows", lambda: True)
            configure_clinical_styles(frame)
            monkeypatch.undo()
            assert isinstance(is_high_contrast_windows(), bool)
        finally:
            panel2.close()
        _exercise_closed_panel(panel2)
