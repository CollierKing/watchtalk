"""Domain tool against a stub Namecheap API: no network, no Ollama."""

import httpx
import pytest
from langchain_core.messages import AIMessage
from pydantic import ValidationError

from watchtalk_server import domains as domains_module
from watchtalk_server.agent import OPENING_HINT
from watchtalk_server.domains import DEFAULT_ENDINGS, MAX_DOMAINS, PRODUCTION_URL, SANDBOX_URL, DomainArgs, domain_list, normalize
from watchtalk_server.toolkit import ToolInputError, ToolUnavailableError
from watchtalk_server.pipelines import spoken_domains
from watchtalk_server.tools import CUES, HINTS, READ_ONLY, REPLY_HINTS, TOOLS

from .test_agent import call, service, turn, user, said
from .test_meals import runtime

ENV = {
    "WATCHTALK_NAMECHEAP_API_USER": "owner",
    "WATCHTALK_NAMECHEAP_API_KEY": "key-123",
    "WATCHTALK_NAMECHEAP_CLIENT_IP": "203.0.113.7",
}

# MARK: - Stub Namecheap

# The shape of a real sandbox answer (go-namecheap-sdk namecheaptest/fixtures/domains_check.xml).
ENVELOPE = """<?xml version="1.0" encoding="utf-8"?>
<ApiResponse Status="{status}" xmlns="http://api.namecheap.com/xml.response">
  <Errors>{errors}</Errors>
  <Warnings />
  <RequestedCommand>namecheap.domains.check</RequestedCommand>
  <CommandResponse Type="namecheap.domains.check">{results}</CommandResponse>
  <Server>PHX01SBAPIEXT06</Server>
  <GMTTimeDifference>--4:00</GMTTimeDifference>
  <ExecutionTime>0.417</ExecutionTime>
</ApiResponse>"""
RESULT = (
    '<DomainCheckResult Domain="{domain}" Available="{available}" ErrorNo="{error_no}" Description="{description}" '
    'IsPremiumName="{premium}" PremiumRegistrationPrice="{registration}" PremiumRenewalPrice="{renewal}" '
    'PremiumRestorePrice="0" PremiumTransferPrice="0" IcannFee="0" EapFee="{eap}" />'
)


