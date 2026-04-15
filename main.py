# =============================================================================
# main.py — Orchestration Entry Point
# =============================================================================
# This file does three things:
#   1. Defines the workflow structure (what steps run in what order)
#   2. Runs a background polling loop so workers can pick up tasks from Orkes
#   3. Triggers sample invoice runs to demonstrate the workflow
#
# Architecture:
#   - The workflow lives in Orkes Conductor (cloud). It manages state,
#     routing, and the human review queue — we don't build any of that.
#   - This script connects to Orkes over its REST API (no SDK) and acts as
#     the "worker host" — it polls for pending tasks, runs the Python logic,
#     and reports results back.
#   - Credentials and server URL come from the .env file.
# =============================================================================

import argparse
import inspect
import os
import threading
import time

import requests

try:
    import pdfplumber
    HAS_PDFPLUMBER = True
except ImportError:
    HAS_PDFPLUMBER = False

from dotenv import load_dotenv
load_dotenv()  # reads CONDUCTOR_SERVER_URL, CONDUCTOR_AUTH_KEY, etc. from .env

import workers


# -----------------------------------------------------------------------------
# Configuration — loaded from .env
# -----------------------------------------------------------------------------
CONDUCTOR_SERVER_URL = os.environ["CONDUCTOR_SERVER_URL"].rstrip("/")
CONDUCTOR_AUTH_KEY = os.environ["CONDUCTOR_AUTH_KEY"]
CONDUCTOR_AUTH_SECRET = os.environ["CONDUCTOR_AUTH_SECRET"]

# Base URL for the Orkes UI — used to print a clickable link after each run
BASE_UI_URL = "https://developer.orkescloud.com"


# -----------------------------------------------------------------------------
# Workflow Definition
# -----------------------------------------------------------------------------
# This is the blueprint for the invoice approval workflow.
# It tells Orkes what tasks to run, in what order, and how to route between them.
# The workflow is registered once in the Orkes UI; this definition is kept here
# as the source of truth for the POC.
#
# Flow:
#   extract_fields → ai_validate_invoice → route_by_rule
#                                               ├── [auto_approve=true]  → notify_and_log
#                                               └── [default]            → human_review → notify_and_log
WORKFLOW_DEFINITION = {
    "name": "invoice_approval_workflow",
    "description": "Invoice approval workflow with AI validation and human review escalation",
    "version": 1,
    "tasks": [
        {
            # Step 1: Parse the invoice into structured fields (vendor, amount, date, line items)
            "name": "extract_fields",
            "taskReferenceName": "extract_fields_ref",
            "type": "SIMPLE",          # SIMPLE = handled by an external Python worker
            "inputParameters": {
                "invoice_payload": "${workflow.input.invoice_payload}"
            }
        },
        {
            # Step 2: Send to Claude for validation — outputs confidence_score and auto_approve flag
            "name": "ai_validate_invoice",
            "taskReferenceName": "ai_validate_invoice_ref",
            "type": "SIMPLE",
            "inputParameters": {
                "vendor_name": "${extract_fields_ref.output.vendor_name}",
                "amount": "${extract_fields_ref.output.amount}",
                "date": "${extract_fields_ref.output.date}",
                "line_items": "${extract_fields_ref.output.line_items}"
            }
        },
        {
            # Step 3: Route based on the auto_approve flag set by Claude
            # "true"   → skip human review, go straight to notify_and_log
            # anything else → escalate to human_review task first
            "name": "route_by_rule",
            "taskReferenceName": "route_by_rule_ref",
            "type": "SWITCH",          # SWITCH = Conductor's built-in conditional branching
            "expression": "${ai_validate_invoice_ref.output.auto_approve}",
            "evaluatorType": "value-param",
            "inputParameters": {
                "switchCaseValue": "${ai_validate_invoice_ref.output.auto_approve}"
            },
            "decisionCases": {
                # Branch A: auto-approved (amount < $5k AND confidence >= 0.85)
                "true": [
                    {
                        "name": "notify_and_log",
                        "taskReferenceName": "notify_and_log_auto_ref",
                        "type": "SIMPLE",
                        "inputParameters": {
                            "vendor_name": "${extract_fields_ref.output.vendor_name}",
                            "amount": "${extract_fields_ref.output.amount}",
                            "final_status": "AUTO_APPROVED",
                            "confidence_score": "${ai_validate_invoice_ref.output.confidence_score}"
                        }
                    }
                ]
            },
            # Branch B (default): escalate — finance team reviews in the Orkes UI
            "defaultCase": [
                {
                    # HUMAN task — Conductor pauses the workflow here and shows it
                    # in the Orkes human tasks UI for the finance team to approve/reject
                    "name": "human_review",
                    "taskReferenceName": "human_review_ref",
                    "type": "HUMAN",
                    "inputParameters": {
                        "vendor_name": "${extract_fields_ref.output.vendor_name}",
                        "amount": "${extract_fields_ref.output.amount}",
                        "reason": "${ai_validate_invoice_ref.output.reason}",
                        "anomalies": "${ai_validate_invoice_ref.output.anomalies}",
                        "confidence_score": "${ai_validate_invoice_ref.output.confidence_score}"
                    }
                },
                {
                    "name": "notify_and_log",
                    "taskReferenceName": "notify_and_log_human_ref",
                    "type": "SIMPLE",
                    "inputParameters": {
                        "vendor_name": "${extract_fields_ref.output.vendor_name}",
                        "amount": "${extract_fields_ref.output.amount}",
                        "final_status": "ESCALATED_TO_HUMAN",
                        "confidence_score": "${ai_validate_invoice_ref.output.confidence_score}"
                    }
                }
            ]
        }
    ],
    "inputParameters": ["invoice_payload"],
    "outputParameters": {
        "vendor_name": "${extract_fields_ref.output.vendor_name}",
        "amount": "${extract_fields_ref.output.amount}",
        "auto_approve": "${ai_validate_invoice_ref.output.auto_approve}",
        "confidence_score": "${ai_validate_invoice_ref.output.confidence_score}"
    },
    "schemaVersion": 2,
    "restartable": True,
    "workflowStatusListenerEnabled": False,
    "ownerEmail": "admin@example.com",
    "timeoutPolicy": "ALERT_ONLY",
    "timeoutSeconds": 0
}

