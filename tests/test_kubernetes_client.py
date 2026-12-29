"""Tests for CoreV1KubernetesClient config loading, with a stub package."""

import sys
import types

import pytest

from chaoskit.injectors.kubernetes import CoreV1KubernetesClient, KubernetesError


class ConfigException(Exception):
    pass


class ApiException(Exception):
    """Mirrors kubernetes.client.exceptions.ApiException's shape and __str__.

    The real client always populates ``self.headers`` from the HTTP
    response, so ``headers`` here defaults to a non-empty dict rather than
    ``None`` to match what a real cluster actually returns.
    """

    def __init__(self, status=None, reason=None, body=None, headers=None):
        self.status = status
        self.reason = reason
        self.body = body
        self.headers = (
            headers
            if headers is not None
            else {"Audit-Id": "26bb4558-2936-41fe-b7d5-83fe48691be5", "Content-Length": "156"}
        )
        super().__init__(str(self))

    def __str__(self):
        message = f"({self.status})\nReason: {self.reason}\n"
        if self.headers:
            message += f"HTTP response headers: {self.headers}\n"
        if self.body:
            message += f"HTTP response body: {self.body}\n"
        return message


class MaxRetryError(Exception):
    pass


@pytest.fixture
def stub_kubernetes(monkeypatch):
    """Install a minimal fake 'kubernetes' package with no usable config."""

    def load_kube_config():
        raise ConfigException("Invalid kube-config file. No configuration found.")

    def load_incluster_config():
        raise ConfigException("Service host/port is not set.")

    modules = {
        "kubernetes": types.ModuleType("kubernetes"),
        "kubernetes.client": types.ModuleType("kubernetes.client"),
        "kubernetes.client.exceptions": types.ModuleType(
            "kubernetes.client.exceptions"
        ),
        "kubernetes.config": types.ModuleType("kubernetes.config"),
        "kubernetes.config.config_exception": types.ModuleType(
            "kubernetes.config.config_exception"
        ),
        "urllib3": types.ModuleType("urllib3"),
        "urllib3.exceptions": types.ModuleType("urllib3.exceptions"),
    }
    modules["kubernetes"].client = modules["kubernetes.client"]
    modules["kubernetes"].config = modules["kubernetes.config"]
    modules["kubernetes.config"].load_kube_config = load_kube_config
    modules["kubernetes.config"].load_incluster_config = load_incluster_config
    modules["kubernetes.client.exceptions"].ApiException = ApiException
    modules["kubernetes.config.config_exception"].ConfigException = ConfigException
    modules["urllib3.exceptions"].MaxRetryError = MaxRetryError
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)


def test_config_error_reports_kubeconfig_problem(stub_kubernetes):
    # Outside a cluster the in-cluster error alone is misleading; the
    # kubeconfig failure is the one the user needs to see.
    with pytest.raises(KubernetesError) as excinfo:
        CoreV1KubernetesClient()
    message = str(excinfo.value)
    assert "kubeconfig: Invalid kube-config file" in message
    assert "in-cluster: Service host/port is not set" in message


class FakeExecStream:
    """Stands in for kubernetes.stream.ws_client.WSClient after the exec."""

    def __init__(self, returncode, output=""):
        self.returncode = returncode
        self._output = output
        self.closed = False

    def run_forever(self, timeout=None):
        pass

    def read_all(self):
        return self._output

    def close(self):
        self.closed = True


@pytest.fixture
def connected_client(stub_kubernetes, monkeypatch):
    """A CoreV1KubernetesClient whose config loads and whose exec is faked."""
    exec_ = types.SimpleNamespace(calls=[], response=None, pods=[], list_error=None)

    class CoreV1Api:
        def list_namespaced_pod(self, namespace, label_selector):
            if exec_.list_error is not None:
                raise exec_.list_error
            return types.SimpleNamespace(items=exec_.pods)

        def connect_get_namespaced_pod_exec(self, *args, **kwargs):
            raise AssertionError("must be called through kubernetes.stream.stream")

    def stream(fn, **kwargs):
        exec_.calls.append(kwargs)
        return exec_.response

    stream_module = types.ModuleType("kubernetes.stream")
    stream_module.stream = stream
    monkeypatch.setitem(sys.modules, "kubernetes.stream", stream_module)
    monkeypatch.setattr(
        sys.modules["kubernetes.config"], "load_kube_config", lambda: None, raising=False
    )
    monkeypatch.setattr(sys.modules["kubernetes.client"], "CoreV1Api", CoreV1Api, raising=False)
    client = CoreV1KubernetesClient()
    return client, exec_


def test_exec_in_pod_raises_when_command_fails(connected_client):
    # Seen on a real cluster: exec'ing stress-ng in an image without it
    # returned the runtime's error text with status 127, and chaos-kit
    # reported the stress as injected.
    client, exec_ = connected_client
    exec_.response = FakeExecStream(
        127, 'exec: "stress-ng": executable file not found in $PATH\n'
    )
    with pytest.raises(KubernetesError) as excinfo:
        client.exec_in_pod("default", "api-1", ["stress-ng", "--cpu", "1"])
    message = str(excinfo.value)
    assert "default/api-1" in message
    assert "exited with status 127" in message
    assert "executable file not found" in message
    assert exec_.calls[0]["_preload_content"] is False
    assert exec_.response.closed


