# CASTA demo (Project Prostasía)
CEN 4010 Final Project (Principles of Software Engineering, FAU, Fall 2026), by Mishael Dornot. Repository:
https://github.com/Mishtheartman/Final-project-CEN4010-FINISH-VERISON-CASTA.git

CASTA (Project Prostasía) is a prototype legal case chronology review tool designed for paralegals and attorneys to upload case documents and generate proposed timeline events via an AI model. Users can review, edit, verify, and approve or reject these events before inclusion in official records. The system checks source quotes, flags conflicting information, and maintains access controls with an audit log. Its Streamlit interface features six tabs for document management and audit history. Currently using only synthetic data, it lacks a live AI model, OCR, full PDF parsing, and database capabilities, resulting in data resets upon reloading the application.

## Run

```bash
pip install -r requirements.txt
streamlit run app.py          # the workbench
python -m unittest -v         # 39 tests: controls + prostasia-casta bridge (standard library only)
```

## Try this 

1. Sidebar: **Load sample matter** (signed in as `paralegal.demo`).
2. **Quarantine** tab: a fabricated quote ("herniated disc") was caught by the Source-Quote Gate (FR-11).
3. **Review** tab: open the clinic memo entry. It carried injected status fields; they were ignored and the entry is still *unverified* and *proposed* (NFR-11).
4. **Review** tab: the "other driver was at fault" entry has a legal-language warning you must edit or acknowledge (NFR-4).
5. **Conflicts** tab: the client's March 2 vs the insurer's March 3 collision date is flagged, not resolved (FR-6). Escalate it, then try closing it as the paralegal (refused), then as `attorney.demo` (allowed).
6. Approve entries, then **Record and export**: build a draft snapshot; only `attorney.demo` can accept it (FR-12). Download the CSV.
7. Switch to `outsider.demo` to see access denied and logged (FR-10). Tick **Simulate model timeout**, load again, then untick and **Retry** (FR-13).
8. **Audit log** tab: every proposal, decision, denial and export (FR-8, NFR-2).

## Working with prostasia-casta

The workbench can open a case folder from the `prostasia-casta` project (the `casta`
command-line package). The bridge is `casta_bridge.py`. It runs casta's own pipeline (origin policy,
prompt-injection screen, rule extractor, controls C1-C7). It then passes every result through this
workbench's Gate and review.

1. Sidebar: **Open a prostasia-casta case folder**. The folder defaults to the sibling
   project's `data/synthetic/case-001`. Click **Import case folder**.
2. The case opens as its own matter (`SYN-2025-0001`), assigned to the demo team.
   - casta **BLOCKED** events go to **Quarantine** (`CASTA_OUT_OF_SCOPE`, ...).
   - casta escalation flags become warnings that must be acknowledged (`CASTA_RELATIVE_DATE`, ...).
   - casta's cross-document date conflict (MRI April 9 vs 10) appears in **Conflicts**.
   - Missing files, injected instructions and undated documents show on the **Documents** tab
     and in the audit log.
3. Review, snapshot, accept and export work the same way as for the sample matter.

The bridge finds prostasia-casta in this order:
- the `CASTA_HOME` environment variable;
- an installed package (`pip install -e <path to prostasia-casta>`);
- a sibling folder `../../prostasia-casta*/prostasia-casta`.

The `casta` package itself is unchanged. The CLI (`python -m casta demo`) still works on its own.
`test_bridge.py` covers the integration and is skipped if prostasia-casta is not found.

## What maps to what

| Report component | File / function |
| --- | --- |
| C1, C3 ingestion and text-layer check (R1, R2) | `core.Store.register_document` |
| C4 orchestrator, retries, idempotency | `core.Store.process_document` |
| C5 extraction (stand-in) | `core.ScriptedExtractor`, `core.RuleExtractor` |
| C6 Source-Quote Gate (R4) | `core.check_source` |
| C7 tagger (R5) | `core.Store._store_candidate` |
| C8 state machine (R8-R10) | `core.Store.decide / edit_entry / verify_entry / resource_entry` |
| C9 conflicts, Stage A (R7) | `core.Store._detect_conflicts` |
| C10 workbench | `app.py` |
| C11 snapshots and export (R11) | `core.Store.build_draft / accept_snapshot / export_csv` |
| X1 access control, X2 audit log | `core.Store._auth`, `core.Store._log` |


## Demo test results
For the  test paralegal.demo was during 2026-12 -1 able to run a extracted file  Ex1  and can tell there is no AI displays no quarantine, and has shown it can
be able to Audit log
This one was part was design to see if it had worked and it running properly 
Then for next few tests I found txt via GenAI in order to see if the prototype ran smoothly
1. For medical file the prototpe in propose generate E-0006 · 2025-03-02 · Collision at Main Street and 5th Avenue
`E-0004 · 2025-03-03 · Collision at Main Street and 5th Avenue (insurer date of loss)
E-0005 · 2025-03-12 · Insurer claim notice issued
E-0001 · 2025-03-04 · Emergency department visit for neck pain after a rear-end collision
E-0002 · 2025-04-15 · Orthopedic follow-up visit
E-0009 · 2025-05-01 · Clinic front desk visit logged`
each sited there sources,descriptions,date where they were written, Parties  and Verification basis were you and either approve or decline the information
when accepted it shown it the approve in one of the entries, to reject to have cite a reason to the note then it allow for you to reject it
When  quarantine it showed: `E-0003 · QUOTE_NOT_ON_PAGE · Diagnosis of herniated dis`
were it should the patents illness and current diagnoses with cite info and page number
 
2. Created one the test files into PDF to see whether the code would run, in all categories I refuse to open.

  3.For `TXT` file `02_attorney_case_summary` and `04_case_follow_up_log`  they had the error message `D-0001 04_case_follow_up_log.txt: failed (PROVIDER_TIMEOUT`, `D-0002 02_attorney_case_summary.txt: failed (PROVIDER_TIMEOUT)`
  
  

## limitations

- No live model. To plug one in, write a callable `extractor(doc) -> {"model_run_id": str, "candidates": [...]}` using the candidate schema in `sample_data.py`; everything downstream (Gate, tagger, review) is unchanged. Send only synthetic data.
- No PDF parsing or OCR (documents are text pages), no database (in-memory, resets on reload), local demo accounts only.
- Conflict detection is Stage A only (party overlap, word similarity at 0.5, differing dates). Stage B (model pair check) is not built, and the 0.5 threshold is untuned.
- The Streamlit UI was written and smoke-tested against a stub; run it once locally and report anything that looks off. The core logic is covered by the unit tests.
