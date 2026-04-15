"""
register_human_template.py

One-time script to register the invoice_review_form human task template
via the Orkes API. Run this once, then reference the template in the
human_review task in the Orkes UI using __humanTaskDefinition.

Usage:
    python register_human_template.py
"""

import os
import requests
from dotenv import load_dotenv

load_dotenv()

BASE_URL = os.environ["CONDUCTOR_SERVER_URL"].rstrip("/")
AUTH_KEY = os.environ["CONDUCTOR_AUTH_KEY"]
AUTH_SECRET = os.environ["CONDUCTOR_AUTH_SECRET"]

TEMPLATE_NAME = "invoice_review_form"


def get_token() -> str:
    resp = requests.post(
        f"{BASE_URL}/token",
        json={"keyId": AUTH_KEY, "keySecret": AUTH_SECRET},
        timeout=10,
    )
    resp.raise_for_status()
    token = resp.json().get("token")
    if not token:
        raise RuntimeError(f"No token in response: {resp.json()}")
    return token


def register_template(token: str) -> None:
    template = {
        "name": TEMPLATE_NAME,
        "jsonSchema": {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "type": "object",
            "properties": {
                "vendor_name": {
                    "type": "string",
                    "title": "Vendor Name"
                },
                "amount": {
                    "type": "number",
                    "title": "Invoice Amount ($)"
                },
                "reason": {
                    "type": "string",
                    "title": "AI Validation Reason"
                },
                "anomalies": {
                    "type": "array",
                    "title": "Detected Anomalies",
                    "items": {"type": "string"}
                },
                "confidence_score": {
                    "type": "number",
                    "title": "AI Confidence Score"
                },
                "decision": {
                    "type": "string",
                    "title": "Decision",
                    "enum": ["APPROVED", "REJECTED"]
                },
                "comments": {
                    "type": "string",
                    "title": "Reviewer Comments"
                }
            },
            "required": ["decision"]
        },
        "templateUI": {
            "type": "VerticalLayout",
            "elements": [
                {"type": "Control", "scope": "#/properties/vendor_name", "options": {"readonly": True}},
                {"type": "Control", "scope": "#/properties/amount", "options": {"readonly": True}},
                {"type": "Control", "scope": "#/properties/reason", "options": {"readonly": True}},
                {"type": "Control", "scope": "#/properties/anomalies", "options": {"readonly": True}},
                {"type": "Control", "scope": "#/properties/confidence_score", "options": {"readonly": True}},
                {"type": "Control", "scope": "#/properties/decision"},
                {"type": "Control", "scope": "#/properties/comments"}
            ]
        }
    }

    resp = requests.post(
        f"{BASE_URL}/human/template",
        headers={"X-Authorization": token, "Content-Type": "application/json"},
        json=template,
        params={"newVersion": "true"},
        timeout=10,
    )

    if resp.ok:
        print(f"[OK] Template '{TEMPLATE_NAME}' registered successfully.")
        print(f"     Response: {resp.json()}")
    else:
        print(f"[ERROR] {resp.status_code}: {resp.text}")


def main():
    print("=" * 60)
    print(f"  Registering Human Task Template: {TEMPLATE_NAME}")
    print(f"  Server: {BASE_URL}")
    print("=" * 60)
    token = get_token()
    print("[auth] Token obtained.")
    register_template(token)
    print()
    print("Next step:")
    print("  In the Orkes UI, open the human_review task in your workflow")
    print("  and add this to its inputParameters:")
    print()
    print('  "__humanTaskDefinition": {')
    print('      "userFormTemplate": {')
    print(f'          "name": "{TEMPLATE_NAME}",')
    print('          "version": 1')
    print('      },')
    print('      "displayName": "Invoice Review",')
    print('      "assignmentCompletionStrategy": "LEAVE_OPEN"')
    print('  }')


if __name__ == "__main__":
    main()
