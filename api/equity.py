import base64
from decimal import Decimal, InvalidOperation
import requests
from django.conf import settings
from django.utils import timezone


def normalize_phone_number(phone_number):
    phone_number = str(phone_number).strip().replace(" ", "").replace("-", "")

    if phone_number.startswith("+254"):
        phone_number = phone_number[1:]
    elif phone_number.startswith("07") or phone_number.startswith("01"):
        phone_number = "254" + phone_number[1:]

    if len(phone_number) != 12 or not phone_number.startswith("254") or not phone_number.isdigit():
        raise ValueError(
            "Invalid Kenyan phone number. Use 07XXXXXXXX, 01XXXXXXXX, +254XXXXXXXXX, or 254XXXXXXXXX."
        )
    return phone_number


def _load_rsa_private_key():
    """
    Loads an RSA private key from settings.EQUITY_PRIVATE_KEY_PEM or
    settings.EQUITY_PRIVATE_KEY_PATH if `cryptography` is installed.
    """
    pem_data = getattr(settings, "EQUITY_PRIVATE_KEY_PEM", "")
    key_path = getattr(settings, "EQUITY_PRIVATE_KEY_PATH", "")
    if not pem_data and key_path:
        with open(key_path, "rb") as f:
            pem_data = f.read()
    if not pem_data:
        return None
    if isinstance(pem_data, str):
        pem_data = pem_data.encode("utf-8")

    try:
        from cryptography.hazmat.primitives import serialization
        return serialization.load_pem_private_key(pem_data, password=None)
    except ImportError:
        return None


def sign_jenga_payload(payload_string: str) -> str:
    """
    Signs a concatenated Jenga signature string with RSA SHA-256 and Base64-encodes it.
    Returns empty string if no private key is configured yet.
    """
    private_key = _load_rsa_private_key()
    if not private_key:
        return ""
    try:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding

        signature = private_key.sign(
            payload_string.encode("utf-8"),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
        return base64.b64encode(signature).decode("utf-8")
    except ImportError:
        return ""


class EquityService:
    """Equity Bank / Jenga API client for token auth, account queries, and STK/payment flows."""

    @staticmethod
    def normalize_phone_number(phone_number):
        return normalize_phone_number(phone_number)

    @staticmethod
    def _config_value(equity_config, name, setting_name=None, default=None):
        if equity_config is not None:
            value = getattr(equity_config, name, None)
            if value not in (None, ""):
                return value
        if setting_name:
            return getattr(settings, setting_name, default)
        return default

    @classmethod
    def base_url(cls, equity_config=None):
        env = str(
            cls._config_value(equity_config, "environment", "EQUITY_ENVIRONMENT", "SANDBOX")
        ).upper()
        if env in ("PRODUCTION", "LIVE", "PROD"):
            return "https://api.finserve.africa"
        return "https://uat.finserve.africa"

    @classmethod
    def get_access_token(cls, equity_config=None):
        merchant_code = cls._config_value(equity_config, "merchant_code", "EQUITY_MERCHANT_CODE")
        consumer_secret = cls._config_value(equity_config, "consumer_secret", "EQUITY_CONSUMER_SECRET")
        api_key = cls._config_value(equity_config, "api_key", "EQUITY_API_KEY")

        if not merchant_code or not consumer_secret:
            raise ValueError("Equity / Jenga merchant_code and consumer_secret are not configured.")

        url = f"{cls.base_url(equity_config)}/authentication/api/v3/authenticate/merchant"
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Api-Key"] = str(api_key)

        response = requests.post(
            url,
            json={"merchantCode": str(merchant_code), "consumerSecret": str(consumer_secret)},
            headers=headers,
            timeout=30,
        )
        response.raise_for_status()
        data = response.json()
        token = data.get("accessToken") or data.get("access_token")
        if not token:
            raise RuntimeError(f"Equity authentication did not return an accessToken: {data}")
        return token

    @classmethod
    def get_account_transactions(cls, account_number, start_date, end_date, equity_config=None):
        """
        Fetches account transactions for reconciliation/polling fallback.
        start_date and end_date should be YYYY-MM-DD strings.
        """
        token = cls.get_access_token(equity_config)
        api_key = cls._config_value(equity_config, "api_key", "EQUITY_API_KEY")
        country_code = cls._config_value(equity_config, "country_code", "EQUITY_COUNTRY_CODE", "KE")

        url = (
            f"{cls.base_url(equity_config)}/v3-apis/account-api/v3.0/accounts/"
            f"{country_code}/{account_number}/transactions"
        )
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        if api_key:
            headers["Api-Key"] = str(api_key)

        response = requests.get(
            url,
            params={"startDate": start_date, "endDate": end_date},
            headers=headers,
            timeout=30,
        )
        response.raise_for_status()
        return response.json()

    @classmethod
    def initiate_mpesa_stk_to_account(
        cls,
        phone_number,
        amount,
        account_reference,
        equity_config=None,
        callback_url="",
    ):
        """
        Optional: Jenga M-Pesa STK Push routed directly to an Equity account.
        """
        phone_number = normalize_phone_number(phone_number)
        try:
            decimal_amount = Decimal(str(amount)).quantize(Decimal("0.01"))
        except (InvalidOperation, TypeError, ValueError):
            raise ValueError("Invalid payment amount.")
        if decimal_amount <= Decimal("0.00"):
            raise ValueError("Amount must be greater than zero.")

        account_number = str(
            cls._config_value(equity_config, "account_number", "EQUITY_ACCOUNT_NUMBER", "")
        ).strip()
        if not account_number:
            raise ValueError("Equity account number is not configured.")

        cb_url = (
            callback_url
            or cls._config_value(equity_config, "callback_url", "EQUITY_CALLBACK_URL", "")
        ).strip()
        if not cb_url or not cb_url.lower().startswith("https://"):
            raise ValueError("A public HTTPS Equity callback URL is required.")

        ref = str(account_reference).strip()[:25]
        amt_str = f"{decimal_amount:.2f}"
        telco = "Safaricom"
        country_code = "KE"
        currency = "KES"

        signature_raw = f"{account_number}{ref}{phone_number}{telco}{amt_str}{currency}"
        signature = sign_jenga_payload(signature_raw)

        token = cls.get_access_token(equity_config)
        api_key = cls._config_value(equity_config, "api_key", "EQUITY_API_KEY")

        url = f"{cls.base_url(equity_config)}/api-checkout/mpesa-stk-push/v3.0/init"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "X-Timestamp": timezone.now().isoformat(),
        }
        if api_key:
            headers["Api-Key"] = str(api_key)
        if signature:
            headers["signature"] = signature

        payload = {
            "merchant": {
                "accountNumber": account_number,
                "callbackUrl": cb_url,
            },
            "customer": {
                "mobileNumber": phone_number,
                "telco": telco,
                "countryCode": country_code,
            },
            "payment": {
                "amount": str(decimal_amount),
                "currency": currency,
                "ref": ref,
            },
        }
        response = requests.post(url, json=payload, headers=headers, timeout=30)
        try:
            data = response.json()
        except ValueError:
            data = {"raw_response": response.text}
        if not response.ok:
            raise RuntimeError(f"Equity STK Push failed (HTTP {response.status_code}): {data}")
        return data