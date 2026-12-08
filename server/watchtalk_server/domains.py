"""Domain tool: whether domain names are free to register, from Namecheap (SPEC section 8.5).

One `namecheap.domains.check` request answers up to 50 names. A name said
without an ending ("acmewidgets") is tried with the usual endings. Only the
names leave the host, with the owner's API user, key and whitelisted IP.
The tool only checks: it never registers or buys anything.

```text
[agent] -> check_domains(names) -> normalize, add endings -> api.namecheap.com/xml.response
                                                               (namecheap.domains.check)
        <- available / premium with its price / taken / not checked <-+
```

The API user, key and the server's public IPv4 address (whitelisted on
Namecheap's API Access page) come from `.env`. The key travels in the
request's query string, as the API requires; tool arguments and results
never reach the logs (section 8.4).
"""

import asyncio
import ipaddress
import os
import re
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass

import httpx
from langchain.tools import ToolRuntime, tool
from pydantic import BaseModel, Field

from watchtalk_server.toolkit import AgentContext, ToolInputError, ToolUnavailableError

# MARK: - Constants

PRODUCTION_URL = "https://api.namecheap.com/xml.response"
SANDBOX_URL = "https://api.sandbox.namecheap.com/xml.response"
NAMESPACE = "{http://api.namecheap.com/xml.response}"

ENV_API_USER = "WATCHTALK_NAMECHEAP_API_USER"
ENV_API_KEY = "WATCHTALK_NAMECHEAP_API_KEY"
ENV_CLIENT_IP = "WATCHTALK_NAMECHEAP_CLIENT_IP"
ENV_SANDBOX = "WATCHTALK_NAMECHEAP_SANDBOX"

# One request, tried at most twice, fits the profile's 10 s tool limit.
REQUEST_TIMEOUT_SECONDS = 4
RETRY_DELAY_SECONDS = 0.3

# Endings tried for a name said without one, in the order they are read out.
DEFAULT_ENDINGS = ("com", "net", "org", "io", "ai", "co", "dev", "app")
MAX_NAMES = 5
MAX_NAME_LENGTH = 80
# `namecheap.domains.check` takes at most 50 domains (error 2011169).
MAX_DOMAINS = 50

LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
ENDING = re.compile(r"^(?:[a-z]{2,63}|xn--[a-z0-9-]{1,59})$")
SPOKEN_DOT = re.compile(r"\s+dot\s+")

# MARK: - Arguments


class DomainArgs(BaseModel):
    names: list[str] = Field(
        min_length=1,
        max_length=MAX_NAMES,
        description=(
            "Each domain the user said, written as a domain: 'example.com', or 'example' with no ending "
            "to try the usual endings (.com, .net, .org, .io, .ai, .co, .dev, .app)."
        ),
    )


# MARK: - Tool


@tool(args_schema=DomainArgs)
async def check_domains(runtime: ToolRuntime[AgentContext], names: list[str]) -> str:
    """Whether domain names are available to register, and the price of a premium one. Never buys anything."""
    domains = domain_list(names)
    account = Account.from_env()
    async with client() as http:
        root = await fetch(http, account, domains)
    return report(results(root))


TOOLS = (check_domains,)
READ_ONLY = {"check_domains"}

# Read by the agent (tools.HINTS); one sentence each.
HINTS: dict[str, str] = {
    "check_domains": "Never guess whether a domain is taken: call check_domains. You cannot buy one.",
}

REPLY_HINTS: dict[str, str] = {
    "check_domains": (
        "\n(Your whole reply is the sentences above, word for word, with 'dot' as a word and in that order. "
        "Add nothing before or after them, and ask no question.)"
    ),
}

# MARK: - Names


def domain_list(names: list[str]) -> list[str]:
    """The domains to check, in the order said: a name without an ending gets each usual one."""
    domains: dict[str, None] = {}
    for said in names:
        name = normalize(said)
        if "." in name:
            domains[name] = None
        else:
            domains.update(dict.fromkeys(f"{name}.{ending}" for ending in DEFAULT_ENDINGS))
    return list(domains)[:MAX_DOMAINS]


def normalize(said: str) -> str:
    """'Fuse Cloud dot IO', 'https://www.acmewidgets.io/' and 'acmewidgets.io' are all 'acmewidgets.io'."""
    text = said.strip().lower()
    text = re.sub(r"^[a-z]+://", "", text).split("/", 1)[0]
    text = SPOKEN_DOT.sub(".", f" {text} ").strip()
    text = re.sub(r"\s+", "", text).strip(".")
    text = text.removeprefix("www.")
    try:
        name = text.encode("idna").decode("ascii") if not text.isascii() else text
    except UnicodeError:
        name = ""
    labels = name.split(".")
    if (
        not name
        or len(name) > MAX_NAME_LENGTH
        or not all(LABEL.match(label) for label in labels)
        or (len(labels) > 1 and not ENDING.match(labels[-1]))
    ):
        raise ToolInputError(
            f"{said!r} is not a domain name. Use letters, digits and hyphens, e.g. 'example.com', or 'example' "
            "to try the usual endings."
        )
    return name


# MARK: - Account


