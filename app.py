"""CASTA demo: a Streamlit view of the Solution Design Report's review workbench (C10).

Run:  streamlit run app.py
Synthetic data only. The model is scripted (see sample_data.py); nothing is sent anywhere.
"""
import html

import streamlit as st

import casta_bridge
from core import (AI_NOTICE, DOC_CLASSES, PRECISIONS, CastaError, ScriptedExtractor,
                  Store, locate)
from sample_data import (MATTER_ID, REJECTION_TESTS, RESPONSES, SAMPLE_DOCS, USERS)

st.set_page_config(page_title="CASTA demo", layout="wide")

ORIGIN_LABEL = {"client_account": "Client account", "document_extracted": "Extracted from document"}


# ------------------------------------------------------------------ state
def fresh_store() -> Store:
    return Store({u: {"role": v["role"], "matters": set(v["matters"])} for u, v in USERS.items()})


if "store" not in st.session_state:
    st.session_state["store"] = fresh_store()
store: Store = st.session_state["store"]


def extractor():
    if st.session_state.get("simulate_timeout"):
        def down(doc):
            raise TimeoutError("simulated provider timeout")
        return down
    return ScriptedExtractor(RESPONSES)


def extractor_for(doc):
    """Documents imported from prostasia-casta are re-run through the casta pipeline."""
    if doc.document_id in st.session_state.get("casta_docs", set()) and not st.session_state.get("simulate_timeout"):
        casta, home = casta_bridge.load_casta()
        return casta_bridge.CastaExtractor(casta, casta_bridge.casta_config(casta, home))
    return extractor()


def import_casta_case(user, case_dir):
    """Open a prostasia-casta case folder as its own matter, assigned to the demo team."""
    try:
        matter_id = casta_bridge.case_id_of(case_dir)
        # the team assigned to the sample matter is assigned to imported cases too;
        # anyone else is still refused (and the refusal is logged) by import_case
        for u in store.users.values():
            if MATTER_ID in u["matters"]:
                u["matters"].add(matter_id)
        report = casta_bridge.import_case(store, user, matter_id, case_dir)
    except CastaError as err:
        st.session_state["flash_error"] = f"Case import failed: {err.code}: {err}"
    else:
        st.session_state.setdefault("casta_docs", set()).update(d[0] for d in report.documents)
        st.session_state["pending_matter"] = matter_id
        st.session_state["flash"] = report.summary()
    st.rerun()


def act(fn, *args, done="Done", **kwargs):
    """Run a store action; show the error code on failure, refresh on success."""
    try:
        fn(*args, **kwargs)
    except CastaError as err:
        st.error(f"{err.code}: {err}")
        return
    st.session_state["flash"] = done
    st.rerun()


def load_sample(user):
    for name, cls, pages in SAMPLE_DOCS:
        try:
            doc = store.register_document(user, MATTER_ID, name, cls, pages)
            store.process_document(user, doc.document_id, extractor())
        except CastaError as err:
            st.session_state["flash"] = f"Sample load stopped: {err.code}: {err}"
            break
    else:
        st.session_state["flash"] = "Sample matter loaded"
    st.session_state["pending_matter"] = MATTER_ID
    st.rerun()


def source_html(doc, e):
    page = doc.pages[e.page_no - 1] if 1 <= e.page_no <= len(doc.pages) else ""
    span = locate(page, e.quote) if page else None
    esc = html.escape
    if span:
        s, t = span
        body = (esc(page[:s]) + "<mark style='background:#ffe066;color:#000'>"
                + esc(page[s:t]) + "</mark>" + esc(page[t:]))
    else:
        body = esc(page) or "(source page unavailable)"
    return ("<div style='white-space:pre-wrap;border:1px solid #8886;"
            f"border-radius:6px;padding:8px'>{body}</div>")


def status_line(e):
    return (f"**Origin:** {ORIGIN_LABEL[e.origin_type]} · **Verification:** {e.verification_state} · "
            f"**Review:** {e.review_state} · **Conflict:** {e.conflict_state}")


