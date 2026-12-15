import json
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal

from django.conf import settings
from django.core.cache import cache


class PaymentProviderError(Exception):
    pass


def _request(url, method="GET", headers=None, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request_headers = {
        "Accept": "application/json",
        "User-Agent": "Scooobi/1.0",
        **(headers or {}),
    }
    request = urllib.request.Request(url, data=data, headers=request_headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=settings.PAYMENT_HTTP_TIMEOUT_SECONDS) as response:
            payload = response.read().decode("utf-8")
            return json.loads(payload) if payload else {}
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8")
            payload = json.loads(body)
            message = payload.get("message") or payload.get("error")
            if isinstance(message, str) and message.strip():
                raise PaymentProviderError(message.strip()) from exc
        except (UnicodeDecodeError, json.JSONDecodeError):
            pass
        raise PaymentProviderError(f"Payment provider returned an error ({exc.code}).") from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise PaymentProviderError("Could not reach the payment provider. Please try again.") from exc


def iotec_configured():
    return all((settings.IOTEC_CLIENT_ID, settings.IOTEC_CLIENT_SECRET, settings.IOTEC_WALLET_ID))


def flutterwave_configured():
    return bool(settings.FLW_SECRET_KEY)


def flutterwave_bank_transfer_supported(country, currency):
    markets = {}
    for entry in settings.FLW_BANK_TRANSFER_MARKETS.split(","):
        parts = entry.strip().upper().split(":", 1)
        if len(parts) == 2 and parts[0] and parts[1]:
            markets[parts[0]] = parts[1]
    return markets.get(str(country).upper()) == str(currency).upper()


def iotec_token():
    token = cache.get("iotec_access_token")
    if token:
        return token
    form = urllib.parse.urlencode({"client_id": settings.IOTEC_CLIENT_ID,
        "client_secret": settings.IOTEC_CLIENT_SECRET, "grant_type": "client_credentials"}).encode()
    request = urllib.request.Request(settings.IOTEC_AUTH_URL, data=form,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "User-Agent": "Scooobi/1.0",
        }, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=settings.PAYMENT_HTTP_TIMEOUT_SECONDS) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError) as exc:
        raise PaymentProviderError("Could not authenticate with ioTec Pay.") from exc
    token = payload.get("access_token")
    if not token:
        raise PaymentProviderError("ioTec Pay did not return an access token.")
    cache.set("iotec_access_token", token, max(30, int(payload.get("expires_in", 300)) - 30))
    return token


def start_iotec_collection(payment):
    payload = {"category": "MobileMoney", "currency": payment.currency,
        "walletId": settings.IOTEC_WALLET_ID, "externalId": str(payment.reference),
        "payer": payment.payer_phone, "payerName": payment.user.first_name or payment.user.get_username(),
        "payerNote": f"Scooobi {payment.plan.name}"[:100], "payeeNote": f"Scooobi {payment.reference}"[:100],
        "amount": payment.amount, "channel": "Api"}
    response = _request(f"{settings.IOTEC_API_BASE_URL}/collections/collect", "POST",
        {"Authorization": f"Bearer {iotec_token()}", "Content-Type": "application/json"}, payload)
    result = response.get("data", response)
    request_id = result.get("id")
    if not request_id:
        raise PaymentProviderError("ioTec Pay did not return a collection request ID.")
    return {"request_id": str(request_id), "message": str(result.get("statusMessage") or result.get("status") or "Approve the payment prompt on your phone.")}


def start_iotec_creator_collection(payment):
    payload = {"category": "MobileMoney", "currency": "UGX",
        "walletId": settings.IOTEC_WALLET_ID, "externalId": payment.reference,
        "payer": payment.payout_number, "payerName": payment.artist_name,
        "payerNote": f"Scooobi artist registration"[:100],
        "payeeNote": f"Scooobi {payment.reference}"[:100],
        "amount": payment.amount_ugx, "channel": "Api"}
    response = _request(f"{settings.IOTEC_API_BASE_URL}/collections/collect", "POST",
        {"Authorization": f"Bearer {iotec_token()}", "Content-Type": "application/json"}, payload)
    result = response.get("data", response)
    request_id = result.get("id")
    if not request_id:
        raise PaymentProviderError("ioTec Pay did not return a collection request ID.")
    return {"request_id": str(request_id), "message": str(result.get("statusMessage") or result.get("status") or "Approve the payment prompt on your phone.")}


def check_iotec_collection(payment):
    if not payment.provider_request_id:
        raise PaymentProviderError("The ioTec collection request is not available yet.")
    response = _request(f"{settings.IOTEC_API_BASE_URL}/collections/status/{urllib.parse.quote(payment.provider_request_id)}",
        headers={"Authorization": f"Bearer {iotec_token()}"})
    return response.get("data", response)


def start_flutterwave_checkout(payment, redirect_url):
    payload = {"tx_ref": str(payment.reference), "amount": str(payment.amount), "currency": payment.currency,
        "redirect_url": redirect_url, "payment_options": "banktransfer",
        "customer": {"email": payment.user.email, "name": payment.user.first_name or payment.user.get_username()},
        "customizations": {"title": "Scooobi subscription", "description": payment.plan.name},
        "meta": {"scooobi_plan": payment.plan.code, "scooobi_user": str(payment.user_id)}}
    response = _request(f"{settings.FLW_API_BASE_URL}/payments", "POST",
        {"Authorization": f"Bearer {settings.FLW_SECRET_KEY}", "Content-Type": "application/json"}, payload)
    data = response.get("data", {})
    if response.get("status") != "success" or not data.get("link"):
        raise PaymentProviderError("Flutterwave could not create a checkout link.")
    return data["link"]


def start_flutterwave_creator_checkout(payment, redirect_url):
    payload = {"tx_ref": payment.reference, "amount": str(payment.amount_ugx), "currency": "UGX",
        "redirect_url": redirect_url, "payment_options": "card",
        "customer": {"email": payment.user.email, "name": payment.artist_name},
        "customizations": {"title": "Scooobi artist registration", "description": "One-time artist registration fee"},
        "meta": {"scooobi_creator_registration": payment.reference, "scooobi_user": str(payment.user_id)}}
    response = _request(f"{settings.FLW_API_BASE_URL}/payments", "POST",
        {"Authorization": f"Bearer {settings.FLW_SECRET_KEY}", "Content-Type": "application/json"}, payload)
    data = response.get("data", {})
    if response.get("status") != "success" or not data.get("link"):
        raise PaymentProviderError("Flutterwave could not create a card checkout link.")
    return data["link"]


def verify_flutterwave_transaction(transaction_id):
    response = _request(f"{settings.FLW_API_BASE_URL}/transactions/{urllib.parse.quote(str(transaction_id))}/verify",
        headers={"Authorization": f"Bearer {settings.FLW_SECRET_KEY}"})
    return response.get("data", {})


def decimal_amount_matches(actual, expected):
    try:
        return Decimal(str(actual)) >= Decimal(str(expected))
    except Exception:
        return False


def iotec_currency_matches(result, expected):
    actual = str(result.get("currency", "")).upper()
    if actual == str(expected).upper():
        return True
    wallet = result.get("wallet")
    wallet_name = str(wallet.get("name", "")) if isinstance(wallet, dict) else ""
    is_mock_wallet = "TEST" in wallet_name.upper() or str(result.get("vendor", "")).lower() == "mock"
    return actual == "ITX" and is_mock_wallet
