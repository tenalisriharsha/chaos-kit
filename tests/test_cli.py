"""Tests for the chaoskit CLI."""

import textwrap

import pytest

from chaoskit.cli import main

VALID_YAML = textwrap.dedent(
    """\
    name: cli-demo
    description: demo
    steady_state:
      - name: errors
        query: rate(errors[5m])
        operator: lt
        threshold: 0.01
    actions:
      - type: pod_kill
        target:
          label_selector: app=api
    """
)


@pytest.fixture
def experiment_file(tmp_path):
    path = tmp_path / "exp.yaml"
    path.write_text(VALID_YAML)
    return path


def test_validate_ok(experiment_file, capsys):
    assert main(["validate", str(experiment_file)]) == 0
    out = capsys.readouterr().out
    assert "cli-demo" in out
    assert "OK" in out


def test_validate_invalid(tmp_path, capsys):
    path = tmp_path / "bad.yaml"
    path.write_text("actions: []")
    assert main(["validate", str(path)]) == 2
    assert "INVALID" in capsys.readouterr().err


def test_validate_missing_file(tmp_path, capsys):
    assert main(["validate", str(tmp_path / "nope.yaml")]) == 2
    assert "not found" in capsys.readouterr().err


def test_validate_rejects_wrong_typed_action_param(tmp_path, capsys):
    """A param type/range error must fail `validate`, not just `run`.

    Previously `count: "abc"` passed validate as OK and only surfaced as
    an InjectionError once `run` actually tried to inject the action.
    """
    path = tmp_path / "bad-params.yaml"
    path.write_text(
        textwrap.dedent(
            """\
            name: bad-params-test
            description: test
            steady_state:
              - name: low-error-rate
                query: rate(http_requests_total{status=~"5.."}[5m])
                operator: lt
                threshold: 0.01
            actions:
              - type: pod_kill
                target:
                  namespace: default
                  label_selector: app=api
                params:
                  count: "abc"
            """
        )
    )
    assert main(["validate", str(path)]) == 2
    err = capsys.readouterr().err
    assert "INVALID" in err
    assert "params.count" in err


def test_check_pass(experiment_file, prometheus, capsys):
    prometheus.respond_value(0.001)
    rc = main(["check", str(experiment_file), "--prometheus", prometheus.url])
    assert rc == 0
    out = capsys.readouterr().out
    assert "PASS errors" in out
    assert "Steady state: OK" in out
    assert prometheus.queries == ["rate(errors[5m])"]


def test_check_rounds_unrounded_float_probe_value(experiment_file, prometheus, capsys):
    """histogram_quantile() on real Prometheus data routinely returns values
    like 0.09900000000000002 (linear interpolation across bucket
    boundaries). `chaoskit check`'s output must show a readable rounded
    value, not raw float repr."""
    ugly_value = 0.1 + 0.2 - 0.3 + 0.099  # 0.09900000000000006
    prometheus.respond_value(ugly_value)
    rc = main(["check", str(experiment_file), "--prometheus", prometheus.url])
    assert rc == 1
    out = capsys.readouterr().out
    assert repr(ugly_value) not in out
    assert str(ugly_value) not in out
    assert "value=0.099 " in out


def test_check_fail(experiment_file, prometheus, capsys):
    prometheus.respond_value(0.5)
    rc = main(["check", str(experiment_file), "--prometheus", prometheus.url])
    assert rc == 1
    out = capsys.readouterr().out
    assert "FAIL errors" in out
    assert "VIOLATED" in out


def test_check_unreachable(experiment_file, capsys):
    rc = main(["check", str(experiment_file), "--prometheus", "http://127.0.0.1:1"])
    assert rc == 2
    assert "ERROR" in capsys.readouterr().err


@pytest.fixture
def fake_k8s(monkeypatch):
    import chaoskit.cli
    from fakes import FakeKubernetesClient

    client = FakeKubernetesClient({("default", "app=api"): ["api-1"]})
    monkeypatch.setattr(chaoskit.cli, "_build_kubernetes_client", lambda: client)
    return client


@pytest.mark.parametrize("command", ["check", "run"])
def test_malformed_prometheus_url(command, experiment_file, fake_k8s, capsys):
    rc = main([command, str(experiment_file), "--prometheus", "not-a-url"])
    assert rc == 2
    error = capsys.readouterr().err
    assert "invalid prometheus URL" in error
    assert "not-a-url" in error
    assert "returned" not in error
    assert fake_k8s.deleted == []