# ---------------------------------------------------------------- sidebar
with st.sidebar:
    st.header("CASTA demo")
    user = st.selectbox("Signed in as", list(USERS), key="user")
    st.caption(f"Role: {USERS[user]['role']} · Matter access: "
               f"{', '.join(sorted(store.users[user]['matters'])) or 'none'}")
    matters = [MATTER_ID] + sorted({m for u in store.users.values() for m in u["matters"]} - {MATTER_ID})
    if "pending_matter" in st.session_state:
        st.session_state["matter"] = st.session_state.pop("pending_matter")
    matter = st.selectbox("Matter", matters, key="matter")
    st.checkbox("Simulate model timeout", key="simulate_timeout",
                help="Processing fails visibly after 3 attempts; untick and retry.")
    if st.button("Load sample matter", type="primary"):
        load_sample(user)
    with st.expander("Open a prostasia-casta case folder"):
        st.caption("Runs the prostasia-casta pipeline (origin policy, injection screen, C1-C7 "
                   "controls), then the workbench Gate. Blocked events go to Quarantine, escalation "
                   "flags become warnings, cross-document date conflicts become flags.")
        default = casta_bridge.default_case_dir()
        case_dir = st.text_input("Case folder (contains manifest.json)", str(default or ""))
        if st.button("Import case folder", disabled=not case_dir.strip()):
            import_casta_case(user, case_dir.strip())
    if st.button("Reset demo"):
        st.session_state["store"] = fresh_store()
        st.session_state.pop("casta_docs", None)
        st.session_state["pending_matter"] = MATTER_ID
        st.rerun()
    st.caption("Synthetic data only. The model is scripted, not live. "
               "Reviewer decisions are the only way an entry reaches the record.")

st.title("Project Prostasía: CASTA review workbench")
st.info(AI_NOTICE + ". Prototype of the design in the Solution Design Report.")
if "flash" in st.session_state:
    st.success(st.session_state.pop("flash"))
if "flash_error" in st.session_state:
    st.error(st.session_state.pop("flash_error"))

try:
    store.check_access(user, matter)
except CastaError as err:
    st.error(f"{err.code}: {err}. Switch to an assigned user in the sidebar.")
    st.stop()

tabs = st.tabs(["Documents", "Review", "Quarantine", "Conflicts", "Record and export", "Audit log"])
entries = [e for e in store.entries.values() if e.matter_id == matter]

# -------------------------------------------------------------- documents
with tabs[0]:
    docs = [d for d in store.documents.values() if d.matter_id == matter]
    if not docs:
        st.write("No documents yet. Use **Load sample matter** in the sidebar, or upload a .txt below.")
    else:
        st.dataframe([{
            "id": d.document_id, "file": d.filename, "class": d.doc_class, "status": d.status,
            "reason": d.failure_reason,
            "entries": sum(e.document_id == d.document_id for e in entries),
            "notes": "; ".join(d.warnings)} for d in docs])
        for d in docs:
            if d.status in ("failed", "needs_attention"):
                st.warning(f"{d.document_id} {d.filename}: {d.status} ({d.failure_reason})")
                if st.button(f"Retry {d.document_id}", key=f"retry_{d.document_id}"):
                    act(store.process_document, user, d.document_id, extractor_for(d),
                        done=f"Retried {d.document_id}")

    with st.expander("Upload a synthetic .txt (regex demo extractor, no AI)"):
        st.caption("Separate pages with a form-feed character. Sentences containing a date like "
                   "'March 4, 2025' become candidate entries; each is checked by the Quote Gate.")
        up = st.file_uploader("Text file", type=["txt"])
        cls = st.selectbox("Document class", list(DOC_CLASSES), index=2, key="up_class")
        if up is not None and st.button("Register and process"):
            text = up.getvalue().decode("utf-8", errors="replace")
            try:
                doc = store.register_document(user, matter, up.name, cls, text.split("\f"))
            except CastaError as err:
                st.error(f"{err.code}: {err}")
            else:
                act(store.process_document, user, doc.document_id, extractor(),
                    done=f"Processed {up.name}")

    with st.expander("Try the rejection rules (FR-1)"):
        for label, (fname, fcls, fpages) in REJECTION_TESTS.items():
            if st.button(label, key=f"rej_{label}"):
                try:
                    store.register_document(user, matter, fname, fcls, fpages)
                    st.warning("Unexpectedly accepted")
                except CastaError as err:
                    st.error(f"{label}: rejected with {err.code}: {err}")