# Maps Orkes task names to the Python functions that handle them (defined in workers.py)
WORKER_REGISTRY = {
    "extract_fields": workers.extract_fields,
    "ai_validate_invoice": workers.ai_validate_invoice,
    "notify_and_log": workers.notify_and_log,
}


# -----------------------------------------------------------------------------
# OrkesClient — Direct REST API wrapper
# -----------------------------------------------------------------------------
# Handles all communication with the Orkes Conductor REST API.
# Uses key_id + key_secret to obtain a short-lived JWT token, then attaches
# it as X-Authorization header on every subsequent request.
# No third-party Conductor SDK — just the requests library.
class OrkesClient:

    def __init__(self, server_url: str, key_id: str, key_secret: str):
        self.server_url = server_url
        self.key_id = key_id
        self.key_secret = key_secret
        self._token = None  # cached JWT, refreshed automatically on expiry

    def _get_token(self) -> str:
        """Fetches a JWT from Orkes using the app key credentials. Cached until a 401 forces a refresh."""
        if self._token:
            return self._token
        url = f"{self.server_url}/token"
        resp = requests.post(
            url,
            json={"keyId": self.key_id, "keySecret": self.key_secret},
        )
        print(f"[auth] POST {url} → {resp.status_code}")
        if resp.status_code != 200:
            print(f"[auth] response body: {resp.text[:300]}")
        resp.raise_for_status()
        data = resp.json()
        print(f"[auth] response keys: {list(data.keys())}")
        self._token = data["token"]
        print(f"[auth] token acquired: {self._token[:20]}...")
        return self._token

    def _request(self, method: str, path: str, **kwargs) -> requests.Response:
        """Makes an authenticated request. Retries once with a fresh token on 401."""
        headers = {
            "X-Authorization": self._get_token(),  # Orkes uses X-Authorization, not Bearer
            "Content-Type": "application/json",
        }
        resp = requests.request(method, f"{self.server_url}{path}", headers=headers, **kwargs)
        if resp.status_code == 401:
            # Token may have expired — clear cache and retry once
            self._token = None
            headers["X-Authorization"] = self._get_token()
            resp = requests.request(method, f"{self.server_url}{path}", headers=headers, **kwargs)
        return resp

    def register_workflow(self, definition: dict) -> None:
        """Registers or updates the workflow definition in Orkes."""
        name = definition["name"]
        version = definition.get("version", 1)
        resp = self._request("GET", f"/metadata/workflow/{name}?version={version}")
        if resp.status_code == 200:
            print(f"Workflow '{name}' already exists — updating...")
            resp = self._request("PUT", "/metadata/workflow", json=[definition])
        else:
            print(f"Registering workflow '{name}'...")
            resp = self._request("POST", "/metadata/workflow", json=definition)
        resp.raise_for_status()
        print("Workflow registered.")

    def start_workflow(self, name: str, version: int, input_data: dict) -> str:
        """Triggers a new workflow execution. Returns the execution ID."""
        resp = self._request("POST", "/workflow", json={
            "name": name,
            "version": version,
            "input": input_data,
        })
        resp.raise_for_status()
        return resp.text.strip().strip('"')

    def poll_tasks(self, task_type: str, worker_id: str, count: int = 1, timeout_ms: int = 1000) -> list:
        """Asks Orkes if there are any pending tasks of the given type. Returns a list (may be empty)."""
        resp = self._request("GET", f"/tasks/poll/batch/{task_type}", params={
            "workerid": worker_id,
            "count": count,
            "timeout": timeout_ms,   # long-poll: Orkes holds the connection open up to this many ms
        })
        if resp.status_code == 204:
            return []  # no tasks available right now
        resp.raise_for_status()
        return resp.json() or []

    def update_task(self, workflow_instance_id: str, task_id: str, status: str,
                    output_data: dict = None, reason: str = None) -> None:
        """Reports a task result back to Orkes (COMPLETED or FAILED)."""
        body = {
            "workflowInstanceId": workflow_instance_id,
            "taskId": task_id,
            "status": status,
            "outputData": output_data or {},
        }
        if reason:
            body["reasonForIncompletion"] = reason
        resp = self._request("POST", "/tasks", json=body)
        resp.raise_for_status()


