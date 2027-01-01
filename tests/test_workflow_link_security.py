"""Verify the Lychee workflow's actual curl transport and integrity controls."""

import os
import re
import select
import shlex
import socket
import ssl
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import cast

import pytest
import pytest_socket
import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/link-check.yml"
ASSET_URL = "https://api.github.com/repos/lycheeverse/lychee/releases/assets/409959156"
AUTHORIZATION = "Bearer synthetic-test-token"
PAYLOAD = b"synthetic release archive"


def _install_script() -> str:
    """Read the actual release installation step, not a copied command."""
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["link-check"]["steps"]
    return next(
        step["run"]
        for step in steps
        if step["name"] == "Install verified Lychee stable release"
    )


def _download_arguments() -> list[str]:
    """Parse the workflow's shell command with its real quoting."""
    script = _install_script().replace("\\\n", " ")
    match = re.search(r"(?m)^\s*curl [^\n]+", script)
    assert match is not None
    return shlex.split(match.group())


def _assert_transport_policy(args: list[str]) -> None:
    """Require exclusive HTTPS and reject options that weaken TLS or auth."""
    assert args[:2] == ["curl", "--disable"]
    assert "--location" in args
    for option in ("--proto", "--proto-redir"):
        assert args.count(option) == 1
        assert args[args.index(option) + 1] == "=https"
    assert not {"--insecure", "-k", "--location-trusted", "-K", "--config"} & set(args)


def test_lychee_download_enforces_transport_policy() -> None:
    """Protect the workflow's actual protocol restrictions and pinned URL."""
    args = _download_arguments()
    _assert_transport_policy(args)
    assert args[-1] == ASSET_URL
    script = _install_script()
    assert script.index("curl ") < script.index("sha256sum --check")
    assert script.index("sha256sum --check") < script.index("tar -xzf")
    assert script.index("tar -xzf") < script.index("install -m 0755")


@pytest.mark.parametrize("option", ("--proto", "--proto-redir"))
def test_transport_policy_rejects_missing_or_weaker_options(option: str) -> None:
    """Fail if either mandatory option is removed or permits HTTP."""
    args = _download_arguments()
    index = args.index(option)
    with pytest.raises(AssertionError):
        _assert_transport_policy(args[:index] + args[index + 2 :])
    args[index + 1] = "=https,http"
    with pytest.raises(AssertionError):
        _assert_transport_policy(args)


@pytest.mark.parametrize("option", ("--insecure", "-k", "--location-trusted"))
def test_transport_policy_rejects_unsafe_options(option: str) -> None:
    """Reject explicit bypasses of certificate or credential protection."""
    args = _download_arguments()
    _assert_transport_policy(args)
    args.append(option)
    with pytest.raises(AssertionError):
        _assert_transport_policy(args)


class _RecordingServer(ThreadingHTTPServer):
    """Serve a synthetic asset or redirect and record received authorization."""

    redirect: str | None = None

    def __init__(self) -> None:
        """Bind an ephemeral IPv4 loopback port and initialize request storage."""
        self.authorizations: list[str | None] = []
        super().__init__(("127.0.0.1", 0), _Handler)


class _Handler(BaseHTTPRequestHandler):
    """Return a controlled response without logging credentials."""

    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        """Record the request and return the configured response."""
        server = cast(_RecordingServer, self.server)
        server.authorizations.append(self.headers.get("Authorization"))
        if server.redirect is not None:
            self.send_response(302)
            self.send_header("Location", server.redirect)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(PAYLOAD)))
        self.end_headers()
        self.wfile.write(PAYLOAD)

    def log_message(self, format: str, *args: object) -> None:
        """Avoid writing synthetic authorization or request data to stderr."""


@pytest.fixture
def test_certificate(tmp_path: Path, socket_enabled: None) -> tuple[Path, Path]:
    """Generate a certificate and permit only loopback sockets for this test."""
    # The HA plugin blocks socket creation even for local HTTP servers.
    # Use the function-scoped socket fixture; retain host restrictions.
    pytest_socket.socket_allow_hosts(["127.0.0.1", "::1"], allow_unix_socket=True)
    certificate = tmp_path / "certificate.pem"
    key = tmp_path / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=DNS:localhost,IP:127.0.0.1",
            "-keyout",
            str(key),
            "-out",
            str(certificate),
        ],
        check=True,
        capture_output=True,
        timeout=15,
    )
    return certificate, key