# ----------------------------------------------------------------- review
with tabs[1]:
    state = st.selectbox("Show entries in state", ["proposed", "needs_info", "approved", "rejected"])
    shown = sorted((e for e in entries if e.review_state == state),
                   key=lambda e: (e.date_start or "9999", e.entry_id))
    st.caption(f"{len(shown)} entries")
    for e in shown:
        doc = store.documents[e.document_id]
        title = f"{e.entry_id} · {e.date_start or e.date_text or 'undated'} · {e.event_description}"
        with st.expander(title):
            st.caption(AI_NOTICE if e.review_state != "approved" else "AI-proposed, human-approved")
            st.markdown(status_line(e))
            if e.warnings:
                st.warning("Warnings to clear before approval (edit the entry or acknowledge below): "
                           + ", ".join(e.warnings))
            if e.conflict_check_pending:
                st.warning("Conflict check pending: approval is blocked until it completes.")
            if e.dropped_fields:
                st.info("Ignored fields in model output: " + ", ".join(e.dropped_fields))
            st.markdown(f"**Source:** {doc.filename}, page {e.page_no} ({doc.doc_class})")
            st.markdown(source_html(doc, e), unsafe_allow_html=True)

            k = e.entry_id
            note = st.text_input("Reason, question or override note", key=f"note_{k}")
            ack = st.checkbox("I reviewed the warnings", key=f"ack_{k}") if e.warnings else False
            cols = st.columns(4)
            if e.review_state == "proposed":
                if cols[0].button("Approve", key=f"approve_{k}"):
                    act(store.decide, user, k, "approve", e.version, override_note=note,
                        ack_warning=ack, done=f"{k} approved")
                if cols[1].button("Reject", key=f"reject_{k}"):
                    act(store.decide, user, k, "reject", e.version, note=note, done=f"{k} rejected")
                if cols[2].button("Needs info", key=f"ni_{k}"):
                    act(store.decide, user, k, "needs_info", e.version, note=note, done=f"{k} needs info")
            elif e.review_state == "needs_info":
                if cols[0].button("Reopen", key=f"reopen_{k}"):
                    act(store.decide, user, k, "reopen", e.version, done=f"{k} reopened")
                if cols[1].button("Reject", key=f"reject_{k}"):
                    act(store.decide, user, k, "reject", e.version, note=note, done=f"{k} rejected")
            elif e.review_state == "rejected":
                if cols[0].button("Restore", key=f"restore_{k}"):
                    act(store.decide, user, k, "restore", e.version, done=f"{k} restored")

            if e.review_state in ("proposed", "needs_info", "approved"):
                with st.form(key=f"edit_{k}"):
                    st.markdown("**Edit** (an edit returns an approved entry to *proposed* and clears verification)")
                    d_in = st.text_input("Description", e.event_description)
                    c1, c2, c3 = st.columns(3)
                    dt_in = c1.text_input("Date as written", e.date_text or "")
                    ds_in = c2.text_input("Date (ISO)", e.date_start or "")
                    pr_in = c3.selectbox("Precision", PRECISIONS, index=PRECISIONS.index(e.date_precision))
                    pa_in = st.text_input("Parties (comma separated)", ", ".join(e.parties))
                    if st.form_submit_button("Save edit"):
                        act(store.edit_entry, user, k, {
                            "event_description": d_in.strip(), "date_text": dt_in.strip() or None,
                            "date_start": ds_in.strip() or None, "date_precision": pr_in,
                            "parties": [p.strip() for p in pa_in.split(",") if p.strip()]},
                            e.version, note="edited in workbench", done=f"{k} edited")
                with st.form(key=f"verify_{k}"):
                    st.markdown("**Verify** against an authoritative source")
                    basis = st.text_input("Verification basis", key=f"basis_{k}")
                    if st.form_submit_button("Mark verified"):
                        act(store.verify_entry, user, k, basis, e.version, done=f"{k} verified")

            hist = [h for h in store.history if h["entry_id"] == k]
            st.caption("History: " + " → ".join(f"{h['action']} ({h['actor']})" for h in hist))

# ------------------------------------------------------------- quarantine
with tabs[2]:
    quarantined = [e for e in entries if e.review_state == "quarantined"]
    st.caption("Candidates that failed the Source-Quote Gate. They are never shown as normal entries.")
    if not quarantined:
        st.write("Nothing quarantined.")
    for e in quarantined:
        doc = store.documents[e.document_id]
        with st.expander(f"{e.entry_id} · {e.quarantine_reason} · {e.event_description}"):
            st.markdown(f"**Model claimed** (page {e.page_no}):")
            st.code(e.quote or "(none)")
            if 1 <= e.page_no <= len(doc.pages):
                st.markdown(f"**Actual text of {doc.filename}, page {e.page_no}:**")
                st.markdown(source_html(doc, e), unsafe_allow_html=True)
            k = e.entry_id
            with st.form(key=f"resource_{k}"):
                pg = st.number_input("Correct page", min_value=1, value=max(e.page_no, 1), step=1)
                qt = st.text_area("Verbatim quote from that page")
                if st.form_submit_button("Re-source (runs the Gate again)"):
                    act(store.resource_entry, user, k, int(pg), qt.strip(), e.version,
                        done=f"{k} re-sourced")
            why = st.text_input("Reason for rejecting", key=f"qrej_note_{k}")
            if st.button("Reject", key=f"qrej_{k}"):
                act(store.decide, user, k, "reject", e.version, note=why, done=f"{k} rejected")