# -----------------------------------------------------------------------------
# Worker Polling Infrastructure
# -----------------------------------------------------------------------------

def _call_worker(fn, input_data: dict):
    """Calls a worker function with only the parameters it declares (ignores extras)."""
    sig = inspect.signature(fn)
    kwargs = {k: input_data[k] for k in sig.parameters if k in input_data}
    return fn(**kwargs)


def _poll_loop(task_name: str, fn, client: OrkesClient, stop_event: threading.Event):
    """
    Continuously polls Orkes for tasks of a given type and executes them.
    Runs in a background thread — one thread per task type.
    On success: reports COMPLETED + output back to Orkes.
    On failure: reports FAILED + reason so Orkes can retry or alert.
    """
    while not stop_event.is_set():
        try:
            tasks = client.poll_tasks(
                task_type=task_name,
                worker_id="poc-worker",
                count=1,
                timeout_ms=1000,
            )
            for task in tasks:
                wf_id = task.get("workflowInstanceId", "")
                task_id = task.get("taskId", "")
                try:
                    output = _call_worker(fn, task.get("inputData") or {})
                    client.update_task(wf_id, task_id, "COMPLETED", output_data=output or {})
                except Exception as exc:
                    print(f"[{task_name}] ERROR: {exc}")
                    client.update_task(wf_id, task_id, "FAILED", reason=str(exc))
        except Exception as exc:
            if not stop_event.is_set():
                print(f"[{task_name}] poll error: {exc}")
            time.sleep(2)  # back off briefly before retrying


def start_workers(client: OrkesClient, stop_event: threading.Event) -> list:
    """Launches one background polling thread per registered task type."""
    threads = []
    for task_name, fn in WORKER_REGISTRY.items():
        t = threading.Thread(
            target=_poll_loop,
            args=(task_name, fn, client, stop_event),
            daemon=True,
            name=f"worker-{task_name}",
        )
        t.start()
        threads.append(t)
    return threads


# -----------------------------------------------------------------------------
# PDF Support
# -----------------------------------------------------------------------------

