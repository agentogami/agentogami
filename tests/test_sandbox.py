"""Execution posture tests that had no native twin when `agentogami/sandbox.py` (`ContainerSandbox.build_argv`) was deleted (05.74).

The mandatory execution boundary is `agentogami/adapters/execution.py` now (`DockerExecutionBackend`, `docker_argv`; 04.50, I14).
`docker_argv` is a pure function, so the posture is asserted flag by flag without running docker. The legacy cases, one by one:

| Legacy case (tests/test_sandbox.py) | Here |
|---|---|
| `TestFailClosedDoctrine` (5 cases) | moved by 03.22 to tests/kernel/runtime/test_execution_backend.py (`test_i14_*`) |
| `TestBuildArgvHardening::test_default_posture_has_all_mandated_flags`, `::test_resource_limits_are_applied` | tests/adapters/test_execution_docker.py::test_backend_isolation_digest_and_limits (read-only, cap-drop ALL, no-new-privileges, network none, user 65534, pids, memory, memory-swap, cpus, command last, no privileged flag) |
| `::test_readonly_rootfs_gets_tmpfs_scratch`, `::test_no_workspace_mounts_tmpfs_at_workdir`, `::test_workspace_binds_writable_at_workdir` | legacy-only mechanism (a writable host workspace bind and tmpfs at /tmp, /run, the workdir): the native plan binds the manifest read-only and gives scratch as one `/scratch` tmpfs, asserted in test_backend_isolation_digest_and_limits and tests/adapters/test_execution_docker.py::test_backend_scratch_quota_refuses_rounding_up |
| `::test_gvisor_runtime_flag`, `::test_workspace_only_workdir`, `::test_egress_enabled_without_proxy_is_refused`, `::test_egress_enabled_refused_even_with_proxy` | no twin: converted here (`TestDockerArgvPosture`) |
| `::test_exec_timeout_sourced_from_config` | legacy-only (`config.SANDBOX_EXEC_TIMEOUT_S`): the wall clock is the request's `ExecLimits.wall_time_s`, tests/adapters/test_execution_docker.py::test_backend_admission_delay_cannot_refresh_the_execution_deadline |
| `TestDinDBanned::test_wrong_tier_rejected_at_construction` | tests/adapters/test_execution_docker.py::test_backend_configuration_cannot_silently_drop_isolation and ::test_backend_rejects_invalid_operator_image_pins_at_construction |
| `TestDinDBanned::test_privileged_injection_guarded` | legacy-only (a subclass hook injecting flags into `build_argv`): `docker_argv` is a function over validated models and the twin asserts `--privileged`, `--cap-add`, `--env`, `-e`, `-v` are absent |
| `TestPathContainment` (3) | tests/test_scaffold_sandbox.py::test_resolve_within_refuses_traversal_and_symlink_escape (the scaffold seam keeps `resolve_within`); the execution manifest: tests/adapters/test_execution_docker.py::test_backend_rejects_manifest_aliases_before_artifact_reads |
| `TestSSRFBlocking` (6) | tests/adapters/test_egress_policy.py::test_egress_every_dns_answer_is_checked_before_any_dial (loopback, link-local metadata, private, unspecified, mapped v6; one private answer among public ones refuses) and ::test_egress_pins_numeric_answers_without_a_second_hostname_resolution (a public answer is allowed, no rebind) |
| `TestConformance` | legacy-only (the `Sandbox` protocol and `RefusingSandbox`): the scaffold seam keeps them, tests/test_scaffold_sandbox.py::test_refusing_sandbox_fails_closed |
| `TestStreamingOutputCap` (3) | tests/adapters/test_execution_docker.py::test_backend_real_bounds_memory_output_and_process_lifetime and tests/adapters/test_sandbox_runner.py::test_sandbox_megabyte_output_is_complete_and_only_excerpt_is_capped |
"""

from __future__ import annotations

import pytest