# -------------------------------------------------------------- conflicts
with tabs[3]:
    flags = [f for f in store.flags.values() if f.matter_id == matter]
    st.caption("CASTA flags conflicts and never resolves them. Escalated flags can only be closed by an attorney.")
    if not flags:
        st.write("No conflicts flagged.")
    for f in flags:
        a, b = store.entries[f.entry_a], store.entries[f.entry_b]
        tag = "escalated to attorney" if f.escalated else f.state
        with st.expander(f"{f.flag_id} · {f.conflict_type} conflict · {tag} · similarity {f.score}"):
            for x in (a, b):
                dx = store.documents[x.document_id]
                st.markdown(f"**{x.entry_id}** ({ORIGIN_LABEL[x.origin_type]}, {x.review_state}): "
                            f"{x.event_description} · **{x.date_start}** · {dx.filename} p.{x.page_no}")
                st.caption(f'"{x.quote}"')
            if f.state == "open":
                note = st.text_input("Note", key=f"fnote_{f.flag_id}")
                c1, c2 = st.columns(2)
                if c1.button("Escalate to attorney", key=f"esc_{f.flag_id}"):
                    act(store.escalate_flag, user, f.flag_id, note, done=f"{f.flag_id} escalated")
                if c2.button("Close with note", key=f"close_{f.flag_id}"):
                    act(store.close_flag, user, f.flag_id, note, done=f"{f.flag_id} closed")
            else:
                st.write(f"Closed by {f.closed_by}: {f.closed_note}")

# ----------------------------------------------------------------- record
with tabs[4]:
    approved = [e for e in entries if e.review_state == "approved"]
    st.subheader("Matter record (approved entries only)")
    if approved:
        st.dataframe([{"entry": e.entry_id, "date": e.date_start or e.date_text or "undated",
                       "description": e.event_description, "origin": ORIGIN_LABEL[e.origin_type],
                       "verification": e.verification_state,
                       "conflict": "OPEN" if e.conflict_state == "open" else "",
                       "source": f"{store.documents[e.document_id].filename} p.{e.page_no}"}
                      for e in sorted(approved, key=lambda e: (e.date_start or "9999", e.entry_id))],
                     )
    else:
        st.write("No approved entries yet. Approve entries in the Review tab.")
    if st.button("Build draft snapshot"):
        act(store.build_draft, user, matter, done="Draft snapshot built")
    for s in [x for x in store.snapshots.values() if x.matter_id == matter]:
        st.markdown(f"**{s.snapshot_id}** · {s.state} · {len(s.rows)} entries"
                    + (f" · accepted by {s.accepted_by}" if s.state == "accepted" else ""))
        if s.state == "draft":
            open_ids = [eid for eid in s.pins if store.entries[eid].conflict_state == "open"]
            ack = st.multiselect("Acknowledge entries with open conflicts", open_ids,
                                 key=f"snack_{s.snapshot_id}")
            if st.button("Accept as attorney", key=f"accept_{s.snapshot_id}"):
                act(store.accept_snapshot, user, s.snapshot_id, ack, done=f"{s.snapshot_id} accepted")
        try:
            data = store.export_csv(user, s.snapshot_id, log=False)
            st.download_button("Download CSV", data, file_name=f"{s.snapshot_id}.csv", mime="text/csv",
                               key=f"dl_{s.snapshot_id}", on_click=store.log_export,
                               args=(user, s.snapshot_id))
        except CastaError as err:
            st.error(f"{err.code}: {err}")

# ------------------------------------------------------------------ audit
with tabs[5]:
    st.caption("Append-only. Every AI proposal, decision, denial and export is recorded.")
    st.dataframe([{"seq": h["seq"], "time": h["time"], "actor": h["actor"], "type": h["actor_type"],
                   "action": h["action"], "entry": h["entry_id"], "note": h["note"],
                   "before": str(h["before"] or ""), "after": str(h["after"] or "")}
                  for h in reversed(store.history)])