def load_pdf(pdf_source: str) -> dict:
    """
    Extracts raw text from a PDF invoice (local file or URL).
    Returns a payload with a 'raw_text' key — extract_fields will parse it via Claude.
    """
    if not HAS_PDFPLUMBER:
        raise RuntimeError("pdfplumber not installed — run: pip install pdfplumber")
    if pdf_source.startswith("http://") or pdf_source.startswith("https://"):
        import io
        print(f"[load_pdf] Downloading PDF from URL...")
        resp = requests.get(pdf_source, timeout=30)
        resp.raise_for_status()
        pdf_file = io.BytesIO(resp.content)
    else:
        pdf_file = pdf_source
    with pdfplumber.open(pdf_file) as pdf:
        raw_text = "\n".join(page.extract_text() or "" for page in pdf.pages)
    if not raw_text.strip():
        raise ValueError(f"Could not extract text from {pdf_source}")
    print(f"[load_pdf] Extracted {len(raw_text)} chars")
    return {"invoice_payload": {"raw_text": raw_text}}


# -----------------------------------------------------------------------------
# Entry Point
# -----------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Conductor Invoice Approval POC")
    parser.add_argument("pdfs", nargs="*", metavar="PDF", help="PDF invoice file(s) to process")
    args = parser.parse_args()

    print("=" * 60)
    print("  Conductor Invoice Approval POC")
    print("=" * 60)

    # Authenticate and create the API client
    client = OrkesClient(CONDUCTOR_SERVER_URL, CONDUCTOR_AUTH_KEY, CONDUCTOR_AUTH_SECRET)

    # Workflow is managed via Orkes UI — uncomment below only if you need to re-register
    # client.register_workflow(WORKFLOW_DEFINITION)

    # Start background worker threads (one per task type)
    stop_event = threading.Event()
    start_workers(client, stop_event)
    print("Workers started...\n")
    time.sleep(1)

    if args.pdfs:
        # PDF mode: extract fields via Claude first, then trigger the workflow
        for pdf_path in args.pdfs:
            print(f"Processing PDF: {pdf_path}")
            raw = load_pdf(pdf_path)
            print(f"  Extracting fields via Claude...")
            structured = workers.extract_fields(raw["invoice_payload"])
            print(f"  vendor={structured.get('vendor_name')}, amount={structured.get('amount')}")
            payload = {"invoice_payload": structured}
            wf_id = client.start_workflow(WORKFLOW_DEFINITION["name"], WORKFLOW_DEFINITION["version"], payload)
            print(f"  Execution ID : {wf_id}")
            print(f"  Orkes URL    : {BASE_UI_URL}/execution/{wf_id}\n")
    else:
        # Demo mode: trigger two hardcoded sample invoices to show both routing paths
        samples = [
            ("Acme Supplies $1,250 — AUTO-APPROVE expected", {
                "invoice_payload": {
                    "vendor_name": "Acme Supplies",
                    "amount": 1250.00,
                    "date": "2026-04-01",
                    "line_items": [
                        {"description": "Office Supplies", "qty": 10, "unit_price": 50.00},
                        {"description": "Printer Cartridges", "qty": 5, "unit_price": 150.00},
                    ],
                }
            }),
            ("MegaCorp Ltd $87,500 — ESCALATE expected", {
                "invoice_payload": {
                    "vendor_name": "MegaCorp Ltd",
                    "amount": 87500.00,
                    "date": "2026-04-01",
                    "line_items": [
                        {"description": "Strategic Consulting", "qty": 1, "unit_price": 87500.00},
                    ],
                }
            }),
        ]
        for label, payload in samples:
            print(f"Triggering: {label}")
            wf_id = client.start_workflow(WORKFLOW_DEFINITION["name"], WORKFLOW_DEFINITION["version"], payload)
            print(f"  Execution ID : {wf_id}")
            print(f"  Orkes URL    : {BASE_UI_URL}/execution/{wf_id}\n")

    print("-" * 60)
    print("Workers running. Press Ctrl+C to stop.")
    print("-" * 60)

    # Keep the process alive so background worker threads keep polling
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nShutting down...")
        stop_event.set()


if __name__ == "__main__":
    main()