from agentogami.adapters.execution import docker_argv
from agentogami.contracts import ExecLimits, ExecRequest

DIGEST = "sha256:" + "a" * 64
IMAGE = "registry.example/execution@" + DIGEST
NAME = "agentogami-exec-" + "a" * 32


def _request(**changes) -> ExecRequest:
    return ExecRequest.model_validate({"op_id": "operation-a", "image_digest": DIGEST,
                                       "argv": ["python", "-c", "print('safe')"], "files": [],
                                       "scratch_quota_bytes": 5 * 1024 * 1024, "egress_hosts": [], **changes})


def _limits() -> ExecLimits:
    return ExecLimits.model_validate(dict(cpus=1.25, memory_bytes=64 * 1024 * 1024, max_processes=24,
                                          wall_time_s=10.0, output_bytes=4096))


def _argv(tmp_path, **kw) -> list[str]:
    request = kw.pop("request", None) or _request()
    return docker_argv(request, _limits(), image=IMAGE, manifest=tmp_path, name=NAME, **kw)


class TestDockerArgvPosture:
    def test_no_runtime_flag_by_default_and_a_named_runtime_is_passed(self, tmp_path) -> None:
        # was test_gvisor_runtime_flag
        assert "--runtime" not in _argv(tmp_path)
        argv = _argv(tmp_path, runtime="runsc")
        assert argv[argv.index("--runtime") + 1] == "runsc"
        assert argv.index("--runtime") < argv.index("--entrypoint")      # an option of docker, never of the command

    @pytest.mark.parametrize("runtime", ["", "runsc --privileged", "runsc;rm", "../runsc", "a b"])
    def test_a_runtime_that_could_carry_another_flag_is_refused(self, tmp_path, runtime) -> None:
        with pytest.raises(ValueError, match="runtime"):
            _argv(tmp_path, runtime=runtime)

    def test_the_only_workdir_is_the_read_only_manifest(self, tmp_path) -> None:
        # was test_workspace_only_workdir: the legacy writable workspace is the native read-only manifest
        argv = _argv(tmp_path)
        assert argv[argv.index("--workdir") + 1] == "/workspace"
        mounts = [argv[i + 1] for i, a in enumerate(argv) if a == "--mount"]
        assert mounts == [f"type=bind,src={tmp_path.resolve()},dst=/workspace,readonly"]

    def test_egress_hosts_without_the_broker_mount_are_refused(self, tmp_path) -> None:
        # was test_egress_enabled_without_proxy_is_refused: a host list alone never opens the network
        with pytest.raises(ValueError, match="egress is not supported"):
            _argv(tmp_path, request=_request(egress_hosts=["example.test:443"]))

    def test_the_broker_mount_without_egress_hosts_is_refused(self, tmp_path) -> None:
        with pytest.raises(ValueError, match="egress is not supported"):
            _argv(tmp_path, _egress_mount=f"type=volume,src={NAME}-egress,dst=/egress,readonly")

    def test_a_broker_mount_that_is_not_this_executions_own_is_refused(self, tmp_path) -> None:
        # was test_egress_enabled_refused_even_with_proxy: naming a proxy must not drop --network none
        request = _request(egress_hosts=["example.test:443"])
        for mount in ("type=bind,src=/,dst=/egress", f"type=volume,src={NAME}-egress,dst=/egress",
                      "type=volume,src=agentogami-exec-" + "b" * 32 + "-egress,dst=/egress,readonly"):
            with pytest.raises(ValueError, match="broker mount"):
                _argv(tmp_path, request=request, _egress_mount=mount)

    def test_with_the_broker_mount_the_network_is_still_none(self, tmp_path) -> None:
        argv = _argv(tmp_path, request=_request(egress_hosts=["example.test:443"]),
                     _egress_mount=f"type=volume,src={NAME}-egress,dst=/egress,readonly")
        assert argv[argv.index("--network") + 1] == "none"
        assert f"type=volume,src={NAME}-egress,dst=/egress,readonly" in argv