@contextmanager
def _https_server(
    certificate: tuple[Path, Path], redirect: str | None = None
) -> Iterator[_RecordingServer]:
    """Serve TLS on loopback and shut down the listener even after failure."""
    with _RecordingServer() as server:
        server.redirect = redirect
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(*certificate)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join(timeout=5)
            assert not worker.is_alive()


def _url(server: _RecordingServer, host: str = "127.0.0.1") -> str:
    """Return a loopback HTTPS URL with the server's actual port."""
    return f"https://{host}:{server.server_port}/asset"


def _curl(
    url: str, certificate: Path, output: Path, *, trust: bool = True
) -> subprocess.CompletedProcess[str]:
    """Execute the actual workflow arguments against an isolated test server."""
    args = _download_arguments()
    args[-1] = url
    args[args.index("--output") + 1] = str(output)
    args[args.index("Authorization: Bearer $GITHUB_TOKEN")] = (
        f"Authorization: {AUTHORIZATION}"
    )
    # Avoid retries and proxies in tests; retain the production protocol flags.
    args[args.index("--retry") + 1] = "0"
    args.extend(("--noproxy", "*"))
    if trust:
        args.extend(("--cacert", str(certificate)))
    return subprocess.run(args, capture_output=True, text=True, timeout=10, check=False)


def test_https_redirect_preserves_origin_credential_isolation(
    test_certificate: tuple[Path, Path], tmp_path: Path
) -> None:
    """Follow HTTPS across origins without forwarding authorization."""
    with _https_server(test_certificate) as destination:
        with _https_server(test_certificate, _url(destination, "localhost")) as source:
            output = tmp_path / "asset"
            result = _curl(_url(source), test_certificate[0], output)
            assert result.returncode == 0, result.stderr
            assert output.read_bytes() == PAYLOAD
            assert source.authorizations == [AUTHORIZATION]
            assert destination.authorizations == [None]


@pytest.mark.parametrize("scheme", ("http", "ftp", "ftps"))
def test_insecure_redirect_never_connects(
    scheme: str, test_certificate: tuple[Path, Path], tmp_path: Path
) -> None:
    """Reject forbidden schemes before connecting to the listening socket."""
    with socket.socket() as sink:
        sink.bind(("127.0.0.1", 0))
        sink.listen()
        redirect = f"{scheme}://127.0.0.1:{sink.getsockname()[1]}/asset"
        with _https_server(test_certificate, redirect) as source:
            result = _curl(_url(source), test_certificate[0], tmp_path / "asset")
            assert result.returncode == 1, result.stderr
            assert "protocol" in result.stderr.lower()
            assert source.authorizations == [AUTHORIZATION]
            assert not select.select([sink], [], [], 0)[0]


def test_initial_http_connection_is_rejected(
    test_certificate: tuple[Path, Path], tmp_path: Path
) -> None:
    """Require HTTPS even when the initial URL itself is insecure."""
    with socket.socket() as sink:
        sink.bind(("127.0.0.1", 0))
        sink.listen()
        url = f"http://127.0.0.1:{sink.getsockname()[1]}/asset"
        result = _curl(url, test_certificate[0], tmp_path / "asset")
        assert result.returncode == 1, result.stderr
        assert "protocol" in result.stderr.lower()
        assert not select.select([sink], [], [], 0)[0]


def test_untrusted_tls_certificate_is_rejected(
    test_certificate: tuple[Path, Path], tmp_path: Path
) -> None:
    """Reject an untrusted certificate without sending an HTTP request."""
    with _https_server(test_certificate) as source:
        result = _curl(
            _url(source), test_certificate[0], tmp_path / "asset", trust=False
        )
        assert result.returncode == 60, result.stderr
        assert not source.authorizations


