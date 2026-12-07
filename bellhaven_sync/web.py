"""Local review app. Every CRM write happens here, and only after an explicit approval."""
from __future__ import annotations

import threading

from flask import Flask, flash, redirect, render_template, request, url_for

from .apply import ApplyError, apply_proposal
from .config import get_settings
from .crm import CRMClient, CRMError
from .store import Store

KIND_LABELS = {
    "update_fields": "Field update",
    "reparent": "Re-parent",
    "chow": "Change of ownership",
    "mark_duplicate": "Duplicate",
    "create_account": "New account",
    "departed": "Not on website",
}
CLASS_LABELS = {
    "confident_match": "Confident match",
    "match_needs_fix": "Match - needs fix",
    "new_location": "No CRM account",
    "not_on_website": "Not on website",
}


def create_app() -> Flask:
    settings = get_settings()
    store = Store(settings.db_path)
    app = Flask(__name__)
    app.secret_key = "local-review-app"
    run_lock = threading.Lock()

    def crm() -> CRMClient:
        return CRMClient(settings.crm_base_url, settings.api_token)

    @app.context_processor
    def inject():
        def crm_link(account_id: str) -> str:
            base = settings.crm_browser_account_url
            return f"{base.rstrip('/')}/{account_id}" if base and account_id else ""
        return {"KIND_LABELS": KIND_LABELS, "CLASS_LABELS": CLASS_LABELS, "crm_link": crm_link,
                "counts": store.counts()}

    @app.get("/")
    def queue():
        status = request.args.get("status", "pending")
        kind = request.args.get("kind", "")
        proposals = store.list_proposals(None if status == "all" else status)
        if kind:
            proposals = [p for p in proposals if p["kind"] == kind]
        return render_template("queue.html", proposals=proposals, status=status, kind=kind,
                               run=store.latest_run())

    @app.get("/p/<fp>")
    def detail(fp: str):
        p = store.get_proposal(fp)
        if not p:
            return "Not found", 404
        return render_template("detail.html", p=p)

    @app.post("/p/<fp>/approve")
    def approve(fp: str):
        p = store.get_proposal(fp)
        if not p or p["status"] not in ("pending", "failed"):
            flash("This proposal is not awaiting a decision.", "error")
            return redirect(url_for("queue"))
        reviewer = request.form.get("reviewer", "").strip() or "reviewer"
        try:
            res = apply_proposal(crm(), store, p, reviewer=reviewer, reviewer_note=request.form.get("note", ""))
            new_id = res.get("created_account_id")
            flash(f"Approved and written to CRM: {p['title']}" + (f" (new account {new_id})" if new_id else ""), "ok")
        except (ApplyError, CRMError) as exc:
            flash(f"Not applied: {exc}", "error")
            return redirect(url_for("detail", fp=fp))
        return redirect(request.form.get("next") or url_for("queue"))

    @app.post("/p/<fp>/reject")
    def reject(fp: str):
        p = store.get_proposal(fp)
        if not p or p["status"] not in ("pending", "failed"):
            flash("This proposal is not awaiting a decision.", "error")
            return redirect(url_for("queue"))
        store.set_status(fp, "rejected", reviewer=request.form.get("reviewer", "").strip() or "reviewer",
                         reviewer_note=request.form.get("note", ""))
        flash(f"Rejected (will not be proposed again): {p['title']}", "ok")
        return redirect(request.form.get("next") or url_for("queue"))

    @app.get("/locations")
    def locations():
        run = store.latest_run()
        rows = store.run_locations(run["id"]) if run else []
        accts = store.run_accounts(run["id"]) if run else []
        return render_template("locations.html", rows=rows, accts=accts, run=run)

    @app.get("/history")
    def history():
        return render_template("history.html", entries=store.audit())

    @app.post("/run")
    def run_now():
        from .pipeline import run
        if not run_lock.acquire(blocking=False):
            flash("A run is already in progress.", "error")
            return redirect(url_for("queue"))
        try:
            stats = run(settings)
            q = stats["queue"]
            flash(f"Pipeline run {stats['run_id']} finished: {q['new']} new, {q['refreshed']} still pending, "
                  f"{q['skipped_already_decided']} already decided (skipped), {q['superseded']} superseded.", "ok")
        except Exception as exc:  # surface any failure to the reviewer
            flash(f"Run failed: {exc}", "error")
        finally:
            run_lock.release()
        return redirect(url_for("queue"))

    return app