def test_run_pass(experiment_file, prometheus, fake_k8s, capsys):
    prometheus.respond_value(0.001)  # pre-check
    prometheus.respond_value(0.002)  # post-check
    rc = main(
        ["run", str(experiment_file), "--prometheus", prometheus.url, "--settle", "0"]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "Injected chaos" in out
    assert "pod_kill" in out
    assert "experiment PASSED" in out
    assert fake_k8s.deleted == [("default", "api-1")]
    assert prometheus.queries == ["rate(errors[5m])"] * 2


def test_run_aborts_when_pre_check_fails(experiment_file, prometheus, fake_k8s, capsys):
    prometheus.respond_value(0.5)  # pre-check fails
    rc = main(
        ["run", str(experiment_file), "--prometheus", prometheus.url, "--settle", "0"]
    )
    assert rc == 1
    out = capsys.readouterr().out
    assert "ABORTED" in out
    assert fake_k8s.deleted == []
    assert prometheus.queries == ["rate(errors[5m])"]


def test_run_fails_when_system_does_not_recover(
    experiment_file, prometheus, fake_k8s, capsys
):
    prometheus.respond_value(0.001)  # pre-check
    prometheus.respond_value(0.5)  # post-check violates
    rc = main(
        ["run", str(experiment_file), "--prometheus", prometheus.url, "--settle", "0"]
    )
    assert rc == 1
    out = capsys.readouterr().out
    assert "experiment FAILED" in out
    assert fake_k8s.deleted == [("default", "api-1")]


MULTI_ACTION_YAML = textwrap.dedent(
    """\
    name: cli-multi
    description: demo
    steady_state:
      - name: errors
        query: rate(errors[5m])
        operator: lt
        threshold: 0.01
    actions:
      - type: pod_kill
        target:
          namespace: default
          label_selector: app=api
        params:
          count: 1
      - type: cpu_stress
        target:
          namespace: default
          label_selector: app=missing
      - type: pod_kill
        target:
          namespace: default
          label_selector: app=api
    """
)


def test_run_reports_earlier_injections_when_a_later_action_fails(
    tmp_path, prometheus, fake_k8s, capsys
):
    """action 2 of 3 fails: the report must still name action 1's effects."""
    path = tmp_path / "multi.yaml"
    path.write_text(MULTI_ACTION_YAML)
    prometheus.respond_value(0.001)  # pre-check passes, so injection is attempted

    rc = main(["run", str(path), "--prometheus", prometheus.url, "--settle", "0"])

    assert rc == 3
    out, err = capsys.readouterr()
    assert "Injected chaos" in out
    assert "deleted 1 pod(s): api-1" in out
    assert "no pods found matching 'app=missing'" in err
    assert fake_k8s.deleted == [("default", "api-1")]


def test_run_interrupted_exits_130(experiment_file, prometheus, fake_k8s, monkeypatch, capsys):
    import chaoskit.cli

    def raise_interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(chaoskit.cli, "run_experiment", raise_interrupt)
    prometheus.respond_value(0.001)

    rc = main(
        ["run", str(experiment_file), "--prometheus", prometheus.url, "--settle", "0"]
    )

    assert rc == 130
    assert "INTERRUPTED" in capsys.readouterr().err


def test_run_json_report(experiment_file, prometheus, fake_k8s, capsys):
    import json

    prometheus.respond_value(0.001)  # pre-check
    prometheus.respond_value(0.002)  # post-check
    rc = main(
        [
            "run",
            str(experiment_file),
            "--prometheus",
            prometheus.url,
            "--settle",
            "0",
            "--json",
        ]
    )
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["experiment"]["name"] == "cli-demo"
    assert data["verdict"] == "passed"
    assert data["steady_state"]["pre"][0]["passed"] is True
    assert data["steady_state"]["post"][0]["passed"] is True
    assert data["injections"][0]["type"] == "pod_kill"
    assert data["duration_seconds"] >= 0


def test_run_json_report_aborted(experiment_file, prometheus, fake_k8s, capsys):
    import json

    prometheus.respond_value(0.5)  # pre-check fails
    rc = main(
        [
            "run",
            str(experiment_file),
            "--prometheus",
            prometheus.url,
            "--settle",
            "0",
            "--json",
        ]
    )
    assert rc == 1
    data = json.loads(capsys.readouterr().out)
    assert data["verdict"] == "aborted"
    assert data["steady_state"]["post"] is None
    assert fake_k8s.deleted == []


def test_run_without_kubernetes_package(experiment_file, monkeypatch, capsys):
    import chaoskit.cli
    from chaoskit.injectors.kubernetes import KubernetesError

    def _raise():
        raise KubernetesError("the 'kubernetes' package is required")

    monkeypatch.setattr(chaoskit.cli, "_build_kubernetes_client", _raise)
    rc = main(["run", str(experiment_file)])
    assert rc == 2
    assert "ERROR" in capsys.readouterr().err


def test_run_kubernetes_unreachable(experiment_file, prometheus, monkeypatch, capsys):
    """A cluster that can't be reached must print a clean ERROR line, not a
    raw urllib3/kubernetes-client traceback."""
    import chaoskit.cli
    from chaoskit.injectors.kubernetes import KubernetesError

    class UnreachableKubernetesClient:
        def list_pods(self, namespace, label_selector):
            raise KubernetesError("could not reach the Kubernetes API: connection refused")

        def delete_pod(self, namespace, name):
            raise KubernetesError("could not reach the Kubernetes API: connection refused")

        def exec_in_pod(self, namespace, name, command):
            raise KubernetesError("could not reach the Kubernetes API: connection refused")

    prometheus.respond_value(0.001)  # pre-check passes, so injection is attempted
    monkeypatch.setattr(
        chaoskit.cli, "_build_kubernetes_client", UnreachableKubernetesClient
    )
    rc = main(
        ["run", str(experiment_file), "--prometheus", prometheus.url, "--settle", "0"]
    )
    assert rc == 3
    out, err = capsys.readouterr()
    assert "ERROR" in err
    assert "Traceback" not in err
    assert "Injected chaos" in out


def test_run_post_check_prometheus_error_still_reports_completed_injection(
    experiment_file, prometheus, fake_k8s, capsys
):
    """If Prometheus becomes unreachable on the post-injection check (after
    chaos has already been injected into real pods), the operator must
    still get a resilience report naming what was injected -- not a bare
    ERROR line with no record that a pod was just killed."""
    prometheus.respond_value(0.001)  # pre-check succeeds
    prometheus.respond_connection_error()  # post-check: prometheus becomes unreachable

    rc = main(
        ["run", str(experiment_file), "--prometheus", prometheus.url, "--settle", "0"]
    )

    out, err = capsys.readouterr()
    assert fake_k8s.deleted == [("default", "api-1")]
    assert "Injected chaos" in out
    assert "pod_kill" in out
    assert rc != 0


def test_check_non_json_prometheus_response(experiment_file, prometheus, capsys):
    prometheus.respond_raw(b"<html>login</html>")
    assert main(["check", str(experiment_file), "--prometheus", prometheus.url]) == 2
    assert "ERROR: prometheus returned a non-JSON response" in capsys.readouterr().err


def test_check_nan_prometheus_value_is_an_error_not_a_pass_or_fail(
    experiment_file, prometheus, capsys
):
    # histogram_quantile over an empty bucket, or a 0/0 rate ratio, makes
    # Prometheus legitimately return the string "NaN". chaoskit must report
    # that as an ERROR, not silently evaluate the probe against nan and
    # print a PASS/FAIL as if it were a real measurement.
    prometheus.respond(
        {"status": "success", "data": {"result": [{"value": [0, "NaN"]}]}}
    )
    rc = main(["check", str(experiment_file), "--prometheus", prometheus.url])
    captured = capsys.readouterr()
    assert rc == 2
    assert "ERROR" in captured.err
    assert "value=nan" not in captured.out
    assert "PASS" not in captured.out
    assert "FAIL" not in captured.out


def test_validate_undecodable_file(tmp_path, capsys):
    path = tmp_path / "binary.yaml"
    path.write_bytes(b"\xff\xfe\x00not utf-8")
    assert main(["validate", str(path)]) == 2
    assert "INVALID: cannot read experiment file" in capsys.readouterr().err


@pytest.mark.parametrize("settle", ["-1", "nan", "inf", "soon"])
def test_run_rejects_invalid_settle_before_injecting(
    experiment_file, prometheus, fake_k8s, settle, capsys
):
    # Previously '--settle -1' deleted pods and then crashed in time.sleep()
    # with a traceback and no report.
    with pytest.raises(SystemExit) as excinfo:
        main(["run", str(experiment_file), "--prometheus", prometheus.url,
              "--settle", settle])
    assert excinfo.value.code == 2
    assert "--settle" in capsys.readouterr().err
    assert fake_k8s.deleted == []
    assert prometheus.queries == []
