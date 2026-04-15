# Invoice Approval POC — Orkes Conductor

An automated invoice approval workflow built on [Orkes Conductor](https://orkes.io), demonstrating AI-driven validation, rule-based routing, and human review — replacing a manual, email-driven approval process.

---

## Overview

When an invoice is submitted, the workflow:

1. **Extracts fields** — vendor name, amount, date, line items (from PDF or structured JSON)
2. **AI validates** — Claude LLM checks for anomalies and assigns a confidence score
3. **Routes by rule** — auto-approves if amount < $5,000 AND confidence ≥ 0.85; otherwise escalates
4. **Human review** — finance reviewer sees a pre-populated form in the Orkes UI and approves or rejects
5. **Logs the decision** — structured audit trail written by the notify_and_log worker

---

## Workflow Architecture

```
START
  └─ extract_fields        (SIMPLE — Python worker, Claude for PDFs)
       └─ ai_validate_invoice  (SIMPLE — Python worker, Claude)
            └─ route_by_rule       (SWITCH — Conductor built-in)
                 ├─ [true]    notify_and_log → AUTO_APPROVED
                 └─ [default] human_review (HUMAN — Orkes UI form)
                                └─ notify_and_log → APPROVED / REJECTED
END
```

**Task types used:**
- `SIMPLE` — handled by a Python worker running on this machine (polled via REST API)
- `SWITCH` — Conductor's built-in conditional branching, no worker needed
- `HUMAN` — Conductor pauses the workflow and shows a form in the Orkes UI for a human to complete

---

## Stack

| Component | Technology |
|-----------|-----------|
| Orchestration | Orkes Conductor (Developer Edition, cloud-hosted) |
| API Integration | Orkes REST API — direct HTTP via `requests`, no SDK |
| AI Validation + Extraction | Anthropic Claude (`claude-sonnet-4-6`) via Python workers |
| PDF Parsing | pdfplumber + Claude |
| Human Task Form | Orkes Human Task Template API (`register_human_template.py`) |

---

## Project Structure

```
conductor-invoice-poc/
├── main.py                      # Entry point — OrkesClient, worker polling, workflow trigger
├── workers.py                   # Business logic: extract_fields, ai_validate_invoice, notify_and_log
├── register_human_template.py   # One-time script to register the human review form in Orkes
├── requirements.txt
└── .env                         # Credentials (not committed to source control)
```

---

## How It Works

### No SDK — Direct REST API

This POC talks to Orkes entirely over its REST API using the `requests` library. The `OrkesClient` class in `main.py` handles:

- **Auth** — `POST /api/token` with key + secret → JWT cached in memory, auto-refreshed on expiry. Orkes requires the token as `X-Authorization: {token}` (not a standard Bearer header).
- **Start workflow** — `POST /api/workflow`
- **Poll for tasks** — `GET /api/tasks/poll/batch/{taskType}` — workers long-poll every second
- **Report results** — `POST /api/tasks` with COMPLETED or FAILED status + output data

### Worker Polling Model

Orkes Conductor uses a **poll model** — workers are not called by Orkes; they ask Orkes for work:

1. Three background threads run continuously (one per task type)
2. Each thread polls Orkes every second asking "any pending `extract_fields` tasks?"
3. When a task arrives, the matching Python function is called with the task's input data
4. The result is posted back to Orkes, and Conductor advances the workflow to the next step

---

## Setup

### 1. Prerequisites

- Python 3.9+
- Orkes Developer Edition account — [developer.orkescloud.com](https://developer.orkescloud.com)
- Anthropic API key

### 2. Install dependencies

```bash
python -m venv venv
venv\Scripts\activate      # Windows
# source venv/bin/activate  # macOS/Linux
pip install -r requirements.txt
```

### 3. Configure environment

Create a `.env` file in the project root:

```env
CONDUCTOR_SERVER_URL=https://developer.orkescloud.com/api
CONDUCTOR_AUTH_KEY=your_key_here
CONDUCTOR_AUTH_SECRET=your_secret_here
ANTHROPIC_API_KEY=your_anthropic_key_here
```

---

## Human Task Form Setup (one-time)

The human review form is registered via the Orkes Human Task Template API. Run this once:

```bash
python register_human_template.py
```

This registers `invoice_review_form` in Orkes with:

**Read-only fields** (pre-populated from the workflow):
- Vendor Name, Invoice Amount, AI Validation Reason, Detected Anomalies, AI Confidence Score

**Editable fields** (filled by the reviewer):
- Decision (APPROVED / REJECTED)
- Reviewer Comments

After registering, go to **Definitions → Workflow → invoice_approval_workflow** in the Orkes UI, open the `human_review` task, and set the **User form template** to `invoice_review_form`.

---

## Running the Workflow

### Sample data (no arguments)

```bash
python main.py
```

Triggers two sample invoices to demonstrate both routing paths:
- **Acme Supplies $1,250** — expected: AUTO-APPROVED
- **MegaCorp Ltd $87,500** — expected: ESCALATED to human review

### Local PDF invoice

```bash
python main.py path/to/invoice.pdf
```

### Multiple PDFs

```bash
python main.py invoice1.pdf invoice2.pdf
```

After triggering, the script prints a direct Orkes UI link for each execution:
```
Execution ID : mbqr9021d617-350e-11f1-bdf7-daf857224531
Orkes URL    : https://developer.orkescloud.com/execution/mbqr9021d617-...
```

---

## Human Review Flow

When an invoice is escalated (amount ≥ $5k or low confidence):

1. Go to **Executions → Human Tasks** in the Orkes UI
2. Open the pending `Invoice Review` task
3. The form is pre-populated with all invoice details
4. Click **Claim Task**
5. Select **APPROVED** or **REJECTED**, add comments
6. Click **Complete**

The workflow resumes and `notify_and_log` records the final audit entry.

---

## Key Design Decisions

### Direct REST API instead of conductor-python SDK
All Orkes communication uses plain HTTP (`requests`). This removes a library dependency and makes the integration fully transparent — every API call is visible in `OrkesClient` in `main.py`.

### Python workers for all SIMPLE tasks
All three task workers (`extract_fields`, `ai_validate_invoice`, `notify_and_log`) are plain Python functions in `workers.py`. Claude is called directly from the worker for both field extraction (PDF path) and AI validation.

### Auto-approval rule
Defined in `ai_validate_invoice` in `workers.py`: amount < $5,000 AND confidence ≥ 0.85. The `auto_approve` flag is read by the `SWITCH` task in Conductor to decide the routing path.

### Human task handled natively by Orkes
The `HUMAN` task type is built into Conductor — no custom polling or external form tooling. Orkes manages the task queue, form rendering, and claim/complete lifecycle entirely.