def test_bad_archive_digest_stops_actual_install_script(
    test_certificate: tuple[Path, Path], tmp_path: Path
) -> None:
    """Run the actual install script; a bad digest must block extraction."""
    with _https_server(test_certificate) as source:
        script = _install_script().replace(ASSET_URL, _url(source))
        environment = {
            **os.environ,
            "GITHUB_TOKEN": "synthetic-test-token",
            "LYCHEE_SHA256": "0" * 64,
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_PATH": str(tmp_path / "github-path"),
            "CURL_CA_BUNDLE": str(test_certificate[0]),
            "NO_PROXY": "*",
            "no_proxy": "*",
        }
        result = subprocess.run(
            ["bash", "--noprofile", "--norc", "-c", script],
            env=environment,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert result.returncode != 0
        assert "FAILED" in result.stdout
        assert source.authorizations == [AUTHORIZATION]
        assert not (tmp_path / "lychee-extract").exists()
        assert not (tmp_path / "lychee-bin").exists()
        assert not (tmp_path / "github-path").exists()


def _metadata_curl_arguments(script: str) -> list[str]:
    """Extract the full one-line curl command before shell control operators."""
    flattened = script.replace("\\\n", " ")
    match = re.search(r"\bcurl\s+([^\n]+)", flattened)
    assert match is not None
    lexer = shlex.shlex(match.group(), posix=True, punctuation_chars="|&;()<>")
    lexer.whitespace_split = True
    args = []
    for token in lexer:
        if token in {"|", "||", "&&", ";", ")", ")||", ")|"}:
            break
        if token in {">", ">>", "<"}:
            # Shell redirection is not a curl argument; options may follow it.
            assert lexer.get_token() is not None
            continue
        args.append(token)
    return args


def _assert_metadata_transport(args: list[str]) -> None:
    """Validate all effective options, including those after the URL."""
    assert args[:2] == ["curl", "--disable"]
    for option in ("--proto", "--proto-redir"):
        assert args.count(option) == 1
        assert args[args.index(option) + 1] == "=https"
    # Only the switches needed by the metadata lookups are allowed, including
    # their exact arguments; combined short flags cannot hide a TLS bypass.
    allowed = {
        "--disable",
        "--proto",
        "--proto-redir",
        "=https",
        "-fsS",
        "-sS",
        "-o",
        "/dev/null",
        "-w",
        "%{http_code}",
    }
    urls = [arg for arg in args[1:] if arg.startswith("https://")]
    assert len(urls) == 1
    assert set(args[1:]) <= allowed | set(urls)


@pytest.mark.parametrize("option", ["-k", "-L", "-fsSk", "--insecure", "--location"])
@pytest.mark.parametrize("redirection", ["", ' > "$metadata"'])
def test_metadata_curl_rejects_trailing_unsafe_options(
    option: str, redirection: str
) -> None:
    """A mutation after the URL must not disappear during command extraction."""
    script = (
        'url=$(curl --disable --proto "=https" --proto-redir "=https" '
        f"-fsS https://example.invalid{redirection} {option} | cat)"
    )
    args = _metadata_curl_arguments(script)
    assert option in args
    with pytest.raises(AssertionError):
        _assert_metadata_transport(args)


@pytest.mark.parametrize(
    ("workflow", "job", "step"),
    [
        (
            "ci.yaml",
            "latest-home-assistant",
            "Require the matching pytest-homeassistant release",
        ),
        (
            "ha-beta-tests.yml",
            "beta",
            "Look up the beta channel's Home Assistant version",
        ),
        ("ha-beta-tests.yml", "beta", "Check pytest-homeassistant has that version"),
        ("ha-beta-tests.yml", "beta", "Verify beta channel is still current"),
        ("ha-beta-tests.yml", "report-beta-failure", "Recheck beta before reporting"),
    ],
)
def test_release_metadata_curl_transport(
    workflow: str,
    job: str,
    step: str,
    test_certificate: tuple[Path, Path],
) -> None:
    """Exercise the actual metadata curl flags against loopback HTTPS and HTTP."""
    from tests.test_workflow_ci_reliability import _named_step

    script = str(_named_step(workflow, job, step)["run"])
    args = _metadata_curl_arguments(script)
    _assert_metadata_transport(args)
    url_index = next(i for i, arg in enumerate(args) if arg.startswith("https://"))

    def invoke(url: str, *, trusted: bool = True) -> subprocess.CompletedProcess[str]:
        """Run real curl with a local synthetic certificate and no proxy."""
        trust = ["--cacert", str(test_certificate[0])] if trusted else []
        return subprocess.run(
            [*args[:url_index], "--noproxy", "*", *trust, url, *args[url_index + 1 :]],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    with _https_server(test_certificate) as source:
        assert invoke(_url(source)).returncode == 0
        assert invoke(_url(source), trusted=False).returncode == 60
        assert source.authorizations == [None]
    with socket.socket() as sink:
        sink.bind(("127.0.0.1", 0))
        sink.listen()
        target = f"http://127.0.0.1:{sink.getsockname()[1]}/metadata"
        assert invoke(target).returncode == 1
        with _https_server(test_certificate, target) as source:
            # Metadata calls deliberately do not follow redirects at all.
            assert invoke(_url(source)).returncode == 0
        assert not select.select([sink], [], [], 0)[0]
