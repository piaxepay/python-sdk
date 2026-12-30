from __future__ import annotations

import json
import sys
import unittest
from copy import deepcopy
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, urlparse

import httpx

ROOT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT_DIR / "src"))

from piaxis_sdk import PiaxisClient, generate_pkce_pair, verify_webhook_signature  # noqa: E402


FIXTURES = json.loads((ROOT_DIR / "contracts" / "payment-api-fixtures.json").read_text())
DEFAULT_BASE_URL = "https://sandbox.api.gopiaxis.com/api"


class FakeHttpxClient(httpx.Client):
    """Real httpx.Client whose transport records each request and replays queued JSON.

    Requests go through httpx's real URL building, body serialization and any
    SDK-applied headers, so recorded calls reflect what would be on the wire.
    "path" is relative to the base URL path (as the SDK resources pass it).
    """

    def __init__(self, responses: list[dict], base_url: str = DEFAULT_BASE_URL) -> None:
        self.responses = list(responses)
        self.calls: list[dict] = []
        self.requests: list[httpx.Request] = []
        self._base_path = httpx.URL(base_url).path.rstrip("/")
        super().__init__(base_url=base_url, transport=httpx.MockTransport(self._handle))

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if not path.startswith(self._base_path + "/"):
            raise AssertionError(f"Request path {path!r} is outside base path {self._base_path!r}")
        content_type = request.headers.get("content-type", "")
        body = request.content
        self.requests.append(request)
        self.calls.append(
            {
                "method": request.method,
                "path": path[len(self._base_path):],
                "params": dict(request.url.params) or None,
                "json": json.loads(body) if content_type.startswith("application/json") else None,
                "data": dict(parse_qsl(body.decode("utf-8"), keep_blank_values=True))
                if content_type.startswith("application/x-www-form-urlencoded")
                else None,
                "headers": request.headers,
                "timeout": request.extensions.get("timeout", {}).get("read"),
            }
        )
        if not self.responses:
            raise AssertionError(f"No fake response queued for {request.method} {path}")
        return httpx.Response(200, json=self.responses.pop(0))


