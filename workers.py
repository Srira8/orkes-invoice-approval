# =============================================================================
# workers.py — Task Worker Functions
# =============================================================================
# These are the "worker" functions that do the actual business logic for each
# task in the invoice approval workflow. Each function maps to one task type
# defined in the workflow (extract_fields, ai_validate_invoice, notify_and_log).
#
# How it works:
#   - Orkes Conductor holds the workflow state in the cloud.
#   - main.py polls Orkes every second asking "any pending tasks for me?"
#   - When a task arrives, main.py calls the matching function here,
#     then reports the result back to Orkes via the REST API.
#   - No Conductor SDK is used here — these are plain Python functions.
# =============================================================================

import json
import os
import anthropic


# -----------------------------------------------------------------------------
# Step 1: Extract Fields
# -----------------------------------------------------------------------------
# Receives the raw invoice payload from the workflow input.
# If the invoice came in as a PDF, it will have a 'raw_text' key — Claude is
# used to parse that text into structured fields (vendor, amount, date, items).
# If the invoice was submitted as structured JSON, it passes through directly.
def extract_fields(invoice_payload) -> dict:
    if isinstance(invoice_payload, str):
        invoice_payload = json.loads(invoice_payload)

    if "raw_text" in invoice_payload:
        # Invoice came from a PDF — use Claude to extract structured fields
        client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
        prompt = f"""Extract invoice fields from the following text and return ONLY a valid JSON object.

Text:
{invoice_payload['raw_text']}

Return exactly this structure:
{{
  "vendor_name": "<string>",
  "amount": <number, total amount due>,
  "date": "<YYYY-MM-DD>",
  "line_items": [
    {{"description": "<string>", "qty": <number>, "unit_price": <number>}}
  ]
}}"""
        message = client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=512,
            messages=[{"role": "user", "content": prompt}],
        )
        response_text = message.content[0].text.strip()
        # Strip markdown code fences if Claude wraps the JSON in ```
        if response_text.startswith("```"):
            lines = response_text.splitlines()
            response_text = "\n".join(lines[1:-1]) if lines[-1].strip() == "```" else "\n".join(lines[1:])
        parsed = json.loads(response_text)
    else:
        # Invoice already structured — use as-is
        parsed = invoice_payload

    vendor_name = parsed.get("vendor_name", "Unknown Vendor")
    amount = float(parsed.get("amount", 0.0))
    date = parsed.get("date", "")
    line_items = parsed.get("line_items", [])

    print(f"[extract_fields] vendor={vendor_name}, amount={amount}, date={date}, items={len(line_items)}")

    return {
        "vendor_name": vendor_name,
        "amount": amount,
        "date": date,
        "line_items": line_items,
    }


# -----------------------------------------------------------------------------
# Step 2: AI Validate Invoice
# -----------------------------------------------------------------------------
# Sends the extracted invoice fields to Claude for validation.
# Claude assigns a confidence score (0.0–1.0) and flags any anomalies
# (e.g. unusually high amount, missing line items, suspicious vendor).
#
# Auto-approval rule:
#   - Amount < $5,000 AND confidence >= 0.85 → auto_approve = "true"
#   - Otherwise → escalate to human review
def ai_validate_invoice(vendor_name: str, amount: float, date: str, line_items: list) -> dict:
    client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])

    prompt = f"""You are an invoice validation expert. Analyze the following invoice and return ONLY a valid JSON object.

Invoice:
- Vendor: {vendor_name}
- Amount: ${amount}
- Date: {date}
- Line Items: {json.dumps(line_items, indent=2)}

Return exactly:
{{
  "confidence_score": <float 0.0-1.0>,
  "anomalies": ["list of issues, empty if none"],
  "reason": "<brief explanation>"
}}"""

    message = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=512,
        messages=[{"role": "user", "content": prompt}],
    )

    response_text = message.content[0].text.strip()
    # Strip markdown code fences if Claude wraps the JSON in ```
    if response_text.startswith("```"):
        lines = response_text.splitlines()
        response_text = "\n".join(lines[1:-1]) if lines[-1].strip() == "```" else "\n".join(lines[1:])

    parsed = json.loads(response_text)
    confidence_score = float(parsed.get("confidence_score", 0.0))
    anomalies = parsed.get("anomalies", [])
    reason = parsed.get("reason", "")

    # Apply the routing rule: low-value + high-confidence = auto-approve
    auto_approve = "true" if (float(amount) < 5000 and confidence_score >= 0.85) else "false"

    print(f"[ai_validate_invoice] vendor={vendor_name}, amount={amount}, confidence={confidence_score:.2f}, auto_approve={auto_approve}")

    return {
        "confidence_score": confidence_score,
        "anomalies": anomalies,
        "reason": reason,
        "auto_approve": auto_approve,  # read by the SWITCH task in the workflow
    }


# -----------------------------------------------------------------------------
# Step 3: Notify and Log
# -----------------------------------------------------------------------------
# Final step in both branches (auto-approved and human-reviewed).
# Writes a structured audit log entry with the final decision.
# In a production system this would write to a database or send a notification.
def notify_and_log(vendor_name: str, amount: float, final_status: str, confidence_score: float) -> dict:
    audit_log = {
        "event": "invoice_decision",
        "vendor_name": vendor_name,
        "amount": amount,
        "final_status": final_status,       # AUTO_APPROVED or ESCALATED_TO_HUMAN
        "confidence_score": confidence_score,
    }
    print(f"[notify_and_log] AUDIT LOG: {json.dumps(audit_log, indent=2)}")
    return {"logged": True, "audit_log": audit_log}