def test_exec_in_pod_succeeds_on_zero_exit(connected_client):
    client, exec_ = connected_client
    exec_.response = FakeExecStream(0, "ok\n")
    client.exec_in_pod("default", "api-1", ["sh", "-c", "echo ok"])
    assert exec_.response.closed


def test_exec_in_pod_raises_without_exit_status(connected_client):
    client, exec_ = connected_client
    exec_.response = FakeExecStream(None)
    with pytest.raises(KubernetesError, match="did not report an exit status"):
        client.exec_in_pod("default", "api-1", ["true"])


def _pod(name, phase="Running", deleting=False):
    return types.SimpleNamespace(
        metadata=types.SimpleNamespace(
            name=name, deletion_timestamp="2026-10-13T00:00:00Z" if deleting else None
        ),
        status=types.SimpleNamespace(phase=phase),
    )


def test_list_pods_skips_terminating_and_not_running_pods(connected_client):
    # Seen on a real cluster: right after pod_kill, the deleted pod is
    # still listed as Running (with a deletion timestamp) and its
    # replacement is Pending. Neither is a valid chaos target.
    client, exec_ = connected_client
    exec_.pods = [
        _pod("api-a", deleting=True),
        _pod("api-b"),
        _pod("api-c", phase="Pending"),
        _pod("api-d"),
    ]
    assert client.list_pods("default", "app=api") == ["api-b", "api-d"]


def test_list_pods_rbac_forbidden_does_not_claim_unreachable(connected_client):
    # Reproduced on a real kind cluster: a service account with no RBAC
    # grants on pods gets a 403 Forbidden back from a cluster that answered
    # immediately. Reporting that as "could not reach the Kubernetes API"
    # sends an operator chasing a network outage that doesn't exist.
    client, exec_ = connected_client
    exec_.list_error = ApiException(
        status=403,
        reason="Forbidden",
        body=(
            '{"kind":"Status","message":"pods is forbidden: User '
            '\\"system:serviceaccount:restricted-ns:limited-sa\\" cannot '
            'list resource \\"pods\\" in API group \\"\\" in the namespace '
            '\\"default\\""}'
        ),
    )
    with pytest.raises(KubernetesError) as excinfo:
        client.list_pods("default", "app=api")
    message = str(excinfo.value)
    assert "could not reach the Kubernetes API" not in message
    assert "403" in message
    assert "Forbidden" in message
    assert "pods is forbidden" in message


def test_list_pods_bad_request_does_not_claim_unreachable(connected_client):
    # Reproduced on a real, fully-reachable cluster: an invalid label
    # selector syntax ("app=@@@") gets a 400 Bad Request back, not a
    # connectivity failure.
    client, exec_ = connected_client
    exec_.list_error = ApiException(
        status=400,
        reason="Bad Request",
        body=(
            '{"kind":"Status","message":"unable to parse requirement: '
            'values[0][app]: Invalid value: \\"@@@\\""}'
        ),
    )
    with pytest.raises(KubernetesError) as excinfo:
        client.list_pods("default", "app=@@@")
    message = str(excinfo.value)
    assert "could not reach the Kubernetes API" not in message
    assert "400" in message
    assert "Bad Request" in message
    assert "unable to parse requirement" in message


def test_list_pods_bad_request_does_not_dump_http_headers(connected_client):
    # Reproduced on a real kind cluster: ApiException.__str__() appends the
    # full raw HTTP response headers (Audit-Id, X-Kubernetes-Pf-*,
    # Content-Length, Date, ...) whenever self.headers is set, which it
    # always is for a real API response. That multi-line blob must not leak
    # into the KubernetesError message, since it breaks the single-line
    # "Injection failed: ..." / "Verdict: ..." report format and buries the
    # one thing an operator needs (the body's message field).
    client, exec_ = connected_client
    exec_.list_error = ApiException(
        status=400,
        reason="Bad Request",
        body=(
            '{"kind":"Status","message":"unable to parse requirement: '
            'values[0][app]: Invalid value: \\"@@@\\""}'
        ),
        headers={
            "Audit-Id": "26bb4558-2936-41fe-b7d5-83fe48691be5",
            "Cache-Control": "no-cache, private",
            "Content-Type": "application/json",
            "X-Kubernetes-Pf-Flowschema-Uid": "48e52a99-b645-4a3e-9560-840a1d875ff8",
            "X-Kubernetes-Pf-Prioritylevel-Uid": "fc16fe07-7f1d-40af-beef-53e2be13d27e",
            "Date": "Mon, 28 Dec 2026 09:39:38 GMT",
            "Content-Length": "156",
        },
    )
    with pytest.raises(KubernetesError) as excinfo:
        client.list_pods("default", "app=@@@")
    message = str(excinfo.value)
    assert "HTTP response headers" not in message
    assert "Audit-Id" not in message
    assert "\n" not in message
    assert "400" in message
    assert "Bad Request" in message
    assert "unable to parse requirement" in message


def test_list_pods_connection_failure_still_reports_unreachable(connected_client):
    # A genuine connectivity failure (no response from the cluster at all)
    # should keep the "could not reach the Kubernetes API" wording.
    client, exec_ = connected_client
    exec_.list_error = MaxRetryError("connection refused")
    with pytest.raises(KubernetesError, match="could not reach the Kubernetes API"):
        client.list_pods("default", "app=api")