class StubNamecheap:
    """Taken: anything in `taken`; premium: anything in `premium`; else available."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.fail: list = []
        self.taken = {"acmewidgets.com", "acmewidgets.net"}
        self.premium = {"acmewidgets.ai": (2488.0, 2488.0, 0.0)}
        self.unchecked = {"acmewidgets.co": "Enom error"}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail:
            failure = self.fail.pop(0)
            if isinstance(failure, Exception):
                raise failure
            return failure if isinstance(failure, httpx.Response) else httpx.Response(failure, text="")
        items = []
        for domain in request.url.params["DomainList"].split(","):
            registration, renewal, eap = self.premium.get(domain, (0, 0, 0))
            items.append(
                RESULT.format(
                    domain=domain,
                    available=str(domain not in self.taken and domain not in self.unchecked).lower(),
                    error_no="3031510" if domain in self.unchecked else "0",
                    description=self.unchecked.get(domain, ""),
                    premium=str(domain in self.premium).lower(),
                    registration=registration,
                    renewal=renewal,
                    eap=eap,
                )
            )
        return httpx.Response(200, text=ENVELOPE.format(status="OK", errors="", results="".join(items)))


def refusal(number: str, text: str) -> httpx.Response:
    errors = f'<Error Number="{number}">{text}</Error>'
    return httpx.Response(200, text=ENVELOPE.format(status="ERROR", errors=errors, results=""))


@pytest.fixture
def stub(monkeypatch):
    server = StubNamecheap()
    monkeypatch.setattr(domains_module, "client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(server)))
    monkeypatch.setattr(domains_module, "RETRY_DELAY_SECONDS", 0)
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("WATCHTALK_NAMECHEAP_SANDBOX", raising=False)
    return server


async def invoke(**args) -> str:
    return await TOOLS["check_domains"].ainvoke({**args, "runtime": runtime()})


# MARK: - Names


@pytest.mark.parametrize(
    "said, name",
    [
        ("acmewidgets.io", "acmewidgets.io"),
        ("AcmeWidgets.IO", "acmewidgets.io"),
        ("acme widgets dot io", "acmewidgets.io"),
        ("https://www.acmewidgets.io/pricing", "acmewidgets.io"),
        ("acmewidgets.co.uk", "acmewidgets.co.uk"),
        ("fuse-cloud", "fuse-cloud"),
        ("bücher.de", "xn--bcher-kva.de"),
    ],
)
def test_names_are_written_as_domains(said, name):
    assert normalize(said) == name


@pytest.mark.parametrize("said", ["", "fuse_cloud.com", "-fuse.com", "fuse.c0m", "fuse..com", "a" * 64 + ".com"])
def test_a_name_that_is_not_a_domain_is_an_input_error(said):
    with pytest.raises(ToolInputError, match="not a domain name"):
        normalize(said)


def test_a_name_without_an_ending_gets_the_usual_ones_and_repeats_are_dropped():
    assert domain_list(["acmewidgets", "acmewidgets.com", "other.dev"]) == [
        *(f"acmewidgets.{e}" for e in DEFAULT_ENDINGS),
        "other.dev",
    ]


def test_at_most_five_names_and_fifty_domains():
    with pytest.raises(ValidationError):
        DomainArgs(names=[f"n{i}" for i in range(6)])
    with pytest.raises(ValidationError):
        DomainArgs(names=[])
    assert len(domain_list([f"n{i}" for i in range(5)] * 2)) <= MAX_DOMAINS


# MARK: - Check


async def test_one_request_gives_one_spoken_sentence_per_domain_available_first(stub):
    # said as written, "bluequokka dot si is not available".
    result = await invoke(names=["acmewidgets"])
    assert len(stub.requests) == 1
    assert result.splitlines() == [
        "acmewidgets dot org is available.",
        "acmewidgets dot io is available.",
        "acmewidgets dot dev is available.",
        "acmewidgets dot app is available.",
        "acmewidgets dot ai is available as a premium name, 2,488 dollars to register, 2,488 dollars a year to renew.",
        "acmewidgets dot com is not available.",
        "acmewidgets dot net is not available.",
        "acmewidgets dot co could not be checked.",
    ]


async def test_the_request_carries_the_account_and_the_domains(stub):
    await invoke(names=["acmewidgets.io", "other.dev"])
    request = stub.requests[0]
    assert str(request.url).startswith(PRODUCTION_URL) and request.method == "GET"
    assert dict(request.url.params) == {
        "ApiUser": "owner",
        "ApiKey": "key-123",
        "UserName": "owner",
        "ClientIp": "203.0.113.7",
        "Command": "namecheap.domains.check",
        "DomainList": "acmewidgets.io,other.dev",
    }


async def test_the_sandbox_is_used_when_asked(stub, monkeypatch):
    monkeypatch.setenv("WATCHTALK_NAMECHEAP_SANDBOX", "1")
    await invoke(names=["acmewidgets.io"])
    assert str(stub.requests[0].url).startswith(SANDBOX_URL)


async def test_cents_and_an_early_access_fee_are_said(stub):
    stub.premium = {"new.xyz": (12.5, 0, 150.0)}
    result = await invoke(names=["new.xyz"])
    assert result == "new dot xyz is available as a premium name, 12.50 dollars to register, plus an early access fee of 150 dollars."


# MARK: - Failures


@pytest.mark.parametrize("missing", list(ENV))
async def test_without_the_account_the_tool_is_not_set_up(stub, monkeypatch, missing):
    monkeypatch.delenv(missing)
    with pytest.raises(ToolUnavailableError, match="not set up"):
        await invoke(names=["acmewidgets.io"])
    assert stub.requests == []


async def test_an_ip_that_is_not_ipv4_is_unavailable(stub, monkeypatch):
    monkeypatch.setenv("WATCHTALK_NAMECHEAP_CLIENT_IP", "2001:db8::1")
    with pytest.raises(ToolUnavailableError, match="not an IPv4 address"):
        await invoke(names=["acmewidgets.io"])


async def test_one_network_failure_or_5xx_is_retried(stub):
    stub.fail = [httpx.ConnectTimeout("slow")]
    assert await invoke(names=["acmewidgets.com"]) == "acmewidgets dot com is not available."
    stub.fail = [503]
    assert await invoke(names=["acmewidgets.com"]) == "acmewidgets dot com is not available."


@pytest.mark.parametrize(
    "fail, text",
    [
        ([503, 503], "not answering"),
        ([httpx.ConnectError("down"), httpx.ConnectError("down")], "not answering"),
        ([403], "not answering"),
        ([429], "request limit"),
        ([httpx.Response(200, text="<html")], "could not be read"),
        ([httpx.Response(200, text=ENVELOPE.format(status="OK", errors="", results=""))], "could not be read"),
        ([refusal("1011150", "Parameter RequestIP is invalid")], r"refused the request: Parameter RequestIP is invalid \(error 1011150\)"),
        ([httpx.Response(200, text=ENVELOPE.format(status="ERROR", errors="", results=""))], "without saying why"),
    ],
)
async def test_failures_become_text_the_model_can_say(stub, fail, text):
    stub.fail = fail
    with pytest.raises(ToolUnavailableError, match=text):
        await invoke(names=["acmewidgets.io"])


# MARK: - Agent


def test_check_domains_is_registered():
    assert "check_domains" in READ_ONLY and "check_domains" in HINTS and "check_domains" in CUES


async def test_the_agent_calls_the_tool_and_its_own_reply_hint_replaces_the_opening_one(stub):
    svc = service(
        [call("check_domains", {"names": ["acmewidgets.io"]}), AIMessage("acmewidgets dot io is available.")],
        tools=[TOOLS["check_domains"]],
        reply_hints=REPLY_HINTS,
    )
    context = user("Is acmewidgets dot io available?")
    spoken, events = await turn(svc, context)
    assert spoken == "acmewidgets dot io is available." and ("check_domains", "ok") in events
    result = said(context.get_messages())[2]["content"]
    assert result.startswith("acmewidgets dot io is available.\n(Your whole reply is the sentences above")
    assert result.endswith(REPLY_HINTS["check_domains"]) and OPENING_HINT not in result


# MARK: - Spoken


@pytest.mark.parametrize(
    "written, said",
    [
        ("bluequokka.si is not available.", "bluequokka dot si is not available."),
        ("Bluequokka.si is taken, and yahoo.co.uk too.", "Bluequokka dot si is taken, and yahoo dot co dot uk too."),
        ("bluequokka dot si is not available.", "bluequokka dot si is not available."),
        ("It is 3.5 miles, e.g. to the U.S. border.", "It is 3.5 miles, e.g. to the U.S. border."),
        ("Done. Next one.", "Done. Next one."),
    ],
)
async def test_the_tts_says_the_dots_of_a_domain(written, said):
    assert await spoken_domains(written, "sentence") == said