class ContractTests(unittest.TestCase):
    def test_auth_helpers_cover_authorize_and_token_exchange(self) -> None:
        client = PiaxisClient(base_url="https://sandbox.api.gopiaxis.com/api")
        fake_httpx = FakeHttpxClient(
            [FIXTURES["authorize_test"]["response"], FIXTURES["token"]["response"]]
        )
        client._http._client = fake_httpx

        authorize_url = client.build_authorize_url(
            merchant_id="merchant-123",
            external_user_id="external-user-789",
            redirect_uri="https://merchant.example.com/oauth/callback",
            state="state-123",
            code_challenge="challenge-abc",
            code_challenge_method="S256",
        )
        authorize_response = client.authorize_test(
            merchant_id="merchant-123",
            external_user_id="external-user-789",
            redirect_uri="https://merchant.example.com/oauth/callback",
            state="state-123",
            code_challenge="challenge-abc",
            code_challenge_method="S256",
        )
        token_response = client.exchange_token(
            code="auth-code-123",
            redirect_uri="https://merchant.example.com/oauth/callback",
            client_id="client_123",
            client_secret="secret_456",
            code_verifier="verifier-789",
        )

        parsed = urlparse(authorize_url)
        self.assertEqual(parsed.path, "/api/authorize")
        self.assertEqual(parse_qs(parsed.query)["merchant_id"], ["merchant-123"])
        self.assertEqual(parse_qs(parsed.query)["state"], ["state-123"])
        self.assertEqual(authorize_response["redirect_url"], FIXTURES["authorize_test"]["response"]["redirect_url"])
        self.assertEqual(token_response["access_token"], FIXTURES["token"]["response"]["access_token"])
        self.assertEqual(fake_httpx.calls[0]["headers"]["x-test-request"], "true")
        self.assertNotIn("api-key", fake_httpx.calls[0]["headers"])
        self.assertEqual(fake_httpx.calls[1]["data"]["grant_type"], "authorization_code")
        self.assertEqual(fake_httpx.calls[1]["data"]["code_verifier"], "verifier-789")

    def test_auth_helpers_reject_insecure_redirect_uris(self) -> None:
        client = PiaxisClient(base_url="https://sandbox.api.gopiaxis.com/api")

        with self.assertRaisesRegex(
            ValueError, "redirect_uri must use HTTPS unless targeting localhost."
        ):
            client.build_authorize_url(
                merchant_id="merchant-123",
                external_user_id="external-user-789",
                redirect_uri="http://merchant.example.com/oauth/callback",
            )

    def test_payment_and_otp_helpers_match_contract(self) -> None:
        client = PiaxisClient(
            api_key="test_api_key",
            base_url="https://sandbox.api.gopiaxis.com/api",
        )
        fake_httpx = FakeHttpxClient(
            [
                FIXTURES["otp_request"]["response"],
                FIXTURES["payment_create"]["response"],
                FIXTURES["payment_details"]["response"],
                FIXTURES["payment_list"]["response"],
            ]
        )
        client._http._client = fake_httpx

        otp_response = client.request_otp(
            {"email": "buyer@example.com", "phone_number": "+256700000000"}
        )
        payment_response = client.create_payment(
            {
                "amount": "15000",
                "currency": "UGX",
                "payment_method": "mtn",
                "user_info": {
                    "email": "buyer@example.com",
                    "phone_number": "+256700000000",
                    "otp": "123456",
                },
                "customer_pays_fees": True,
            },
            mfa_code="654321",
        )
        payment_details = client.get_payment("pay_123")
        payment_list = client.list_merchant_payments(
            {
                "status": "pending",
                "payment_method": "mtn",
                "limit": 20,
                "offset": 0,
            }
        )

        self.assertEqual(otp_response["verification_methods"]["phone_sent"], True)
        self.assertEqual(payment_response["payment_id"], "pay_123")
        self.assertEqual(payment_details["payment_method"], "mtn")
        self.assertEqual(payment_list["results"][0]["payment_id"], "pay_123")
        self.assertEqual(fake_httpx.calls[0]["headers"]["api-key"], "test_api_key")
        self.assertNotIn("X-Idempotency-Key", fake_httpx.calls[0]["headers"])
        self.assertEqual(fake_httpx.calls[1]["json"]["mfa_code"], "654321")
        self.assertIn("X-Idempotency-Key", fake_httpx.calls[1]["headers"])
        self.assertNotIn("X-Idempotency-Key", fake_httpx.calls[2]["headers"])

    def test_card_checkout_sends_return_url_and_returns_payment_url(self) -> None:
        fixture = FIXTURES["payment_create_card"]
        client = PiaxisClient(
            api_key="test_api_key",
            base_url="https://sandbox.api.gopiaxis.com/api",
        )
        fake_httpx = FakeHttpxClient([fixture["response"]])
        client._http._client = fake_httpx

        payment = client.create_payment(fixture["request"])

        self.assertEqual(fake_httpx.calls[0]["json"], fixture["request"])
        self.assertEqual(payment["payment_url"], "https://checkout.example.test/opaque-token")

    def test_card_appearance_is_optional_and_nested_on_the_wire(self) -> None:
        from piaxis_sdk.types import PaymentCreateInput

        self.assertIn("checkout", PaymentCreateInput.__optional_keys__)
        fixture = FIXTURES["payment_create_card"]
        client = PiaxisClient(api_key="test_api_key", base_url=DEFAULT_BASE_URL)
        transport = FakeHttpxClient([fixture["response"]])
        client._http._client = transport
        expected = {**fixture["request"], "checkout": FIXTURES["card_checkout_override"]}

        client.create_payment(deepcopy(expected))

        self.assertEqual(transport.calls[0]["json"], expected)
        self.assertIn("X-Idempotency-Key", transport.calls[0]["headers"])

    def test_escrow_helpers_match_contract(self) -> None:
        client = PiaxisClient(
            api_key="test_api_key",
            base_url="https://sandbox.api.gopiaxis.com/api",
        )
        fake_httpx = FakeHttpxClient(
            [
                FIXTURES["escrow_create"]["response"],
                FIXTURES["escrow_create"]["response"],
                FIXTURES["escrow_status"]["response"],
                FIXTURES["escrow_release"]["response"],
                FIXTURES["escrow_fulfill_term"]["response"],
                FIXTURES["escrow_reverse"]["response"],
                FIXTURES["escrow_dispute"]["response"],
            ]
        )
        client._http._client = fake_httpx

        created = client.create_escrow(
            {
                "receiver_id": "22222222-2222-2222-2222-222222222222",
                "amount": "50000",
                "currency_code": "UGX",
                "payment_method": "mtn",
                "external_order_id": "order-789",
                "metadata": {"channel": "marketplace"},
                "allocations": [
                    {
                        "allocation_key": "seller-alpha",
                        "amount": "20000",
                        "seller_reference": "seller-001",
                        "description": "Alpha seller settlement",
                        "metadata": {"sku": "SKU-ALPHA"},
                    },
                    {
                        "allocation_key": "seller-beta",
                        "amount": "30000",
                        "seller_reference": "seller-002",
                        "description": "Beta seller settlement",
                    },
                ],
                "user_info": {
                    "email": "buyer@example.com",
                    "phone_number": "+256700000000",
                    "otp": "123456",
                },
                "terms": [{"type": "manual_release", "data": {}}],
            }
        )
        fetched = client.get_escrow(created["id"])
        status = client.get_escrow_status(created["id"])
        released = client.release_escrow(
            created["id"],
            payload={
                "force": True,
                "reason": "Manual merchant release",
                "amount": "20000",
                "allocation_keys": ["seller-alpha"],
            },
        )
        fulfilled = client.fulfill_escrow_term(
            created["id"],
            "33333333-3333-3333-3333-333333333333",
            {
                "term_type": "meeting_delivery",
                "data": {
                    "buyer_latitude": 0.312,
                    "buyer_longitude": 32.582,
                    "device_info": {"platform": "web"},
                },
            },
        )
        reversed_escrow = client.reverse_escrow(
            created["id"],
            {
                "reason": "Buyer cancelled order",
                "amount": "30000",
                "allocation_keys": ["seller-beta"],
            },
        )
        dispute = client.dispute_escrow(
            created["id"],
            {"reason": "Goods not delivered", "initiator_role": "sender"},
        )

        self.assertEqual(fetched["currency_code"], "UGX")
        self.assertEqual(fetched["balance_escrow_in"], "50000.00")
        self.assertEqual(fetched["allocations"][0]["allocation_key"], "seller-alpha")
        self.assertEqual(fetched["allocation_summary"]["pending_count"], 2)
        self.assertEqual(status["buyer_info"]["phone_number"], "+256700000000")
        self.assertEqual(released["status"], "released")
        self.assertEqual(released["amount"], "20000.00")
        self.assertEqual(released["allocation_keys"], ["seller-alpha"])
        self.assertEqual(fulfilled["requires_other_party"], True)
        self.assertEqual(reversed_escrow["status"], "reversed")
        self.assertEqual(reversed_escrow["allocation_keys"], ["seller-beta"])
        self.assertEqual(dispute["initiator_role"], "sender")
        self.assertEqual(fake_httpx.calls[0]["json"]["external_order_id"], "order-789")
        self.assertEqual(
            fake_httpx.calls[0]["json"]["allocations"][0]["allocation_key"], "seller-alpha"
        )
        self.assertEqual(fake_httpx.calls[3]["json"]["amount"], "20000")
        self.assertEqual(fake_httpx.calls[3]["json"]["allocation_keys"], ["seller-alpha"])
        self.assertEqual(fake_httpx.calls[5]["json"]["amount"], "30000")
        self.assertEqual(fake_httpx.calls[5]["json"]["allocation_keys"], ["seller-beta"])
        self.assertEqual(fake_httpx.calls[0]["json"]["terms"][0]["type"], "manual_release")
        self.assertIn("X-Idempotency-Key", fake_httpx.calls[0]["headers"])
        self.assertNotIn("X-Idempotency-Key", fake_httpx.calls[1]["headers"])
        self.assertNotIn("X-Idempotency-Key", fake_httpx.calls[2]["headers"])
        self.assertIn("X-Idempotency-Key", fake_httpx.calls[3]["headers"])
        self.assertIn("X-Idempotency-Key", fake_httpx.calls[4]["headers"])
        self.assertIn("X-Idempotency-Key", fake_httpx.calls[5]["headers"])
        self.assertNotIn("X-Idempotency-Key", fake_httpx.calls[6]["headers"])

    def test_disbursement_helpers_match_contract(self) -> None:
        client = PiaxisClient(
            api_key="test_api_key",
            base_url="https://sandbox.api.gopiaxis.com/api",
        )
        fake_httpx = FakeHttpxClient(
            [
                FIXTURES["disbursement_create"]["response"],
                FIXTURES["disbursement_detail"]["response"],
                FIXTURES["disbursement_list"]["response"],
                FIXTURES["disbursement_cancel"]["response"],
                FIXTURES["escrow_disbursement_create"]["response"],
                FIXTURES["escrow_disbursement_create"]["response"],
                FIXTURES["escrow_disbursement_list"]["response"],
                FIXTURES["escrow_disbursement_release"]["response"],
                FIXTURES["escrow_disbursement_cancel"]["response"],
            ]
        )
        client._http._client = fake_httpx

        disbursement = client.disburse(
            recipients=[
                {
                    "recipient_id": "recipient-001",
                    "amount": "100000",
                    "reference": "supplier-001",
                },
                {
                    "phone_number": "+256711111111",
                    "amount": "50000",
                    "reference": "supplier-002",
                },
            ],
            currency="UGX",
            payment_method="airtel",
            description="Weekly supplier payout",
        )
        detail = client.get_disbursement(disbursement["disbursement_id"])
        listing = client.list_disbursements(status="pending", limit=20, offset=0)
        cancelled = client.cancel_disbursement(
            disbursement["disbursement_id"],
            reason="Merchant cancelled batch",
        )

        escrow_batch = client.escrow_disburse(
            recipients=[
                {
                    "recipient_id": "recipient-001",
                    "amount": "100000",
                    "reference": "courier-escrow-001",
                    "terms": [{"type": "manual_release", "data": {}}],
                },
                {
                    "phone_number": "+256722222222",
                    "amount": "150000",
                    "reference": "courier-escrow-002",
                    "terms": [{"type": "manual_release", "data": {}}],
                },
            ],
            currency="UGX",
            payment_method="mtn",
            description="Courier escrow batch",
            user_location={"latitude": 0.31, "longitude": 32.58},
        )
        escrow_detail = client.get_escrow_disbursement(escrow_batch["disbursement_id"])
        escrow_listing = client.list_escrow_disbursements(status="pending", limit=20, offset=0)
        released = client.release_escrow_disbursement(
            escrow_batch["disbursement_id"],
            force=True,
            reason="Bulk release approved",
        )
        escrow_cancelled = client.cancel_escrow_disbursement(
            escrow_batch["disbursement_id"],
            reason="Merchant cancelled batch",
        )

        self.assertEqual(detail["payment_method"], "airtel")
        self.assertEqual(listing["results"][0]["status"], "pending")
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(escrow_detail["escrow_items"][0]["reference"], "courier-escrow-001")
        self.assertEqual(escrow_listing["results"][0]["status"], "pending")
        self.assertEqual(released["released_count"], 1)
        self.assertEqual(escrow_cancelled["cancellation_reason"], "Merchant cancelled batch")
        self.assertIn("X-Idempotency-Key", fake_httpx.calls[0]["headers"])
        self.assertNotIn("X-Idempotency-Key", fake_httpx.calls[1]["headers"])
        self.assertNotIn("X-Idempotency-Key", fake_httpx.calls[2]["headers"])
        self.assertIn("X-Idempotency-Key", fake_httpx.calls[3]["headers"])
        self.assertIn("X-Idempotency-Key", fake_httpx.calls[4]["headers"])
        self.assertNotIn("X-Idempotency-Key", fake_httpx.calls[5]["headers"])
        self.assertNotIn("X-Idempotency-Key", fake_httpx.calls[6]["headers"])
        self.assertIn("X-Idempotency-Key", fake_httpx.calls[7]["headers"])
        self.assertIn("X-Idempotency-Key", fake_httpx.calls[8]["headers"])

    def test_money_moving_posts_preserve_caller_idempotency_key(self) -> None:
        client = PiaxisClient(
            api_key="test_api_key",
            base_url="https://sandbox.api.gopiaxis.com/api",
        )
        fake_httpx = FakeHttpxClient([FIXTURES["payment_create"]["response"]])
        client._http._client = fake_httpx

        client.create_payment(
            {
                "amount": "15000",
                "currency": "UGX",
                "payment_method": "mtn",
                "user_info": {"phone_number": "+256700000000"},
            },
            request_options={"headers": {"X-Idempotency-Key": "merchant-key-123"}},
        )

        self.assertEqual(
            fake_httpx.calls[0]["headers"]["X-Idempotency-Key"], "merchant-key-123"
        )

    def test_respond_async_escrow_sends_prefer_and_returns_pending_body(self) -> None:
        pending = FIXTURES["escrow_create_pending"]

        class AcceptedFirst(FakeHttpxClient):
            """First reply is the API's 202 + Preference-Applied; the rest are 200s."""

            def _handle(self, request: httpx.Request) -> httpx.Response:
                response = super()._handle(request)
                if len(self.calls) > 1:
                    return response
                return httpx.Response(
                    pending["status"], json=response.json(), headers=pending["response_headers"]
                )

        client = PiaxisClient(
            api_key="test_api_key",
            base_url="https://sandbox.api.gopiaxis.com/api",
        )
        fake_httpx = AcceptedFirst(
            [
                pending["response"],
                pending["response"],
                pending["response"],
                FIXTURES["escrow_create"]["response"],
            ]
        )
        client._http._client = fake_httpx
        payload = {
            "receiver_id": "22222222-2222-2222-2222-222222222222",
            "amount": "50000",
            "currency_code": "UGX",
            "payment_method": "mtn",
            "metadata": {"channel": "marketplace"},
            "user_info": {"phone_number": "+256700000000"},
            "terms": [{"type": "manual_release", "data": {}}],
        }
        original = json.loads(json.dumps(payload))

        created = client.create_escrow(
            payload,
            respond_async=True,
            request_options={"headers": {"X-Idempotency-Key": "merchant-escrow-key-1"}},
        )
        fetched = client.get_escrow(created["id"])
        status = client.get_escrow_status(created["id"])
        funded = client.create_escrow(
            payload, request_options={"headers": {"X-Idempotency-Key": "merchant-escrow-key-2"}}
        )

        first, plain = fake_httpx.calls[0], fake_httpx.calls[3]
        self.assertEqual(first["method"], "POST")
        self.assertEqual(first["path"], "/escrows/")
        self.assertEqual(first["headers"]["Prefer"], "respond-async")
        self.assertEqual(first["headers"]["X-Idempotency-Key"], "merchant-escrow-key-1")
        self.assertEqual(first["json"], original)
        self.assertEqual(payload, original)
        self.assertNotIn("prefer", plain["headers"])
        self.assertEqual(plain["headers"]["X-Idempotency-Key"], "merchant-escrow-key-2")
        self.assertEqual(plain["json"], original)

        for body in (created, fetched, status):
            self.assertEqual(body["id"], pending["response"]["id"])
            self.assertEqual(body["escrow_id"], pending["response"]["id"])
            self.assertEqual(body["status"], "pending_payment")
            self.assertIs(body["funded"], False)
            self.assertEqual(body["message"], pending["response"]["message"])
        self.assertEqual(funded["status"], "pending")
        self.assertNotIn("funded", funded)

    def test_security_helpers_cover_pkce_and_webhook_verification(self) -> None:
        pair = generate_pkce_pair()
        self.assertEqual(pair["code_challenge_method"], "S256")
        self.assertTrue(pair["code_verifier"])
        self.assertTrue(pair["code_challenge"])

        body = b'{"event":"payment.succeeded"}'
        timestamp = "1712345678"

        import hashlib
        import hmac

        legacy_signature = hmac.new(b"secret", body, hashlib.sha256).hexdigest()
        self.assertTrue(
            verify_webhook_signature(body, secret="secret", signature=legacy_signature)
        )

        signed = f"{timestamp}.".encode("utf-8") + body
        v2_signature = hmac.new(b"secret", signed, hashlib.sha256).hexdigest()
        self.assertTrue(
            verify_webhook_signature(
                body,
                secret="secret",
                signature_v2=v2_signature,
                timestamp=timestamp,
                tolerance_seconds=10**9,
            )
        )

    def test_client_rejects_non_https_base_url_outside_localhost(self) -> None:
        with self.assertRaises(ValueError):
            PiaxisClient(base_url="http://api.example.com/api")