@dataclass(frozen=True)
class Account:
    api_user: str
    api_key: str
    client_ip: str
    url: str

    @classmethod
    def from_env(cls) -> "Account":
        user, key, ip = (os.environ.get(name, "").strip() for name in (ENV_API_USER, ENV_API_KEY, ENV_CLIENT_IP))
        if not (user and key and ip):
            raise ToolUnavailableError(
                "Domain search is not set up: the owner sets the Namecheap API user, key and IP address in the "
                "server's .env."
            )
        try:
            ipaddress.IPv4Address(ip)
        except ValueError:
            raise ToolUnavailableError(
                "The Namecheap IP address in the server's .env is not an IPv4 address; the owner fixes it."
            ) from None
        sandbox = os.environ.get(ENV_SANDBOX, "").strip().lower() in {"1", "true", "yes"}
        return cls(user, key, ip, SANDBOX_URL if sandbox else PRODUCTION_URL)

    def params(self, command: str, **extra: str) -> dict[str, str]:
        # UserName is the account acted on; for the owner's own account it is the API user.
        return {
            "ApiUser": self.api_user,
            "ApiKey": self.api_key,
            "UserName": self.api_user,
            "ClientIp": self.client_ip,
            "Command": command,
            **extra,
        }


# MARK: - HTTP


def client() -> httpx.AsyncClient:
    """Replaced in tests with a stub transport."""
    return httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SECONDS)


async def fetch(http: httpx.AsyncClient, account: Account, domains: list[str]) -> ElementTree.Element:
    """The `CommandResponse` of one domains.check request, tried once more after a network failure or a 5xx."""
    params = account.params("namecheap.domains.check", DomainList=",".join(domains))
    response = None
    for attempt in range(2):
        try:
            response = await http.get(account.url, params=params)
        except httpx.TransportError:
            response = None
        if response is not None and response.status_code < 500:
            break
        if attempt == 0:
            await asyncio.sleep(RETRY_DELAY_SECONDS)
    if response is not None and response.status_code == 429:
        raise ToolUnavailableError("Namecheap's request limit is reached; try again in a few minutes.")
    if response is None or response.status_code != 200:
        raise ToolUnavailableError("Namecheap is not answering.")
    try:
        root = ElementTree.fromstring(response.content)
    except ElementTree.ParseError:
        raise ToolUnavailableError("Namecheap sent an answer that could not be read.") from None
    if root.get("Status") != "OK":
        error = root.find(f"{NAMESPACE}Errors/{NAMESPACE}Error")
        if error is None:
            raise ToolUnavailableError("Namecheap refused the request without saying why.")
        # Namecheap's own words, e.g. an IP address missing from the API whitelist.
        message = (error.text or "").strip() or "no reason given"
        raise ToolUnavailableError(f"Namecheap refused the request: {message} (error {error.get('Number', '?')}).")
    command = root.find(f"{NAMESPACE}CommandResponse")
    if command is None:
        raise ToolUnavailableError("Namecheap sent an answer that could not be read.")
    return command


# MARK: - Report


@dataclass(frozen=True)
class Result:
    domain: str
    available: bool
    premium: bool = False
    registration: float = 0
    renewal: float = 0
    eap_fee: float = 0
    error: str | None = None


def results(command: ElementTree.Element) -> list[Result]:
    found = []
    try:
        for item in command.iter(f"{NAMESPACE}DomainCheckResult"):
            error_no = item.get("ErrorNo", "0")
            if error_no != "0":
                found.append(Result(item.attrib["Domain"], False, error=item.get("Description") or f"error {error_no}"))
                continue
            found.append(
                Result(
                    domain=item.attrib["Domain"],
                    available=item.attrib["Available"].lower() == "true",
                    premium=item.get("IsPremiumName", "false").lower() == "true",
                    registration=float(item.get("PremiumRegistrationPrice") or 0),
                    renewal=float(item.get("PremiumRenewalPrice") or 0),
                    eap_fee=float(item.get("EapFee") or 0),
                )
            )
    except (KeyError, ValueError):
        raise ToolUnavailableError("Namecheap sent an answer that could not be read.") from None
    if not found:
        raise ToolUnavailableError("Namecheap sent an answer that could not be read.")
    return found


def report(found: list[Result]) -> str:
    """One sentence per domain, as the agent says it: available ones first, then premium, taken and unchecked."""
    free = [r for r in found if r.available and not r.premium and not r.eap_fee]
    premium = [r for r in found if r.available and (r.premium or r.eap_fee)]
    taken = [r for r in found if not r.available and r.error is None]
    unchecked = [r for r in found if r.error is not None]
    return "\n".join([
        *(f"{spoken_domain(r.domain)} is available." for r in free),
        *(premium_sentence(r) for r in premium),
        *(f"{spoken_domain(r.domain)} is not available." for r in taken),
        *(f"{spoken_domain(r.domain)} could not be checked." for r in unchecked),
    ])


def spoken_domain(domain: str) -> str:
    """`bluequokka.si` as said: `bluequokka dot si`."""
    return domain.replace(".", " dot ")


def premium_sentence(result: Result) -> str:
    parts = [f"{spoken_domain(result.domain)} is available as a premium name"]
    if result.registration:
        parts.append(f"{dollars(result.registration)} to register")
    if result.renewal:
        parts.append(f"{dollars(result.renewal)} a year to renew")
    if result.eap_fee:
        parts.append(f"plus an early access fee of {dollars(result.eap_fee)}")
    return ", ".join(parts) + "."


def dollars(amount: float) -> str:
    return f"{amount:,.0f} dollars" if amount == round(amount) else f"{amount:,.2f} dollars"
