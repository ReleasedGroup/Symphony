"""Key Vault versions and provider credential checks for the three installed Marketplace slots."""
import json
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler, Request

FIELDS = {"github": "githubSecret", "openai": "codexSecret", "entra": "oidcSecret"}
VERSION = re.compile(r"[a-fA-F0-9]{32}")
SECRET = re.compile(r"(https://[a-z0-9-]{3,24}\.vault\.azure\.net/secrets/[A-Za-z0-9-]{1,127})(?:/([a-fA-F0-9]{32}))?")
VALUE = re.compile(r"[A-Za-z0-9._~+/=:-]{1,4096}")
IMDS = "http://169.254.169.254/metadata/identity/oauth2/token"


class RotationError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def secret_base(uri):
    match = SECRET.fullmatch(uri) if isinstance(uri, str) else None
    if not match:
        raise RotationError(409, "This credential has no supported Azure Key Vault reference.")
    return match[1].lower()


def version_of(uri, base):
    match = SECRET.fullmatch(uri) if isinstance(uri, str) else None
    if not match or match[1].lower() != base or not match[2]:
        raise RotationError(502, "Key Vault did not identify a version of the configured secret.")
    return match[2].lower()


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def fetch(url, *, headers=None, body=None, method="GET", payload=True):
    # Every destination is fixed by the installation. Authorization never follows a redirect.
    request = Request(url, data=body, headers=headers or {}, method=method)
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=10) as response:
            if not payload:
                return response.status, {}
            data = response.read(65537)
            if len(data) > 65536:
                raise RotationError(502, "The credential service returned an oversized response.")
            return response.status, json.loads(data)
    except HTTPError as error:
        # A provider can echo submitted values. Never return or log its raw diagnostics.
        with error:
            try:
                data = json.loads(error.read(16384))
            except (ValueError, UnicodeError):
                data = {}
            return error.code, data if isinstance(data, dict) else {}
    except (URLError, TimeoutError, OSError, ValueError):
        raise RotationError(502, "The VM could not reach the credential service. Check connectivity and retry.") from None


class CredentialVault:
    def __init__(self, record, transport=fetch):
        self.record, self.transport = record, transport
        self.bearer = None

    def access(self):
        if self.bearer is None:
            query = urlencode({"resource": "https://vault.azure.net", "api-version": "2018-02-01",
                               "client_id": self.record["identityClientId"]})
            code, data = self.transport(IMDS + "?" + query, headers={"Metadata": "true"})
            token = data.get("access_token") if isinstance(data, dict) else None
            if code != 200 or not isinstance(token, str) or not token:
                raise RotationError(502, "The VM could not authenticate to Key Vault with its managed identity.")
            self.bearer = "Bearer " + token
        return {"Authorization": self.bearer, "Content-Type": "application/json"}

    def read(self, base, version=""):
        url = base + ("/" + version if version else "") + "?api-version=7.4"
        code, data = self.transport(url, headers=self.access())
        if code != 200 or not isinstance(data, dict):
            raise RotationError(422, "The VM could not read that version. Check its existence, enabled state and Key Vault read access.")
        actual = version_of(data.get("id"), base)
        if (version and actual != version.lower()) or not isinstance(data.get("value"), str) or not VALUE.fullmatch(data["value"]):
            raise RotationError(422, "This Key Vault version does not contain a usable credential.")
        return actual, data["value"]

    def store(self, base, value):
        headers = self.access()
        uncertain = "Key Vault did not confirm the new version. Check its version history before submitting again."
        try:
            code, data = self.transport(base + "?api-version=7.4", method="PUT", headers=headers,
                                        body=json.dumps({"value": value}).encode())
        except RotationError:
            raise RotationError(502, uncertain) from None
        if code == 403:
            raise RotationError(403, "The VM needs permission to set this Key Vault secret. Select an existing version or grant access to this secret.")
        if code not in (200, 201) or not isinstance(data, dict):
            raise RotationError(502, uncertain)
        return version_of(data.get("id"), base)

    def verify(self, kind, value):
        if not isinstance(value, str) or not VALUE.fullmatch(value):
            raise RotationError(400, "Enter the provider-issued credential value on one line.")
        if kind == "entra":
            tenant, client = self.record["tenantId"], self.record["entraClientId"]
            guid = r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}"
            if not re.fullmatch(guid, tenant) or not re.fullmatch(guid, client):
                raise RotationError(409, "The installed Entra application settings are invalid.")
            body = urlencode({"client_id": client, "client_secret": value, "grant_type": "client_credentials",
                              "scope": "https://graph.microsoft.com/.default"}).encode()
            code, data = self.transport("https://login.microsoftonline.com/" + tenant + "/oauth2/v2.0/token",
                method="POST", headers={"Content-Type": "application/x-www-form-urlencoded"}, body=body)
            if code == 200 and isinstance(data, dict) and data.get("access_token"):
                return
        else:
            headers = {"Authorization": "Bearer " + value, "User-Agent": "Symphony-Marketplace"}
            if kind == "github":
                url = "https://api.github.com/repos/" + self.record["githubOwner"] + "/" + self.record["githubRepo"]
            else:
                url = "https://api.openai.com/v1/models"
            code, data = self.transport(url, headers=headers, payload=False)
            if code == 200:
                return
            # Restricted inference keys can authenticate without the model-list scope.
            error = data.get("error", {}) if isinstance(data, dict) else {}
            if (kind == "openai" and code in (401, 403) and isinstance(error, dict)
                    and ("api.model.read" in str(error.get("message", "")) and "missing scope" in str(error.get("message", "")).lower())):
                return
        if code == 429 or code >= 500:
            raise RotationError(503, "The provider could not verify the credential right now. Retry shortly.")
        message = {"github": "GitHub could not authenticate the token for the configured repository.",
                   "openai": "OpenAI could not authenticate the API key.",
                   "entra": "Microsoft Entra could not authenticate this application. Enter the client secret value, and check its expiry."}
        raise RotationError(422, message[kind])
