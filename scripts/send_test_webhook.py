"""Send a signed fake Monnify SUCCESSFUL_TRANSACTION to the local server.
   python -m scripts.send_test_webhook 2500 "Ade Bello" 789012"""

import json
import sys
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

from app.config import get_settings
from app.security import compute_hmac_sha512

amount, name, session_suffix = float(sys.argv[1]), sys.argv[2], sys.argv[3]
s = get_settings()
paid_on = datetime.now(ZoneInfo(s.provider_timezone)).strftime("%Y-%m-%d %H:%M:%S.0")
event = {
    "eventType": "SUCCESSFUL_TRANSACTION",
    "eventData": {
        "transactionReference": f"TEST|{uuid.uuid4().hex[:16]}",
        "paymentReference": uuid.uuid4().hex[:12],
        "amountPaid": amount,
        "paidOn": paid_on,
        "paymentStatus": "PAID",
        "currency": "NGN",
        "paymentMethod": "ACCOUNT_TRANSFER",
        "product": {"type": "RESERVED_ACCOUNT", "reference": s.moniepoint_account_reference},
        "destinationAccountInformation": {"accountNumber": s.moniepoint_virtual_account_number},
        "paymentSourceInformation": [
            {"accountName": name, "bankCode": "058", "amountPaid": amount,
             "sessionId": "0904052612151023451234" + session_suffix}
        ],
    },
}
raw = json.dumps(event).encode()
sig = compute_hmac_sha512(raw, s.moniepoint_secret_key.get_secret_value())
r = httpx.post("http://127.0.0.1:8000/api/v1/webhooks/moniepoint", content=raw,
               headers={"monnify-signature": sig, "Content-Type": "application/json"})
print(r.status_code, r.text)