class TimeoutRegressionTests(unittest.TestCase):
    def test_default_timeout_and_request_override_reach_httpx(self) -> None:
        import httpx
        from piaxis_sdk.http_client import PiaxisHttpClient

        seen = []
        def handler(request):
            seen.append(request.extensions['timeout'])
            return httpx.Response(200, json={})

        client = PiaxisHttpClient(base_url='https://sandbox.api.gopiaxis.com/api', timeout=7.0)
        client.close()
        client._client = httpx.Client(base_url=client._base_url, transport=httpx.MockTransport(handler))
        try:
            client.get('/payments/one')
            client.get('/payments/two', request_options={})
            client.get('/payments/three', request_options={'timeout': 2.0})
            self.assertEqual([x['read'] for x in seen], [7.0, 7.0, 2.0])
        finally:
            client.close()


class ListTransactionsTests(unittest.TestCase):
    """GET /api/transactions: the merchant's wallet history."""

    def test_list_transactions_sends_given_filters_and_returns_payload(self) -> None:
        import httpx

        seen: list[httpx.Request] = []
        payload = FIXTURES["transaction_list"]["response"]

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json=payload)

        client = PiaxisClient(
            api_key="test_api_key",
            base_url="https://sandbox.api.gopiaxis.com/api",
        )
        client._http.close()
        client._http._client = httpx.Client(
            base_url=client._http._base_url, transport=httpx.MockTransport(handler)
        )
        try:
            listing = client.list_transactions(
                {
                    "transaction_type": "merchant_credit",
                    "status": "completed",
                    "currency": "UGX",
                    "from_date": "2026-01-01T00:00:00Z",
                    "to_date": "2026-01-31T23:59:59Z",
                    "limit": 50,
                    "offset": 0,
                }
            )
            client.payments.list_transactions({"currency": "USD", "limit": 10, "status": None})
            client.list_transactions()
        finally:
            client.close()

        self.assertEqual([r.method for r in seen], ["GET", "GET", "GET"])
        self.assertEqual(
            {str(r.url.copy_with(query=None)) for r in seen},
            {"https://sandbox.api.gopiaxis.com/api/transactions"},
        )
        self.assertEqual(
            parse_qs(seen[0].url.query.decode()),
            {
                "transaction_type": ["merchant_credit"],
                "status": ["completed"],
                "currency": ["UGX"],
                "from_date": ["2026-01-01T00:00:00Z"],
                "to_date": ["2026-01-31T23:59:59Z"],
                "limit": ["50"],
                "offset": ["0"],
            },
        )
        # None filters are omitted rather than sent as "None".
        self.assertEqual(parse_qs(seen[1].url.query.decode()), {"currency": ["USD"], "limit": ["10"]})
        self.assertEqual(seen[2].url.query, b"")
        self.assertEqual(seen[0].headers.get("api-key"), "test_api_key")
        self.assertIsNone(seen[0].headers.get("x-idempotency-key"))

        self.assertEqual(listing, payload)
        credit = listing["results"][0]
        self.assertEqual(credit["transaction_type"], "merchant_credit")
        self.assertEqual((credit["net_amount"], credit["fee_amount"]), ("48750.00", "1250.00"))
        self.assertIsNone(listing["results"][1]["net_amount"])


if __name__ == "__main__":
    unittest.main()
